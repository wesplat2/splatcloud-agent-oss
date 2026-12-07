import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from xml.etree import ElementTree as ET

import discord
import httpx

from app import Memory, SplatcloudBot, Workspace, main
from nextcloud import DAV, LIST_PROPERTIES, RESOURCE_TYPE
from nextcloud_beta_reader import (
    ACCOUNT_PATH, DAV_PATH, FIXTURE_ORIGIN, MAX_ROWS, MAX_XML_BYTES, SEARCH_LIMIT, FixtureDavReader, MetadataLimit,
    synthetic_reader,
)
from routing import CHANNEL_SETTINGS
from test_nextcloud import multistatus

OWNER = 101
OTHER = 102
BOT = 103
DM = 104
SECRET = "synthetic-private-marker"


def user(user_id, *, bot=False):
    return {"id": str(user_id), "username": "test-user", "discriminator": "0", "avatar": None, "bot": bot}


def channel_data(*recipients, kind=1, channel_id=DM):
    return {"id": str(channel_id), "type": kind, "recipients": [user(value) for value in recipients]}


def message_data(content, *, author=OWNER, bot=False, channel_id=DM, **extra):
    return {
        "id": "310", "channel_id": str(channel_id), "content": content, "type": 0,
        "author": user(author, bot=bot), **extra,
    }


