import asyncio
import os
import sqlite3
import struct
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import test_nextcloud_beta as beta
import test_nextcloud_phase2 as phase2
from app import SplatcloudBot, _refresh_after_ready, main
from nextcloud_beta_reader import ACCOUNT_PATH, MetadataUnavailable
from nextcloud_owner_service import HttpsOwnerDav, SocketOwnerReader, owner_socket, read_password
from nextcloud_phase2_discord import DiscordAttachmentPost, SingleAttemptDelivery
from nextcloud_phase2_index import OwnerFilenameIndex
from nextcloud_phase2_reader import (
    AttachmentUnavailable, FileProof, FileVersion, FixtureOwnerDav, MAX_ATTACHMENT_BYTES, VersionChanged,
)
from routing import CHANNEL_SETTINGS


class GatewayHarness:
    command = phase2.Phase2Gateway.command
    response = phase2.Phase2Gateway.response
    response_message = staticmethod(phase2.Phase2Gateway.response_message)
    open_index = phase2.Phase2Gateway.open_index
    handle_post = phase2.Phase2Gateway.handle_post
    refresh = phase2.Phase2Gateway.refresh
    complete = phase2.Phase2Gateway.complete
    lookup = phase2.Phase2Gateway.lookup
    token = phase2.Phase2Gateway.token

    async def asyncSetUp(self):
        await phase2.Phase2Gateway.asyncSetUp(self)


class GeneratedCatalogue(GatewayHarness, unittest.IsolatedAsyncioTestCase):
    async def test_wide_catalogue_restart_and_bounded_gateway_paging(self):
        case = self
        model = case.dav
        model.items = {(): phase2.Item(), ("Wide",): phase2.Item()}
        for i in range(1_300):
            model.items[("Wide", f"Wide record {i:04}.txt")] = phase2.Item(id=i + 1)
        for i in range(145):
            dir_path = (f"Shelf {i:03}",)
            model.items[dir_path] = phase2.Item()
            model.items[(*dir_path, f"Shelf record {i:03}.txt")] = phase2.Item(id=2000 + i)
        for i in range(1, 22):
            model.items[("Deep",) * i] = phase2.Item()
        model.items[("Deep",) * 21 + ("Deep record.txt",)] = phase2.Item(id=4000)

        self.assertIn("resume", await case.refresh())
        case.db.close()
        case.open_index()
        for _ in range(150):
            status = await case.index.refresh()
            if not status.active:
                break
        self.assertFalse(status.active)
        self.assertFalse(status.partial)
        self.assertEqual(case.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 1446)
        self.assertEqual(sum(depth == "1" for _, _, depth in model.calls), 168)
        self.assertTrue(case.index.search("deep record", "/").entries)

        model.calls.clear()
        first = await case.lookup("Wide record")
        self.assertIn("Wide record 0000.txt", first)
        self.assertIn("Wide record 0004.txt", first)
        self.assertNotIn("Wide record 0005.txt", first)
        cursor = next(iter(case.bot.nextcloud_beta.phase2._cursors))
        await case.command(f"!nc-beta more {cursor}")
        second = case.response()
        self.assertIn("Wide record 0005.txt", second)
        self.assertIn("Wide record 0009.txt", second)
        self.assertEqual(len(model.calls), 10)

        # Deleting a wide subtree invalidates its matches immediately and reclaims it incrementally.
        model.items = {key: item for key, item in model.items.items() if key[:1] != ("Wide",)}
        await case.refresh()
        self.assertTrue(case.index.status().active)
        self.assertNotIn("Wide record 0000", await case.lookup("Wide record"))
        for _ in range(150):
            if not (await case.index.refresh()).active:
                break
        self.assertEqual(case.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 146)

    async def test_disk_budget_pauses_and_pending_folder_resumes(self):
        model = phase2.DavFixture()
        model.items = {(): phase2.Item(), ("Wide",): phase2.Item()}
        for i in range(1_300):
            model.items[("Wide", f"{i:04}-" + "a" * 160)] = phase2.Item(id=i + 1)
        reader = FixtureOwnerDav(model.handle)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "catalogue.db"
        budget = 96 * 1024
        with closing(sqlite3.connect(path)) as db:
            index = OwnerFilenameIndex(db, beta.OWNER, reader, disk_bytes=budget)
            status = await index.refresh()
            self.assertTrue(status.paused and status.disk_full and status.partial and status.active)
            self.assertLessEqual(path.stat().st_size, budget)
            self.assertEqual(db.execute("SELECT path FROM folders WHERE pending=1").fetchone()[0], "/Wide")
        with closing(sqlite3.connect(path)) as db:
            index = OwnerFilenameIndex(db, beta.OWNER, reader)
            self.assertTrue(index.status().disk_full)
            for _ in range(10):
                if not (await index.refresh()).active:
                    break
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 1300)
            self.assertEqual(sum(path == () for _, path, _ in model.calls), 1)

    async def test_automatic_waits_for_readiness_resumes_and_sleeps_when_fresh(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        model = phase2.DavFixture()
        reader = FixtureOwnerDav(model.handle)
        index = OwnerFilenameIndex(db, beta.OWNER, reader)
        ready = asyncio.Event()
        bot = type("Bot", (), {"wait_until_ready": lambda self: ready.wait()})()
        loop = asyncio.create_task(_refresh_after_ready(bot, index))
        await asyncio.sleep(0.01)
        self.assertEqual(model.calls, [])
        entered = asyncio.Event()
        original = reader.scan_folder

        async def interrupted(parts):
            entered.set()
            await asyncio.Event().wait()

        try:
            with patch.object(reader, "scan_folder", side_effect=interrupted):
                ready.set()
                await asyncio.wait_for(entered.wait(), 1)
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        self.assertTrue(index.status().active)
        self.assertEqual(db.execute("SELECT path FROM folders WHERE pending=1").fetchone()[0], "/")

        with patch.object(reader, "scan_folder", wraps=original) as scans:
            loop = asyncio.create_task(index.auto_refresh(step_delay=0.005, idle_delay=0.005))
            try:
                async with asyncio.timeout(1):
                    while index.status().active:
                        await asyncio.sleep(0.005)
                calls = scans.await_count
                await asyncio.sleep(0.025)
                self.assertEqual(scans.await_count, calls)
                self.assertEqual(calls, 4)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)


