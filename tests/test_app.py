import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import httpx
import httpx2
from google import genai

from app import (
    GEMINI_HTTP_OPTIONS, HISTORY_BYTES, WORKSPACE_BYTE_LIMIT, WORKSPACE_FILE_LIMIT,
    WORKSPACE_QUOTA_MESSAGE, Memory, SplatcloudBot, Workspace, WorkspaceQuotaExceeded, system_status,
)
from gemini_limits import GeminiLimits
from routing import ADMIN, ANNOUNCEMENTS, ANY_COMMAND_CHANNEL, BRIEFING, HQ, IDEAS, UPLOADS, route_for

DEPARTMENTS = {HQ: 20, ADMIN: 21, BRIEFING: 24, ANNOUNCEMENTS: 25, IDEAS: 55, UPLOADS: 99}
DM_CHANNEL = 70


def message(content, *, owner_id=10, channel_id=20, guild=False):
    private_reply = AsyncMock()
    return SimpleNamespace(
        content=content,
        attachments=[],
        author=SimpleNamespace(id=owner_id, bot=False, dm_channel=SimpleNamespace(
            id=DM_CHANNEL, type=discord.ChannelType.private, send=private_reply,
        )),
        guild=SimpleNamespace(id=1, owner_id=10) if guild else None,
        channel=SimpleNamespace(
            id=channel_id,
            type=discord.ChannelType.text if guild else discord.ChannelType.private,
            typing=nullcontext,
            send=AsyncMock(),
        ),
        reply=AsyncMock(),
        private_reply=private_reply,
        delete=AsyncMock(),
    )


def department_message(content, *, owner_id=10, channel_id=None):
    if channel_id is None:
        command, *arguments = content.split(maxsplit=1)
        route = route_for(command.lower(), arguments[0] if arguments else '', owner_id == 10)
        department = route.department if route else HQ
        channel_id = DEPARTMENTS[HQ if department == ANY_COMMAND_CHANNEL else department]
    return message(content, owner_id=owner_id, channel_id=channel_id, guild=True)


def ready_bot(bot):
    bot.departments = DEPARTMENTS.copy()
    bot.command_guild_id = 1
    return bot


def gemini_response(part, *, reason="STOP"):
    return httpx2.Response(200, json={
        "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": reason}],
    })