def href(path=""):
    return f"{ACCOUNT_PATH}/{path}"


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.bot = await self.enterAsyncContext(SplatcloudBot(
            OWNER, "synthetic", None, Memory(db), Workspace(Path(directory) / "workspace"), None, "",
            nextcloud_beta_reader=synthetic_reader(), secrets=(SECRET,),
        ))
        self.bot._connection.user = discord.ClientUser(state=self.bot._connection, data=user(BOT, bot=True))
        self.get_channel = self.enterContext(patch.object(
            self.bot.http, "get_channel", new=AsyncMock(return_value=channel_data(OWNER)),
        ))
        self.send = self.enterContext(patch.object(
            self.bot.http, "send_message", new=AsyncMock(side_effect=self.response_message),
        ))
        self.delete = self.enterContext(patch.object(self.bot.http, "delete_message", new=AsyncMock()))

    @staticmethod
    def response_message(channel_id, *, params):
        return message_data(params.payload["content"], author=BOT, bot=True, channel_id=channel_id)

    async def command(self, content, **fields):
        schedule = self.bot._schedule_event
        tasks = []

        def record(*args, **kwargs):
            task = schedule(*args, **kwargs)
            tasks.append(task)
            return task

        with patch.object(self.bot, "_schedule_event", side_effect=record):
            self.bot._connection.parse_message_create(message_data(content, **fields))
        self.assertEqual(len(tasks), 1)
        await tasks[0]

    def response(self):
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.args, (DM,))
        params = self.send.await_args.kwargs["params"]
        self.assertEqual(params.payload["allowed_mentions"], {"parse": []})
        self.assertEqual(params.payload["flags"], 4)
        self.assertFalse(params.files)
        self.assertNotIn("embeds", params.payload)
        body = params.payload["content"]
        self.assertIn("synthetic data", body)
        self.assertLess(len(body.encode("utf-16-le")) // 2, 2_000)
        self.send.reset_mock()
        return body

    async def test_fixture_via_gateway_before_guild_readiness(self):
        self.assertIsNone(self.bot.command_guild_id)
        with patch.object(self.bot.access, "lease") as lease:
            await self.command("!nc-beta ls")
            root = self.response()
            self.assertIn('folder "/Incoming share"', root)
            self.assertIn('folder "/Team folder"', root)

            await self.command('!NC-BETA ls "/Reports"')
            page_one = self.response()
            self.assertIn("More entries on page 2.", page_one)
            self.assertIn("Review note 08.txt", page_one)
            self.assertNotIn("Review note 09.txt", page_one)

            await self.command('!nc-beta ls "/Reports" 2')
            page_two = self.response()
            self.assertIn("Page 2.", page_two)
            self.assertIn("Review note 09.txt", page_two)
            self.assertNotIn("More entries", page_two)

            await self.command('!nc-beta find "design"')
            matches = self.response()
            self.assertIn("/Incoming share/Design brief.pdf", matches)
            self.assertIn("/Team folder/Design notes.txt", matches)
            self.assertNotIn("Partial", matches)

            await self.command('!nc-beta find "Review note" "/Reports"')
            partial = self.response()
            self.assertIn("Partial results. Narrow the filename or folder.", partial)
            self.assertIn("Review note 08.txt", partial)
            self.assertNotIn("Review note 09.txt", partial)

            await self.command('!nc-beta stat "/Team folder/Design notes.txt"')
            details = self.response()
            self.assertIn('file "/Team folder/Design notes.txt" · 2400 B · 2026-11-30 UTC', details)
            lease.assert_not_called()
        self.assertEqual(self.get_channel.await_count, 6)
        self.delete.assert_not_awaited()

    async def test_disabled_and_nonowners_guilds_bots_and_webhooks_are_ignored(self):
        self.bot.access.change(OWNER, "add", OTHER)
        self.assertIsNotNone(self.bot.access.lease(OTHER))
        self.bot.command_guild_id = 299
        self.bot._connection._add_guild_from_data({
            "id": "299", "owner_id": str(OWNER), "name": "Fixture guild",
            "channels": [{"id": "300", "type": 0, "name": "headquarters", "position": 0}],
        })
        reader = self.bot.nextcloud_beta.reader
        with patch.object(reader, "list_folder", new=AsyncMock()) as read:
            await self.command("!nc-beta ls", author=OTHER)
            await self.command("!nc-beta ls", author=199)
            await self.command("!nc-beta ls", guild_id="299", channel_id=300)
            await self.command("!nc-beta ls", guild_id="399")
            await self.command("!nc-beta ls", bot=True)
            await self.command("!nc-beta ls", webhook_id="301")
            self.bot.nextcloud_beta = None
            await self.command("!nc-beta ls")
            read.assert_not_awaited()
        self.get_channel.assert_not_awaited()
        self.send.assert_not_awaited()
        self.delete.assert_not_awaited()

    async def test_group_and_unverified_placeholder_dm_are_ignored(self):
        reader = self.bot.nextcloud_beta.reader
        with patch.object(reader, "list_folder", new=AsyncMock()) as read:
            for data in (
                channel_data(OWNER, OTHER, kind=3), channel_data(OTHER),
                channel_data(), channel_data(OWNER, OTHER), channel_data(OWNER, channel_id=DM + 1),
            ):
                with self.subTest(data=data):
                    self.get_channel.return_value = data
                    await self.command("!nc-beta ls")
            self.get_channel.side_effect = OSError(SECRET)
            with self.assertNoLogs(level="WARNING"):
                await self.command("!nc-beta ls")
            read.assert_not_awaited()
        self.assertEqual(self.get_channel.await_count, 6)
        self.send.assert_not_awaited()
        self.delete.assert_not_awaited()

    async def test_unsupported_operations_and_paths_cannot_reach_dav(self):
        calls = []
        self.bot.nextcloud_beta.reader = FixtureDavReader(lambda request: calls.append(request))
        for action in ("download", "link", "share", "move", "delete", "quota", "permissions", "admin", "ai", "get"):
            with self.subTest(action=action):
                await self.command(f'!nc-beta {action} "{SECRET}"')
                output = self.response()
                self.assertIn("!nc-beta stat", output)
                self.assertNotIn(SECRET, output)
        for path in (
            "../bad", "/Reports/../bad", "/Reports/%2fetc", "/%252E%252E", "/Reports/．．/bad",
            "/.splatcloud-backups/hidden", "https://foreign.invalid/secret", "//foreign.invalid/secret",
        ):
            with self.subTest(path=path):
                await self.command(f'!nc-beta stat "{path}"')
                self.assertIn("Enter a Files path", self.response())
        for page in ("0", "65", "-1", "0002", "99999999999999999"):
            await self.command(f'!nc-beta ls "/" {page}')
            self.assertIn("supported format", self.response())
        self.assertEqual(calls, [])

    async def test_foreign_and_malformed_results_are_filtered_without_leaking(self):
        out_of_scope = (
            f"https://other.invalid{href(SECRET)}", f"http://metadata-fixture.invalid{href(SECRET)}",
            f"https://metadata-fixture.invalid:8443{href(SECRET)}", f"//metadata-fixture.invalid{href(SECRET)}",
            f"https://{SECRET}@metadata-fixture.invalid{href(SECRET)}", href("parent/" + SECRET),
            ACCOUNT_PATH + "-other/" + SECRET, "/files/fixture-owner/" + SECRET,
            href("%2e%2e/" + SECRET), href("%252f" + SECRET), href("bad%2f" + SECRET),
            href("bad%5c" + SECRET), href("%FF" + SECRET), href("%ZZ" + SECRET), href("%0A" + SECRET),
            href("file?" + SECRET), href("file#" + SECRET),
        )
        terminal_escape = "report \u202e<@123> ``` 100%.txt"
        entries = [
            (href(), True, {}),
            (FIXTURE_ORIGIN + href(quote(terminal_escape, safe="")), False, {
                DAV + "getcontentlength": 33, DAV + "getlastmodified": SECRET, DAV + "getetag": SECRET,
            }),
            (href("redact-" + SECRET + ".txt"), False, {}),
            (href("duplicate.txt"), False, {}),
            (href("%64uplicate.txt"), True, {}),
            *((foreign, False, {}) for foreign in out_of_scope),
        ]
        raw = ET.fromstring(multistatus(*entries).content)
        malformed = ET.fromstring(multistatus((href("malformed-kind.txt"), False, {})).content)[0]
        ET.SubElement(malformed.find(f".//{RESOURCE_TYPE}"), DAV + "foreign-kind")
        raw.append(malformed)
        invalid = ET.SubElement(raw, DAV + "response")
        for value in ("should-not-display.txt", "also-rejected.txt"):
            ET.SubElement(invalid, DAV + "href").text = href(value)
        ET.SubElement(invalid, DAV + "status").text = "HTTP/1.1 507 Insufficient Storage"
        self.bot.nextcloud_beta.reader = FixtureDavReader(
            lambda request: httpx.Response(207, content=ET.tostring(raw, encoding="utf-8")),
        )
        with self.assertNoLogs(level="WARNING"), self.assertNoLogs("httpx", level="DEBUG"):
            await self.command("!nc-beta ls")
        output = self.response()
        self.assertIn("Partial listing", output)
        self.assertIn(r"report \u202e\u003c\u0040123\u003e \u0060\u0060\u0060 100%.txt", output)
        self.assertIn("33 B", output)
        self.assertIn("redact-[redacted].txt", output)
        for denied in (SECRET, "<@123>", "\u202e", "duplicate.txt", "malformed-kind", "should-not-display", FIXTURE_ORIGIN):
            self.assertNotIn(denied, output)
        self.assertEqual(output.count("```"), 2)

    async def test_dav_and_discord_failures_keep_raw_details_private(self):
        cases = (
            (httpx.Response(302, headers={"Location": "https://foreign.invalid/" + SECRET}, text=SECRET), "unavailable"),
            (httpx.Response(401, text=SECRET), "unavailable"),
            (httpx.Response(403, text=SECRET), "unavailable"),
            (httpx.Response(404, text=SECRET), "could not be verified"),
            (httpx.Response(405, text=SECRET), "unavailable"),
            (httpx.Response(429, text=SECRET), "unavailable"),
            (httpx.Response(503, text=SECRET), "unavailable"),
            (httpx.Response(507, text=SECRET), "Metadata limit reached"),
            (httpx.Response(207, text="<" + SECRET), "unavailable"),
            (httpx.Response(207, text=f'<!DOCTYPE x [<!ENTITY x "{SECRET}">]><x>&x;</x>'), "unavailable"),
            (httpx.Response(207, text=SECRET * MAX_XML_BYTES), "Metadata limit reached"),
            (httpx.ReadTimeout(SECRET), "unavailable"),
        )
        for response, expected in cases:
            with self.subTest(expected=expected):
                requests = []

                def handler(request):
                    requests.append(request)
                    if isinstance(response, Exception):
                        raise response
                    return response

                self.bot.nextcloud_beta.reader = FixtureDavReader(handler)
                with self.assertNoLogs(level="WARNING"), self.assertNoLogs("httpx", level="DEBUG"):
                    await self.command(f'!nc-beta stat "/{SECRET}.txt"')
                output = self.response()
                self.assertIn(expected, output)
                self.assertNotIn(SECRET, output)
                self.assertEqual([(r.method, r.url.host) for r in requests], [("PROPFIND", "metadata-fixture.invalid")])

        self.send.side_effect = OSError(SECRET)
        self.bot.nextcloud_beta.reader = synthetic_reader()
        with self.assertNoLogs(level="WARNING"):
            await self.command("!nc-beta ls")
        self.send.assert_awaited_once()

    async def test_bound_stream_and_concurrent_reads(self):
        class Oversized(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield b"x" * MAX_XML_BYTES
                yield b"x"
                raise AssertionError("read continued past metadata limit")

            async def aclose(self):
                self.closed = True

        stream = Oversized()
        self.bot.nextcloud_beta.reader = FixtureDavReader(
            lambda request: httpx.Response(207, stream=stream, request=request),
        )
        await self.command("!nc-beta ls")
        self.assertIn("Metadata limit reached", self.response())
        self.assertTrue(stream.closed)

        started = asyncio.Event()
        resume = asyncio.Event()

        async def wait_for_reply(request):
            started.set()
            await resume.wait()
            return multistatus((href(), True, {}))

        self.bot.nextcloud_beta.reader = FixtureDavReader(wait_for_reply)
        first = asyncio.create_task(self.command("!nc-beta ls"))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            await self.command("!nc-beta ls")
            self.send.assert_not_awaited()
        finally:
            resume.set()
            await first
        self.assertIn("No entries to show", self.response())

    async def test_long_results_fit_one_inline_reply(self):
        name = ("\U0001f4c1" * 160) + ".txt"
        self.bot.nextcloud_beta.reader = FixtureDavReader(lambda request: multistatus(
            (href(), True, {}),
            *((href(quote(f"{index}-{name}")), False, {DAV + "getcontentlength": "9" * 20}) for index in range(8)),
        ))
        self.bot.nextcloud_beta.redact = lambda text: text.replace("9", "[redacted]")
        await self.command("!nc-beta ls")
        output = self.response()
        self.assertEqual(output.count("…"), 8)
        self.assertEqual(output.count(" · [redacted] B"), 8)


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_filename_search_uses_only_dav_metadata(self):
        requests = []

        def handler(request):
            requests.append(request)
            folder = href("Mounted%20team/")
            return multistatus(
                (folder + "sub/r_%25%26.txt", False, {}),
                ("/files/fixture-owner/Mounted%20team/r_%25%26.txt", False, {}),
                (folder + "r_%25%26-dir", True, {}),
                (folder + "r_%25%26-dir/other.txt", False, {}),
                (href("Outside/r_%25%26.txt"), False, {}),
                (href("Mounted%20team-other/r_%25%26.txt"), False, {}),
            )

        reader = FixtureDavReader(handler)
        result = await reader.find_files("R_%&", "/Mounted team")
        self.assertEqual([item.parts[-1] for item in result.entries], ["r_%&.txt", "r_%&.txt"])
        self.assertTrue(result.partial)
        self.assertIsNone(result.next_page)
        request, = requests
        self.assertEqual(request.method, "SEARCH")
        self.assertEqual(str(request.url), FIXTURE_ORIGIN + DAV_PATH)
        self.assertNotIn("Authorization", request.headers)
        query = ET.fromstring(request.content)
        scope = query.find(f".//{DAV}scope")
        self.assertEqual(scope.findtext(DAV + "href"), "/files/fixture-owner/Mounted%20team")
        self.assertEqual(scope.findtext(DAV + "depth"), "infinity")
        self.assertEqual(query.findtext(f".//{DAV}literal"), r"%R\_\%&%")
        self.assertEqual(query.findtext(f".//{DAV}nresults"), str(SEARCH_LIMIT))
        self.assertEqual(tuple(p.tag for p in query.find(f".//{DAV}select/{DAV}prop")), LIST_PROPERTIES)
        self.assertIsNotNone(query.find(f".//{DAV}like/{DAV}prop/{DAV}displayname"))

    async def test_propfind_depth_and_truncation_have_distinct_states(self):
        requests = []

        def handler(request):
            requests.append(request)
            return multistatus((href("Team%20folder/"), True, {}), (href("Team%20folder/report.txt"), False, {}))

        reader = FixtureDavReader(handler)
        result = await reader.list_folder("/Team folder", 1)
        self.assertEqual(len(result.entries), 1)
        self.assertFalse(result.partial)
        self.assertIsNone(result.next_page)
        request, = requests
        self.assertEqual((request.method, str(request.url), request.headers["Depth"]), (
            "PROPFIND", FIXTURE_ORIGIN + href("Team%20folder/"), "1",
        ))
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(tuple(p.tag for p in ET.fromstring(request.content).find(DAV + "prop")), LIST_PROPERTIES)
        requests.clear()

        def stat_handler(request):
            requests.append(request)
            return multistatus((href("Team%20folder/report.txt"), False, {}))

        self.assertFalse((await FixtureDavReader(stat_handler).stat("/Team folder/report.txt")).directory)
        request, = requests
        self.assertEqual((request.method, str(request.url), request.headers["Depth"]), (
            "PROPFIND", FIXTURE_ORIGIN + href("Team%20folder/report.txt"), "0",
        ))

        async def search_count(count):
            reader = FixtureDavReader(lambda request: multistatus(*(
                (href(f"file-{n}.txt"), False, {}) for n in range(count)
            )))
            return await reader.find_files("file", "/")

        exact = await search_count(8)
        self.assertEqual(len(exact.entries), 8)
        self.assertFalse(exact.partial)
        overflow = await search_count(9)
        self.assertEqual(len(overflow.entries), 8)
        self.assertTrue(overflow.partial)

    async def test_search_marks_server_limit_even_if_most_results_are_invalid(self):
        root = ET.fromstring(multistatus((href("file.txt"), False, {})).content)
        for _ in range(SEARCH_LIMIT - 1):
            response = ET.SubElement(root, DAV + "response")
            ET.SubElement(response, DAV + "href").text = f"https://foreign.invalid/{SECRET}"
        reader = FixtureDavReader(lambda request: httpx.Response(207, content=ET.tostring(root)))
        result = await reader.find_files("file", "/")
        self.assertEqual(len(result.entries), 1)
        self.assertTrue(result.partial)
        root.remove(root[-1])
        error = ET.SubElement(root, DAV + "error")
        ET.SubElement(error, DAV + "number-of-matches-within-limits")
        self.assertTrue((await reader.find_files("file", "/")).partial)

    async def test_raw_row_bound_applies_before_paging(self):
        root = ET.Element(DAV + "multistatus")
        for _ in range(MAX_ROWS + 1):
            ET.SubElement(root, DAV + "response")
        reader = FixtureDavReader(lambda request: httpx.Response(207, content=ET.tostring(root)))
        with self.assertRaises(MetadataLimit):
            await reader.list_folder("/", 1)


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_flag_wires_only_synthetic_data_and_defaults_disabled(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "DISCORD_TOKEN": "fixture-token", "OWNER_ID": str(OWNER), "GEMINI_MODEL": "fixture-model",
            "GEMINI_API_KEY": "fixture-key", "SPLATCLOUD_DATA_DIR": directory,
            "NEXTCLOUD_URL": "https://legacy-fixture.invalid",
            "NEXTCLOUD_USERNAME": "fixture-shared-user", "NEXTCLOUD_APP_PASSWORD": "fixture-shared-key",
        }
        env.update({key: str(index) for index, key in enumerate(CHANNEL_SETTINGS.values(), start=20)})

        async def capture(instance, token):
            if os.getenv("SPLATCLOUD_NC_BETA_SYNTHETIC") == "true":
                self.assertIsInstance(instance.nextcloud_beta.reader, FixtureDavReader)
            else:
                self.assertIsNone(instance.nextcloud_beta)
            self.assertEqual(instance.nextcloud.account, ("files", "fixture-shared-user"))

        with patch("app.load_dotenv"), patch.object(SplatcloudBot, "start", autospec=True, side_effect=capture) as start:
            with patch.dict(os.environ, env, clear=True):
                await main()
            with patch.dict(os.environ, {**env, "SPLATCLOUD_NC_BETA_SYNTHETIC": "true"}, clear=True):
                await main()
            with patch.dict(os.environ, {**env, "SPLATCLOUD_NC_BETA_SYNTHETIC": "yes"}, clear=True):
                await main()
        self.assertEqual(start.await_count, 3)
