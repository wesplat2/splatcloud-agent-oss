import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord
from datetime import datetime, timezone
import httpx
import httpx2
from google import genai

from access import Access, AccessChanged, AccessError, DEFAULT, discord_id
from app import GEMINI_HTTP_OPTIONS, Memory, SplatcloudBot, Workspace
from gemini_limits import GeminiLimits
from ideas import Ideas
from nextcloud import DAV, OC
from test_app import DEPARTMENTS, department_message, gemini_response, message, ready_bot
from test_nextcloud import ACCOUNT_PATH, BASE, PASSWORD, USERNAME, interaction, multistatus


class MigrationTests(unittest.TestCase):
    def create_production_schema(self, db):
        db.executescript('''
            CREATE TABLE memory (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, content TEXT, channel_id INTEGER);
            INSERT INTO memory(role, content, channel_id) VALUES
              ('User','legacy',NULL),('Agent','legacy reply',NULL),('User','owner data',20),('Agent','owner reply',20);
            CREATE TABLE nextcloud_health_checks (slot INTEGER PRIMARY KEY, checked_at INTEGER NOT NULL,
                state TEXT NOT NULL, latency_ms INTEGER);
            INSERT INTO nextcloud_health_checks VALUES (100,101,'reachable',17);
            CREATE TABLE nextcloud_incidents (id INTEGER PRIMARY KEY, first_failure INTEGER NOT NULL,
                confirmed_at INTEGER NOT NULL, recovered_at INTEGER, owner_notified_at INTEGER);
            INSERT INTO nextcloud_incidents VALUES (1,7,17,27,19);
            CREATE TABLE briefing_archive (local_date TEXT PRIMARY KEY, report_at INTEGER NOT NULL, embed_json TEXT NOT NULL);
            INSERT INTO briefing_archive VALUES ('2026-11-26',1,'{"title":"archive"}');
            CREATE TABLE briefing_deliveries (local_date TEXT PRIMARY KEY, delivery_status TEXT NOT NULL);
            INSERT INTO briefing_deliveries VALUES ('2026-11-26','confirmed');
        ''')

    def test_production_migration_and_online_backup_preserve_state(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / 'memory.db'
            copy = Path(directory) / 'copy.db'
            with closing(sqlite3.connect(original)) as db, closing(sqlite3.connect(copy)) as restored:
                self.create_production_schema(db)
                tables = ('nextcloud_health_checks', 'nextcloud_incidents', 'briefing_archive', 'briefing_deliveries')
                baseline = {table: list(db.execute(f'SELECT * FROM {table}')) for table in tables}
                store = Memory(db, 10)
                access = Access(db, 10)
                access.change(10, 'add', 2**64 - 1)
                access.change(10, 'allowpath', 2**64 - 1, '/Private')
                access.change(10, 'revoke', 2**64 - 1, 'ai')
                idea_id = Ideas(db).add(2**64 - 1, 'persisted idea', 17)
                store.remember(20, 'user prompt', 'user reply', user=2**64 - 1)
                db.backup(restored)
                recovered = Memory(restored, 10)
                self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                self.assertEqual(baseline, {table: list(restored.execute(f'SELECT * FROM {table}')) for table in tables})
                self.assertEqual([x.parts[0].text for x in recovered.history(20, True)],
                                 ['legacy', 'legacy reply', 'owner data', 'owner reply'])
                self.assertEqual(recovered.history(21, False, user=2**64 - 1), [])
                self.assertEqual([x.parts[0].text for x in recovered.history(20, True, user=2**64 - 1)],
                                 ['user prompt', 'user reply'])
                lease = Access(restored, 10).lease(2**64 - 1)
                self.assertNotIn('ai', lease.permissions)
                self.assertEqual(lease.roots, (('Private',),))
                self.assertEqual(Ideas(restored).get(idea_id).author, str(2**64 - 1))

    def test_failed_migration_rolls_back_ddl_and_owner_assignment(self):
        with closing(sqlite3.connect(':memory:')) as db:
            self.create_production_schema(db)
            before = list(db.iterdump())
            with patch.object(Ideas, 'migrate', side_effect=sqlite3.OperationalError('synthetic failure')):
                with self.assertRaises(sqlite3.OperationalError):
                    Memory(db, 10)
            self.assertEqual(list(db.iterdump()), before)

    def test_changing_owner_after_migration_fails_and_keeps_original_owner_data(self):
        with closing(sqlite3.connect(':memory:')) as db:
            self.create_production_schema(db)
            original = Memory(db, 10)
            saved = list(db.iterdump())
            with self.assertRaisesRegex(ValueError, 'OWNER_ID does not match'):
                Memory(db, 11)
            self.assertEqual(list(db.iterdump()), saved)
            self.assertEqual(original.history(20, False)[0].parts[0].text, 'owner data')

    def test_permissions_owner_protection_and_reauthorization(self):
        with closing(sqlite3.connect(':memory:')) as db:
            Memory(db, 10)
            access = Access(db, 10)
            access.change(10, 'add', 11)
            lease = access.lease(11)
            self.assertEqual(lease.permissions, DEFAULT)
            self.assertIsNone(lease.default_path)
            with self.assertRaises(AccessError):
                lease.path('nc_browse', '/')
            with self.assertRaises(AccessError):
                access.change(10, 'grant', 11, 'manage_users')
            for action in ('add', 'remove', 'revoke', 'allowpath'):
                with self.assertRaises(AccessError):
                    access.change(10, action, 10, 'status')
            access.change(10, 'allowpath', 11, '/Private')
            access.change(10, 'uploadpath', 11, '/Private/Sub')
            self.assertEqual(access.lease(11).default_path, '/Private/Sub')
            access.change(10, 'denypath', 11, '/Private')
            self.assertIsNone(access.lease(11).default_path)
            access.change(10, 'remove', 11)
            self.assertIsNone(access.lease(11))
            access.change(10, 'add', 11)
            with self.assertRaises(AccessChanged):
                lease.current()
            self.assertEqual(discord_id('<@!11>'), 11)
            for value in ('name', '@name', '<@&11>', '<@0>', str(2**64)):
                with self.assertRaises(AccessError):
                    discord_id(value)


class MultiUserTests(unittest.IsolatedAsyncioTestCase):
    async def bot(self, dav=None, gemini=None, limits=None):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.dbfile = Path(directory) / 'memory.db'
        db = self.enterContext(closing(sqlite3.connect(self.dbfile)))
        self.workspace = Workspace(Path(directory) / 'workspace')

        def no_call(request):
            self.fail('This operation must make zero external requests')

        dav_http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(dav or no_call)))
        limits = limits or GeminiLimits()
        gemini_http = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.MockTransport(gemini or no_call),
            event_hooks={'request': [limits.before_request], 'response': [limits.observe_response]},
        ))
        ai = self.enterContext(genai.Client(api_key='synthetic-key', vertexai=False,
            http_options=GEMINI_HTTP_OPTIONS.model_copy(update={'httpx_async_client': gemini_http})))
        async_ai = await self.enterAsyncContext(ai.aio)
        return ready_bot(SplatcloudBot(10, 'gemini-flash-latest', async_ai, Memory(db), self.workspace, dav_http, BASE,
                            nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD, gemini_limits=limits))

    async def send(self, bot, text, user=10, guild=True, channel=None):
        command = (department_message(text, owner_id=user, channel_id=channel) if guild
                   else message(text, owner_id=user, channel_id=channel or 20))
        await bot.on_message(command)
        return command

    async def test_admin_routing_default_permissions_immediate_change_and_help(self):
        bot = await self.bot()
        (await self.send(bot, '!whoami', 11)).reply.assert_not_awaited()
        denied = await self.send(bot, '!user add 11', channel=DEPARTMENTS['headquarters'])
        self.assertIn(f"<#{DEPARTMENTS['administration']}>", denied.private_reply.await_args.args[0])
        denied.reply.assert_not_awaited()
        self.assertIsNone(bot.access.lease(11))
        await self.send(bot, '!user add <@11>')
        info = await self.send(bot, '!whoami', 11)
        self.assertIn('Role: User', info.private_reply.await_args.args[0])
        help_reply = str((await self.send(bot, '!help', 11)).private_reply.await_args.kwargs['embed'].to_dict())
        self.assertIn('!ai', help_reply)
        for unauthorized in ('!user add', '!nc quota', '!nc ls', '`!upload`', '!ideas all'):
            self.assertNotIn(unauthorized, help_reply)
        self.assertIn('permission', (await self.send(bot, '!user add 12', 11)).private_reply.await_args.args[0])
        await self.send(bot, '!user grant 11 nc_quota')
        self.assertNotIn('!quota', (await self.send(bot, '!help', 11)).private_reply.await_args.kwargs['embed'].description)
        self.assertIn('permission', (await self.send(bot, '!quota', 11)).private_reply.await_args.args[0])
        await self.send(bot, '!user revoke 11 status')
        self.assertIn('permission', (await self.send(bot, '!status', 11)).private_reply.await_args.args[0])
        self.assertIn('protected', (await self.send(bot, '!user remove 10')).private_reply.await_args.args[0])
        await self.send(bot, '!user remove 11')
        (await self.send(bot, '!whoami', 11)).reply.assert_not_awaited()

    async def test_memory_workspace_and_tool_schema_are_user_scoped(self):
        requests = []

        def gemini(request):
            requests.append(json.loads(request.content))
            return gemini_response({'text': 'answer'})

        bot = await self.bot(gemini=gemini)
        for user in (11, 12):
            bot.access.change(10, 'add', user)
        bot.memory.remember(20, 'private owner', 'reply')
        bot.memory.remember(20, 'private eleven', 'reply', user=11)
        bot.memory.remember(21, 'another channel', 'reply', user=12)
        w11 = bot.user_workspace(bot.access.lease(11))
        w12 = bot.user_workspace(bot.access.lease(12))
        self.workspace.create_file('owner.txt', 'owner data')
        w11.create_file('file.txt', 'person eleven')
        w12.create_file('file.txt', 'person twelve')
        self.assertEqual(self.workspace.list_files(), 'owner.txt')
        with self.assertRaises(ValueError):
            self.workspace.read_file(str(w11.root.relative_to(self.workspace.root) / 'file.txt'))
        with self.assertRaises(ValueError):
            w12.read_file('../11/file.txt')
        (self.workspace.root / 'other-user-link').symlink_to(w11.root / 'file.txt')
        with self.assertRaises(ValueError):
            self.workspace.read_file('other-user-link')
        with self.assertRaises(ValueError):
            w11.read_file(str(w12.root / 'file.txt'))
        bot.access.change(10, 'revoke', 11, 'status')
        await self.send(bot, '!ai question from eleven', 11)
        sent = json.dumps(requests[0])
        self.assertNotIn('private eleven', sent)
        self.assertNotIn('private owner', sent)
        self.assertNotIn('another channel', sent)
        self.assertNotIn('"name": "system_status"', sent)
        self.assertNotIn('"name": "nextcloud_quota"', sent)
        self.assertIn('permission', (await self.send(bot, '!reset', 11)).private_reply.await_args.args[0])
        self.assertTrue(bot.memory.history(20, False, user=11))
        self.assertTrue(bot.memory.history(20, False))
        self.assertTrue(bot.memory.history(21, False, user=12))

    async def test_nextcloud_paths_filter_raw_and_returned_alternate_paths(self):
        calls = []

        def dav(request):
            calls.append((request.method, request.url.path))
            if request.method == 'SEARCH':
                self.assertIn(b'/files/example-cloud-user/Allowed', request.content)
                return multistatus(*((ACCOUNT_PATH + suffix, False, {}) for suffix in (
                    '/Allowed/Sub/report.txt', '/AllowedOther/report.txt', '/Allowed/%2e%2e/report.txt',
                    '/Allowed/%252e%252e/report.txt', '/Allowed/.splatcloud-backups/report.txt',
                )), ('https://elsewhere.example' + ACCOUNT_PATH + '/Allowed/foreign-report.txt', False, {}))
            return multistatus((ACCOUNT_PATH + '/Allowed', True, {}))

        bot = await self.bot(dav=dav)
        await self.send(bot, '!user add 11')
        for path in ('/', '/Allowed', '/AllowedOther'):
            await self.send(bot, f'!nc ls "{path}"', 11)
        self.assertFalse(calls)
        await self.send(bot, '!user allowpath 11 "/Allowed"')
        for path in ('/', '/AllowedOther', '/Allowed/../elsewhere', '/Allowed/%2e%2e/elsewhere',
                     '/Allowed/%252e%252e/elsewhere', '/Allowed/．/elsewhere', '/Allowed/.splatcloud-backups'):
            await self.send(bot, f'!nc stat "{path}"', 11)
        self.assertEqual(len(calls), 1)
        result = await self.send(bot, '!nc find "report" "/Allowed"', 11)
        response = result.private_reply.await_args.args[0]
        self.assertIn('/Allowed/Sub/report.txt', response)
        for outside in ('AllowedOther', 'foreign-report', 'restic', '%252e'):
            self.assertNotIn(outside, response)
        lease = bot.access.lease(11)
        tool = {f.__name__: f for f in bot.nextcloud_tools(lease, bot.nextcloud, lease.current)}['nextcloud_metadata']
        self.assertIn('outside', await tool('/AllowedOther/report.txt'))
        self.assertEqual(len(calls), 2)
        await self.send(bot, '!user denypath 11 "/Allowed"')
        with self.assertRaises(AccessChanged):
            await tool('/Allowed/report.txt')

    async def test_revocation_suppresses_in_flight_metadata(self):
        sent, resume = asyncio.Event(), asyncio.Event()

        async def dav(request):
            sent.set()
            await resume.wait()
            return multistatus((ACCOUNT_PATH + '/Allowed/private-data', False, {OC + 'fileid': 19}))

        bot = await self.bot(dav=dav)
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'allowpath', 11, '/Allowed')
        command = asyncio.create_task(self.send(bot, '!nc stat /Allowed/private-data', 11))
        await asyncio.wait_for(sent.wait(), 2)
        await self.send(bot, '!user remove 11')
        resume.set()
        (await command).private_reply.assert_not_awaited()

    async def test_only_owner_can_confirm_a_share_and_revocation_invalidates_button(self):
        calls = []

        def dav(request):
            calls.append(request.method)
            self.assertEqual(request.method, 'PROPFIND')
            return multistatus((ACCOUNT_PATH + '/Allowed/file', False, {OC + 'fileid': 4, DAV + 'getetag': 'etag'}))

        bot = await self.bot(dav=dav)
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'allowpath', 11, '/Allowed')
        request = await self.send(bot, '!nc share /Allowed/file', 11)
        self.assertNotIn('view', request.private_reply.await_args.kwargs)
        key = next(iter(bot.commands.shares))
        pending = await self.send(bot, f'!shares {key}')
        view = pending.private_reply.await_args.kwargs['view']
        non_owner = interaction(owner_id=11)
        await view.confirm.callback(non_owner)
        non_owner.response.send_message.assert_awaited_once()
        await self.send(bot, '!user revoke 11 nc_share')
        owner = interaction()
        await view.confirm.callback(owner)
        self.assertIn('access changed', owner.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(calls, ['PROPFIND', 'PROPFIND'])

    async def test_suggestions_persist_and_owner_delete_confirms_once(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'add', 12)
        await self.send(bot, '!idea Add a dashboard', 11)
        await self.send(bot, '!idea Private second entry', 12)
        self.assertIn('Add a dashboard', (await self.send(bot, '!idea view 1', 11)).private_reply.await_args.kwargs['embed'].description)
        for text in ('!idea view 1', '!idea approve 1', '!ideas all'):
            denied = await self.send(bot, text, 12)
            self.assertNotIn('dashboard', denied.private_reply.await_args.args[0])
        await self.send(bot, '!idea approve 1')
        with closing(sqlite3.connect(self.dbfile)) as db:
            self.assertEqual(Ideas(db).get(1).status, 'Accepted')
        deletion = await self.send(bot, '!idea delete 1')
        first = deletion.private_reply.await_args.kwargs['view']
        await self.send(bot, '!idea complete 1')
        outdated = interaction()
        await first.confirm.callback(outdated)
        self.assertIn('changed', outdated.response.edit_message.await_args.kwargs['content'])
        fresh = (await self.send(bot, '!idea delete 1')).private_reply.await_args.kwargs['view']
        forbidden = interaction(11)
        await fresh.confirm.callback(forbidden)
        forbidden.response.send_message.assert_awaited_once()
        for click in (interaction(), interaction()):
            await fresh.confirm.callback(click)
        self.assertIsNone(bot.commands.ideas.get(1))
        self.assertEqual(bot.commands.ideas.get(2).author, '12')

    async def test_real_sdk_per_user_and_global_limits_count_requests(self):
        now = [1]
        limits = GeminiLimits(1, 2, lambda: now[0])
        calls = []

        def gemini(request):
            calls.append(request)
            return gemini_response({'text': 'ok'})

        bot = await self.bot(gemini=gemini, limits=limits)
        for user in (11, 12, 13):
            bot.access.change(10, 'add', user)
        await self.send(bot, '!ai first', 11)
        user_limited = await self.send(bot, '!ai second', 11)
        self.assertIn('rate limited', user_limited.reply.await_args.args[0])
        await self.send(bot, '!ai third', 12)
        global_limited = await self.send(bot, '!ai fourth', 13)
        self.assertIn('rate limited', global_limited.reply.await_args.args[0])
        self.assertEqual(len(calls), 2)
        now[0] = 61
        await self.send(bot, '!ai after window', 11)
        self.assertEqual(len(calls), 3)


    async def test_regular_guild_command_replies_privately(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        cmd = department_message('!idea Suggest a dashboard', owner_id=11)
        cmd.author.dm_channel = SimpleNamespace(send=AsyncMock())
        await bot.on_message(cmd)
        cmd.delete.assert_awaited_once()
        cmd.reply.assert_not_awaited()
        cmd.author.dm_channel.send.assert_awaited_once()
        self.assertEqual(cmd.author.dm_channel.send.await_args.args[0], 'Suggestion #1 saved for review.')
        self.assertEqual(bot.commands.ideas.get(1).author, '11')

    async def test_individual_gemini_rate_override_and_clear(self):
        calls = []

        def gemini(request):
            calls.append(request)
            return gemini_response({'text': 'ok'})

        bot = await self.bot(gemini=gemini, limits=GeminiLimits(3, 4))
        bot.access.change(10, 'add', 11)
        await self.send(bot, '!user geminirpm <@11> 1')
        self.assertEqual(bot.access.lease(11).gemini_rpm, 1)
        await self.send(bot, '!ai once', 11)
        blocked = await self.send(bot, '!ai twice', 11)
        self.assertIn('rate limited', blocked.reply.await_args.args[0])
        await self.send(bot, '!user geminirpm <@11> --clear')
        self.assertIsNone(bot.access.lease(11).gemini_rpm)
        await self.send(bot, '!ai after clear', 11)
        self.assertEqual(len(calls), 2)

    async def test_revocation_prevents_gemini_tool_followup(self):
        started, resume = asyncio.Event(), asyncio.Event()
        gemini_calls = []

        async def dav(request):
            started.set()
            await resume.wait()
            return multistatus((ACCOUNT_PATH + '/Allowed/file', False, {OC + 'fileid': 4040}))

        def gemini(request):
            gemini_calls.append(request)
            return gemini_response({'functionCall': {'name': 'nextcloud_metadata', 'args': {'path': '/Allowed/file'}}})

        bot = await self.bot(dav=dav, gemini=gemini)
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'allowpath', 11, '/Allowed')
        command = message('!ai Check the file', owner_id=11)
        turn = asyncio.create_task(bot.ask(command, 'Check the file', bot.access.lease(11)))
        await asyncio.wait_for(started.wait(), 2)
        await self.send(bot, '!user remove 11')
        resume.set()
        with self.assertRaises(AccessChanged):
            await turn
        command.channel.send.assert_not_awaited()
        self.assertEqual(len(gemini_calls), 1)
        self.assertFalse(bot.memory.history(20, False, user=11))


    async def test_regular_briefing_archive_grant_preserves_global_record(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        bot.clock = lambda: now
        bot.briefing_store.save(now.date(), now, discord.Embed(title='Owner briefing'),
                                shared=discord.Embed(title='Global briefing'))
        result = await self.send(bot, '!briefing last', 11)
        self.assertEqual(result.private_reply.await_args.kwargs['embed'].title, 'Global briefing')
        self.assertNotIn('Delivery', result.private_reply.await_args.args[0])
        dated = await self.send(bot, '!briefing 2026-11-26', 11)
        self.assertEqual(dated.private_reply.await_args.kwargs['embed'].title, 'Global briefing')
        owner = await self.send(bot, '!briefing last')
        self.assertEqual(owner.private_reply.await_args.kwargs['embed'].title, 'Owner briefing')
        self.assertIn('Delivery', owner.private_reply.await_args.args[0])
        await self.send(bot, '!user revoke 11 briefing_archive')
        blocked = await self.send(bot, '!briefing last', 11)
        self.assertNotIn('embed', blocked.private_reply.await_args.kwargs)
        self.assertIsNotNone(bot.briefing_store.get(now))

    async def test_approved_public_link_returns_to_requester_dm(self):
        from urllib.parse import parse_qs

        stage = {}

        def dav(request):
            if request.method == 'PROPFIND':
                return multistatus((ACCOUNT_PATH + '/Allowed/file', False,
                                    {OC + 'fileid': 7, DAV + 'getetag': 'version'}))
            if request.method == 'POST':
                stage['label'] = parse_qs(request.content.decode())['label'][0]
            else:
                self.assertEqual(request.method, 'PUT')
            return httpx.Response(200, json={'ocs': {'meta': {'statuscode': 100}, 'data': {
                'token': 'examplePublicToken', 'share_type': 3, 'permissions': 1, 'file_source': 7,
                'id': 17, 'label': stage['label'], 'password': 'redacted' if request.method == 'POST' else None,
            }}})

        bot = await self.bot(dav=dav)
        bot.access.change(10, 'add', 11)
        bot.access.change(10, 'allowpath', 11, '/Allowed')
        request = await self.send(bot, '!nc share /Allowed/file', 11)
        request.channel.send.assert_not_awaited()
        key = next(iter(bot.commands.shares))
        review = await self.send(bot, f'!shares {key}')
        click = interaction()
        await review.private_reply.await_args.kwargs['view'].confirm.callback(click)
        self.assertIn('examplePublicToken', click.edit_original_response.await_args.kwargs['content'])
        self.assertIn('examplePublicToken', request.private_reply.await_args.args[0])


    async def test_owner_diagnostics_and_user_management_never_reply_in_server_channels(self):
        bot = await self.bot()
        bot.check_nextcloud = AsyncMock(return_value='private administrator diagnostics')
        for name in ('announcements', 'briefing', 'headquarters', 'administration'):
            diagnostic = department_message('!health', channel_id=DEPARTMENTS[name])
            diagnostic.channel.name = 'misleading-name'
            await bot.on_message(diagnostic)
            diagnostic.delete.assert_awaited_once_with()
            diagnostic.reply.assert_not_awaited()
            diagnostic.channel.send.assert_not_awaited()
            reply = diagnostic.private_reply.await_args.args[0]
            if name == 'administration':
                self.assertEqual(reply, 'private administrator diagnostics')
            else:
                self.assertIn(f"<#{DEPARTMENTS['administration']}>", reply)
        bot.check_nextcloud.assert_awaited_once()

    async def test_owner_guild_commands_delete_before_processing_and_keep_private_payloads(self):
        bot = await self.bot()
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        bot.clock = lambda: now
        preview = discord.Embed(title='Private preview')
        archived = discord.Embed(title='Private archive')
        bot.briefing = SimpleNamespace(build_lock=asyncio.Lock(), build=AsyncMock(return_value=preview))
        bot.briefing_store.save(now.date(), now, archived)
        bot.nextcloud.browse = AsyncMock(return_value={'next_page': 3, 'files': ['private file']})
        status = department_message('!status')

        async def system_status():
            status.delete.assert_awaited_once_with()
            return 'private resource measurements'

        bot.system_status = system_status
        for request, expected in (
            (status, 'private resource measurements'),
            (department_message('!reset'), 'Confirm within two minutes'),
            (department_message('!nc'), '!nc ls'),
            (department_message('!nc ls /Reports 2'), '"next_page": 3'),
            (department_message('!nc ls "unclosed'), 'Check the quotes'),
            (department_message('!briefing last'), archived),
            (department_message('!briefing'), preview),
            (department_message('!briefing 2026-11-26'), archived),
            (department_message('!briefing 2026-02-29'), 'Use `!briefing last`'),
        ):
            with self.subTest(command=request.content):
                await bot.on_message(request)
                request.delete.assert_awaited_once_with()
                request.reply.assert_not_awaited()
                request.channel.send.assert_not_awaited()
                sent = request.author.dm_channel.send
                sent.assert_awaited_once()
                if isinstance(expected, discord.Embed):
                    self.assertEqual(sent.await_args.kwargs['embed'].to_dict(), expected.to_dict())
                    self.assertTrue(sent.await_args.kwargs['silent'])
                else:
                    self.assertIn(expected, sent.await_args.args[0])
        bot.nextcloud.browse.assert_awaited_once_with('/Reports', page=2)

    async def test_unrelated_messages_are_untouched_and_unauthorized_commands_have_no_reply(self):
        bot = await self.bot()
        for request in (message('!health', owner_id=11, guild=True), message('!unknown', guild=True),
                        message('ordinary message', guild=True)):
            await bot.on_message(request)
            self.assertEqual(request.delete.await_count, int(request.content == '!health'))
            request.reply.assert_not_awaited()
            request.channel.send.assert_not_awaited()
            request.author.dm_channel.send.assert_not_awaited()

    async def test_owner_dm_reset_is_rejected_without_deleting_original(self):
        bot = await self.bot()
        request = await self.send(bot, '!reset', guild=False)
        request.delete.assert_not_awaited()
        self.assertIn(f"<#{DEPARTMENTS['administration']}>", request.reply.await_args.args[0])
        request.author.dm_channel.send.assert_not_awaited()

    async def test_owner_ai_keeps_original_channel_history_and_reply_route(self):
        requests = []

        def gemini(request):
            requests.append(json.loads(request.content))
            return gemini_response({'text': 'AI reply'})

        bot = await self.bot(gemini=gemini)
        bot.memory.remember(20, 'original channel history', 'reply', public=True)
        bot.memory.remember(20, 'separate DM history', 'reply')
        request = await self.send(bot, '!ai follow-up')
        self.assertEqual(len(requests), 1)
        self.assertIn('original channel history', str(requests[0]['contents']))
        self.assertNotIn('separate DM history', str(requests[0]['contents']))
        request.delete.assert_not_awaited()
        request.private_reply.assert_not_awaited()
        self.assertEqual(request.channel.send.await_args.args[0], 'AI reply')
        self.assertEqual(bot.memory.history(20, False, public=True)[-1].parts[0].text, 'AI reply')

    async def test_delete_failure_still_delivers_privately(self):
        bot = await self.bot()
        bot.check_nextcloud = AsyncMock(return_value='private diagnostics')
        request = department_message('!health')
        request.delete.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason='Forbidden'), 'missing permissions',
        )
        await bot.on_message(request)
        request.delete.assert_awaited_once()
        self.assertEqual(request.private_reply.await_args.args[0], 'private diagnostics')
        request.channel.send.assert_not_awaited()
        request.reply.assert_not_awaited()

    async def test_revocation_while_opening_dm_suppresses_private_result(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        bot.check_nextcloud = AsyncMock(return_value='private diagnostics')
        starting, ready = asyncio.Event(), asyncio.Event()
        cmd = department_message('!whoami', owner_id=11)
        dm = cmd.author.dm_channel
        cmd.author.dm_channel = None

        async def create_dm():
            starting.set()
            await ready.wait()
            return dm

        cmd.author.create_dm = create_dm
        pending = asyncio.create_task(bot.on_message(cmd))
        await asyncio.wait_for(starting.wait(), 2)
        bot.access.change(10, 'remove', 11)
        ready.set()
        await pending
        dm.send.assert_not_awaited()
        cmd.reply.assert_not_awaited()
        cmd.channel.send.assert_not_awaited()

    async def test_restore_mismatch_and_hardlinks_cannot_expose_private_workspace(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        current = bot.user_workspace(bot.access.lease(11))
        current.create_file('private.txt', 'private current workspace data')
        orphan = self.workspace.root / ('.splatcloud-users-' + 'e' * 32) / '11'
        orphan.mkdir(parents=True)
        (orphan / 'private.txt').write_text('private workspace from a different checkpoint')
        self.workspace.create_file('legacy-owner.txt', 'preserved owner file')
        (self.workspace.root / 'orphan-alias').symlink_to(orphan / 'private.txt')
        os.link(current.root / 'private.txt', self.workspace.root / 'hardlink-alias')
        for path in ('orphan-alias', 'hardlink-alias', str((orphan / 'private.txt').relative_to(self.workspace.root))):
            with self.assertRaises(ValueError):
                self.workspace.read_file(path)
        self.assertEqual(self.workspace.list_files(), 'legacy-owner.txt')
        self.assertEqual(self.workspace.read_file('legacy-owner.txt'), 'preserved owner file')
        (self.workspace.root / 'untrusted-root').symlink_to(orphan, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symbolic link'):
            Workspace(self.workspace.root / 'untrusted-root')


    async def test_closed_dm_withholds_owner_diagnostics_without_a_public_fallback(self):
        bot = await self.bot()
        bot.check_nextcloud = AsyncMock(return_value='private diagnostics')
        cmd = department_message('!health')
        cmd.author.dm_channel.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason='Forbidden'), 'cannot send messages',
        )
        await bot.on_message(cmd)
        cmd.delete.assert_awaited_once_with()
        cmd.author.dm_channel.send.assert_awaited_once()
        cmd.channel.send.assert_not_awaited()
        cmd.reply.assert_not_awaited()

    async def test_failed_dm_creation_withholds_owner_command_error(self):
        bot = await self.bot()
        request = department_message('!user add 13 extra')
        request.author.dm_channel = None
        request.author.create_dm = AsyncMock(side_effect=discord.HTTPException(
            SimpleNamespace(status=503, reason='Service unavailable'), 'Discord unavailable',
        ))
        await bot.on_message(request)
        request.delete.assert_awaited_once_with()
        request.author.create_dm.assert_awaited_once_with()
        request.reply.assert_not_awaited()
        request.channel.send.assert_not_awaited()
        self.assertIsNone(bot.access.lease(13))


    async def test_regular_manual_briefing_requests_the_shared_view(self):
        bot = await self.bot()
        bot.access.change(10, 'add', 11)
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        bot.clock = lambda: now
        build = AsyncMock(return_value=discord.Embed(title='Shared preview'))
        bot.briefing = SimpleNamespace(build_lock=asyncio.Lock(), build=build)
        command = await self.send(bot, '!briefing', 11)
        build.assert_awaited_once_with(now, shared=True)
        self.assertEqual(command.private_reply.await_args.kwargs['embed'].title, 'Shared preview')