class MemoryTests(unittest.TestCase):
    def test_legacy_migration_channel_isolation_and_reset(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE memory (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, content TEXT);
                INSERT INTO memory(role, content) VALUES ('User', 'legacy'), ('Agent', 'old reply');
            """)
            memory = Memory(db)
            memory.remember(20, "shared request", "shared reply")
            memory.remember(30, "DM request", "DM reply")

            self.assertEqual([item.parts[0].text for item in memory.history(20, False)],
                             ["shared request", "shared reply"])
            self.assertEqual([item.parts[0].text for item in memory.history(30, True)],
                             ["legacy", "old reply", "DM request", "DM reply"])
            self.assertEqual(memory.history(40, False), [])
            memory.remember(20, "public prompt", "public reply", public=True)
            memory.clear_public(None, 20)
            self.assertEqual(memory.history(20, False, public=True), [])
            self.assertEqual(len(memory.history(30, True)), 4)
            self.assertEqual(len(memory.history(20, False)), 2)

    def test_utf8_history_budget_and_retention(self):
        with closing(sqlite3.connect(":memory:")) as db:
            memory = Memory(db)
            for index in range(55):
                memory.remember(20, f"{index} " + "☁️" * 1_000, "🙂" * 1_000)

            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 100)
            history = memory.history(20, False)
            self.assertEqual([item.role for item in history], ["user", "model"])
            self.assertTrue(history[0].parts[0].text.startswith("54 "))
            self.assertLessEqual(sum(len(item.parts[0].text.encode()) for item in history), HISTORY_BYTES)


class WorkspaceTests(unittest.TestCase):
    def test_no_overwrite_and_rejects_outside_paths_and_special_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = Workspace(root / "workspace")
            self.assertEqual(workspace.create_file("reports/status.txt", "original"),
                             "Created reports/status.txt")
            self.assertIn("already exists", workspace.create_file("reports/status.txt", "replacement"))
            self.assertEqual(workspace.read_file("reports/status.txt"), "original")
            self.assertEqual(workspace.list_files(), "reports/status.txt")

            (root / "outside.txt").write_text("outside")
            (workspace.root / "link").symlink_to(root / "outside.txt")
            (workspace.root / "loop").symlink_to("loop")
            with self.assertRaises(ValueError):
                workspace.read_file("link")
            with self.assertRaises(ValueError):
                workspace.create_file("../outside.txt", "replacement")
            self.assertEqual(workspace.list_files(), "reports/status.txt")

            os.mkfifo(workspace.root / "pipe")
            with self.assertRaises(ValueError):
                workspace.read_file("pipe")

    def test_concurrent_creates_publish_one_complete_file(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor() as pool:
            workspace = Workspace(Path(directory) / "workspace")
            candidates = ["a" * 10_000, "b" * 10_000]
            results = list(pool.map(lambda data: workspace.create_file("report", data), candidates))
            self.assertEqual(sum(result == "Created report" for result in results), 1)
            self.assertIn(workspace.read_file("report"), candidates)
            self.assertEqual(list(workspace.root.iterdir()), [workspace.root / "report"])

    def test_workspace_quota_counts_utf8_bytes_and_preserves_an_oversized_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace")
            nested = workspace.root / "nested"
            nested.mkdir()
            existing = nested / "legacy"
            with existing.open("wb") as file:
                file.truncate(WORKSPACE_BYTE_LIMIT - 2)
            self.assertEqual(workspace.create_file("exact", "é"), "Created exact")
            with self.assertRaises(WorkspaceQuotaExceeded):
                workspace.create_file("nested/over", "a")
            with existing.open("r+b") as file:
                file.truncate(WORKSPACE_BYTE_LIMIT + 1)
            with self.assertRaises(WorkspaceQuotaExceeded):
                workspace.create_file("unchanged", "")
            self.assertEqual(existing.stat().st_size, WORKSPACE_BYTE_LIMIT + 1)
            self.assertEqual(workspace.read_file("exact"), "é")
            self.assertEqual(set(workspace.list_files().splitlines()), {"nested/legacy", "exact"})

    def test_existing_workspace_above_file_limit_is_readable_and_cannot_grow(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace")
            for index in range(WORKSPACE_FILE_LIMIT + 1):
                (workspace.root / str(index)).write_text("existing")
            initial = set(workspace.root.iterdir())
            with self.assertRaises(WorkspaceQuotaExceeded):
                workspace.create_file("subdirectory/new", "")
            self.assertEqual(set(workspace.root.iterdir()), initial)
            self.assertEqual(workspace.read_file("0"), "existing")

    def test_concurrent_instances_serialize_the_last_available_file_and_bytes(self):
        for limit in ("files", "bytes"):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor() as pool:
                root = Path(directory) / "workspace"
                first, second = Workspace(root), Workspace(root)
                if limit == "files":
                    for index in range(WORKSPACE_FILE_LIMIT - 1):
                        (root / str(index)).touch()
                else:
                    with (root / "existing").open("wb") as file:
                        file.truncate(WORKSPACE_BYTE_LIMIT - 1)
                barrier = Barrier(2)

                def create(workspace, path):
                    barrier.wait(timeout=5)
                    try:
                        return workspace.create_file(path, "X")
                    except WorkspaceQuotaExceeded:
                        return "quota reached"

                writes = [pool.submit(create, first, "first"), pool.submit(create, second, "second")]
                results = [write.result(timeout=5) for write in writes]
                self.assertEqual(results.count("quota reached"), 1)
                added = [path for path in (root / "first", root / "second") if path.is_file()]
                self.assertEqual(len(added), 1)
                self.assertEqual(added[0].read_text(), "X")

    def test_status_uses_container_limits_when_available(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cpu.max").write_text("200000 100000")
            (root / "cpu.stat").write_text("usage_usec 123\n")
            (root / "memory.max").write_text(str(6 * 1024**3))
            (root / "memory.current").write_text(str(32 * 1024**2))
            with (
                patch("app.cgroup_directory", return_value=root),
                patch("app.psutil.cpu_percent", return_value=12.5),
            ):
                status = json.loads(system_status(root))
            self.assertEqual(status["container_cpu_limit_cores"], 2)
            self.assertEqual(status["container_ram_limit_mb"], 6144)
            self.assertEqual(status["container_ram_used_mb"], 32)
            self.assertEqual(status["cpu_percent"], 12.5)


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.workspace = Workspace(Path(directory) / "workspace")
        self.memory = Memory(db)

    async def make_bot(self, gemini_handler, nextcloud_handler=None, *, request_guard=False):
        limits = GeminiLimits()
        hooks = {"request": [limits.before_request], "response": [limits.observe_response]} if request_guard else None
        gemini_http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.MockTransport(gemini_handler), event_hooks=hooks,
        ))
        ai = self.enterContext(genai.Client(
            api_key="fake-test-key", vertexai=False,
            http_options=GEMINI_HTTP_OPTIONS.model_copy(update={"httpx_async_client": gemini_http}),
        ))
        async_ai = await self.enterAsyncContext(ai.aio)
        nextcloud = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(nextcloud_handler),
        ))
        url = "https://invalid.example/nextcloud" if nextcloud_handler else ""
        return ready_bot(SplatcloudBot(10, "gemini-flash-latest", async_ai, self.memory, self.workspace,
                            nextcloud, url, gemini_limits=limits))

    async def test_unconfigured_nextcloud_quota_reports_configuration_privately(self):
        bot = await self.make_bot(None)
        for command in ('!quota', '!nc quota'):
            request = department_message(command)
            await bot.on_message(request)
            request.reply.assert_not_awaited()
            request.private_reply.assert_awaited_once()
            self.assertIn('NEXTCLOUD_URL', request.private_reply.await_args.args[0])

    async def test_command_cleanup_failure_does_not_prevent_private_reply(self):
        bot = await self.make_bot(None)
        request = department_message('!whoami')
        request.delete.side_effect = OSError('synthetic Discord transport failure')
        await bot.on_message(request)
        request.private_reply.assert_awaited_once()
        self.assertIn('Owner', request.private_reply.await_args.args[0])

    async def test_memory_write_failure_does_not_send_second_ai_response(self):
        bot = await self.make_bot(lambda _: gemini_response({"text": "Synthetic answer"}))
        request = department_message('!ai Test memory')
        with patch.object(self.memory, 'remember', side_effect=sqlite3.OperationalError('database or disk is full')):
            with self.assertLogs('splatcloud.audit', 'INFO') as logs:
                await bot.on_message(request)
        self.assertTrue(any('ai_memory_unavailable' in line for line in logs.output))
        request.channel.send.assert_awaited_once()
        self.assertEqual(request.channel.send.await_args.args[0], 'Synthetic answer')
        request.reply.assert_not_awaited()

    async def test_local_commands_and_owner_guard_use_no_gemini_requests(self):
        def gemini_handler(request):
            self.fail("Unexpected Gemini request")

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * 2_000
                raise AssertionError("Unexpected read beyond the preview")

        def nextcloud_handler(request):
            self.assertEqual(request.url.path, "/nextcloud/status.php")
            return httpx.Response(200, stream=Body())

        bot = await self.make_bot(gemini_handler, nextcloud_handler)
        self.memory.remember(20, "saved prompt", "saved answer", public=True)
        other = department_message("!reset", owner_id=11)
        await bot.on_message(other)
        other.private_reply.assert_not_awaited()
        self.assertTrue(self.memory.history(20, False, public=True))

        ignored = department_message("!ai   ")
        await bot.on_message(ignored)
        self.assertIn("Use", ignored.reply.await_args.args[0])
        health = department_message("!health")
        await bot.on_message(health)
        self.assertIn('"http_status": 200', health.private_reply.await_args.args[0])
        status = department_message("!status")
        with patch.object(bot, "system_status", return_value='{"cpu_percent": 0}'):
            await bot.on_message(status)
        self.assertEqual(status.private_reply.await_args.args[0], '{"cpu_percent": 0}')
        reset = department_message("!reset")
        await bot.on_message(reset)
        self.assertIn("view", reset.private_reply.await_args.kwargs)
        self.assertTrue(self.memory.history(20, False, public=True))

    async def test_real_sdk_runs_workspace_tools_and_chunks_discord_output(self):
        requests = []
        answer = "☁️" + "🙂" * 1_200

        def gemini_handler(request):
            self.assertIn("/v1beta/", request.url.path)
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return gemini_response({"functionCall": {
                    "name": "create_file", "args": {"filename": "note", "content": "saved"},
                }})
            return gemini_response({"text": answer})

        bot = await self.make_bot(gemini_handler)
        request = department_message("!ai Please create the note")
        await bot.on_message(request)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["contents"][0]["role"], "user")
        function_result = requests[1]["contents"][-1]["parts"][0]["functionResponse"]
        self.assertEqual(function_result["response"], {"result": "Created note"})
        self.assertEqual(self.workspace.read_file("note"), "saved")
        sent = [call.args[0] for call in request.channel.send.await_args_list]
        self.assertEqual("".join(sent), answer)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) // 2 <= 1_900 for chunk in sent))

    async def test_workspace_quota_refusal_is_private_and_other_workspaces_are_independent(self):
        requests = []

        def gemini_handler(request):
            requests.append(request.content)
            return gemini_response({"functionCall": {
                "name": "create_file", "args": {"filename": "note", "content": "saved"},
            }})

        bot = await self.make_bot(gemini_handler, request_guard=True)
        bot.access.change(10, "add", 11)
        bot.access.change(10, "add", 12)
        workspace = bot.user_workspace(bot.access.lease(11))
        with (workspace.root / "legacy").open("wb") as file:
            file.truncate(WORKSPACE_BYTE_LIMIT)
        for dm_open in (True, False):
            with self.subTest(dm_open=dm_open):
                request = department_message("!ai Please create a note", owner_id=11)
                if not dm_open:
                    request.private_reply.side_effect = discord.Forbidden(
                        SimpleNamespace(status=403, reason="Forbidden"), "DM unavailable",
                    )
                before = len(requests)
                await bot.on_message(request)
                self.assertEqual(len(requests) - before, 1)
                request.private_reply.assert_awaited_once()
                self.assertEqual(request.private_reply.await_args.args[0], WORKSPACE_QUOTA_MESSAGE)
                request.channel.send.assert_not_awaited()
                request.reply.assert_not_awaited()
                self.assertFalse((workspace.root / "note").exists())
        self.assertEqual(bot.user_workspace(bot.access.lease(12)).create_file("note", "other"), "Created note")
        self.assertEqual(bot.user_workspace(bot.access.lease(10)).create_file("note", "owner"), "Created note")
        self.assertEqual(workspace.list_files(), "legacy")

    async def test_monitor_logs_http_metadata_without_the_response_body(self):
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"private response marker"

        bot = await self.make_bot(
            None, lambda request: httpx.Response(200, stream=Body()),
        )
        with (
            patch("app.asyncio.sleep", new_callable=AsyncMock),
            patch.object(bot, "wait_until_ready", new_callable=AsyncMock),
            patch.object(bot, "is_closed", side_effect=[False, True]),
            self.assertLogs("splatcloud", level="INFO") as logs,
        ):
            await bot.monitor()
        self.assertIn("Nextcloud health HTTP 200", logs.output[0])
        self.assertNotIn("private response marker", logs.output[0])

    async def test_real_sdk_limits_tool_rounds_and_skips_quota_retries(self):
        requests = 0
        rate_limited = False

        def gemini_handler(request):
            nonlocal requests
            requests += 1
            if rate_limited:
                return httpx2.Response(
                    429, headers={"Retry-After": "120"}, json={"error": {"status": "RESOURCE_EXHAUSTED"}},
                )
            return gemini_response({"functionCall": {"name": "create_file", "args": {"filename": "note", "content": "data"}}})

        bot = await self.make_bot(gemini_handler)
        limited = department_message("!ai List files")
        await bot.on_message(limited)
        self.assertEqual(requests, 5)
        self.assertIn("tool-call limit", limited.reply.await_args.args[0])
        rate_limited = True
        first = department_message("!ai Try again")
        await bot.on_message(first)
        self.assertIn("120 seconds", first.reply.await_args.args[0])
        await bot.on_message(department_message("!ai One more attempt"))
        self.assertEqual(requests, 6)