class OwnerAdapters(GatewayHarness, unittest.IsolatedAsyncioTestCase):
    def test_darwin_peer_rejects_malformed_credentials(self):
        import nextcloud_owner_service as service
        from unittest.mock import Mock

        writer = Mock()
        connection = writer.get_extra_info.return_value
        with patch.object(service.sys, "platform", "darwin"), patch.object(
            service.socket, "LOCAL_PEERCRED", 1, create=True,
        ):
            for credentials in (b"", struct.pack("=II", 1, os.geteuid())):
                connection.getsockopt.return_value = credentials
                with self.assertRaises(OSError):
                    service._peer_uid(writer)

    async def test_private_socket_dav_and_real_mode_discord_entry_point(self):
        model = phase2.DavFixture()
        model.items[("Own", "Note 1.txt")].size = MAX_ATTACHMENT_BYTES + 1
        model.items[("Own", "Note 1.txt")].id = 712
        requests = []

        def handle(request):
            self.assertEqual(request.url.host, "owner.invalid")
            self.assertEqual(request.headers["Authorization"], "Basic Zml4dHVyZS1vd25lcjpmaXh0dXJl")
            self.assertEqual(request.method, "PROPFIND")
            self.assertNotIn(b"fixture-only", request.content)
            requests.append(str(request.url))
            request.headers.pop("authorization")
            request.url = request.url.copy_with(host="metadata-fixture.invalid")
            return model.handle(request)

        service = HttpsOwnerDav("https://owner.invalid/cloud", "fixture-owner", transport=httpx.MockTransport(handle))
        await service.start("fixture")
        self.addAsyncCleanup(service.aclose)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = str(Path(directory) / "reader.sock")
        async with owner_socket(path, service, os.geteuid()):
            reader = SocketOwnerReader(path, os.geteuid(), service.binding)
            gateway = self
            controller = gateway.bot.nextcloud_beta
            controller.reader = None
            controller.phase2.synthetic = False
            controller.phase2.index.reader = reader

            async def command(text):
                await gateway.command(text)
                gateway.send.assert_awaited_once()
                result = gateway.send.await_args.kwargs["params"].payload["content"]
                gateway.send.reset_mock()
                return result

            self.assertIn("resume", await command("!nc-beta index refresh"))
            self.assertIn("Index complete", await command("!nc-beta index refresh"))
            self.assertIn("Note 1.txt", await command('!nc-beta ls "/Own"'))
            self.assertIn("Note 1.txt", await command('!nc-beta stat "/Own/Note 1.txt"'))
            result = await command('!nc-beta lookup "Note 1"')
            self.assertIn("Nextcloud owner catalogue", result)
            self.assertIn("Attachment unavailable", result)
            self.assertNotIn("http", result)
            self.assertNotIn("!nc-beta attach", result)
            self.assertEqual(gateway.delivered, [])
            key = ("Own", "Note 1.txt")
            proof = await reader.verify_file(key)
            self.assertFalse(proof.download_allowed)
            with self.assertRaises(AttachmentUnavailable):
                reader.open_file(proof)
            model.items[key].etag = '"updated"'
            self.assertNotIn("Note 1.txt", await command('!nc-beta lookup "Note 1"'))
            model.items.pop(key)
            self.assertNotIn("Note 1.txt", await command('!nc-beta lookup "Note 1"'))

            count = len(requests)
            for blocked in (
                SocketOwnerReader(path, os.geteuid() + 1, service.binding),
                SocketOwnerReader(path, os.geteuid(), "0" * 64),
            ):
                with self.assertRaises(MetadataUnavailable):
                    await blocked.scan_folder(())
            self.assertEqual(len(requests), count)
        self.assertFalse(os.path.exists(path))

    async def test_https_get_requires_matching_fresh_policy_and_never_follows_redirect(self):
        requests = []
        version = FileVersion(("Own", "Example.txt"), 24, '"current"', 4)
        granted = FileProof(version, True)
        status = 200

        def handle(request):
            requests.append(request.method)
            self.assertEqual(str(request.url), "https://owner.invalid" + ACCOUNT_PATH + "/Own/Example.txt")
            self.assertEqual(request.headers["If-Match"], '"current"')
            return httpx.Response(status, headers={"ETag": '"current"', "Location": "https://foreign.invalid"},
                                  content=b"test")

        service = HttpsOwnerDav("https://owner.invalid/cloud", "fixture-owner", transport=httpx.MockTransport(handle))
        await service.start("fixture")
        self.addAsyncCleanup(service.aclose)
        with patch.object(service, "verify_file", new=AsyncMock(return_value=FileProof(version, False))) as verify:
            with self.assertRaises(AttachmentUnavailable):
                async with service.open_file(granted):
                    self.fail("Unknown policy allowed an open")
            self.assertEqual(requests, [])
            changed = FileVersion(version.parts, version.file_id, '"new"', version.size)
            verify.return_value = FileProof(changed, True)
            with self.assertRaises(VersionChanged):
                async with service.open_file(granted):
                    self.fail("Changed version allowed an open")
            self.assertEqual(requests, [])
            verify.return_value = granted
            async with service.open_file(granted) as chunks:
                self.assertEqual(b"".join([chunk async for chunk in chunks]), b"test")
            status = 302
            with self.assertRaises(MetadataUnavailable):
                async with service.open_file(granted) as chunks:
                    async for _ in chunks:
                        self.fail("Redirect produced bytes")
            self.assertEqual(requests, ["GET", "GET"])

    async def test_unpaged_dav_budget_reports_incomplete_and_302_is_not_followed(self):
        for code in (207, 302):
            calls = []

            def handle(request):
                calls.append(str(request.url))
                return httpx.Response(code, headers={"Location": "https://foreign.invalid/secret"}, content=b"x" * 65)

            service = HttpsOwnerDav("https://owner.invalid/cloud", "fixture-owner", transport=httpx.MockTransport(handle))
            service.max_xml_bytes = 64
            await service.start("fixture")
            try:
                with closing(sqlite3.connect(":memory:")) as db:
                    index = OwnerFilenameIndex(db, beta.OWNER, service)
                    status = await index.refresh()
                    self.assertTrue(status.partial)
                    self.assertEqual(status.capped, code == 207)
                    self.assertEqual(status.paused, code == 302)
            finally:
                await service.aclose()
            self.assertEqual(calls, ["https://owner.invalid" + ACCOUNT_PATH + "/"])

    async def test_authenticated_discord_multipart_rate_limit_and_rejection_are_single_post(self):
        case = self
        await case.complete()
        for status in (429, 403, 302, 502, 200):
            attempts = []

            def handle(request):
                self.assertEqual(request.headers["Authorization"], "Bot synthetic.token")
                attempts.append(request.method)
                if status != 200:
                    case.post_reply = httpx.Response(status, headers={"Location": "https://foreign.invalid"})
                else:
                    case.post_reply = None
                return case.handle_post(request)

            post = DiscordAttachmentPost(httpx.MockTransport(handle), bot_token="synthetic.token")
            case.bot.nextcloud_beta.phase2.delivery = SingleAttemptDelivery(post)
            try:
                token = case.token(await case.lookup("Note 1"))
                await case.command(f"!nc-beta attach {token}")
                self.assertEqual(attempts, ["POST"])
                self.assertTrue(case.staged[-1].closed)
                if status != 200:
                    self.assertIn("could not be confirmed", case.response())
                else:
                    case.send.assert_not_awaited()
            finally:
                await post.aclose()


