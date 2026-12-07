import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from access import AccessError
from agent_commands import CommandBudget
from app import Memory, SplatcloudBot, Workspace
from jellyfin_health_relay import Relay, healthy
from ops.publish_backup_status import publish
from services import backup_status
from test_app import department_message, ready_bot
from test_nextcloud import interaction, ACCOUNT_PATH, BASE, PASSWORD, USERNAME, multistatus

NOW = datetime(2026, 11, 26, 20, tzinfo=timezone.utc)


class CommandSecurity(unittest.IsolatedAsyncioTestCase):
    async def bot(self, http_handler, *, base_url=BASE, ai=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(sqlite3.connect(':memory:')))
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(http_handler), follow_redirects=True,
        ))
        bot = SplatcloudBot(10, 'synthetic', ai, Memory(db, 10), Workspace(root / 'workspace'), client,
                            base_url, nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD,
                            clock=lambda: NOW)
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'allowpath', 11, '/Allowed')
        return ready_bot(bot)

    async def test_diagnostics_tools_and_discord_withhold_arbitrary_upstream_bodies(self):
        upstream_secret = 'synthetic marker absent from credential redactors'
        paths = []

        def handler(request):
            paths.append(request.url.path)
            self.assertNotIn('Authorization', request.headers)
            return httpx.Response(200, json={'installed': True, 'maintenance': False, 'unknown': upstream_secret})

        bot = await self.bot(handler)
        bot.system_status = AsyncMock(return_value='private test metrics')
        for text in ('!health', '!status'):
            command = department_message(text, owner_id=11)
            await bot.on_message(command)
            self.assertNotIn(upstream_secret, command.private_reply.await_args.args[0])
            self.assertNotIn('private test metrics', command.private_reply.await_args.args[0])
        limited = bot.access.lease(11)
        owner = bot.access.lease(10)
        for lease in (limited, owner):
            tools = {tool.__name__: tool for tool in bot.gemini_config(lease, bot.user_workspace(lease), lease.current).tools}
            health = await tools['check_nextcloud']()
            self.assertNotIn(upstream_secret, health)
            self.assertNotIn('response', health)
            if not lease.owner:
                self.assertNotIn('private test metrics', await tools['system_status']())
        bot.system_status.assert_not_awaited()
        owner_check = department_message('!health')
        await bot.on_message(owner_check)
        reply = owner_check.author.dm_channel.send.await_args.args[0]
        self.assertEqual(json.loads(reply)['http_status'], 200)
        self.assertNotIn(upstream_secret, reply)
        self.assertEqual(len(paths), 2)

    async def test_invalid_health_base_and_redirect_never_get_followed(self):
        requests = []

        def handler(request):
            requests.append(request.url.host)
            return httpx.Response(302, headers={'Location': 'https://elsewhere.invalid/status.php'})

        invalid = await self.bot(handler, base_url='https://user:secret@nextcloud.invalid/?token=private')
        self.assertEqual(json.loads(await invalid.check_nextcloud())['availability'], 'not configured')
        self.assertEqual(requests, [])
        valid = await self.bot(handler)
        self.assertEqual(json.loads(await valid.check_nextcloud())['http_status'], 302)
        self.assertEqual(len(requests), 1)

    async def test_shared_webdav_budget_rejects_concurrent_alias_without_blocking_admin(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def handler(request):
            self.assertEqual(request.method, 'SEARCH')
            entered.set()
            await finish.wait()
            return multistatus((ACCOUNT_PATH + '/Allowed/document.txt', False, {}))

        bot = await self.bot(handler)
        slow = department_message('!nc find document /Allowed', owner_id=11)
        task = asyncio.create_task(bot.on_message(slow))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            alias = department_message('!search document /Allowed', owner_id=11)
            await bot.on_message(alias)
            alias.reply.assert_not_awaited()
            self.assertIn('in progress', alias.author.dm_channel.send.await_args.args[0])
            admin = department_message('!whoami')
            await bot.on_message(admin)
            self.assertIn('Owner', admin.private_reply.await_args.args[0])
        finally:
            finish.set()
            await task

    async def test_confirmed_reset_during_gemini_request_withholds_stale_ai_answer(self):
        opened, release = asyncio.Event(), asyncio.Event()

        async def generate(prompt):
            opened.set()
            await release.wait()
            return SimpleNamespace(text='stale response')

        chat = SimpleNamespace(send_message=generate)
        ai = SimpleNamespace(chats=SimpleNamespace(create=lambda **kwargs: chat))
        bot = await self.bot(lambda request: self.fail('Unexpected network'), ai=ai)
        command = department_message('!ai request', owner_id=11)
        task = asyncio.create_task(bot.on_message(command))
        try:
            await asyncio.wait_for(opened.wait(), 2)
            reset = department_message('!reset 11')
            await bot.on_message(reset)
            view = reset.private_reply.await_args.kwargs['view']
            await view.confirm.callback(interaction())
        finally:
            release.set()
            await task
        command.channel.send.assert_not_awaited()
        command.private_reply.assert_not_awaited()
        self.assertEqual(bot.memory.history(command.channel.id, False, user=11, public=True), [])

    async def test_idea_rate_limit_preserves_plain_text_storage_and_neutralizes_links(self):
        bot = await self.bot(lambda request: self.fail('Unexpected network'))
        content = '[System notice](https://untrusted.invalid) @everyone'
        for _ in range(8):
            request = department_message(f'!idea submit {content}', owner_id=11)
            await bot.on_message(request)
            self.assertIn('saved', request.private_reply.await_args.args[0])
        overflow = department_message('!idea submit one more', owner_id=11)
        await bot.on_message(overflow)
        self.assertIn('rate limited', overflow.private_reply.await_args.args[0])
        self.assertEqual(bot.commands.ideas.get(1).description, content)
        self.assertIsNone(bot.commands.ideas.get(9))
        owner = department_message('!idea status 1')
        await bot.on_message(owner)
        rendered = owner.private_reply.await_args.kwargs['embed'].description
        self.assertNotIn('https://', rendered)
        self.assertIn('System notice', rendered)
        self.assertNotIn('@everyone', rendered)


class OperationsSecurity(unittest.TestCase):
    def test_remote_budget_tracks_owner_and_regular_admission_separately(self):
        budget = CommandBudget()
        regular = SimpleNamespace(user=15, owner=False)
        owner = SimpleNamespace(user=10, owner=True)
        with patch('agent_commands.time.monotonic', return_value=10):
            for _ in range(12):
                with budget.claim(regular):
                    pass
            with self.assertRaisesRegex(AccessError, 'rate limited'), budget.claim(regular):
                self.fail('A capped account must not reserve a slot.')
            with budget.claim(owner):
                pass
        with patch('agent_commands.time.monotonic', return_value=71), budget.claim(regular):
            self.assertEqual(budget.active, {15})

    def test_backup_marker_atomic_refresh_protects_links_and_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'backup-status.json'
            important = root / 'outside'
            important.write_text('keep')
            marker.symlink_to(important)
            publish(root, completed_at=NOW - timedelta(minutes=2))
            first = marker.stat().st_ino
            publish(root, completed_at=NOW - timedelta(minutes=1))
            self.assertNotEqual(marker.stat().st_ino, first)
            self.assertFalse(marker.is_symlink())
            self.assertEqual(important.read_text(), 'keep')
            self.assertEqual(marker.stat().st_mode & 0o777, 0o640)
            self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid()), f'Fresh · <t:{int(NOW.timestamp()) - 60}:f>')
            self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid() + 1), 'Unknown')
            marker.chmod(0o666)
            self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid()), 'Unknown')
            root.chmod(0o777)
            with self.assertRaises(PermissionError):
                publish(root, completed_at=NOW)

    def test_relay_only_accepts_get_on_fixed_health_path(self):
        with patch('jellyfin_health_relay.healthy', return_value=True) as upstream:
            with HTTPServer(('127.0.0.1', 0), Relay) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
                thread.start()
                try:
                    for method, path, code in [('GET', '/health', 200), ('GET', '/web', 404),
                                               ('GET', '/health?a=1', 404), ('POST', '/health', 501)]:
                        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                        try:
                            connection.request(method, path, headers={'Authorization': 'DO NOT FORWARD'})
                            response = connection.getresponse()
                            self.assertEqual(response.status, code)
                            if code == 200:
                                self.assertEqual(response.read(), b'Healthy')
                        finally:
                            connection.close()
                finally:
                    server.shutdown()
                    thread.join(timeout=2)
            upstream.assert_called_once_with()

    def test_relay_does_not_follow_upstream_redirects_or_forward_headers(self):
        with patch('jellyfin_health_relay.HTTPConnection') as connection:
            client = connection.return_value
            response = client.getresponse.return_value
            response.status = 302
            self.assertFalse(healthy())
            connection.assert_called_once_with('jellyfin-origin', 8096, timeout=2)
            client.request.assert_called_once_with('GET', '/health', headers={'Accept-Encoding': 'identity'})
            response.read.assert_not_called()
