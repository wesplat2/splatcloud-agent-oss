import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import httpx

from app import Memory, SplatcloudBot, Workspace
from services import V3Settings, backup_status
from test_app import message, department_message, ready_bot
from test_nextcloud import ACCOUNT_PATH, AUTH, BASE, PASSWORD, USERNAME, multistatus
from nextcloud import AVAILABLE, DAV, OC, USED
from uploads import Result
from v3_commands import DOWNLOAD_CAP
from v3_store import V3Store

NOW = datetime(2026, 11, 26, 18, tzinfo=timezone.utc)
STAMP = int(NOW.timestamp())
ITEM = ACCOUNT_PATH + '/Allowed/report.pdf'
FILE_PROPERTIES = {OC + 'fileid': 41, DAV + 'getetag': '"rev"', DAV + 'getcontentlength': 4}


class Commands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sandbox = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(sandbox)
        self.db = self.enterContext(closing(sqlite3.connect(self.directory / 'memory.db')))
        self.memory = Memory(self.db, 10)

    async def bot(self, *, handler=None, settings=None, nextcloud=True):
        def unexpected(_):
            self.fail('Unexpected HTTP request')

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler or unexpected)))
        bot = SplatcloudBot(10, 'unused', None, self.memory, Workspace(self.directory / 'workspace'), client,
                            BASE if nextcloud else '', nextcloud_username=USERNAME, nextcloud_app_password=PASSWORD,
                            clock=lambda: NOW, v3_settings=settings)
        ready_bot(bot)
        self.store = self.memory.v3
        for user in (11, 12):
            bot.access.change(10, 'add', user)
            bot.access.change(10, 'allowpath', user, '/Allowed')
        return bot

    async def send(self, bot, command, owner_id=10, *, channel=None):
        request = department_message(command, owner_id=owner_id, channel_id=channel)
        await bot.on_message(request)
        return request

    @staticmethod
    def fields(reply):
        return {field.name: field.value for field in reply.kwargs['embed'].fields}

    def record(self, user=11, outcome='verified'):
        digest = hashlib.sha256(b'%PDF').hexdigest()
        reference = self.store.start_upload(user, 'report.pdf', '/Allowed', 4, STAMP)
        result = Result(path='/Allowed/report.pdf', size=4, reference=reference, sha256=digest,
                        etag='rev', file_id='41', outcome=outcome)
        self.store.update_upload(result)
        return reference

    async def test_upload_history_scopes_pagination_and_checks_moved_files(self):
        paths = []

        def handler(request):
            paths.append(request.url.path)
            return httpx.Response(404)

        bot = await self.bot(handler=handler)
        first = self.record()
        for _ in range(5):
            self.record()
        other = self.record(12, 'uncertain')
        listing = await self.send(bot, '!myuploads', 11)
        fields = self.fields(listing.private_reply.await_args)
        self.assertEqual(fields['Next page'], '`!myuploads 2`')
        self.assertEqual(len(fields), 6)
        older = await self.send(bot, '!recent 2', 11)
        self.assertIn(first, str(self.fields(older.private_reply.await_args)))
        self.assertNotIn(other, str(self.fields(older.private_reply.await_args)))
        denied = await self.send(bot, f'!uploadinfo {other}', 11)
        self.assertIn('not found', denied.private_reply.await_args.args[0])
        owner = await self.send(bot, f'!uploadinfo {other}')
        owner.delete.assert_awaited_once_with()
        owner.reply.assert_not_awaited()
        self.assertEqual(self.fields(owner.author.dm_channel.send.await_args)['Outcome'], 'Uncertain')
        unavailable = await self.send(bot, f'!uploadinfo {first}', 11)
        fields = self.fields(unavailable.private_reply.await_args)
        self.assertEqual(fields['Current availability'], 'Recorded path unavailable')
        self.assertIn(hashlib.sha256(b'%PDF').hexdigest(), fields['SHA-256'])
        self.assertEqual(paths, [ITEM])
        bot.access.change(10, 'denypath', 11, '/Allowed')
        historical = await self.send(bot, f'!uploadinfo {first}', 11)
        self.assertEqual(self.fields(historical.private_reply.await_args)['Current availability'], 'Unknown')
        self.assertEqual(paths, [ITEM])

    async def test_search_scopes_results_to_grants_and_quota_uses_existing_client(self):
        calls = []

        def handler(request):
            calls.append(request.method)
            if request.method == 'SEARCH':
                self.assertIn(b'/files/', request.content)
                self.assertIn(b'/Allowed', request.content)
                return multistatus((ITEM, False, FILE_PROPERTIES),
                                   (ACCOUNT_PATH + '/Private/report.pdf', False, FILE_PROPERTIES))
            return multistatus((ACCOUNT_PATH + '/', True, {AVAILABLE: 66, USED: 34}))

        bot = await self.bot(handler=handler)
        bot.access.change(10, 'allowpath', 11, '/Allowed/Child')
        hits = await self.send(bot, '!search report', 11)
        self.assertIn('/Allowed/report.pdf', hits.private_reply.await_args.args[0])
        self.assertNotIn('/Private', hits.private_reply.await_args.args[0])
        denied = await self.send(bot, '!search report /Private', 11)
        self.assertIn('outside', denied.private_reply.await_args.args[0])
        self.assertIn('permission', (await self.send(bot, '!quota', 11)).private_reply.await_args.args[0])
        quota = await self.send(bot, '!quota')
        quota.delete.assert_awaited_once_with()
        self.assertIn('"total_bytes": 100', quota.author.dm_channel.send.await_args.args[0])
        self.assertEqual(calls, ['SEARCH', 'PROPFIND'])

    async def test_download_dm_checks_etag_size_digest_and_large_file_link(self):
        calls, received = [], []
        states = {'size': 4, 'bytes': b'%PDF', 'etag': '"rev"', 'status': 200,
                  'location': 'https://untrusted.invalid/redirect'}

        def handler(request):
            calls.append(request.method)
            self.assertEqual(request.headers['Authorization'], AUTH)
            self.assertEqual(request.url.path, ITEM)
            if request.method == 'PROPFIND':
                return multistatus((ITEM, False, {**FILE_PROPERTIES, DAV + 'getcontentlength': states['size']}))
            self.assertEqual(request.headers.get('If-Match'), '"rev"')
            return httpx.Response(states['status'], content=states['bytes'], headers={'ETag': states['etag'],
                                  'Location': states['location']})

        async def receive(*_, file, **__):
            received.append((file.filename, file.fp.read()))

        bot = await self.bot(handler=handler)
        ref = self.record()
        self.assertIn('permission', (await self.send(bot, '!download /Allowed/report.pdf', 11)).private_reply.await_args.args[0])
        bot.access.change(10, 'grant', 11, 'nc_download')
        for bad in ('https://untrusted.invalid/path', '/Allowed/../report.pdf', '/Private/report.pdf'):
            rejected = await self.send(bot, f'!download {bad}', 11)
            self.assertIn('path', rejected.private_reply.await_args.args[0])
        self.assertEqual(calls, [])
        request = message(f'!download {ref}', owner_id=11, guild=True)
        request.author.dm_channel.send.side_effect = receive
        await bot.on_message(request)
        request.delete.assert_awaited_once()
        request.reply.assert_not_awaited()
        request.channel.send.assert_not_awaited()
        self.assertEqual(received, [('report.pdf', b'%PDF')])
        for changed, error in (
            ({'bytes': b'oops'}, 'integrity hash'),
            ({'bytes': b'%PDF_extra'}, 'downloaded size'),
            ({'status': 302}, 'could not deliver'),
            ({'status': 302, 'location': 'https://[malformed/location'}, 'could not deliver'),
            ({'etag': '"changed"'}, 'version changed'),
        ):
            states.update(size=4, bytes=b'%PDF', etag='"rev"', status=200, location='https://untrusted.invalid/redirect')
            states.update(changed)
            denied = await self.send(bot, f'!download {ref}', 11)
            self.assertIn(error, denied.private_reply.await_args.args[0])
        self.assertEqual(calls.count('GET'), 6)
        states['size'] = DOWNLOAD_CAP + 1
        large = await self.send(bot, '!download /Allowed/report.pdf', 11)
        self.assertIn(BASE + '/index.php/f/41', large.private_reply.await_args.args[0])
        self.assertEqual(calls.count('GET'), 6)

    async def test_download_revocation_and_concurrent_requests_withhold_bytes(self):
        started, finish = asyncio.Event(), asyncio.Event()

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await finish.wait()
                yield b'%PDF'

        def handler(request):
            if request.method == 'PROPFIND':
                return multistatus((ITEM, False, FILE_PROPERTIES))
            return httpx.Response(200, headers={'ETag': '"rev"'}, stream=Body())

        bot = await self.bot(handler=handler)
        bot.access.change(10, 'grant', 11, 'nc_download')
        launch = asyncio.create_task(self.send(bot, '!download /Allowed/report.pdf', 11))
        await asyncio.wait_for(started.wait(), 2)
        contender = await self.send(bot, '!download /Allowed/report.pdf')
        self.assertIn('in progress', contender.private_reply.await_args.args[0])
        bot.access.change(10, 'revoke', 11, 'nc_download')
        finish.set()
        request = await launch
        request.author.dm_channel.send.assert_not_awaited()
        request.reply.assert_not_awaited()

    async def test_help_ideas_channel_owner_response_and_legacy_aliases(self):
        bot = await self.bot(settings=V3Settings(ideas_channel=55))
        help_for_user = await self.send(bot, '!help', 11)
        self.assertNotIn('Administration', self.fields(help_for_user.private_reply.await_args))
        self.assertNotIn('!download', help_for_user.private_reply.await_args.kwargs['embed'].description)
        examples = await self.send(bot, '!help nc ls', 11)
        self.assertIn('[page]', examples.private_reply.await_args.kwargs['embed'].description)
        protected = await self.send(bot, '!help stats', 11)
        self.assertIn('unavailable', protected.private_reply.await_args.args[0])
        owner_help = await self.send(bot, '!help', channel=21)
        owner_embed = owner_help.private_reply.await_args.kwargs['embed']
        self.assertLess(len(owner_embed), 6000)
        self.assertIn('!changelog publish', owner_embed.description)
        self.assertNotIn('!idea set', owner_embed.description)
        usage = await self.send(bot, '!help idea', 11, channel=55)
        self.assertIn('#ideas', usage.private_reply.await_args.kwargs['embed'].title)
        wrong = await self.send(bot, '!idea add a new feature', 11, channel=20)
        self.assertIn('<#55>', wrong.private_reply.await_args.args[0])
        idea = await self.send(bot, '!idea review the dashboard layout', 11, channel=55)
        self.assertIn('#1', idea.author.dm_channel.send.await_args.args[0])
        for status, expected in (('submitted', 'Submitted'), ('review', 'Under review'), ('accept', 'Accepted'),
                                 ('develop', 'In development'), ('complete', 'Completed'), ('decline', 'Declined')):
            changed = await self.send(bot, f'!idea set 1 {status} Thanks for your suggestion.')
            self.assertIn(expected.lower(), changed.private_reply.await_args.args[0])
            view = await self.send(bot, '!idea status 1', 11)
            self.assertIn(expected, view.private_reply.await_args.kwargs['embed'].title)
            self.assertEqual(self.fields(view.private_reply.await_args)['Owner response'], 'Thanks for your suggestion.')
        intruder = await self.send(bot, '!idea status 1', 12)
        self.assertIn('not found', intruder.private_reply.await_args.args[0])
        blocked = await self.send(bot, '!idea set 1 accept', 11)
        self.assertIn('permission', blocked.private_reply.await_args.args[0])
        legacy = await self.send(bot, '!idea approve 1')
        self.assertIn('accepted', legacy.private_reply.await_args.args[0])

    async def test_services_cache_and_uptime_report_missing_data_and_incidents(self):
        calls = []

        def handler(request):
            calls.append(request.url.path)
            self.assertNotIn('Authorization', request.headers)
            return httpx.Response(200, content=b'Healthy')

        settings = V3Settings(jellyfin_health='http://jellyfin:8096/health')
        bot = await self.bot(handler=handler, settings=settings)
        dashboard = await self.send(bot, '!services', 11)
        self.assertEqual(self.fields(dashboard.private_reply.await_args), {
            'Splatcloud Nextcloud': 'Unknown',
            'Splatcloud Management (Discord agent)': 'Responding to this command',
            'Splatcloud+ Jellyfin (private health check)': 'Unknown',
            'Splatcloud+ public playback': 'Not verified',
        })
        dashboard.delete.assert_awaited_once_with()
        dashboard.private_reply.assert_awaited_once()
        dashboard.reply.assert_not_awaited()
        dashboard.channel.send.assert_not_awaited()
        self.assertEqual(calls, [])
        await bot.services.poll_jellyfin(NOW)
        dashboard = await self.send(bot, '!services', 11)
        fields = self.fields(dashboard.private_reply.await_args)
        self.assertEqual(fields['Splatcloud+ Jellyfin (private health check)'], 'Operational')
        self.assertEqual(fields['Splatcloud+ public playback'], 'Not verified')
        bot.clock = lambda: NOW + timedelta(minutes=10)
        stale = await self.send(bot, '!services', 11)
        fields = self.fields(stale.private_reply.await_args)
        self.assertEqual(fields['Splatcloud+ Jellyfin (private health check)'], 'Unknown')
        self.assertEqual(fields['Splatcloud+ public playback'], 'Not verified')
        self.assertEqual(calls, ['/health'])
        bot.clock = lambda: NOW
        history = bot.health_history
        history.record(NOW - timedelta(minutes=10), 'reachable', 30)
        history.record(NOW - timedelta(minutes=5), 'failed', None)
        history.record(NOW, 'failed', None)
        uptime = await self.send(bot, '!uptime', 11)
        fields = self.fields(uptime.private_reply.await_args)
        self.assertIn('3/288 observed', fields['Last 24 hours'])
        self.assertNotIn('100.00%', fields['Last 24 hours'])
        self.assertEqual(fields['Current incident status'], 'Open')
        self.assertNotIn('First failure', fields['Most recent confirmed incident'])
        owner = await self.send(bot, '!uptime')
        self.assertIn('First failure', self.fields(owner.author.dm_channel.send.await_args)['Most recent confirmed incident'])

    async def test_services_separates_private_failures_and_playback_dependency(self):
        settings = V3Settings(jellyfin_health='http://jellyfin:8096/health')
        bot = await self.bot(settings=settings)
        bot.health_history.record(NOW + timedelta(minutes=10), 'failed', None)
        bot.health_history.record(NOW + timedelta(minutes=15), 'failed', None)
        cases = (
            ('failed', 'Degraded', 'Not verified'),
            ('failed', 'Unavailable', 'Not verified'),
            ('unknown', 'Unknown', 'Not verified'),
            ('reachable', 'Operational', 'Not verified · Nextcloud may affect playback'),
        )

        for index, (observation, private_status, playback_status) in enumerate(cases):
            with self.subTest(index=index, observation=observation):
                now = NOW + timedelta(minutes=5 * index)
                bot.clock = lambda: now
                bot.services.jellyfin_history.record(now, observation, None)
                dashboard = await self.send(bot, '!services', 11)
                fields = self.fields(dashboard.private_reply.await_args)
                self.assertEqual(fields['Splatcloud+ Jellyfin (private health check)'], private_status)
                self.assertEqual(fields['Splatcloud+ public playback'], playback_status)

    async def test_services_reports_unconfigured_health_to_owner_and_keeps_access_private(self):
        bot = await self.bot(nextcloud=False)
        owner = await self.send(bot, '!services')
        fields = self.fields(owner.private_reply.await_args)
        self.assertEqual(fields['Splatcloud Nextcloud'], 'Not configured')
        self.assertEqual(fields['Splatcloud+ Jellyfin (private health check)'], 'Not configured')
        self.assertEqual(fields['Splatcloud+ public playback'], 'Not verified')
        owner.private_reply.assert_awaited_once()
        owner.reply.assert_not_awaited()
        owner.channel.send.assert_not_awaited()

        unauthorized = await self.send(bot, '!services', 13)
        unauthorized.private_reply.assert_not_awaited()
        unauthorized.reply.assert_not_awaited()
        unauthorized.channel.send.assert_not_awaited()

    async def test_maintenance_changelog_and_failed_announcement_delivery(self):
        bot = await self.bot(settings=V3Settings(announcements_channel=77))
        target = SimpleNamespace(type=discord.ChannelType.text, guild=SimpleNamespace(id=1, owner_id=10),
                                 send=AsyncMock())
        bot.get_channel = lambda channel_id: target if channel_id == 77 else None
        forbidden = await self.send(bot, '!maintenance start unauthorized', 11)
        self.assertIn('permission', forbidden.private_reply.await_args.args[0])
        self.assertIsNone(self.store.maintenance())
        invalid = await self.send(bot, '!maintenance start "Scheduled repairs" 2026-11-26T15:30')
        self.assertIn('time zone', invalid.private_reply.await_args.args[0])
        start = await self.send(bot, '!maintenance start "Scheduled repairs" 2026-11-26T22:00+01:00')
        start.delete.assert_awaited_once_with()
        start.channel.send.assert_not_awaited()
        self.assertEqual(target.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(V3Store(self.db).maintenance().expected_end, STAMP + 3 * 3600)
        bot.health_history.record(NOW, 'reachable', 30)
        self.assertEqual(dict(bot.services.states(NOW, True))['Splatcloud Nextcloud'], 'Under maintenance')
        self.assertEqual(bot.health_history.current(NOW).state, 'reachable')
        duplicate = await self.send(bot, '!maintenance start duplicate')
        self.assertIn('already active', duplicate.private_reply.await_args.args[0])
        target.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no permission')
        ended = await self.send(bot, '!maintenance end')
        self.assertIn('could not be confirmed', ended.private_reply.await_args.args[0])
        self.assertIsNone(self.store.maintenance())
        target.send.reset_mock(side_effect=True)
        no_announcement = await self.send(bot, '!changelog publish 3.0.0 "Version three" "Release notes"')
        self.assertIn('published', no_announcement.private_reply.await_args.args[0])
        target.send.assert_not_awaited()
        await self.send(bot, '!changelog publish --announce 3.0.1 "Patch" "More notes"')
        target.send.assert_awaited_once()
        denied = await self.send(bot, '!changelog publish 9.0 "Title" "Notes"', 11)
        self.assertIn('permission', denied.private_reply.await_args.args[0])
        feed = await self.send(bot, '!changelog', 11)
        self.assertEqual(len(self.fields(feed.private_reply.await_args)), 2)

    async def test_feedback_requires_headquarters_and_is_rate_limited_and_retained_if_owner_dm_fails(self):
        bot = await self.bot()
        bot.get_user = lambda user: SimpleNamespace(send=owner_send)
        owner_send = AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'closed'))
        rejected = await self.send(bot, '!feedback private', 11, channel=44)
        rejected.reply.assert_not_awaited()
        self.assertIn('<#20>', rejected.private_reply.await_args.args[0])
        owner_send.assert_not_awaited()
        for reference in range(1, 4):
            saved = await self.send(bot, f'!feedback message {reference}', 11)
            self.assertIn(f'#{reference}', saved.private_reply.await_args.args[0])
        self.assertEqual(owner_send.await_count, 3)
        self.assertEqual(owner_send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        limited = await self.send(bot, '!feedback overflow', 11)
        self.assertIn('rate limited', limited.private_reply.await_args.args[0])
        too_long = await self.send(bot, '!feedback ' + 'x' * 801, 12)
        self.assertIn('800 characters', too_long.private_reply.await_args.args[0])
        regular = await self.send(bot, '!feedback inbox', 11)
        self.assertIn('permission', regular.private_reply.await_args.args[0])
        inbox = await self.send(bot, '!feedback inbox')
        inbox.delete.assert_awaited_once_with()
        self.assertIn('#1 · Saved', self.fields(inbox.author.dm_channel.send.await_args))
        owner_send.side_effect = None
        await self.send(bot, '!feedback successful', 12)
        self.assertEqual(self.store.feedback(1)[0][0][-1], 1)

    async def test_stats_owner_only_and_bounded_unavailable_inputs(self):
        bot = await self.bot(nextcloud=False, settings=V3Settings(version='3.0.0-test'))
        bot.system_status = AsyncMock(return_value=json.dumps({
            'cpu_percent': 2, 'process_ram_mb': 42, 'visible_disk_free_gb': 10,
        }))
        for state in ('verified', 'failed', 'uncertain'):
            self.record(outcome=state)
        with patch('v3_commands.backup_status') as read_marker:
            denied = await self.send(bot, '!stats', 11)
        read_marker.assert_not_called()
        self.assertIn('permission', denied.private_reply.await_args.args[0])
        bot.system_status.assert_not_awaited()
        with tempfile.TemporaryDirectory() as directory:
            agent = Path(directory) / 'backup-status.json'
            jellyfin = agent.with_name('jellyfin-backup-status.json')
            agent.write_text(json.dumps({'last_success_at': NOW.isoformat()}))
            jellyfin.write_text(json.dumps({'last_success_at': (NOW - timedelta(hours=31)).isoformat()}))
            with (patch('v3_commands.BACKUP_MARKER', agent),
                  patch('v3_commands.JELLYFIN_BACKUP_MARKER', jellyfin),
                  patch('v3_commands.backup_status', side_effect=lambda now, path:
                        backup_status(now, path, owner_uid=os.getuid()))):
                request = await self.send(bot, '!stats')
                jellyfin.unlink()
                partial = await self.send(bot, '!stats')
                fields = self.fields(partial.author.dm_channel.send.await_args)
                self.assertEqual(fields['Agent backup'], f'Fresh · <t:{STAMP}:f>')
                self.assertEqual(fields['Jellyfin backup'], 'Unknown')
        request.delete.assert_awaited_once_with()
        request.reply.assert_not_awaited()
        fields = self.fields(request.author.dm_channel.send.await_args)
        self.assertEqual(fields['Agent backup'], f'Fresh · <t:{STAMP}:f>')
        self.assertEqual(fields['Jellyfin backup'], f'Stale · <t:{STAMP - 31 * 3600}:f>')
        self.assertEqual(fields['Release'], '3.0.0-test')
        self.assertEqual(fields['Authorized users'], '3')
        self.assertIn('1 verified · 4 bytes', fields['Tracked uploads'])
        self.assertIn('1 failed · 1 uncertain', fields['Tracked uploads'])
        self.assertEqual(fields['Nextcloud storage'], 'Unavailable')
        self.assertIn('42 MiB', fields['Agent resources'])


class Configuration(unittest.TestCase):
    def test_upgrade_and_private_restore_preserve_existing_state_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            origin = Path(directory) / 'before.db'
            copy = Path(directory) / 'restored.db'
            with closing(sqlite3.connect(origin)) as db, closing(sqlite3.connect(copy)) as restored:
                db.executescript("""
                    CREATE TABLE memory (id INTEGER PRIMARY KEY, role TEXT, content TEXT, channel_id INTEGER);
                    INSERT INTO memory VALUES (1, 'User', 'legacy history', 20);
                    CREATE TABLE ideas (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, description TEXT NOT NULL,
                        created_at INTEGER NOT NULL, modified_at INTEGER NOT NULL, status TEXT NOT NULL,
                        revision INTEGER NOT NULL DEFAULT 0
                    );
                    INSERT INTO ideas VALUES (7, '11', 'legacy idea', 1, 2, 'Approved', 1);
                """)
                db.backup(restored)
                memory = Memory(restored, 10)
                self.assertEqual(memory.history(20, False)[0].parts[0].text, 'legacy history')
                from ideas import Ideas
                current = Ideas(restored).get(7)
                self.assertEqual((current.status, current.revision, current.author), ('Accepted', 1, '11'))
                reference = memory.v3.start_upload(11, 'file', '/Uploads', 4, STAMP)
                memory.v3.start_maintenance('Planned', STAMP, None)
                memory.v3.publish('3.0.0', STAMP, 'Title', 'Body')
                memory.v3.add_feedback(11, STAMP, 'Feedback')
                db_versions = restored.execute('SELECT count(*) FROM v3_migrations').fetchone()
                self.assertEqual(db_versions, (1,))
                migrated = Memory(restored, 10).v3
                self.assertEqual(migrated.get_upload(reference).outcome, 'unattempted')
                self.assertEqual(migrated.maintenance().reason, 'Planned')
                self.assertEqual(migrated.changelog(1)[0][0][0], '3.0.0')
                self.assertEqual(migrated.feedback(1)[0][0][3], 'Feedback')
                self.assertEqual(restored.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_migrations'").fetchone())

    def test_config_rejects_unsafe_jellyfin_origins_and_invalid_ids(self):
        accepted = V3Settings.from_env({'IDEAS_CHANNEL_ID': '55', 'ANNOUNCEMENTS_CHANNEL_ID': '77',
                                       'JELLYFIN_HEALTH_URL': 'http://jellyfin:8096/private/health'})
        self.assertEqual(accepted.announcements_channel, 77)
        for unsafe in ('file:///health', 'http://user:pass@host/health', 'https://host/health?x=1',
                       'http://host/metrics', 'http://host:99999/health', 'http://169.254.169.254/health',
                       'http://metadata.google.internal/health'):
            with self.subTest(value=unsafe), self.assertRaisesRegex(ValueError, 'JELLYFIN_HEALTH_URL'):
                V3Settings.from_env({'JELLYFIN_HEALTH_URL': unsafe})
        with self.assertRaisesRegex(ValueError, 'IDEAS_CHANNEL_ID'):
            V3Settings.from_env({'IDEAS_CHANNEL_ID': '#ideas'})

    def test_backup_marker_freshness_boundary_and_invalid_payloads(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'backup-status.json'
            for payload in (None, 'not JSON', '{}', '{"last_success_at": 1}',
                            '{"last_success_at": "2026-11-01T07:00:00"}'):
                with self.subTest(payload=payload):
                    if payload is not None:
                        marker.write_text(payload)
                    self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid()), 'Unknown')
            for hours, seconds, label in ((30, 0, 'Fresh'), (30, 1, 'Stale')):
                timestamp = NOW - timedelta(hours=hours, seconds=seconds)
                marker.write_text(json.dumps({'last_success_at': timestamp.isoformat()}))
                self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid()),
                                 f'{label} · <t:{int(timestamp.timestamp())}:f>')

    def test_backup_marker_rejects_symlinks_and_future_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'backup-status.json'
            marker.write_text(json.dumps({'last_success_at': NOW.isoformat()}))
            self.assertEqual(backup_status(NOW, marker, owner_uid=os.getuid()), f'Fresh · <t:{STAMP}:f>')
            link = Path(directory) / 'link'
            link.symlink_to(marker)
            self.assertEqual(backup_status(NOW, link), 'Unknown')
            self.assertEqual(backup_status(NOW - timedelta(days=1), marker, owner_uid=os.getuid()), 'Unknown')
            marker.write_text('[' * 1025)
            self.assertEqual(backup_status(NOW, marker), 'Unknown')
