import asyncio
import errno
import io
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import aiohttp
import discord
import httpx
import httpx2
from google import genai

from access import Access, AccessChanged, AccessError
from app import GEMINI_HTTP_OPTIONS, WORKSPACE_FILE_LIMIT, Memory, SplatcloudBot, Workspace
from gemini_limits import GeminiLimits
from nextcloud import DAV, OC, Nextcloud, NextcloudError
from test_app import department_message, gemini_response, message, ready_bot
from test_briefing import NOW, rss_feed, settings as briefing_settings
from test_nextcloud import ACCOUNT_PATH, AUTH, BASE, PASSWORD, USERNAME, multistatus
from uploads import CHUNK, MIB, Result, TransferError, UploadSettings, Uploads, attachment_url, reservation_path, reserved_file
from v3_store import V3Store
from verify_upload_route import cleanup_canary, verify_route

CDN = 'https://cdn.discordapp.com/attachments/20/30/'
PRIVATE_QUERY = 'ex=redacted-test&hm=pretend-signature'


def attachment(name='report.txt', size=5, url=None):
    return SimpleNamespace(filename=name, size=size, url=url or CDN + name + '?' + PRIVATE_QUERY)


class UploadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.memory = Memory(self.db, 10)
        self.access = Access(self.db, 10)
        self.access.change(10, 'add', 11)
        self.access.change(10, 'allowpath', 11, '/Uploads')
        self.access.change(10, 'uploadpath', 11, '/Uploads')
        self.lease = self.access.lease(11)
        self.settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}), file_bytes=10, batch_bytes=15)
        self.files = {}
        self.directories = {ACCOUNT_PATH + "/Uploads": 1}
        self.requests = []

    async def clients(self, *, cdn=None, dav=None, settings=None):
        self.cdn = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(cdn or self.download)))
        self.http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(dav or self.dav)))
        cloud = Nextcloud(self.http, BASE, USERNAME, PASSWORD)
        return Uploads(settings or self.settings, self.cdn), cloud

    def bot(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        return ready_bot(SplatcloudBot(10, 'unused', None, self.memory, Workspace(Path(temporary) / 'workspace'),
                            self.http, BASE, nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD,
                            upload_settings=replace(self.settings, channel_id=99), attachment_http=self.cdn))

    def download(self, request):
        self.assertEqual(request.url.host, 'cdn.discordapp.com')
        self.assertNotIn('Authorization', request.headers)
        self.assertEqual(request.headers.get('accept-encoding'), 'identity')
        return httpx.Response(200, content=b'hello')

    def dav(self, request):
        self.assertEqual(request.headers['Authorization'], AUTH)
        path = request.url.path.rstrip('/')
        self.requests.append((request.method, path))
        if request.method == 'MKCOL':
            self.assertNotIn('If-None-Match', request.headers)
            if path in self.directories:
                return httpx.Response(412)
            if str(Path(path).parent) not in self.directories:
                return httpx.Response(409)
            self.directories[path] = len(self.directories) + 1
            return httpx.Response(201)
        if request.method == 'PROPFIND':
            if path in self.directories:
                entries = [(path, True, {OC + 'fileid': self.directories[path], DAV + 'getetag': 'dir-etag'})]
                if request.headers.get('Depth') == '1':
                    entries.extend((item, False, {}) for item in self.files if str(Path(item).parent) == path)
                return multistatus(*entries)
            if path in self.files:
                return multistatus((path, False, {OC + 'fileid': 19, DAV + 'getetag': 'file-etag',
                                                  DAV + 'getcontentlength': len(self.files[path])}))
            return httpx.Response(404)
        if request.method == 'DELETE':
            if path in self.files:
                self.assertEqual(request.headers['If-Match'], '"file-etag"')
                del self.files[path]
            elif path in self.directories:
                self.assertNotIn('If-Match', request.headers)
                self.assertFalse(any(item.startswith(path + '/') for item in self.files))
                del self.directories[path]
            else:
                return httpx.Response(404)
            return httpx.Response(204)
        if request.method == 'PUT':
            self.assertIn(str(Path(path).parent), self.directories)
            self.assertEqual(request.headers['If-None-Match'], '*')
            self.assertEqual(request.headers['Content-Length'], str(len(request.content)))
            self.assertNotIn('Transfer-Encoding', request.headers)
            self.assertEqual(request.headers['OC-Checksum'], 'SHA256:' + hashlib.sha256(request.content).hexdigest())
            if path in self.files:
                return httpx.Response(412)
            self.files[path] = request.content
            return httpx.Response(201, headers={'ETag': '"file-etag"'})
        if request.method == 'GET':
            self.assertEqual(request.headers['If-Match'], '"file-etag"')
            return httpx.Response(200, content=self.files[path], headers={'ETag': '"file-etag"'})
        self.fail('Unexpected WebDAV operation')

    async def test_multiple_attachments_and_authenticated_links(self):
        uploads, cloud = await self.clients()
        results = await uploads.run(self.lease, cloud, None, [attachment(), attachment('report2.txt')])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.status == 'Uploaded and verified' for r in results))
        self.assertTrue(all(r.link == BASE + '/index.php/f/19' for r in results))
        self.assertEqual(results[0].size, 5)
        self.assertRegex(results[0].path, r'^/Uploads/[0-9a-f]{32}/report\.txt$')
        self.assertEqual(Path(results[0].path).parent, Path(results[1].path).parent)
        self.assertEqual(self.files[ACCOUNT_PATH + results[0].path], b'hello')
        self.assertEqual([method for method, _ in self.requests].count('MKCOL'), 1)
        rendered = str(results[0].embed(lambda text: text).to_dict())
        self.assertIn('Prepared by Splatcloud Management™', rendered)
        self.assertNotIn(PRIVATE_QUERY, rendered)
        self.assertNotIn(PASSWORD, rendered)

    async def test_existing_file_is_never_overwritten(self):
        uploads, cloud = await self.clients()
        path = ACCOUNT_PATH + '/Uploads/report.txt'
        self.files[path] = b'original bytes'
        (result,) = await uploads.run(self.lease, cloud, '/Uploads', [attachment()])
        self.assertEqual(result.status, 'Uploaded and verified')
        self.assertNotEqual(ACCOUNT_PATH + result.path, path)
        self.assertEqual(self.files[path], b'original bytes')
        self.assertEqual(self.files[ACCOUNT_PATH + result.path], b'hello')

    async def test_same_filename_concurrent_across_users_uses_separate_reservations(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def cdn(request):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return self.download(request)

        uploads, cloud = await self.clients(cdn=cdn)
        first = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            (other,) = await uploads.run(self.access.lease(10), cloud, None, [attachment()])
            self.assertEqual(other.status, 'Uploaded and verified')
            with self.assertRaisesRegex(TransferError, 'capacity is busy'):
                await uploads.run(self.lease, cloud, None, [attachment('other.txt')])
        finally:
            release.set()
        (success,) = await first
        self.assertEqual(success.status, 'Uploaded and verified')
        self.assertNotEqual(success.path, other.path)
        self.assertEqual([m for m, _ in self.requests].count('PUT'), 2)
        self.assertFalse(uploads.active)
        self.assertFalse(uploads.reservations)

    async def test_refuses_unverified_route_without_sending_requests(self):
        uploads, cloud = await self.clients(settings=UploadSettings())
        with self.assertRaisesRegex(TransferError, 'verifies directory reservation'):
            await uploads.run(self.lease, cloud, '/Uploads', [attachment()])
        self.assertEqual(self.requests, [])
        self.access.change(10, 'uploadpath', 11, None)
        with self.assertRaisesRegex(TransferError, 'default upload directory'):
            await uploads.run(self.access.lease(11), cloud, None, [attachment()])

    async def test_filename_directory_and_actual_size_limits(self):
        def cdn(request):
            return httpx.Response(200, content=b'012345678901')

        uploads, cloud = await self.clients(cdn=cdn)
        results = await uploads.run(self.lease, cloud, None, [attachment('..'), attachment('over.txt', 11),
                                    attachment('lying.txt', 10)])
        self.assertIn('filename', results[0].status)
        self.assertIn('per-file', results[1].status)
        self.assertIn('transferred bytes exceeded', results[2].status)
        self.assertNotIn('PUT', [m for m, _ in self.requests])
        self.assertFalse(self.files)
        with self.assertRaisesRegex(AccessError, 'authorized paths'):
            await uploads.run(self.lease, cloud, '/Uploads-other', [attachment()])

    async def test_batch_limit_includes_bytes_from_earlier_files(self):
        uploads, cloud = await self.clients(settings=UploadSettings(verified_dirs=frozenset({'/Uploads'}),
                                                                     file_bytes=5, batch_bytes=5))
        one, two = await uploads.run(self.lease, cloud, None, [attachment(), attachment('second.txt')])
        self.assertEqual(one.status, 'Uploaded and verified')
        self.assertIn('batch size limit', two.status)
        self.assertEqual(len(self.files), 1)

    def test_upload_settings_allow_at_most_twenty_mib_per_file(self):
        settings = UploadSettings.from_env({})
        self.assertEqual(settings, UploadSettings())
        self.assertEqual((settings.file_bytes, settings.batch_bytes), (20 * MIB, 24 * MIB))
        self.assertEqual(UploadSettings.from_env({'SPLATCLOUD_UPLOAD_FILE_MIB': '20'}), settings)
        with self.assertRaisesRegex(ValueError, 'SPLATCLOUD_UPLOAD_FILE_MIB must be between 1 and 20'):
            UploadSettings.from_env({'SPLATCLOUD_UPLOAD_FILE_MIB': '21'})
        with self.assertRaisesRegex(ValueError, 'batch limits'):
            UploadSettings.from_env({'SPLATCLOUD_UPLOAD_BATCH_MIB': '19'})

    def test_upload_channel_configuration_requires_a_numeric_channel_id(self):
        self.assertEqual(UploadSettings.from_env({'UPLOAD_CHANNEL_ID': ' 123 '}).channel_id, 123)
        for invalid in ('-1', '#uploads', '<#123>', '18446744073709551616'):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, 'UPLOAD_CHANNEL_ID'):
                UploadSettings.from_env({'UPLOAD_CHANNEL_ID': invalid})

    async def test_twenty_mib_file_and_twenty_four_mib_batch_boundaries(self):
        sizes = {'large.bin': 20 * MIB, 'last.bin': 4 * MIB}
        downloaded = []

        class AttachmentStream(httpx.AsyncByteStream):
            def __init__(self, size):
                self.size = size

            async def __aiter__(self):
                chunk = b'x' * CHUNK
                for _ in range(self.size // CHUNK):
                    yield chunk

        def cdn(request):
            name = request.url.path.rsplit('/', 1)[-1]
            downloaded.append(name)
            self.assertNotIn('Authorization', request.headers)
            return httpx.Response(200, stream=AttachmentStream(sizes[name]))

        settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}))
        uploads, cloud = await self.clients(cdn=cdn, settings=settings)
        results = await uploads.run(self.lease, cloud, None, [
            attachment('large.bin', 20 * MIB), attachment('too-large.bin', 20 * MIB + 1),
            attachment('over-total.bin', 4 * MIB + 1), attachment('last.bin', 4 * MIB),
            attachment('over-by-one.bin', 1), attachment('bad-metadata.bin', -1),
        ])
        self.assertEqual([result.outcome for result in results],
                         ['verified', 'failed', 'failed', 'verified', 'failed', 'failed'])
        self.assertIn('per-file size limit of 20 MiB', results[1].status)
        self.assertIn('24 MiB total', results[2].status)
        self.assertIn('24 MiB total', results[4].status)
        self.assertIn('invalid size metadata', results[5].status)
        self.assertEqual(downloaded, ['large.bin', 'last.bin'])
        self.assertEqual({Path(path).name: len(body) for path, body in self.files.items()}, sizes)
        self.assertEqual(Path(results[0].path).parent, Path(results[3].path).parent)
        for method, count in (('MKCOL', 1), ('PUT', 2), ('GET', 2)):
            self.assertEqual([request_method for request_method, _ in self.requests].count(method), count)

    async def test_maximum_upload_batches_overlap_ai_and_briefing(self):
        ready, release = asyncio.Event(), asyncio.Event()
        staged = 0
        sizes = {"large.bin": 20 * MIB, "tail.bin": 4 * MIB}
        ai_operations = []

        class AttachmentStream(httpx.AsyncByteStream):
            def __init__(self, size):
                self.size = size

            async def __aiter__(self):
                chunk = b"x" * CHUNK
                for index in range(self.size // CHUNK):
                    if index % 16 == 0:
                        await asyncio.sleep(0)
                    yield chunk

        def cdn(request):
            self.assertNotIn("Authorization", request.headers)
            name = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, stream=AttachmentStream(sizes[name]))

        async def provider(request):
            nonlocal staged
            if request.url.host == httpx.URL(BASE).host:
                if request.method == "PUT" and request.url.path.endswith("/large.bin"):
                    staged += 1
                    if staged == 2:
                        ready.set()
                    await release.wait()
                return self.dav(request)
            self.assertNotIn("Authorization", request.headers)
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json={
                    "current": {"time": int(NOW.timestamp()), "temperature_2m": 8, "apparent_temperature": 5},
                    "daily": {"time": [int((NOW - timedelta(hours=7)).timestamp())],
                              "temperature_2m_min": [3], "temperature_2m_max": [15]},
                    "hourly": {"time": [int((NOW + timedelta(hours=i)).timestamp()) for i in range(7)],
                               "temperature_2m": [8, 9, 10, 12, 14, 15, 16],
                               "precipitation_probability": [65, 25, 10, 10, 30, 40, 50],
                               "wind_speed_10m": [12, 13, 15, 14, 12, 11, 10]},
                })
            if request.url.host == "www.apple.com":
                return rss_feed(("A synthetic technology update", "https://www.apple.com/newsroom/test/",
                                 NOW - timedelta(hours=1), "A synthetic technology update is available."))
            return httpx.Response(503)

        def generation(request):
            body = json.loads(request.content)
            if body.get("tools"):
                response = body["contents"][-1]["parts"][0]
                if "functionResponse" in response:
                    ai_operations.append("workspace follow-up")
                    self.assertEqual(response["functionResponse"]["response"]["result"], "Created note")
                    return gemini_response({"text": "Workspace note saved."})
                ai_operations.append("workspace call")
                return gemini_response({"functionCall": {
                    "name": "create_file", "args": {"filename": "note", "content": "a" * 90_000},
                }})
            ai_operations.append("briefing summary")
            return gemini_response({"text": '["A synthetic technology update is available."]'})

        local = self.enterContext(tempfile.TemporaryDirectory())
        workspace = Workspace(Path(local) / "workspace")
        for number in range(WORKSPACE_FILE_LIMIT - 1):
            (workspace.root / str(number)).touch()
        limits = GeminiLimits()
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(provider)))
        attachments = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(cdn)))
        gemini_http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.MockTransport(generation),
            event_hooks={"request": [limits.before_request], "response": [limits.observe_response]},
        ))
        ai = self.enterContext(genai.Client(
            api_key="fake-test-key", vertexai=False,
            http_options=GEMINI_HTTP_OPTIONS.model_copy(update={"httpx_async_client": gemini_http}),
        ))
        async_ai = await self.enterAsyncContext(ai.aio)
        bot = ready_bot(SplatcloudBot(
            10, "gemini-flash-latest", async_ai, self.memory, workspace, http, BASE,
            nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD,
            attachment_http=attachments, gemini_limits=limits,
            upload_settings=UploadSettings(channel_id=99, verified_dirs=frozenset({"/Uploads"})),
            briefing_settings=briefing_settings(WEATHER_CITY="Synthetic city", WEATHER_COUNTRY="IT",
                                                WEATHER_LATITUDE="47.12", WEATHER_LONGITUDE="12.45"),
            clock=lambda: NOW,
        ))
        first, second = [department_message("!upload", owner_id=user) for user in (10, 11)]
        for request in (first, second):
            request.attachments = [attachment(name, size) for name, size in sizes.items()]
        ask = department_message("!ai Create the workspace note")
        preview = department_message("!briefing")

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(bot.on_message(first))
            tasks.create_task(bot.on_message(second))
            try:
                await asyncio.wait_for(ready.wait(), 15)
                await asyncio.gather(bot.on_message(ask), bot.on_message(preview))
            finally:
                release.set()

        self.assertEqual(staged, 2)
        self.assertEqual(ai_operations.count("workspace call"), 1)
        self.assertEqual(ai_operations.count("workspace follow-up"), 1)
        self.assertEqual(ai_operations.count("briefing summary"), 1)
        self.assertEqual((workspace.root / "note").stat().st_size, 90_000)
        self.assertIn("Workspace note saved.", ask.channel.send.await_args.args[0])
        embed = preview.private_reply.await_args.kwargs["embed"]
        self.assertIn("Splatcloud Daily Briefing", embed.title)
        self.assertIn("5°C", str(embed.to_dict()))
        for request in (first, second):
            self.assertEqual(request.channel.send.await_args.kwargs["embed"].description, "2 verified")
            request.channel.send.return_value.delete.assert_awaited_once()
            self.assertEqual(request.private_reply.await_count, 2)
            request.delete.assert_awaited_once()
        self.assertFalse(bot.uploads.active)
        self.assertEqual(self.memory.v3.upload_totals()["verified"], (4, 48 * MIB))

    async def test_ten_attachment_limit_rejects_the_whole_oversized_batch(self):
        settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}))
        uploads, cloud = await self.clients(settings=settings)
        attachments = [attachment(f'{index}.txt') for index in range(11)]
        with self.assertRaisesRegex(TransferError, 'one to ten files'):
            await uploads.run(self.lease, cloud, None, attachments)
        self.assertFalse(self.requests)
        results = await uploads.run(self.lease, cloud, None, attachments[:10])
        self.assertEqual(len(results), 10)
        self.assertTrue(all(result.outcome == 'verified' for result in results))

    async def test_invalid_urls_credentials_and_redirects_are_blocked(self):
        bad = ['http://cdn.discordapp.com/attachments/20/30/file',
               'https://cdn.discordapp.com.evil.example/attachments/20/30/file',
               'https://cdn.discordapp.com@127.0.0.1/attachments/20/30/file',
               'https://127.0.0.1/attachments/20/30/file', 'https://cdn.discordapp.com:444/attachments/20/30/file',
               CDN + '%2e%2e', CDN + 'name%2Fsecret', CDN + 'evil\nname', CDN + 'name#fragment']
        for url in bad:
            with self.subTest(url=url), self.assertRaises(TransferError):
                attachment_url(url)
        cdn_calls = []

        def cdn(request):
            cdn_calls.append(request.url.host)
            return httpx.Response(302, headers={'Location': 'https://127.0.0.1/' + PRIVATE_QUERY})

        uploads, cloud = await self.clients(cdn=cdn)
        (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
        self.assertEqual(cdn_calls, ['cdn.discordapp.com'])
        self.assertIn('trusted', result.status)
        self.assertNotIn(PRIVATE_QUERY, result.status)
        self.assertNotIn('PUT', [m for m, _ in self.requests])

    async def test_malformed_cdn_redirect_fails_one_attachment_and_preserves_receipts(self):
        downloads = []

        def cdn(request):
            self.assertEqual(request.url.host, 'cdn.discordapp.com')
            self.assertNotIn('Authorization', request.headers)
            name = request.url.path.rsplit('/', 1)[-1]
            downloads.append(name)
            if name == 'broken.txt':
                return httpx.Response(302, headers={
                    'Location': CDN + 'redirected.txt?' + PRIVATE_QUERY,
                })
            return self.download(request)

        await self.clients(cdn=cdn)
        cmd = department_message('!upload', owner_id=11)
        cmd.attachments = [attachment('first.txt'), attachment('broken.txt'), attachment('last.txt')]
        # HTTPX pre-parses absolute Location headers even with redirects disabled.
        # Inject the parsing error at the application's join so the regression exercises that boundary.
        with patch.object(httpx.URL, 'join', side_effect=httpx.InvalidURL(PRIVATE_QUERY)) as join:
            await self.bot().on_message(cmd)
        join.assert_called_once()

        self.assertEqual(downloads, ['first.txt', 'broken.txt', 'last.txt'])
        cmd.delete.assert_not_awaited()
        replies = [call.kwargs['embed'].to_dict() for call in cmd.private_reply.await_args_list]
        fields = [{field['name']: field['value'] for field in embed['fields']} for embed in replies]
        self.assertEqual([item['Outcome'] for item in fields], ['Verified', 'Failed', 'Verified'])
        self.assertIn('invalid redirect', fields[1]['Status'])
        self.assertNotIn('Destination', fields[1])
        self.assertNotIn(PRIVATE_QUERY, str(replies))
        self.assertEqual([Path(path).name for path in self.files], ['first.txt', 'last.txt'])

    async def test_cdn_byte_rejections_are_counted_and_redacted(self):
        cases = (
            (b'longer', 'identity', 'excess_bytes', 6, 1),
            (b'ab', 'identity', 'short_read', 2, 2),
            (b'', ' GZip ', 'encoding', 0, 1),
            (b'', PRIVATE_QUERY, 'encoding', 0, 1),
        )
        for body, encoding, reason, received, attempts in cases:
            with self.subTest(reason=reason, encoding=encoding):
                self.requests.clear()
                await self.clients(cdn=lambda _: httpx.Response(
                    200, content=body, headers={'Content-Encoding': encoding},
                ))
                cmd = department_message('!upload', owner_id=11)
                cmd.attachments = [attachment('private-filename.heic')]
                with self.assertLogs('splatcloud.audit', 'INFO') as events:
                    await self.bot().on_message(cmd)
                records, _ = self.memory.v3.uploads(1, 11)
                last_record = records[0]
                self.assertEqual(last_record.outcome, 'failed')
                diagnostics = [line for line in events.output if 'upload_download_rejected' in line]
                self.assertEqual(len(diagnostics), attempts)
                for number, line in enumerate(diagnostics, 1):
                    for field in (f'reference={last_record.reference}', f'attempt={number}',
                                  'advertised_bytes=5', f'received_bytes={received}',
                                  'http_status=200', f'reason={reason}'):
                        self.assertIn(field, line)
                    self.assertNotIn('private-filename.heic', line)
                    self.assertNotIn(PRIVATE_QUERY, line)
                    self.assertNotIn(PASSWORD, line)
                    if body:
                        self.assertNotIn(f'={body.decode()}', line)
                self.assertIn('encoding=' + ({' GZip ': 'gzip', PRIVATE_QUERY: 'other'}.get(encoding, encoding)),
                              diagnostics[0])
                self.assertIn(f'cdn_content_length={len(body) if body else "unavailable"}', diagnostics[0])
                self.assertEqual([method for method, _ in self.requests], ['PROPFIND'])
                self.assertEqual(cmd.channel.send.await_args.kwargs['embed'].fields[0].value, 'Failed')
                cmd.channel.send.return_value.delete.assert_awaited_once()
                cmd.delete.assert_not_awaited()

    async def test_transient_cdn_retry_starts_with_empty_scratch_and_preserves_image_bytes(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'bad'
                raise httpx.ReadError(PRIVATE_QUERY)

        cases = (
            ('photo.heic', lambda: httpx.Response(200, content=b'short'), 'short_read', 5),
            ('photo.heif', lambda: httpx.Response(503), 'http_status', 0),
            ('other.heic', lambda: httpx.Response(200, stream=Interrupted()), 'interrupted', 3),
        )
        image = b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic'
        for name, first, reason, received in cases:
            with self.subTest(reason=reason):
                calls = []
                self.requests.clear()

                def cdn(request):
                    self.assertNotIn('Authorization', request.headers)
                    calls.append(request.url)
                    return first() if len(calls) == 1 else httpx.Response(200, content=image)

                settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}))
                uploads, cloud = await self.clients(cdn=cdn, settings=settings)
                with self.assertLogs('splatcloud.audit', 'INFO') as events:
                    (result,) = await uploads.run(self.lease, cloud, None, [attachment(name, len(image))])
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(len(calls), 2)
                self.assertEqual(result.outcome, 'verified')
                self.assertEqual(result.sha256, hashlib.sha256(image).hexdigest())
                self.assertEqual(self.files[ACCOUNT_PATH + result.path], image)
                self.assertEqual([method for method, _ in self.requests].count('PUT'), 1)
                diagnostic, = [line for line in events.output if 'upload_download_rejected' in line]
                self.assertIn(f'received_bytes={received}', diagnostic)
                self.assertIn(f'reason={reason} retry=True', diagnostic)
                self.assertNotIn(PRIVATE_QUERY, diagnostic)

    async def test_retry_respects_the_remaining_batch_budget(self):
        calls = []

        def cdn(request):
            calls.append(request)
            return httpx.Response(200, content=b'ab')

        settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}), file_bytes=5, batch_bytes=5)
        uploads, cloud = await self.clients(cdn=cdn, settings=settings)
        with self.assertLogs('splatcloud.audit', 'INFO') as events:
            (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.outcome, 'failed')
        self.assertIn('reason=short_read retry=False', '\n'.join(events.output))
        self.assertNotIn('PUT', [method for method, _ in self.requests])

    async def test_scratch_space_failure_is_private_and_precedes_any_nextcloud_write(self):
        class ShortWrite(io.BytesIO):
            def write(self, chunk):
                return super().write(chunk[:-1])

        for failure in ('open', 'partial_write'):
            with self.subTest(failure=failure):
                self.requests.clear()
                await self.clients()
                cmd = department_message('!upload', owner_id=11)
                cmd.attachments = [attachment()]
                scratch = ShortWrite()
                options = ({'side_effect': OSError(errno.ENOSPC, PRIVATE_QUERY)}
                           if failure == 'open' else {'return_value': scratch})
                with patch('uploads.tempfile.TemporaryFile', **options):
                    await self.bot().on_message(cmd)
                records, _ = self.memory.v3.uploads(1, 11)
                self.assertEqual(records[0].outcome, 'failed')
                self.assertEqual([method for method, _ in self.requests], ['PROPFIND'])
                self.assertNotIn(PRIVATE_QUERY, str(cmd.private_reply.await_args.kwargs['embed'].to_dict()))
                status = cmd.private_reply.await_args.kwargs['embed'].fields[1].value
                self.assertIn('scratch space is full', status)
                cmd.channel.send.return_value.delete.assert_awaited_once()
                cmd.delete.assert_not_awaited()
                if failure == 'partial_write':
                    self.assertTrue(scratch.closed)

    async def test_cdn_interruption_keeps_destination_untouched(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'ab'
                raise httpx.ReadError(PRIVATE_QUERY)

        uploads, cloud = await self.clients(cdn=lambda _: httpx.Response(200, stream=Interrupted()))
        with self.assertLogs('splatcloud.audit', 'INFO') as events:
            (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
        diagnostics = [line for line in events.output if 'upload_download_rejected' in line]
        self.assertEqual(len(diagnostics), 2)
        self.assertTrue(all('received_bytes=2' in line and 'http_status=200' in line for line in diagnostics))
        self.assertNotIn(PRIVATE_QUERY, '\n'.join(diagnostics))
        self.assertIn('interrupted before the file write', result.status)
        self.assertNotIn(PRIVATE_QUERY, result.status)
        self.assertEqual(self.requests, [('PROPFIND', ACCOUNT_PATH + '/Uploads')])

    async def test_quota_network_and_unexpected_overwrite_status(self):
        for mode, expected in ((507, 'insufficient storage'), (504, 'outcome uncertain'),
                               (204, 'outcome uncertain'), ('disconnect', 'outcome uncertain')):
            with self.subTest(mode=mode):
                puts = []

                def dav(request):
                    if request.method != 'PUT':
                        return self.dav(request)
                    puts.append(request)
                    if mode == 'disconnect':
                        raise httpx.ReadError(PRIVATE_QUERY)
                    return httpx.Response(mode, content=PASSWORD.encode())

                uploads, cloud = await self.clients(dav=dav)
                (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
                self.assertIn(expected, result.status)
                self.assertNotIn(PASSWORD, result.status)
                self.assertIsNone(result.link)
                self.assertEqual(len(puts), 1)

    async def test_success_requires_verified_metadata_and_content(self):
        for mode in ('missing', 'wrong-size', 'wrong-digest'):
            with self.subTest(mode=mode):
                self.files.clear()
                self.requests.clear()

                def dav(request):
                    if request.method == 'PROPFIND' and request.url.path in self.files:
                        if mode == 'missing':
                            return httpx.Response(404)
                        if mode == 'wrong-size':
                            return multistatus((request.url.path, False, {OC + 'fileid': 19,
                                                DAV + 'getetag': 'file-etag', DAV + 'getcontentlength': 6}))
                    if request.method == 'GET' and mode == 'wrong-digest':
                        return httpx.Response(200, content=b'other', headers={'ETag': '"file-etag"'})
                    return self.dav(request)

                uploads, cloud = await self.clients(dav=dav)
                (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
                self.assertEqual(result.status, 'Upload outcome uncertain. Check Nextcloud before retrying.')
                self.assertIsNone(result.link)
                self.assertEqual([m for m, _ in self.requests].count('PUT'), 1)

    async def test_revocation_interrupts_before_write(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def cdn(request):
            entered.set()
            await release.wait()
            return self.download(request)

        uploads, cloud = await self.clients(cdn=cdn)
        job = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
        await asyncio.wait_for(entered.wait(), 2)
        self.access.change(10, 'revoke', 11, 'upload')
        release.set()
        with self.assertRaises(AccessChanged):
            await job
        self.assertNotIn('PUT', [m for m, _ in self.requests])
        self.assertFalse(uploads.active)

    async def test_discord_upload_requires_upload_department_and_never_calls_gemini(self):
        await self.clients()
        bot = self.bot()
        for user, guild in ((10, True), (11, True), (12, False)):
            cmd = message('!upload', owner_id=user, guild=guild)
            cmd.attachments = [attachment()]
            await bot.on_message(cmd)
        self.assertEqual(self.requests, [])
        cmd = department_message('!upload', owner_id=11)
        cmd.attachments = [attachment(), attachment('second.txt')]

        async def before_delete():
            self.assertFalse(self.db.in_transaction)
            records, _ = self.memory.v3.uploads(1, 11)
            self.assertEqual(len(records), 2)
            self.assertTrue(all(record.outcome == 'verified' and record.sha256 for record in records))
            self.assertEqual(cmd.channel.send.await_count, 2)

        cmd.delete.side_effect = before_delete
        await bot.on_message(cmd)
        self.assertEqual(cmd.private_reply.await_count, 2)
        cmd.delete.assert_awaited_once()
        cmd.reply.assert_not_awaited()
        self.assertEqual([m for m, _ in self.requests].count('PUT'), 2)

    async def test_configured_upload_channel_keeps_progress_and_receipts_in_channel(self):
        await self.clients()
        self.settings = replace(self.settings, channel_id=99)
        bot = self.bot()
        request = message('!upload', guild=True, channel_id=99)
        request.attachments = [attachment(), attachment('duplicate.txt', url='https://invalid.example/private')]
        await bot.on_message(request)
        request.delete.assert_not_awaited()
        progress, summary = request.channel.send.await_args_list
        self.assertEqual(summary.kwargs['embed'].description, '1 verified · 1 failed')
        self.assertEqual(progress.args, ('Processing upload...',))
        request.channel.send.return_value.delete.assert_awaited_once()
        request.reply.assert_not_awaited()
        confirmed, failed = request.author.dm_channel.send.await_args_list
        self.assertEqual(confirmed.kwargs['embed'].fields[0].value, 'Verified')
        self.assertEqual(failed.kwargs['embed'].fields[0].value, 'Failed')
        payload = str(summary.kwargs['embed'].to_dict())
        self.assertNotIn('/Uploads', payload)
        self.assertNotIn('trusted attachment CDN', payload)
        self.assertIn('Destination', [field.name for field in confirmed.kwargs['embed'].fields])
        for call in (progress, summary, confirmed, failed):
            self.assertEqual(call.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual([method for method, _ in self.requests].count('PUT'), 1)

    async def test_history_write_failure_after_readback_keeps_checkpoint_and_sends_receipts(self):
        def dav(request):
            response = self.dav(request)
            if request.method == 'GET':
                self.db.execute('PRAGMA query_only=ON')
            return response

        await self.clients(dav=dav)
        bot = self.bot()
        request = department_message('!upload', owner_id=11)
        request.attachments = [attachment(), attachment('second.txt')]
        try:
            await bot.on_message(request)
        finally:
            self.db.execute('PRAGMA query_only=OFF')

        request.delete.assert_not_awaited()
        request.channel.send.return_value.delete.assert_awaited_once()
        self.assertEqual(request.channel.send.await_args.kwargs['embed'].description, '1 uncertain · 1 unattempted')
        first, second = [call.kwargs['embed'].to_dict()['fields'] for call in request.private_reply.await_args_list]
        self.assertIn('Check Nextcloud before retrying', first[1]['value'])
        self.assertIn('history could not be saved', second[1]['value'])
        records, _ = self.memory.v3.uploads(1, 11)
        unattempted, checkpoint = records
        self.assertEqual(unattempted.outcome, 'unattempted')
        self.assertEqual(checkpoint.outcome, 'uncertain')
        self.assertEqual(checkpoint.sha256, hashlib.sha256(b'hello').hexdigest())
        self.assertEqual(self.files[ACCOUNT_PATH + checkpoint.destination], b'hello')
        self.assertEqual([method for method, _ in self.requests].count('PUT'), 1)

    async def test_terminal_receipt_delivery_failure_keeps_processing_and_source_messages(self):
        for error in (TimeoutError(), ConnectionResetError(), aiohttp.ServerDisconnectedError(),
                      discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'),
                                                        'cannot deliver receipt')):
            with self.subTest(error=type(error).__name__):
                await self.clients()
                request = department_message('!upload', owner_id=11)
                request.attachments = [attachment()]
                processing = SimpleNamespace(delete=AsyncMock())
                request.channel.send.side_effect = [processing, error]
                await self.bot().on_message(request)
                processing.delete.assert_not_awaited()
                request.delete.assert_not_awaited()
                request.private_reply.assert_not_awaited()
                records, _ = self.memory.v3.uploads(1, 11)
                self.assertEqual(records[0].outcome, 'verified')

    async def test_terminal_receipt_precedes_cleanup_and_delete_failures_are_nonfatal(self):
        await self.clients()
        request = department_message('!upload', owner_id=11)
        request.attachments = [attachment()]
        ordering = []

        async def delete_progress():
            ordering.append('delete progress')
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'message missing')

        async def delete_source():
            ordering.append('delete source')
            raise aiohttp.ServerDisconnectedError

        async def send(*args, **kwargs):
            if args and args[0] == 'Processing upload...':
                ordering.append('progress')
                return SimpleNamespace(delete=AsyncMock(side_effect=delete_progress))
            records, _ = self.memory.v3.uploads(1, 11)
            self.assertEqual(records[0].outcome, 'verified')
            ordering.append('terminal receipt')

        request.channel.send.side_effect = send
        request.delete.side_effect = delete_source
        await self.bot().on_message(request)
        self.assertEqual(ordering, ['progress', 'terminal receipt', 'delete progress', 'delete source'])
        request.private_reply.assert_awaited_once()
        self.assertEqual(request.private_reply.await_args.kwargs['embed'].fields[0].value, 'Verified')

    async def test_configured_upload_channel_rejects_other_origins_and_private_errors(self):
        await self.clients()
        self.settings = replace(self.settings, channel_id=99)
        bot = self.bot()
        wrong_channel = message('!upload', guild=True, channel_id=98)
        wrong_channel.channel.name = 'uploads'
        thread = message('!upload', guild=True, channel_id=99)
        thread.channel.type = discord.ChannelType.public_thread
        dm = message('!upload', channel_id=99)
        for request in (wrong_channel, thread, dm):
            request.attachments = [attachment()]
            await bot.on_message(request)
        for request in (wrong_channel, thread):
            request.delete.assert_not_awaited()
            request.reply.assert_not_awaited()
            self.assertIn('<#99>', request.author.dm_channel.send.await_args.args[0])
        dm.delete.assert_not_awaited()
        self.assertIn('<#99>', dm.reply.await_args.args[0])

        for request in (
            message('!upload', guild=True, channel_id=99, owner_id=12),
            message('ordinary attachment', guild=True, channel_id=99),
        ):
            request.attachments = [attachment()]
            await bot.on_message(request)
            request.delete.assert_not_awaited()
            request.reply.assert_not_awaited()
            request.author.dm_channel.send.assert_not_awaited()
        missing = message('!upload', guild=True, channel_id=99)
        await bot.on_message(missing)
        missing.delete.assert_awaited_once()
        missing.reply.assert_not_awaited()
        self.assertIn('Attach one to ten', missing.author.dm_channel.send.await_args.args[0])
        self.assertEqual(self.requests, [])

    async def test_channel_confirmation_survives_closed_dms(self):
        await self.clients()
        self.settings = replace(self.settings, channel_id=99)
        bot = self.bot()
        self.access.change(10, 'uploadpath', 11, None)
        request = message('!upload', owner_id=11, guild=True, channel_id=99)
        request.attachments = [attachment()]
        request.author.dm_channel.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason='Forbidden'), 'cannot send DM',
        )
        await bot.on_message(request)
        request.delete.assert_awaited_once()
        progress, confirmation = request.channel.send.await_args_list
        self.assertEqual(progress.args, ('Processing upload...',))
        request.reply.assert_not_awaited()
        fields = {field.name: field.value for field in confirmation.kwargs['embed'].fields}
        self.assertEqual(fields['Outcome'], 'Verified')
        self.assertNotIn('Destination', fields)
        record = self.memory.v3.get_upload(fields['Reference'].strip('`'), 11)
        self.assertEqual(record.name, 'report.txt')
        self.assertEqual(record.sha256, hashlib.sha256(b'hello').hexdigest())
        self.assertEqual(record.outcome, 'verified')
        self.assertIn('/Uploads/', record.destination)

    async def test_trusted_cdn_redirect_cannot_replace_attachment_with_same_length(self):
        requested = []

        def cdn(request):
            requested.append(request.url.path)
            if request.url.path == '/attachments/20/30/report.txt':
                return httpx.Response(302, headers={'Location': 'https://media.discordapp.net/attachments/20/31/other.txt'})
            self.fail('The redirect to a different attachment must not be fetched.')

        engine, cloud = await self.clients(cdn=cdn)
        results = await engine.run(self.lease, cloud, None, [attachment()])
        self.assertEqual(requested, ['/attachments/20/30/report.txt'])
        self.assertEqual(results[0].outcome, 'failed')
        self.assertIn('different attachment', results[0].status)
        self.assertNotIn('PUT', [method for method, _ in self.requests])

    async def test_interrupted_channel_upload_persists_uncertain_checkpoint_before_request(self):
        accepted, resume = asyncio.Event(), asyncio.Event()

        async def dav(request):
            response = self.dav(request)
            if request.method == 'PUT':
                accepted.set()
                await resume.wait()
            return response

        await self.clients(dav=dav)
        self.settings = replace(self.settings, channel_id=99)
        bot = self.bot()
        request = message('!upload', owner_id=11, guild=True, channel_id=99)
        request.attachments = [attachment()]
        task = asyncio.create_task(bot.on_message(request))
        await asyncio.wait_for(accepted.wait(), 2)
        reopened = V3Store(self.db)
        records, _ = reopened.uploads(1, 11)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].outcome, 'uncertain')
        self.assertTrue(records[0].destination.endswith('/report.txt'))
        self.assertEqual(records[0].sha256, hashlib.sha256(b'hello').hexdigest())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(reopened.get_upload(records[0].reference).outcome, 'uncertain')
        self.assertEqual(reopened.upload_totals()['uncertain'], (1, 5))
        self.assertEqual([method for method, _ in self.requests].count('PUT'), 1)
        self.assertEqual(request.channel.send.await_count, 1)
        request.channel.send.return_value.delete.assert_not_awaited()
        request.delete.assert_not_awaited()


    async def test_operator_route_verifier_checks_reservation_race_and_cleans_canaries(self):
        _, cloud = await self.clients()
        statuses = await verify_route(cloud, '/Uploads', '/Uploads/' + 'a' * 32)
        self.assertEqual(sorted(statuses), [201, 412])
        self.assertEqual([method for method, _ in self.requests].count('MKCOL'), 3)
        self.assertEqual([method for method, _ in self.requests].count('PUT'), 2)
        self.assertEqual([method for method, _ in self.requests].count('DELETE'), 2)
        self.assertEqual(len(self.directories), 1)
        self.assertFalse(self.files)

    async def test_route_is_disabled_after_unexpected_put_success_status(self):
        def dav(request):
            return httpx.Response(204) if request.method == 'PUT' else self.dav(request)

        uploads, cloud = await self.clients(dav=dav)
        first, next_file = await uploads.run(self.lease, cloud, None, [attachment(), attachment('next.txt')])
        self.assertIn('outcome uncertain', first.status)
        self.assertIn('paused', next_file.status)
        self.assertEqual((first.outcome, next_file.outcome), ('uncertain', 'unattempted'))
        with self.assertRaises(TransferError):
            await uploads.run(self.lease, cloud, None, [attachment()])

    async def test_upload_link_grant_is_independent(self):
        self.access.change(10, 'revoke', 11, 'nc_link')
        uploads, cloud = await self.clients()
        (result,) = await uploads.run(self.access.lease(11), cloud, None, [attachment()])
        self.assertEqual(result.status, 'Uploaded and verified')
        self.assertIsNone(result.link)

    async def test_global_upload_concurrency_rejects_other_users(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def cdn(request):
            entered.set()
            await release.wait()
            return self.download(request)

        settings = UploadSettings(verified_dirs=frozenset({'/Uploads'}), concurrent=1)
        uploads, cloud = await self.clients(cdn=cdn, settings=settings)
        job = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            with self.assertRaisesRegex(TransferError, 'capacity is busy'):
                await uploads.run(self.access.lease(10), cloud, None, [attachment('other.txt')])
        finally:
            release.set()
        (result,) = await job
        self.assertEqual(result.status, 'Uploaded and verified')


    async def test_external_writer_between_lookup_and_put_is_protected_by_condition(self):
        def dav(request):
            response = self.dav(request)
            if request.method == 'PROPFIND' and request.url.path.endswith('/report.txt') and response.status_code == 404:
                self.files[request.url.path] = b'simulated external writer'
            return response

        uploads, cloud = await self.clients(dav=dav)
        (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
        self.assertIn('already exists', result.status)
        self.assertEqual([method for method, _ in self.requests], ['PROPFIND', 'MKCOL', 'PROPFIND', 'PUT'])
        self.assertEqual(self.files[ACCOUNT_PATH + result.path], b'simulated external writer')

    async def test_missing_version_on_put_or_readback_never_reports_success(self):
        for step in ('PUT', 'GET'):
            with self.subTest(step=step):
                self.files.clear()

                def dav(request):
                    response = self.dav(request)
                    if request.method == step:
                        response.headers.pop('ETag', None)
                    return response

                uploads, cloud = await self.clients(dav=dav)
                (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
                self.assertIn('outcome uncertain', result.status)
                self.assertIsNone(result.link)

    async def test_revocation_during_destination_lookup_prevents_put(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def dav(request):
            if request.method == 'PROPFIND' and request.url.path.endswith('report.txt'):
                started.set()
                await resume.wait()
            return self.dav(request)

        uploads, cloud = await self.clients(dav=dav)
        task = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
        await asyncio.wait_for(started.wait(), 2)
        self.access.change(10, 'revoke', 11, 'upload')
        resume.set()
        with self.assertRaises(AccessChanged):
            await task
        self.assertNotIn('PUT', [method for method, _ in self.requests])
        self.assertFalse(uploads.active)

    def test_128_bit_directory_generation_and_child_validation(self):
        generated = {reservation_path('/Uploads') for _ in range(64)}
        self.assertEqual(len(generated), 64)
        for path in generated:
            self.assertRegex(path, r'^/Uploads/[a-f0-9]{32}$')
        with patch('uploads.secrets.token_hex', return_value='f' * 32) as random:
            self.assertEqual(reservation_path('/Uploads'), '/Uploads/' + 'f' * 32)
        random.assert_called_once_with(16)
        with patch('uploads.secrets.token_hex', return_value='../outside'), self.assertRaises(ValueError):
            reservation_path('/Uploads')
        for name in ('../outside', '%2e%2e', 'a/b', 'a\\b'):
            with self.subTest(name=name), self.assertRaises(TransferError):
                reserved_file('/Uploads/' + 'f' * 32, name)

    async def test_server_reservation_collision_never_reuses_directory(self):
        canary = '/Uploads/' + 'b' * 32
        self.directories[ACCOUNT_PATH + canary] = 22
        existing = ACCOUNT_PATH + canary + '/report.txt'
        self.files[existing] = b'existing synthetic bytes'
        uploads, cloud = await self.clients()
        with patch('uploads.secrets.token_hex', return_value='b' * 32):
            first, second = await uploads.run(self.lease, cloud, None, [attachment(), attachment('second.txt')])
        self.assertIn('not reused', first.status)
        self.assertEqual((first.outcome, second.outcome), ('failed', 'unattempted'))
        self.assertIsNone(second.path)
        self.assertEqual(self.files, {existing: b'existing synthetic bytes'})
        self.assertEqual([m for m, _ in self.requests], ['PROPFIND', 'MKCOL'])

    async def test_simultaneous_local_collision_does_not_send_second_mkcol(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def dav(request):
            if request.method == 'MKCOL':
                entered.set()
                await release.wait()
            return self.dav(request)

        uploads, cloud = await self.clients(dav=dav)
        with patch('uploads.secrets.token_hex', return_value='c' * 32):
            job = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                (other,) = await uploads.run(self.access.lease(10), cloud, None, [attachment()])
                self.assertIn('name is already in use', other.status)
            finally:
                release.set()
            (first,) = await job
        self.assertEqual(first.status, 'Uploaded and verified')
        self.assertEqual([m for m, _ in self.requests].count('MKCOL'), 1)
        self.assertFalse(uploads.reservations)

    async def test_failed_and_ambiguous_mkcol_never_writes_or_deletes(self):
        for mode, expected in ((403, 'denied directory creation'), (507, 'insufficient storage'),
                               (204, 'outcome uncertain'), (504, 'outcome uncertain'),
                               ('commit-then-disconnect', 'outcome uncertain')):
            with self.subTest(mode=mode):
                attempts = []

                def dav(request):
                    if request.method != 'MKCOL':
                        return self.dav(request)
                    attempts.append(request.url.path)
                    if mode == 'commit-then-disconnect':
                        response = self.dav(request)
                        self.assertEqual(response.status_code, 201)
                        raise httpx.ReadError(PRIVATE_QUERY)
                    return httpx.Response(mode, content=PASSWORD.encode())

                uploads, cloud = await self.clients(dav=dav)
                results = await uploads.run(self.lease, cloud, None, [attachment(), attachment('second.txt')])
                self.assertIn(expected, results[0].status)
                self.assertEqual(results[0].outcome, 'uncertain' if expected == 'outcome uncertain' else 'failed')
                self.assertEqual(results[1].outcome, 'unattempted')
                for result in results:
                    self.assertNotIn(PASSWORD, result.status)
                    self.assertNotIn(PRIVATE_QUERY, result.status)
                    self.assertIsNone(result.link)
                self.assertEqual(len(attempts), 1)
                self.assertFalse(uploads.reservations)
                self.assertFalse(any(method in ('PUT', 'DELETE') for method, _ in self.requests))
                if mode == 'commit-then-disconnect':
                    self.assertIn(attempts[0], self.directories)
                    self.assertEqual(ACCOUNT_PATH + results[0].path, attempts[0])

    async def test_duplicate_filenames_are_individual_failures_in_one_reservation(self):
        uploads, cloud = await self.clients()
        results = await uploads.run(self.lease, cloud, None,
                                    [attachment(), attachment('REPORT.TXT'), attachment('other.txt')])
        self.assertEqual(results[0].status, 'Uploaded and verified')
        self.assertIn('Duplicate filename', results[1].status)
        self.assertIsNone(results[1].link)
        self.assertEqual(results[2].status, 'Uploaded and verified')
        self.assertEqual(Path(results[0].path).parent, Path(results[2].path).parent)
        self.assertEqual([m for m, _ in self.requests].count('MKCOL'), 1)
        self.assertEqual([m for m, _ in self.requests].count('PUT'), 2)

    async def test_partial_failure_preserves_successful_siblings(self):
        def cdn(request):
            if request.url.path.endswith('/missing.txt'):
                return httpx.Response(404)
            return self.download(request)

        uploads, cloud = await self.clients(cdn=cdn)
        results = await uploads.run(self.lease, cloud, None,
                                    [attachment(), attachment('missing.txt'), attachment('other.txt')])
        self.assertEqual(results[0].status, 'Uploaded and verified')
        self.assertIn('original attachment bytes', results[1].status)
        self.assertEqual(results[2].status, 'Uploaded and verified')
        self.assertEqual(Path(results[0].path).parent, Path(results[2].path).parent)
        self.assertNotIn('DELETE', [m for m, _ in self.requests])
        self.assertEqual(len(self.files), 2)

    async def test_committed_file_with_lost_receipt_is_left_for_inspection(self):
        def dav(request):
            response = self.dav(request)
            if request.method == 'PUT':
                self.assertEqual(response.status_code, 201)
                raise httpx.ReadError(PRIVATE_QUERY)
            return response

        uploads, cloud = await self.clients(dav=dav)
        (result,) = await uploads.run(self.lease, cloud, None, [attachment()])
        self.assertIn('outcome uncertain', result.status)
        self.assertEqual(self.files[ACCOUNT_PATH + result.path], b'hello')
        self.assertIsNone(result.link)
        methods = [m for m, _ in self.requests]
        self.assertEqual(methods.count('PUT'), 1)
        self.assertNotIn('DELETE', methods)

    async def test_revocation_after_successful_put_reports_uncertain_and_unattempted(self):
        def dav(request):
            response = self.dav(request)
            if request.method == 'PUT':
                self.assertEqual(response.status_code, 201)
                self.access.change(10, 'revoke', 11, 'upload')
            return response

        await self.clients(dav=dav)
        cmd = department_message('!upload', owner_id=11)
        cmd.attachments = [attachment('committed.txt'), attachment('unattempted.txt')]
        with self.assertLogs('splatcloud.audit', level='INFO') as events:
            await self.bot().on_message(cmd)

        self.assertEqual([method for method, _ in self.requests], ['PROPFIND', 'MKCOL', 'PROPFIND', 'PUT'])
        (stored,) = self.files
        self.assertEqual(Path(stored).name, 'committed.txt')
        reference = Path(stored).parent.name
        self.assertTrue(any(f'upload_reservation actor=11 reservation={reference}' in entry for entry in events.output))
        self.assertTrue(any(f'reservation={reference} outcomes=uncertain,unattempted' in entry for entry in events.output))
        cmd.delete.assert_not_awaited()
        self.assertEqual(cmd.channel.send.await_count, 2)
        self.assertEqual(cmd.channel.send.await_args.args[0].splitlines(), [
            'The upload stopped.', 'Attachment 1 · Uncertain', 'Attachment 2 · Unattempted',
            'Ask the owner to check Nextcloud before retrying.',
        ])
        self.assertNotIn('embed', cmd.channel.send.await_args.kwargs)
        for private_value in ('/Uploads', 'committed.txt', PASSWORD, PRIVATE_QUERY):
            self.assertNotIn(private_value, '\n'.join(events.output))

    async def test_revocation_during_batch_preserves_verified_status_without_protected_details(self):
        downloads = []

        def cdn(request):
            name = request.url.path.rsplit('/', 1)[-1]
            downloads.append(name)
            if name == 'second.txt':
                self.access.change(10, 'denypath', 11, '/Uploads')
            return self.download(request)

        await self.clients(cdn=cdn)
        cmd = department_message('!upload', owner_id=11)
        cmd.attachments = [attachment('first.txt'), attachment('second.txt'), attachment('last.txt')]
        with self.assertLogs('splatcloud.audit', level='INFO') as events:
            await self.bot().on_message(cmd)

        self.assertEqual(downloads, ['first.txt', 'second.txt'])
        self.assertEqual([m for m, _ in self.requests], ['PROPFIND', 'MKCOL', 'PROPFIND', 'PUT', 'PROPFIND', 'GET'])
        (stored,) = self.files
        reference = Path(stored).parent.name
        self.assertTrue(any(f'reservation={reference} outcomes=verified,failed,unattempted' in entry
                            for entry in events.output))
        cmd.delete.assert_not_awaited()
        self.assertEqual(cmd.channel.send.await_count, 2)
        self.assertEqual(cmd.channel.send.await_args.args[0].splitlines(), [
            'The upload stopped.', 'Attachment 1 · Verified', 'Attachment 2 · Failed',
            'Attachment 3 · Unattempted',
        ])
        self.assertNotIn('embed', cmd.channel.send.await_args.kwargs)

    async def test_revocation_between_replies_withholds_further_detailed_receipts(self):
        await self.clients()
        cmd = department_message('!upload', owner_id=11)
        cmd.attachments = [attachment('first.txt'), attachment('second.txt')]

        async def revoke_on_first_reply(*args, **kwargs):
            if 'embed' in kwargs:
                self.access.change(10, 'revoke', 11, 'nc_link')

        cmd.private_reply.side_effect = revoke_on_first_reply
        await self.bot().on_message(cmd)

        cmd.private_reply.assert_awaited_once()
        first = cmd.private_reply.await_args
        remainder = cmd.channel.send.await_args
        self.assertIn('first.txt', str(first.kwargs['embed'].to_dict()))
        self.assertNotIn('embed', remainder.kwargs)
        self.assertEqual(remainder.args[0].splitlines()[1:], ['Attachment 1 · Verified', 'Attachment 2 · Verified'])

    async def test_cancelled_put_records_reservation_and_leaves_committed_file(self):
        put_committed = asyncio.Event()

        async def dav(request):
            response = self.dav(request)
            if request.method == 'PUT':
                put_committed.set()
                await asyncio.Future()
            return response

        uploads, cloud = await self.clients(dav=dav)
        with self.assertLogs('splatcloud.audit', level='INFO') as events:
            task = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment(), attachment('second.txt')]))
            await asyncio.wait_for(put_committed.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        (stored,) = self.files
        reference = Path(stored).parent.name
        self.assertTrue(any(f'reservation={reference} outcomes=uncertain,unattempted' in entry for entry in events.output))
        self.assertEqual([m for m, _ in self.requests], ['PROPFIND', 'MKCOL', 'PROPFIND', 'PUT'])
        self.assertFalse(uploads.active)
        self.assertFalse(uploads.reservations)

    async def test_revocation_during_mkcol_prevents_file_write_and_keeps_empty_directory(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def dav(request):
            response = self.dav(request)
            if request.method == 'MKCOL':
                entered.set()
                await release.wait()
            return response

        uploads, cloud = await self.clients(dav=dav)
        job = asyncio.create_task(uploads.run(self.lease, cloud, None, [attachment()]))
        await asyncio.wait_for(entered.wait(), 2)
        self.access.change(10, 'revoke', 11, 'upload')
        release.set()
        with self.assertRaises(AccessChanged):
            await job
        self.assertEqual([m for m, _ in self.requests], ['PROPFIND', 'MKCOL'])
        self.assertEqual(len(self.directories), 2)
        self.assertFalse(uploads.active)

    async def test_verifier_leaves_reservation_with_unexpected_contents(self):
        canary = '/Uploads/' + 'f' * 32
        foreign = ACCOUNT_PATH + canary + '/unexpected.txt'

        def dav(request):
            response = self.dav(request)
            if request.method == 'MKCOL' and response.status_code == 201:
                self.files[foreign] = b'unexpected synthetic data'
            return response

        _, cloud = await self.clients(dav=dav)
        with self.assertRaisesRegex(NextcloudError, 'unexpected contents'):
            await verify_route(cloud, '/Uploads', canary)
        self.assertIn(ACCOUNT_PATH + canary, self.directories)
        self.assertEqual(self.files[foreign], b'unexpected synthetic data')
        self.assertNotIn(('DELETE', ACCOUNT_PATH + canary), self.requests)

    async def test_verifier_leaves_ambiguous_reservation_without_delete(self):
        candidate = '/Uploads/' + 'e' * 32

        def dav(request):
            if request.method == 'MKCOL':
                self.directories[request.url.path] = 7
                return httpx.Response(201)
            return self.dav(request)

        _, cloud = await self.clients(dav=dav)
        with self.assertRaisesRegex(NextcloudError, 'single exclusive creator'):
            await verify_route(cloud, '/Uploads', candidate)
        self.assertIn(ACCOUNT_PATH + candidate, self.directories)
        self.assertNotIn('DELETE', [m for m, _ in self.requests])

    async def test_cleanup_checks_identity_again_in_empty_listing(self):
        directory = '/Uploads/' + 'd' * 32
        resource = ACCOUNT_PATH + directory
        self.directories[resource] = 4

        def dav(request):
            if request.headers.get('Depth') == '1':
                self.directories[resource] = 5
            return self.dav(request)

        _, cloud = await self.clients(dav=dav)
        with self.assertRaisesRegex(NextcloudError, 'cannot be identified'):
            await cleanup_canary(cloud, directory, 4, None)
        self.assertNotIn(('DELETE', resource), self.requests)

    def test_long_destination_redaction_stays_within_embed_limits(self):
        path = '/' + '_/' * 1000 + 'report.txt'
        result = Result('report.txt', path=path)
        embed = result.embed(lambda value: value)
        self.assertGreater(len(embed.description), 1024)
        self.assertTrue(embed.description.endswith('report.txt'))
        extra_redaction = result.embed(lambda value: value.replace('_', '[redacted]'))
        self.assertLessEqual(len(extra_redaction.description.encode('utf-16-le')) // 2, 4096)
        self.assertTrue(extra_redaction.description.endswith('…'))