class OwnerStartup(unittest.IsolatedAsyncioTestCase):
    async def test_live_flag_keeps_distinct_database_and_auto_task_requires_opt_in(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {
            "DISCORD_TOKEN": "synthetic.token", "OWNER_ID": str(beta.OWNER), "GEMINI_MODEL": "fixture-model",
            "GEMINI_API_KEY": "fixture-key", "SPLATCLOUD_DATA_DIR": str(data),
            "SPLATCLOUD_NC_OWNER_CATALOGUE": "true", "SPLATCLOUD_NC_READER_UID": str(os.geteuid() + 1),
            "SPLATCLOUD_NC_READER_SOCKET": str(data / "unused.sock"), "SPLATCLOUD_NC_READER_BINDING": "a" * 64,
        }
        env.update({key: str(index) for index, key in enumerate(CHANNEL_SETTINGS.values(), start=20)})
        started, stopped = [], []

        async def refresh(bot, index):
            started.append(index)
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(index)

        async def start(bot, token):
            self.assertIsNone(bot.nextcloud_beta.reader)
            self.assertIsNotNone(bot.nextcloud_beta.phase2.delivery)
            self.assertIsInstance(bot.nextcloud_beta.phase2.index.reader, SocketOwnerReader)
            await asyncio.sleep(0)

        with patch("app.load_dotenv"), patch.object(SplatcloudBot, "start", autospec=True, side_effect=start):
            with patch("app._refresh_after_ready", side_effect=refresh) as auto:
                with patch.dict(os.environ, env, clear=True):
                    await main()
                auto.assert_not_called()
                with patch.dict(os.environ, {**env, "SPLATCLOUD_NC_AUTO_REFRESH": "true"}, clear=True):
                    await main()
                auto.assert_awaited_once()
        self.assertEqual(started, stopped)
        self.assertEqual(len(stopped), 1)
        self.assertTrue((data / "rd008-owner-index.db").is_file())
        self.assertFalse((data / "rd008-fixture-index.db").exists())

    async def test_only_private_reader_secret_file_is_accepted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        secret = root / "dummy"
        secret.write_text("fixture\n")
        secret.chmod(0o600)
        self.assertEqual(read_password(secret), "fixture")
        link = root / "link"
        link.symlink_to(secret)
        with self.assertRaises(OSError):
            read_password(link)
        secret.chmod(0o640)
        with self.assertRaises(ValueError):
            read_password(secret)
