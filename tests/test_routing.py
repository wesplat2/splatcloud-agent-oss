import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from app import Memory, SplatcloudBot, Workspace
from routing import ADMIN, ANNOUNCEMENTS, BRIEFING, CHANNEL_SETTINGS, HQ, IDEAS, UPLOADS, department_channels
from test_app import DEPARTMENTS, department_message, message, ready_bot
from test_nextcloud import interaction


class DepartmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(sqlite3.connect(root / 'memory.db')))
        self.bot = ready_bot(SplatcloudBot(10, 'test', None, Memory(db), Workspace(root / 'workspace'), None, ''))
        self.bot.access.change(10, 'add', 11)
        self.bot.access.change(10, 'allowpath', 11, '/Allowed')

    async def test_every_command_family_requires_its_assigned_department(self):
        commands = {
            HQ: ('!ai question', '!nc', '!nc ls', '!nc find item', '!nc stat /path', '!nc link /path',
                 '!nc share /path', '!search item', '!download /path', '!download 0123456789abcdef',
                 '!feedback message', '!services', '!uptime', '!changelog 2'),
            ADMIN: ('!health', '!status', '!quota', '!nc "quota"', '!stats', '!users', '!shares ABC',
                    '!reset 11', '!maintenance', '!maintenance status', '!maintenance start "window"',
                    '!maintenance end', '!changelog "publish" --announce 3.1 "title" "body"', '!feedback inbox 2',
                    *(f'!user {action} 11' for action in
                      ('add', 'remove', 'info', 'grant', 'revoke', 'allowpath', 'denypath', 'uploadpath', 'geminirpm'))),
            UPLOADS: ('!upload', '!myuploads', '!recent', '!uploadinfo 0123456789abcdef'),
            IDEAS: ('!idea text', '!idea submit text', '!ideas', '!ideas all 2', '!idea view 1', '!idea status 1',
                    '!idea delete 1', '!idea set 1 review',
                    *(f'!idea {action} 1' for action in
                      ('submitted', 'review', 'accept', 'develop', 'complete', 'decline', 'approve', 'reject'))),
            BRIEFING: ('!briefing', '!briefing last', '!briefing 2026-11-26'),
        }
        self.bot.dispatch_command = AsyncMock()
        self.bot.upload_command = AsyncMock()
        self.bot.command_budget.claim = Mock(side_effect=lambda _: nullcontext())
        for expected, invocations in commands.items():
            for text in invocations:
                for department, channel in DEPARTMENTS.items():
                    with self.subTest(command=text, department=department):
                        request = department_message(text, channel_id=channel)
                        if text == '!upload':
                            request.attachments = [object()]
                        dispatch = self.bot.upload_command if text == '!upload' else self.bot.dispatch_command
                        dispatch.reset_mock()
                        self.bot.command_budget.claim.reset_mock()
                        await self.bot.on_message(request)
                        self.assertEqual(dispatch.await_count, int(department == expected))
                        self.assertEqual(request.delete.await_count, int(text != '!upload' and not text.startswith('!ai ')))
                        if department != expected:
                            self.bot.command_budget.claim.assert_not_called()
                            self.assertIn(f'<#{DEPARTMENTS[expected]}>', request.private_reply.await_args.args[0])
                            request.reply.assert_not_awaited()

    async def test_restricted_and_unclassified_commands_fail_closed(self):
        self.bot.dispatch_command = AsyncMock()
        future = AsyncMock()
        self.bot.v3_commands.handlers['!future'] = future
        for text in ('!health', '!nc quota', '!reset 11', '!feedback inbox', '!idea set 1 accept', '!future',
                     '!nc future', '!user future 11', '!maintenance future', '!changelog future'):
            request = department_message(text, owner_id=11, channel_id=DEPARTMENTS[HQ])
            await self.bot.on_message(request)
            request.delete.assert_awaited_once()
            self.assertNotIn('<#', request.private_reply.await_args.args[0])
        for text in ('!user add 12', '!nc share /file', '!shares 123', '!reset', '!ai hello', '!help'):
            request = message(text)
            await self.bot.on_message(request)
            request.delete.assert_not_awaited()
            self.assertNotIn('view', request.reply.await_args.kwargs)
        future.assert_not_awaited()
        self.bot.dispatch_command.assert_not_awaited()
        self.assertIsNone(self.bot.access.lease(12))

    async def test_help_and_whoami_follow_department_and_user_grants(self):
        for department, channel in DEPARTMENTS.items():
            user = 10 if department == ADMIN else 11
            for command in ('!help', '!whoami'):
                request = department_message(command, owner_id=user, channel_id=channel)
                await self.bot.on_message(request)
                request.delete.assert_awaited_once()
                request.reply.assert_not_awaited()
                if department == ANNOUNCEMENTS:
                    self.assertIn('command channel', request.private_reply.await_args.args[0])
                elif command == '!help':
                    result = request.private_reply.await_args.kwargs['embed']
                    self.assertIn('#' + department, result.title)
                    self.assertEqual('!reset' in result.description, department == ADMIN)
                    self.assertEqual('!ai <request>' in result.description, department == HQ)
                    self.assertNotIn('!download', result.description)
                else:
                    self.assertIn('Role:', request.private_reply.await_args.args[0])

    async def test_public_ai_uses_only_same_user_public_history_and_safe_tools(self):
        hq = DEPARTMENTS[HQ]
        self.bot.memory.remember(hq, 'previous public prompt', 'previous public reply', user=11, public=True)
        self.bot.memory.remember(hq, 'private v3 history', 'private reply', user=11)
        self.bot.memory.remember(hq, 'other member history', 'other reply', user=10, public=True)
        self.bot.memory.remember(hq + 1, 'other channel history', 'other channel reply', user=11, public=True)
        self.bot.ai = SimpleNamespace(chats=SimpleNamespace(create=Mock(return_value=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(text='!reset @everyone')),
        ))))
        request = department_message('!ai question', owner_id=11)
        await self.bot.on_message(request)
        request.delete.assert_not_awaited()
        request.private_reply.assert_not_awaited()
        sent = request.channel.send.await_args
        self.assertEqual(sent.args[0], '!reset @everyone')
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        call = self.bot.ai.chats.create.call_args.kwargs
        self.assertEqual([content.parts[0].text for content in call['history']],
                         ['previous public prompt', 'previous public reply'])
        self.assertFalse({'read_file', 'list_files', 'nextcloud_metadata', 'nextcloud_quota'}
                         & {tool.__name__ for tool in call['config'].tools})
        bot_message = department_message('!reset', channel_id=DEPARTMENTS[ADMIN])
        bot_message.author.bot = True
        await self.bot.on_message(bot_message)
        bot_message.delete.assert_not_awaited()
        bot_message.private_reply.assert_not_awaited()

    async def test_reset_confirms_only_selected_user_channel_and_visibility(self):
        hq = DEPARTMENTS[HQ]
        for user, channel, public in ((10, hq, True), (11, hq, True), (11, hq, False), (11, hq + 1, True)):
            self.bot.memory.remember(channel, 'prompt', 'reply', user=user, public=public)
        request = department_message('!reset <@11>')
        await self.bot.on_message(request)
        request.delete.assert_awaited_once()
        response = request.private_reply.await_args
        self.assertIn('`11`', response.args[0])
        self.assertIn(f'<#{hq}>', response.args[0])
        view = response.kwargs['view']
        for denied in (interaction(owner_id=11), interaction(channel_id=90), interaction(guild_id=1)):
            await view.confirm.callback(denied)
            denied.response.send_message.assert_awaited_once()
        self.assertTrue(self.bot.memory.history(hq, False, user=11, public=True))
        await view.confirm.callback(interaction())
        self.assertFalse(self.bot.memory.history(hq, False, user=11, public=True))
        for user, channel, public in ((10, hq, True), (11, hq, False), (11, hq + 1, True)):
            self.assertTrue(self.bot.memory.history(channel, False, user=user, public=public))

        self.bot.memory.remember(hq, 'new prompt', 'new reply', user=11, public=True)
        await view.confirm.callback(interaction())
        self.assertTrue(self.bot.memory.history(hq, False, user=11, public=True))
        default = department_message('!reset')
        await self.bot.on_message(default)
        default_view = default.private_reply.await_args.kwargs['view']
        self.assertEqual(default_view.target, 10)
        default_view.deadline = 0
        expired = interaction()
        await default_view.confirm.callback(expired)
        self.assertIn('expired', expired.response.send_message.await_args.args[0])
        self.assertTrue(self.bot.memory.history(hq, False, user=10, public=True))
        fresh = department_message('!reset')
        await self.bot.on_message(fresh)
        await fresh.private_reply.await_args.kwargs['view'].confirm.callback(interaction())
        self.assertFalse(self.bot.memory.history(hq, False, user=10, public=True))
        self.assertTrue(self.bot.memory.history(hq, False, user=11, public=True))

    async def test_startup_requires_valid_channels_in_the_owners_guild(self):
        env = {setting: str(DEPARTMENTS[key]) for key, setting in CHANNEL_SETTINGS.items()}
        self.assertEqual(department_channels(env), DEPARTMENTS)
        for change in ({'HEADQUARTERS_CHANNEL_ID': ''}, {'ADMINISTRATION_CHANNEL_ID': '20'},
                       {'HEADQUARTERS_CHANNEL_ID': str(2**64)}):
            with self.assertRaises(ValueError):
                department_channels({**env, **change})
        channels = {}
        for value in DEPARTMENTS.values():
            guild = SimpleNamespace(id=1, owner_id=10, me=object())
            channel = Mock(spec=discord.TextChannel, guild=guild)
            channel.permissions_for.return_value = discord.Permissions.all()
            channels[value] = channel
        self.bot.get_channel = channels.get
        await self.bot.on_ready()
        self.assertEqual(self.bot.command_guild_id, 1)
        channels[DEPARTMENTS[IDEAS]].guild.owner_id = 11
        with self.assertLogs('splatcloud', level='ERROR') as log:
            await self.bot.on_ready()
        self.assertIn('IDEAS_CHANNEL_ID', ' '.join(log.output))
        self.assertIsNone(self.bot.command_guild_id)
