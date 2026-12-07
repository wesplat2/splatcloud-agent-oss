import asyncio
import base64
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, quote
from xml.etree import ElementTree as ET

import httpx
import httpx2
from google import genai

from app import GEMINI_HTTP_OPTIONS, Memory, SplatcloudBot, Workspace
from nextcloud import AVAILABLE, DAV, OC, RESOURCE_TYPE, USED, Nextcloud, NextcloudError, path_parts
from test_app import DM_CHANNEL, department_message, gemini_response, message, ready_bot

BASE = "https://cloud.example/mount"
USERNAME = "example-cloud-user"
PASSWORD = "synthetic-test-secret"
DAV_PATH = "/mount/remote.php/dav/"
ACCOUNT_PATH = DAV_PATH + "files/" + USERNAME
AUTH = "Basic " + base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()


def multistatus(*entries):
    root = ET.Element(DAV + "multistatus")
    for href, folder, fields in entries:
        response = ET.SubElement(root, DAV + "response")
        ET.SubElement(response, DAV + "href").text = href
        success = ET.SubElement(response, DAV + "propstat")
        ET.SubElement(success, DAV + "status").text = "HTTP/1.1 200 OK"
        props = ET.SubElement(success, DAV + "prop")
        kind = ET.SubElement(props, RESOURCE_TYPE)
        if folder:
            ET.SubElement(kind, DAV + "collection")
        for name, value in fields.items():
            ET.SubElement(props, name).text = str(value)
        missing = ET.SubElement(response, DAV + "propstat")
        ET.SubElement(missing, DAV + "status").text = "HTTP/1.1 404 Not Found"
        ET.SubElement(ET.SubElement(missing, DAV + "prop"), DAV + "getcontentlength").text = "9999"
    return httpx.Response(207, content=ET.tostring(root, encoding="utf-8"))


