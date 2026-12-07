import asyncio
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from app import Memory, SplatcloudBot, Workspace
from idea_review import IdeaReview, ReviewButtons
from ideas import Ideas
from test_app import department_message, ready_bot

NOW = datetime(2026, 11, 27, tzinfo=timezone.utc)
CHANNEL, MESSAGE, BOT = 78, 79, 80


class IdeaReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / 'memory.db'
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.bot = ready_bot(SplatcloudBot(
            10, 'test', None, Memory(self.db), Workspace(directory / 'workspace'), None, '',
            clock=lambda: NOW, idea_review_channel=CHANNEL,
        ))
        self.bot._connection.user = SimpleNamespace(id=BOT)
        self.bot.access.change(10, 'add', 11)
        self.channel = Mock(spec=discord.TextChannel, id=CHANNEL, guild=SimpleNamespace(id=1, me=object()))
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=MESSAGE))
        self.edit = AsyncMock()
        self.channel.get_partial_message.return_value = SimpleNamespace(edit=self.edit)
        self.bot.fetch_channel = AsyncMock(return_value=self.channel)
        self.bot.owner_only_text_channel = AsyncMock(return_value=True)
        self.dm = AsyncMock()
        self.bot.get_user = Mock(return_value=SimpleNamespace(send=self.dm))
        self.review = self.bot.idea_review
        self.ideas = self.bot.commands.ideas

    def click(self, *, user=10, channel=CHANNEL, guild=1, message=MESSAGE):
        return SimpleNamespace(user=SimpleNamespace(id=user), channel_id=channel, guild_id=guild,
                               message=SimpleNamespace(id=message, author=SimpleNamespace(id=BOT)),
                               response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                               edit_original_response=AsyncMock())

    async def submit(self, *, flush=True):
        request = department_message('!idea Provide dark mode', owner_id=11)
        await self.bot.on_message(request)
        request.delete.assert_awaited_once()
        self.assertIn('Suggestion #1 saved', request.private_reply.await_args.args[0])
        request.reply.assert_not_awaited()
        if flush:
            await self.review.flush()

    async def test_private_submission_embed_and_persistent_controls(self):
        await self.submit()
        self.bot.fetch_channel.assert_awaited_once_with(CHANNEL)
        posted = self.channel.send.await_args.kwargs
        self.assertEqual(posted['embed'].title, 'Idea #1')
        self.assertEqual(posted['embed'].description, 'Provide dark mode')
        self.assertEqual(posted['embed'].timestamp, NOW)
        self.assertEqual([field.value for field in posted['embed'].fields], ['<@11> · `11`', 'Submitted'])
        self.assertEqual(posted['allowed_mentions'].to_dict(), {'parse': []})
        self.assertTrue(posted['view'].is_persistent())
        self.assertEqual([item.label for item in posted['view'].children], ['Accept', 'Reject'])
        self.assertEqual(self.ideas.review_for_message(MESSAGE).idea_id, 1)

    async def test_restart_and_simultaneous_clicks_share_one_decision(self):
        await self.submit()
        restarted_db = self.enterContext(closing(sqlite3.connect(self.path)))
        restarted = IdeaReview(self.bot, Ideas(restarted_db, CHANNEL), CHANNEL)
        view = ReviewButtons(restarted)
        self.bot.add_view(view)
        first, second = self.click(), self.click()
        await asyncio.gather(view.accept.callback(first), view.reject.callback(second))
        self.assertEqual(self.ideas.get(1).status, 'Accepted')
        self.assertIn('already', second.edit_original_response.await_args.kwargs['content'])
        await restarted.flush()
        self.channel.send.assert_awaited_once()
        updated = self.edit.await_args.kwargs
        self.assertTrue(all(item.disabled for item in updated['view'].children))
        self.assertEqual(updated['embed'].fields[-1].value, 'Accepted')
        notice = self.dm.await_args.kwargs['embed']
        self.assertEqual((notice.title, notice.description, notice.colour),
                         ('Your idea was accepted', 'Provide dark mode', discord.Colour.green()))
        self.assertEqual(notice.fields[0].value, '#1')
        await view.accept.callback(self.click())
        await restarted.flush()
        self.dm.assert_awaited_once()

    async def test_wrong_actor_channel_message_and_changed_privacy_are_denied(self):
        self.bot.owner_only_text_channel.return_value = False
        with self.assertLogs('splatcloud.idea_review', level='WARNING'):
            await self.submit()
        self.channel.send.assert_not_awaited()
        self.bot.owner_only_text_channel.return_value = True
        await self.review.flush()
        view = ReviewButtons(self.review)
        for click in (self.click(user=11), self.click(channel=77), self.click(guild=2)):
            await view.accept.callback(click)
            click.response.send_message.assert_awaited_once()
        await view.accept.callback(self.click(message=123))
        self.bot.owner_only_text_channel.return_value = False
        await view.accept.callback(self.click())
        self.assertEqual(self.ideas.get(1).status, 'Submitted')
        self.dm.assert_not_awaited()

    async def test_command_decisions_update_reviews_and_failed_dm_remains_private(self):
        await self.submit()
        review = department_message('!idea set 1 review')
        await self.bot.on_message(review)
        await ReviewButtons(self.review).reject.callback(self.click())
        self.assertEqual(self.ideas.get(1).status, 'Under review')
        await self.review.flush()
        self.assertFalse(any(item.disabled for item in self.edit.await_args.kwargs['view'].children))
        reject = department_message('!idea reject 1')
        await self.bot.on_message(reject)
        self.dm.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'closed DMs')
        with self.assertLogs('splatcloud.idea_review', level='WARNING') as logs:
            await self.review.flush()
        self.assertNotIn('Provide dark mode', '\n'.join(logs.output))
        self.assertEqual(self.ideas.get(1).status, 'Declined')
        self.assertEqual(self.edit.await_args.kwargs['embed'].fields[-1].value, 'Declined')
        notice = self.dm.await_args.kwargs['embed']
        self.assertEqual((notice.title, notice.description, notice.colour),
                         ('Your idea was rejected', 'Provide dark mode', discord.Colour.red()))
        self.assertEqual(self.db.execute('SELECT delivery FROM idea_notices').fetchone(), ('failed',))
        await self.bot.on_message(department_message('!idea reject 1'))
        await self.review.flush()
        self.dm.assert_awaited_once()
        reject.reply.assert_not_awaited()

    async def test_unconfirmed_review_send_recovers_existing_message(self):
        await self.submit(flush=False)
        sent = []

        async def interrupted(**kwargs):
            sent.append(SimpleNamespace(id=MESSAGE, author=self.bot.user, embeds=[kwargs['embed']]))
            raise TimeoutError

        async def history(**kwargs):
            for message in sent:
                yield message

        self.channel.send.side_effect = interrupted
        self.channel.history = history
        with self.assertLogs('splatcloud.idea_review', level='WARNING'):
            await self.review.flush()
        self.assertIsNone(self.ideas.review_for_message(MESSAGE))
        await IdeaReview(self.bot, self.ideas, CHANNEL).flush()
        self.channel.send.assert_awaited_once()
        self.edit.assert_awaited_once()
        self.assertEqual(self.ideas.review_for_message(MESSAGE).idea_id, 1)

    async def test_legacy_idea_notice_is_not_retried_after_an_interrupted_claim(self):
        idea_id = Ideas(self.db).add(11, 'Existing idea', int(NOW.timestamp()))
        await self.bot.on_message(department_message(f'!idea approve {idea_id}'))
        self.assertEqual(self.ideas.pending_notices(), [(idea_id, 'Accepted')])
        self.assertTrue(self.ideas.claim_notice(idea_id, 'Accepted'))
        restarted_db = self.enterContext(closing(sqlite3.connect(self.path)))
        await IdeaReview(self.bot, Ideas(restarted_db, CHANNEL), CHANNEL).flush()
        self.assertEqual(self.ideas.get(idea_id).status, 'Accepted')
        self.channel.send.assert_not_awaited()
        self.dm.assert_not_awaited()