def interaction(owner_id=10, channel_id=DM_CHANNEL, guild_id=None):
    return SimpleNamespace(
        user=SimpleNamespace(id=owner_id), channel_id=channel_id, guild_id=guild_id,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


class NextcloudProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, handler):
        transport = httpx.MockTransport(handler)
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=transport, follow_redirects=True))
        return Nextcloud(http, BASE, USERNAME, PASSWORD)

    async def test_browse_encodes_path_and_uses_only_scoped_child_metadata(self):
        folder = ACCOUNT_PATH + "/reports%20%26%20plans/"

        def handler(request):
            self.assertEqual((request.method, request.url.raw_path.decode()), ("PROPFIND", folder))
            self.assertEqual(request.headers["Authorization"], AUTH)
            self.assertEqual(request.headers["Depth"], "1")
            self.assertNotIn(b"downloadURL", request.content)
            return multistatus(
                (folder, True, {}),
                (folder + "summary%20%23%3F%25.txt", False, {DAV + "getcontentlength": 321}),
                (folder + "nested/", True, {}),
                (folder + "nested/deep.txt", False, {}),
                (folder + "%2e%2e/outside.txt", False, {}),
                (folder + "encoded%2Fslash.txt", False, {}),
                ("https://other.example" + folder + "outside.txt", False, {}),
                ("https://" + PASSWORD + "@cloud.example" + folder + "malicious.txt", False, {}),
                (ACCOUNT_PATH + "-other/forbidden.txt", False, {}),
            )

        cloud = await self.client(handler)
        first = await cloud.browse("reports & plans", page_size=1)
        self.assertEqual(first["entries"][0]["path"], "/reports & plans/nested")
        self.assertEqual(first["next_page"], 2)
        second = await cloud.browse("reports & plans", page=2, page_size=1)
        self.assertEqual(second["next_page"], None)
        self.assertEqual(second["entries"], [{
            "path": "/reports & plans/summary #?%.txt", "size_bytes": 321,
            "modified_at": None, "type": "file",
        }])

    async def test_recursive_search_escapes_name_and_filters_dav_results(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            self.assertEqual(request.url.path, DAV_PATH)
            query = ET.fromstring(request.content)
            self.assertEqual(query.findtext(f".//{DAV}scope/{DAV}href"), f"/files/{USERNAME}/reports%20%26%20plans")
            self.assertEqual(query.findtext(f".//{DAV}scope/{DAV}depth"), "infinity")
            self.assertEqual(query.findtext(f".//{DAV}literal"), r"%R\_\%&%")
            folder = ACCOUNT_PATH + "/reports%20%26%20plans/"
            return multistatus(
                (BASE.split("/mount")[0] + folder + "nested/r_%25%26.txt", False, {}),
                (folder.removeprefix(DAV_PATH[:-1]) + "nested/R_%25%26-more.txt", False, {}),
                (folder + "nested/R_%25%26-dir/", True, {}),
                (folder + "nested/false-match.txt", False, {}),
                (ACCOUNT_PATH + "/other/R_%25%26.txt", False, {}),
            )

        cloud = await self.client(handler)
        result = await cloud.search("R_%&", "/reports & plans", limit=1)
        self.assertEqual(calls, ["SEARCH"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["entries"][0]["path"], "/reports & plans/nested/r_%&.txt")

    async def test_stat_login_link_and_quota(self):
        statuses = iter(("4096", "-1", "-2", "-3"))
        file_path = ACCOUNT_PATH + "/report.txt"

        def handler(request):
            self.assertEqual(request.method, "PROPFIND")
            self.assertEqual(request.headers["Depth"], "0")
            if request.url.path == ACCOUNT_PATH + "/":
                return multistatus((ACCOUNT_PATH + "/", True, {AVAILABLE: next(statuses), USED: 1024}))
            self.assertEqual(request.url.path, file_path)
            return multistatus((file_path, False, {
                OC + "fileid": 56, DAV + "getcontentlength": 123, DAV + "getcontenttype": "text/plain",
                DAV + "getlastmodified": "Wed, 20 Jul 2022 05:12:23 GMT",
                DAV + "creationdate": "2022-07-20T05:00:00Z", DAV + "getetag": '"abc"',
            }))

        cloud = await self.client(handler)
        self.assertEqual(await cloud.stat("report.txt"), {
            "path": "/report.txt", "type": "file", "size_bytes": 123, "file_id": 56,
            "modified_at": "2022-07-20T05:12:23+00:00", "created_at": "2022-07-20T05:00:00+00:00",
            "content_type": "text/plain", "etag": '"abc"',
        })
        self.assertEqual(await cloud.login_link("report.txt"), BASE + "/index.php/f/56")
        self.assertEqual(await cloud.quota(), {
            "available_bytes": 4096, "used_bytes": 1024, "total_bytes": 5120, "availability": "measured",
        })
        for state in ("uncomputed", "unknown", "unlimited"):
            self.assertEqual(await cloud.quota(), {
                "available_bytes": None, "used_bytes": 1024, "total_bytes": None, "availability": state,
            })

    async def test_rejects_traversal_and_does_not_follow_redirects(self):
        calls = []

        def handler(request):
            calls.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://other.example/bait"}, text=PASSWORD)

        cloud = await self.client(handler)
        for invalid in ("../file", "/a/../file", "https://other.example/file", "//other.example", "a\\b", "\nfile"):
            with self.assertRaises(NextcloudError):
                await cloud.stat(invalid)
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(NextcloudError, "HTTP 302"):
            await cloud.stat("file")
        self.assertEqual(calls, ["cloud.example"])
        for invalid in ("http://cloud.example", "https://user:pass@cloud.example", BASE + "?token=value"):
            with self.assertRaisesRegex(NextcloudError, "HTTPS Nextcloud base URL"):
                Nextcloud(cloud.http, invalid, USERNAME, PASSWORD)

    async def test_rejects_unsafe_oversized_and_failed_responses_without_echo(self):
        replies = iter((
            httpx.Response(207, content=b'<!DOCTYPE a [<!ENTITY x "secret">]><a>&x;</a>'),
            httpx.Response(207, content=b"x" * (2 * 1024 * 1024 + 1)),
            httpx.Response(401, text=PASSWORD),
        ))
        cloud = await self.client(lambda request: next(replies))
        for match in ("unsupported WebDAV XML", "too much metadata", "rejected the configured credentials"):
            with self.assertRaisesRegex(NextcloudError, match) as error:
                await cloud.quota()
            self.assertNotIn(PASSWORD, str(error.exception))


class NextcloudDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def bot(self, dav_handler, gemini_handler=None):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        workspace = Workspace(Path(directory) / "workspace")
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(dav_handler)))
        gemini_transport = httpx2.MockTransport(gemini_handler or self.unexpected_gemini)
        gemini_http = await self.enterAsyncContext(httpx2.AsyncClient(transport=gemini_transport))
        ai = self.enterContext(genai.Client(
            api_key="fake-test-key", vertexai=False,
            http_options=GEMINI_HTTP_OPTIONS.model_copy(update={"httpx_async_client": gemini_http}),
        ))
        async_ai = await self.enterAsyncContext(ai.aio)
        return ready_bot(SplatcloudBot(10, "gemini-flash-latest", async_ai, Memory(db), workspace, http, BASE,
                            nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD))

    def unexpected_gemini(self, request):
        self.fail("Direct Nextcloud commands must not call Gemini")

    async def test_direct_commands_return_nextcloud_data_without_gemini(self):
        calls = []
        file = ACCOUNT_PATH + "/Reports/budget%202026.xlsx"
        folder = ACCOUNT_PATH + "/Reports/"
        fields = {OC + "fileid": 20, DAV + "getcontentlength": 321}

        def handler(request):
            calls.append(request.method)
            if request.method == "SEARCH":
                return multistatus((file, False, fields))
            if request.url.raw_path.decode() == file:
                return multistatus((file, False, fields))
            if request.url.path == folder:
                return multistatus((folder, True, {}), (file, False, fields))
            if request.url.path == "/mount/status.php":
                self.assertNotIn("Authorization", request.headers)
                return httpx.Response(200, stream=HealthBody())
            return multistatus((ACCOUNT_PATH + "/", True, {AVAILABLE: 44, USED: 21}))

        class HealthBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield f"health response {USERNAME} {PASSWORD}".encode()

        bot = await self.bot(handler)
        commands = {
            '!nc ls "/Reports"': "budget 2026.xlsx",
            '!nc find "budget 2026" "/Reports"': "budget 2026.xlsx",
            '!nc stat "/Reports/budget 2026.xlsx"': '"file_id": 20',
            "!nc quota": '"total_bytes": 65',
            '!nc link "/Reports/budget 2026.xlsx"': BASE + "/index.php/f/20",
            "!health": '"http_status": 200',
        }
        for command, expected in commands.items():
            request = department_message(command)
            await bot.on_message(request)
            reply = request.private_reply.await_args.args[0]
            self.assertIn(expected, reply)
            self.assertNotIn(USERNAME, reply)
            self.assertNotIn(PASSWORD, reply)
            self.assertNotIn('health response', reply)
        self.assertEqual(calls, ["PROPFIND", "SEARCH", "PROPFIND", "PROPFIND", "PROPFIND", "GET"])

    async def test_public_link_requires_one_owner_dm_confirmation(self):
        calls = []
        path = "/Q4 report #1.txt"
        stage = {}

        def handler(request):
            calls.append(request.method)
            if request.method == "PROPFIND":
                return multistatus((ACCOUNT_PATH + quote(path, safe="/"), False, {
                    OC + "fileid": 56, DAV + "getetag": '"original"',
                }))
            form = parse_qs(request.content.decode(), keep_blank_values=True)
            self.assertEqual(request.url.params["format"], "json")
            self.assertEqual(request.headers["Authorization"], AUTH)
            self.assertEqual(request.headers["OCS-APIRequest"], "true")
            if request.method == "POST":
                self.assertEqual(request.url.path, "/mount/ocs/v2.php/apps/files_sharing/api/v1/shares")
                stage["label"] = form.pop("label")[0]
                self.assertGreater(len(form.pop("password")[0]), 40)
                self.assertEqual(form, {"path": [path], "shareType": ["3"], "permissions": ["1"], "publicUpload": ["false"]})
            else:
                self.assertEqual(request.method, "PUT")
                self.assertEqual(request.url.path, "/mount/ocs/v2.php/apps/files_sharing/api/v1/shares/17")
                self.assertEqual(form, {"password": [""]})
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 200}, "data": {
                "id": 17, "label": stage["label"], "token": "shareToken", "share_type": 3, "permissions": 1,
                "file_source": 56, "password": "redacted" if request.method == "POST" else None,
                "url": "https://other.example/untrusted", "arbitrary": PASSWORD,
            }}})

        bot = await self.bot(handler)
        command = f'!nc share "{path}"'
        await bot.on_message(message(command, owner_id=11, guild=False))
        server_request = department_message(command, channel_id=98)
        await bot.on_message(server_request)
        server_request.delete.assert_awaited_once_with()
        server_request.reply.assert_not_awaited()
        server_request.channel.send.assert_not_awaited()
        self.assertIn('<#20>', server_request.private_reply.await_args.args[0])
        self.assertEqual(calls, [])
        request = department_message(command)
        await bot.on_message(request)
        request.delete.assert_awaited_once()
        self.assertEqual(calls, ["PROPFIND"])
        view = request.private_reply.await_args.kwargs["view"]
        self.assertIn(path, request.private_reply.await_args.args[0])
        for denied in (interaction(owner_id=11), interaction(channel_id=21), interaction(guild_id=22)):
            await view.confirm.callback(denied)
            denied.response.send_message.assert_awaited_once()
        self.assertEqual(calls, ["PROPFIND"])
        first, replay = interaction(), interaction()
        await asyncio.gather(view.confirm.callback(first), view.confirm.callback(replay))
        self.assertEqual(calls, ["PROPFIND", "PROPFIND", "POST", "PROPFIND", "PUT"])
        reply = first.edit_original_response.await_args.kwargs["content"]
        self.assertIn(BASE + "/index.php/s/shareToken", reply)
        self.assertNotIn("other.example", reply)
        self.assertNotIn(PASSWORD, reply)
        replay.response.send_message.assert_awaited_once()
        self.assertEqual(bot.memory.history(20, True), [])

    async def test_cancelling_expiring_or_changing_target_never_posts(self):
        calls = []
        etag = '"first"'

        def handler(request):
            calls.append(request.method)
            self.assertEqual(request.method, "PROPFIND")
            return multistatus((ACCOUNT_PATH + "/folder/", True, {OC + "fileid": 10, DAV + "getetag": etag}))

        bot = await self.bot(handler)
        for condition in ("cancel", "expire", "change"):
            request = department_message("!nc share /folder")
            await bot.on_message(request)
            self.assertIn("directory and its contents", request.private_reply.await_args.args[0])
            view = request.private_reply.await_args.kwargs["view"]
            reply = interaction()
            if condition == "cancel":
                await view.cancel.callback(interaction())
            elif condition == "expire":
                view.deadline = 0
            else:
                etag = '"second"'
            await view.confirm.callback(reply)
            if condition == "change":
                self.assertIn("item changed", reply.edit_original_response.await_args.kwargs["content"])
            else:
                reply.response.send_message.assert_awaited_once()
        self.assertEqual(calls, ["PROPFIND"] * 4)

    async def test_unsafe_share_response_is_never_disclosed_or_retried(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            if request.method == "PROPFIND":
                return multistatus((ACCOUNT_PATH + "/file.txt", False, {
                    OC + "fileid": 56, DAV + "getetag": '"original"',
                }))
            return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 200}, "data": {
                "token": PASSWORD, "share_type": 3, "permissions": 7, "file_source": 56,
            }}})

        bot = await self.bot(handler)
        request = department_message("!nc share /file.txt")
        await bot.on_message(request)
        view = request.private_reply.await_args.kwargs["view"]
        reply = interaction()
        await view.confirm.callback(reply)
        await view.confirm.callback(interaction())
        self.assertEqual(calls, ["PROPFIND", "PROPFIND", "POST"])
        content = reply.edit_original_response.await_args.kwargs["content"]
        self.assertIn("could not be verified", content)
        self.assertNotIn(PASSWORD, content)

    async def test_replaced_share_node_stays_locked_and_is_never_activated(self):
        for mutation in ('server returned different node', 'path changed after staging', 'password not confirmed'):
            with self.subTest(mutation=mutation):
                calls = []

                def handler(request):
                    calls.append(request.method)
                    if request.method == "PROPFIND":
                        changed = mutation == 'path changed after staging' and 'POST' in calls
                        return multistatus((ACCOUNT_PATH + "/file.txt", False, {
                            OC + "fileid": 57 if changed else 56, DAV + "getetag": '"original"',
                        }))
                    self.assertEqual(request.method, 'POST')
                    form = parse_qs(request.content.decode())
                    self.assertTrue(form.get('password'))
                    return httpx.Response(200, json={"ocs": {"meta": {"statuscode": 200}, "data": {
                        "id": 17, "label": form['label'][0], "token": "mustNotDisclose",
                        "share_type": 3, "permissions": 1,
                        "password": None if mutation == 'password not confirmed' else "redacted",
                        "file_source": 57 if mutation == 'server returned different node' else 56,
                    }}})

                bot = await self.bot(handler)
                request = department_message("!nc share /file.txt")
                await bot.on_message(request)
                confirm = request.private_reply.await_args.kwargs['view']
                click = interaction()
                await confirm.confirm.callback(click)
                replay = interaction()
                await confirm.confirm.callback(replay)
                self.assertEqual(calls.count('POST'), 1)
                self.assertNotIn('PUT', calls)
                reply = click.edit_original_response.await_args.kwargs['content']
                self.assertIn('could not be verified', reply)
                self.assertNotIn('mustNotDisclose', reply)
                replay.response.send_message.assert_awaited_once()

    async def test_gemini_gets_redacted_metadata_and_no_sharing_or_download_tool(self):
        calls = []
        dav_methods = []

        def dav_handler(request):
            dav_methods.append(request.method)
            self.assertEqual(request.headers["Authorization"], AUTH)
            return multistatus(
                (ACCOUNT_PATH + "/", True, {}),
                (ACCOUNT_PATH + f"/{PASSWORD}.txt", False, {DAV + "getcontentlength": 33}),
                (ACCOUNT_PATH + "/normal.txt", False, {DAV + "getcontentlength": 17}),
            )

        def gemini_handler(request):
            body = request.content.decode()
            self.assertNotIn(USERNAME, body)
            self.assertNotIn(PASSWORD, body)
            self.assertNotIn(AUTH, body)
            calls.append(json.loads(body))
            if len(calls) == 1:
                return gemini_response({"functionCall": {"name": "nextcloud_browse", "args": {}}})
            return gemini_response({"text": "Metadata only."})

        bot = await self.bot(dav_handler, gemini_handler)
        bot.memory.remember(20, f"Historic {PASSWORD}", f"Historic user {USERNAME}")
        user = message(f"!ai Browse Nextcloud for {USERNAME}. Password was {PASSWORD}.")
        await bot.ask(user, user.content[4:], bot.access.lease(user.author.id))
        self.assertEqual(dav_methods, ["PROPFIND"])
        self.assertEqual(len(calls), 2)
        declarations = calls[0]["tools"][0]["functionDeclarations"]
        names = {entry["name"] for entry in declarations if entry["name"].startswith("nextcloud_")}
        self.assertEqual(names, {"nextcloud_browse", "nextcloud_search", "nextcloud_metadata",
                                 "nextcloud_quota", "nextcloud_link"})
        tool_value = calls[1]["contents"][-1]["parts"][0]["functionResponse"]["response"]["result"]
        self.assertIn("/[redacted].txt", tool_value)
        self.assertIn("/normal.txt", tool_value)
        user.channel.send.assert_awaited_once_with("Metadata only.")


class ReservedNextcloudPathTests(unittest.TestCase):
    def test_operator_backup_name_is_reserved_alongside_public_default(self):
        with patch.dict('os.environ', {'NEXTCLOUD_BACKUP_DIR_NAME': 'Team Backups'}):
            for path in ('/Shared/Ｔｅａｍ Backups. /item', '/.splatcloud-backups/item'):
                with self.subTest(path=path), self.assertRaises(NextcloudError):
                    path_parts(path)
            self.assertEqual(path_parts('/Shared/Team Backups Old'), ('Shared', 'Team Backups Old'))
