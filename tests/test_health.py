import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import httpx

from app import Memory, SplatcloudBot, Workspace
from briefing import AVAILABILITY_HEADING, NEWS_HEADING, STREAMING_HEADING, WEATHER_HEADING, BriefingDestination, BriefingSettings, BriefingViews
from health import ROME, UTC, HealthLog, active_until, overnight_lines, read_health
from services import V3Settings
from test_app import message, department_message, ready_bot

OWNER = 10
CHANNEL = 20


def local(day, hour, minute=0, *, month=11):
    return datetime(2026, month, day, hour, minute, tzinfo=ROME).astimezone(UTC)


def available(latency=241, **extra):
    return {
        "http_status": 200, "latency_ms": latency,
        "response": json.dumps({"installed": True, "maintenance": False, "needsDbUpgrade": False, **extra}),
    }


UNAVAILABLE = {"http_status": 503, "latency_ms": 17, "response": "private diagnostic body"}


class HealthLogTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.history = HealthLog(self.db)

    def test_probe_classification_keeps_unverified_responses_distinct(self):
        self.assertEqual(read_health(available(0)), ("reachable", 0))
        self.assertEqual(read_health(available(maintenance=True)), ("failed", 241))
        self.assertEqual(read_health(available(needsDbUpgrade=True)), ("failed", 241))
        self.assertEqual(read_health(UNAVAILABLE), ("failed", 17))
        self.assertEqual(read_health({"message": "Connection failed: ConnectTimeout"}), ("failed", None))
        self.assertEqual(read_health({"message": "Connection failed: InvalidURL"}), ("unknown", None))
        self.assertEqual(read_health({"http_status": 403, "latency_ms": 12}), ("unknown", 12))
        self.assertEqual(read_health({"http_status": 200, "response": "<html>login</html>"}), ("unknown", None))

    def test_two_adjacent_failures_confirm_and_one_success_recovers(self):
        self.assertIsNone(self.history.record(local(25, 3), "failed", 10))
        self.assertIsNone(self.history.record(local(25, 3, 10), "failed", None))
        self.assertIsNone(self.history.record(local(25, 3, 15), "unknown", 11))
        self.assertIsNone(self.history.record(local(25, 3, 20), "failed", None))
        transition = self.history.record(local(25, 3, 25), "failed", None)
        self.assertEqual(transition.kind, "outage")
        self.assertEqual(transition.incident.first_failure, int(local(25, 3, 20).timestamp()))
        self.assertIsNone(self.history.record(local(25, 3, 26), "failed", None))
        self.assertIsNone(self.history.record(local(25, 3, 30), "unknown", None))
        self.assertEqual(self.history.open_incident(), transition.incident)
        self.assertIsNone(self.history.ongoing_failure(local(25, 3, 30)))
        recovery = self.history.record(local(25, 3, 35), "reachable", 52)
        self.assertEqual(recovery.kind, "recovery")
        self.assertEqual(recovery.incident.id, transition.incident.id)
        self.assertIsNone(self.history.open_incident())

    def test_retention_removes_old_measurements_and_closed_incidents(self):
        now = local(25, 13)
        old = now - timedelta(days=31)
        self.history.record(old, "failed", None)
        self.history.record(old + timedelta(minutes=5), "failed", None)
        self.history.record(old + timedelta(minutes=10), "reachable", 10)
        self.history.record(old + timedelta(minutes=15), "failed", None)
        active = self.history.record(old + timedelta(minutes=20), "failed", None).incident
        self.history.prune(now)
        self.assertEqual(self.db.execute("SELECT count(*) FROM nextcloud_health_checks").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM nextcloud_incidents").fetchone()[0], 1)
        self.assertEqual(self.history.open_incident(), active)
        self.assertIsNone(self.history.current(now))

    def test_missing_monitoring_does_not_count_as_downtime(self):
        start, end = local(24, 22), local(25, 7)
        self.history.record(start, "reachable", 54)
        self.history.record(local(25, 3), "failed", None)
        for minute in (10, 15):
            self.history.record(local(25, 3, minute), "failed", None)
        self.history.record(local(25, 5), "reachable", 231)
        lines = "\n".join(overnight_lines(self.history, end, end))
        for expected in ("⚪ Splatcloud status unknown", "22:00 — 🟢 Reachable", "03:00 — 🔴 Check failed",
                         "05:00 — 🟢 Reachable", "07:00 — ⚪ No data", "Detected · incomplete coverage",
                         "**Monitoring coverage:** 4%", "**Current latency:** Unavailable",
                         "**Confirmed incidents:** 1", "**Estimated downtime:** ~5 min observed"):
            self.assertIn(expected, lines)
        self.assertNotIn("None detected", lines)

    def test_sunday_coverage_counts_real_dst_hours_and_actual_morning_time(self):
        for month, day, expected in ((3, 29, 121), (10, 25, 145)):
            with self.subTest(month=month):
                end = local(day, 9, month=month)
                start = local(day - 1, 22, month=month)
                self.assertEqual(int((end - start).total_seconds()) // 300 + 1, expected)
                for slot in range(expected):
                    self.history.record(start + timedelta(minutes=5 * slot), "reachable", 123)
                output = "\n".join(overnight_lines(self.history, end, end))
                self.assertIn("03:00 — 🟢 Reachable", output)
                self.assertIn("09:00 — 🟢 Reachable", output)
                self.assertIn("100%", output)
                self.assertIn("None detected", output)
                self.assertNotIn("07:00 —", output)
                self.assertNotIn("Estimated downtime", output)

    def test_sunday_and_dst_quiet_hours_and_later_morning(self):
        for month, day in ((3, 29), (7, 5), (10, 25), (11, 29)):
            with self.subTest(month=month):
                self.assertIsNone(active_until(local(day, 8, 59, month=month)))
                self.assertEqual(active_until(local(day, 9, month=month)), local(day, 22, month=month))
                self.assertIsNone(active_until(local(day, 22, month=month)))
        self.assertIsNone(active_until(local(25, 7), local(25, 8)))
        self.assertEqual(active_until(local(25, 8), local(25, 8)), local(25, 22))
        self.assertEqual(active_until(local(28, 7)), local(28, 22))


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = directory / "memory.db"
        self.workspace = Workspace(directory / "workspace")
        self.channel = SimpleNamespace(send=AsyncMock())
        self.now = local(25, 12)

    def bot(self, db=None, *, enabled=False, **settings):
        if db is None:
            db = self.enterContext(closing(sqlite3.connect(self.db_path)))
        config = BriefingSettings.from_env({
            "BRIEFING_ENABLED": str(enabled), "BRIEFING_CHANNEL_ID": str(CHANNEL), **settings,
        })
        bot = SplatcloudBot(OWNER, "unused", None, Memory(db), self.workspace, None, "https://cloud.example",
                            briefing_settings=config, clock=lambda: self.now)
        bot.nextcloud_status = AsyncMock()
        bot.briefing_channel = AsyncMock(return_value=BriefingDestination(self.channel, owner_only=True))
        bot.briefing.news = AsyncMock(return_value=[])
        return bot

    async def check(self, bot, when, status):
        self.now = when
        bot.nextcloud_status.return_value = status
        await bot.poll_health()

    async def test_daytime_outage_mentions_only_owner_and_recovery_has_no_ping(self):
        bot = self.bot()
        await self.check(bot, local(25, 12), UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        await self.check(bot, local(25, 12, 5), UNAVAILABLE)
        self.channel.send.assert_awaited_once()
        alert = self.channel.send.await_args.kwargs
        self.assertTrue(alert["content"].startswith(f"<@{OWNER}>"))
        self.assertEqual(alert["allowed_mentions"].to_dict(), {"users": [OWNER], "parse": []})
        self.assertNotIn("private diagnostic body", alert["content"])
        await self.check(bot, local(25, 12, 10), UNAVAILABLE)
        self.assertEqual(self.channel.send.await_count, 1)
        await self.check(bot, local(25, 12, 15), available())
        self.assertEqual(self.channel.send.await_count, 2)
        recovery = self.channel.send.await_args.kwargs
        self.assertIn("service recovered", recovery["content"])
        self.assertEqual(recovery["allowed_mentions"].to_dict(), {"parse": []})

    async def test_accepted_then_forbidden_suppresses_replay_and_recovery(self):
        bot = self.bot(ALERT_CHANNEL_ID=str(CHANNEL + 1))
        await self.check(bot, local(25, 12), UNAVAILABLE)
        accepted = []

        async def accepted_then_forbidden(**message):
            accepted.append(message["nonce"])
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "blocked")

        self.channel.send.side_effect = accepted_then_forbidden
        with self.assertRaises(discord.Forbidden):
            await self.check(bot, local(25, 12, 5), UNAVAILABLE)
        bot = self.bot(ALERT_CHANNEL_ID=str(CHANNEL + 1))
        await self.check(bot, local(25, 12, 10), UNAVAILABLE)
        await self.check(bot, local(25, 12, 15), available())
        self.assertEqual(len(accepted), 1)
        self.channel.send.assert_awaited_once()

    async def test_unsent_outage_retries_after_deadline(self):
        bot = self.bot()
        await self.check(bot, local(25, 21, 50), UNAVAILABLE)
        now = local(25, 21, 55)
        bot.clock = Mock(side_effect=[now, now, now, local(25, 22)])
        await self.check(bot, now, UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        bot = self.bot()
        await self.check(bot, local(26, 12), UNAVAILABLE)
        self.channel.send.assert_awaited_once()

    async def test_ambiguous_outage_suppresses_replay_and_recovery(self):
        bot = self.bot()
        await self.check(bot, local(25, 12), UNAVAILABLE)
        self.channel.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.check(bot, local(25, 12, 5), UNAVAILABLE)
        bot = self.bot()
        await self.check(bot, local(25, 12, 10), UNAVAILABLE)
        await self.check(bot, local(25, 12, 15), available())
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_poll_uses_status_endpoint_once_per_slot_and_stores_only_measurements(self):
        bot = self.bot()
        bot.nextcloud_status = SplatcloudBot.nextcloud_status.__get__(bot)
        paths = []

        def handler(request):
            paths.append((request.method, request.url.path))
            return httpx.Response(200, json={"installed": True, "maintenance": False,
                                            "site_name": "private diagnostic body"})

        bot.http_client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        await bot.poll_health()
        await bot.poll_health()
        self.assertEqual(paths, [("GET", "/status.php")])
        check = bot.health_history.current(self.now)
        self.assertEqual(check.state, "reachable")
        self.assertGreaterEqual(check.latency_ms, 0)
        row = bot.memory.db.execute("SELECT * FROM nextcloud_health_checks").fetchone()
        self.assertEqual(len(row), 4)
        self.assertNotIn("private diagnostic body", row)

    async def test_catch_up_report_uses_current_morning_checkpoint(self):
        bot = self.bot(enabled=True)
        await self.check(bot, local(25, 7, 30), available(180))
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
        embed = self.channel.send.await_args.kwargs["embed"]
        field = next(f for f in embed.fields if f.name.startswith("🖥"))
        self.assertIn("07:30 — 🟢 Reachable", field.value)
        self.assertIn("**Current latency:** 180 ms", field.value)
        self.assertNotIn("None detected", field.value)

    async def test_scheduled_send_delayed_to_quiet_hours_is_suppressed(self):
        bot = self.bot(enabled=True, BRIEFING_TIME="21:45")
        self.now = local(25, 21, 45)

        async def delayed(_now, *, slot):
            self.now = local(25, 22)
            return BriefingViews(discord.Embed(title="test"), discord.Embed(title="safe"))

        bot.briefing.build_views = delayed
        self.assertFalse(await bot.briefing.post_due(self.now, bot.briefing_channel))
        self.channel.send.assert_not_awaited()
        self.assertFalse(bot.briefing_store.has_claim(self.now.astimezone(ROME).date()))
        self.assertEqual(bot.briefing_store.get(self.now).delivery_status, "pending")

    async def test_overlapping_sunday_quiet_incident_is_reported_and_mentioned_once_in_briefing(self):
        bot = self.bot(enabled=True)
        await self.check(bot, local(29, 8, 45), UNAVAILABLE)
        await self.check(bot, local(29, 8, 50), UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        self.assertFalse(await bot.briefing.post_due(local(29, 8, 55), bot.briefing_channel))
        self.now = local(29, 9)
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel, refresh_health=bot.poll_health))
        post = self.channel.send.await_args.kwargs
        self.assertEqual(post["content"], f"<@{OWNER}>")
        self.assertEqual(post["allowed_mentions"].to_dict(), {"users": [OWNER], "parse": []})
        embed = post["embed"]
        self.assertIn("Sunday, 29 November 2026\nMorning edition · 09:00 CET", embed.description)
        field = next(f for f in embed.fields if f.name.startswith("🖥"))
        self.assertIn("09:00 — 🔴 Check failed", field.value)
        self.assertIn("🔴 Splatcloud outage ongoing", field.value)
        self.assertFalse(await bot.briefing.post_due(self.now, bot.briefing_channel))
        await self.check(bot, local(29, 9, 5), UNAVAILABLE)
        self.channel.send.assert_awaited_once()

    async def test_confirmation_at_scheduled_start_goes_in_briefing_only(self):
        bot = self.bot(enabled=True)
        await self.check(bot, local(25, 6, 55), UNAVAILABLE)
        await self.check(bot, local(25, 7), UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel, refresh_health=bot.poll_health))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.kwargs["content"], f"<@{OWNER}>")
        self.assertEqual(bot.nextcloud_status.await_count, 2)

    async def test_overnight_finished_incident_is_silent_and_manual_preview_cannot_claim(self):
        bot = self.bot(enabled=True)
        await self.check(bot, local(25, 21, 55), UNAVAILABLE)
        await self.check(bot, local(25, 22), UNAVAILABLE)
        self.assertIsNotNone(bot.health_history.open_incident())
        owner = department_message("!briefing")
        await ready_bot(bot).on_message(owner)
        self.assertEqual(owner.private_reply.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertTrue(owner.private_reply.await_args.kwargs["silent"])
        self.assertFalse(bot.briefing_store.has_claim(self.now.astimezone(ROME).date()))
        await self.check(bot, local(26, 5), available())
        self.assertIsNone(bot.health_history.open_incident())
        self.channel.send.assert_not_awaited()
        self.now = local(26, 7)
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel, refresh_health=bot.poll_health))
        post = self.channel.send.await_args.kwargs
        self.assertIsNone(post["content"])
        field = next(f for f in post["embed"].fields if f.name.startswith("🖥"))
        self.assertIn("Confirmed 22:00 · recovered 05:00", field.value)
        self.assertIn("**Estimated downtime:** Unavailable", field.value)

    async def test_restart_preserves_pending_failures_and_prevents_repeated_ping(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            await self.check(self.bot(db), local(25, 21, 45), UNAVAILABLE)
        with closing(sqlite3.connect(self.db_path)) as db:
            bot = self.bot(db)
            await self.check(bot, local(25, 21, 45), UNAVAILABLE)
            bot.nextcloud_status.assert_not_awaited()
            await self.check(bot, local(25, 21, 50), UNAVAILABLE)
            self.channel.send.assert_awaited_once()
        with closing(sqlite3.connect(self.db_path)) as db:
            bot = self.bot(db, enabled=True)
            await self.check(bot, local(26, 7), UNAVAILABLE)
            self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
            self.assertIsNone(self.channel.send.await_args.kwargs["content"])
            await self.check(bot, local(26, 7, 5), available())
        with closing(sqlite3.connect(self.db_path)) as db:
            await self.check(self.bot(db), local(26, 7, 10), available())
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_resolution_that_finishes_at_quiet_boundary_does_not_send(self):
        bot = self.bot()

        async def channel_at_cutoff(channel_id):
            self.assertEqual(channel_id, CHANNEL)
            self.now = local(25, 22)
            return BriefingDestination(self.channel, owner_only=True)

        bot.briefing_channel = channel_at_cutoff
        await self.check(bot, local(25, 21, 50), UNAVAILABLE)
        await self.check(bot, local(25, 21, 55), UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        self.assertIsNotNone(bot.health_history.open_incident())

    def guild_channel(self):
        everyone = Mock(spec=discord.Role, id=999, tags=None)
        everyone.permissions = discord.Permissions.none()
        guild = SimpleNamespace(id=999, owner_id=OWNER, default_role=everyone, unavailable=False, roles=[everyone])
        channel = Mock(spec=discord.TextChannel, id=CHANNEL, guild=guild)
        channel.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=False)
        channel.overwrites = {everyone: discord.PermissionOverwrite(view_channel=False)}
        channel.send = AsyncMock()
        return channel

    async def test_only_owner_dm_or_verified_owner_only_server_channel_is_private(self):
        bot = self.bot()
        bot.briefing_channel = SplatcloudBot.briefing_channel.__get__(bot)
        channel = self.guild_channel()
        bot.fetch_channel = AsyncMock(return_value=channel)
        bot.fetch_guild = AsyncMock(return_value=channel.guild)
        self.assertEqual(await bot.briefing_channel(CHANNEL), BriefingDestination(channel, owner_only=True))
        channel.overwrites_for.assert_called_once_with(channel.guild.default_role)
        channel.overwrites_for.return_value = discord.PermissionOverwrite()
        self.assertEqual(await bot.briefing_channel(CHANNEL), BriefingDestination(channel, owner_only=False))
        dm = Mock(spec=discord.DMChannel, id=CHANNEL, recipient=SimpleNamespace(id=OWNER + 1))
        bot.fetch_channel.return_value = dm
        with self.assertLogs("splatcloud", level="WARNING"):
            self.assertIsNone(await bot.briefing_channel(CHANNEL))
        dm.recipient.id = OWNER
        self.assertEqual(await bot.briefing_channel(CHANNEL), BriefingDestination(dm, owner_only=True))

    async def test_hidden_channel_with_other_member_role_or_administrator_is_shared(self):
        bot = self.bot()
        bot.briefing_channel = SplatcloudBot.briefing_channel.__get__(bot)
        channel = self.guild_channel()
        bot.fetch_channel = AsyncMock(return_value=channel)
        current_guild = SimpleNamespace(owner_id=OWNER, unavailable=False, roles=channel.guild.roles)
        bot.fetch_guild = AsyncMock(return_value=current_guild)
        everyone = channel.guild.default_role
        deny = discord.PermissionOverwrite(view_channel=False)
        allow = discord.PermissionOverwrite(view_channel=True)
        for target in (discord.Object(id=12, type=discord.User), discord.Object(id=13, type=discord.Role)):
            channel.overwrites = {everyone: deny, target: allow}
            self.assertFalse((await bot.briefing_channel(CHANNEL)).owner_only)
        channel.overwrites = {everyone: deny, discord.Object(id=OWNER, type=discord.User): allow}
        self.assertTrue((await bot.briefing_channel(CHANNEL)).owner_only)
        admin = Mock(spec=discord.Role, id=14, tags=None)
        admin.permissions = discord.Permissions(administrator=True)
        current_guild.roles = [everyone, admin]
        self.assertFalse((await bot.briefing_channel(CHANNEL)).owner_only)
        current_guild.roles = [everyone]
        current_guild.owner_id = OWNER + 1
        self.assertFalse((await bot.briefing_channel(CHANNEL)).owner_only)
        self.assertEqual(channel.guild.owner_id, OWNER)
        bot.fetch_guild.assert_awaited_with(channel.guild.id, with_counts=False)

    async def test_separate_alerts_send_outage_and_recovery_without_pinging_in_briefing(self):
        bot = self.bot(enabled=True, ALERT_CHANNEL_ID="30")
        alerts = SimpleNamespace(send=AsyncMock())
        bot.briefing_channel.side_effect = lambda target: BriefingDestination(
            alerts if target == 30 else self.channel, owner_only=True,
        )
        await self.check(bot, local(25, 6, 55), UNAVAILABLE)
        await self.check(bot, local(25, 7), UNAVAILABLE)
        self.assertEqual(bot.briefing_channel.await_args.args, (30,))
        self.assertIn("outage confirmed", alerts.send.await_args.kwargs["content"])
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
        self.assertEqual(bot.briefing_channel.await_args.args, (CHANNEL,))
        self.assertIsNone(self.channel.send.await_args.kwargs["content"])
        self.assertEqual(self.channel.send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        await self.check(bot, local(25, 7, 5), available())
        self.assertIn("service recovered", alerts.send.await_args.kwargs["content"])
        self.assertEqual(alerts.send.await_count, 2)
        self.channel.send.assert_awaited_once()

    async def test_separate_alert_notified_when_quiet_hours_end_without_new_incident(self):
        bot = self.bot(enabled=True, ALERT_CHANNEL_ID="30")
        await self.check(bot, local(25, 6, 50), UNAVAILABLE)
        await self.check(bot, local(25, 6, 55), UNAVAILABLE)
        self.channel.send.assert_not_awaited()
        await self.check(bot, local(25, 7), UNAVAILABLE)
        self.channel.send.assert_awaited_once()
        bot.briefing_channel.assert_awaited_once_with(30)
        await self.check(bot, local(25, 7, 5), UNAVAILABLE)
        self.channel.send.assert_awaited_once()

    async def test_unsafe_explicit_alert_destination_never_falls_back(self):
        bot = self.bot(ALERT_CHANNEL_ID="30")
        bot.briefing_channel.return_value = BriefingDestination(self.channel, owner_only=False)
        await self.check(bot, local(25, 12), UNAVAILABLE)
        await self.check(bot, local(25, 12, 5), UNAVAILABLE)
        await self.check(bot, local(25, 12, 10), available())
        self.channel.send.assert_not_awaited()
        self.assertEqual([call.args for call in bot.briefing_channel.await_args_list], [(30,), (30,)])

    async def test_shared_briefing_uses_a_public_allowlist_and_keeps_private_archive(self):
        bot = self.bot(enabled=True, ALERT_CHANNEL_ID="30")
        bot.briefing_channel.return_value = BriefingDestination(self.channel, owner_only=False)
        self.now = local(25, 7)
        bot.health_history.record(local(25, 6, 50), "failed", None)
        bot.health_history.record(local(25, 6, 55), "failed", None)
        private = discord.Embed(title="private title", description="private owner note", url="https://private.invalid")
        private.add_field(name=NEWS_HEADING, value="Public technology headline")
        private.add_field(name="🖥 Splatcloud intelligence", value="private infrastructure details")
        private.add_field(name="🌦️ Weather", value="private weather details")
        private.set_footer(text="private footer")
        public = discord.Embed(title="Public bulletin")
        public.add_field(name=NEWS_HEADING, value="Public technology headline")
        bot.briefing.build_views = AsyncMock(return_value=BriefingViews(private, public))
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
        post = self.channel.send.await_args.kwargs
        self.assertEqual([field.name for field in post["embed"].fields], [NEWS_HEADING])
        rendered = str(post["embed"].to_dict())
        self.assertIn("Public technology headline", rendered)
        self.assertNotIn("private", rendered)
        self.assertIsNone(post["content"])
        self.assertEqual(bot.briefing_store.get(self.now).embed.to_dict(), private.to_dict())
        self.assertIsNotNone(bot.health_history.pending_outage(local(25, 6, 55)))


    async def test_shared_destination_without_explicit_alerts_gets_news_only(self):
        bot = self.bot(enabled=True)
        bot.briefing_channel.return_value = BriefingDestination(self.channel, owner_only=False)
        await self.check(bot, local(25, 7), UNAVAILABLE)
        await self.check(bot, local(25, 7, 5), UNAVAILABLE)
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
        post = self.channel.send.await_args.kwargs
        self.assertIsNone(post["content"])
        self.assertEqual([field.name for field in post["embed"].fields], [AVAILABILITY_HEADING])
        self.assertIn(WEATHER_HEADING, post["embed"].description)
        self.assertIn(NEWS_HEADING, post["embed"].description)
        await self.check(bot, local(25, 7, 10), available())
        self.channel.send.assert_awaited_once()


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = directory / 'memory.db'
        self.workspace = Workspace(directory / 'workspace')
        self.now = local(25, 12)
        self.channel = SimpleNamespace(send=AsyncMock())
        self.response = httpx.Response(200, content=b'Healthy')
        self.paths = []

    async def bot(self, *, separate=True):
        db = self.enterContext(closing(sqlite3.connect(self.db_path)))

        def health(request):
            self.paths.append((request.method, str(request.url)))
            self.assertNotIn('Authorization', request.headers)
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(health)))
        settings = BriefingSettings.from_env({
            'BRIEFING_ENABLED': 'true', 'BRIEFING_CHANNEL_ID': str(CHANNEL),
            'ALERT_CHANNEL_ID': '30' if separate else '',
        })
        bot = SplatcloudBot(OWNER, 'unused', None, Memory(db), self.workspace,
                            None, 'https://cloud.example', clock=lambda: self.now,
                            v3_settings=V3Settings(jellyfin_health='http://jellyfin:8096/health'),
                            jellyfin_http=client, briefing_settings=settings)
        bot.nextcloud_status = AsyncMock(return_value=available())
        bot.briefing_channel = AsyncMock(return_value=BriefingDestination(self.channel, owner_only=True))
        bot.briefing.news = AsyncMock(return_value=[])
        return bot

    def advance(self):
        self.now += timedelta(minutes=5)

    async def test_debounce_persistence_recovery_and_private_namespaced_alerts(self):
        bot = await self.bot()
        self.response = httpx.ConnectError('private relay diagnostics')
        await asyncio.gather(bot.poll_jellyfin(), bot.poll_jellyfin())
        self.assertEqual(self.paths, [('GET', 'http://jellyfin:8096/health')])
        self.assertEqual(bot.services.jellyfin_state(self.now, True), 'Degraded')
        self.channel.send.assert_not_awaited()
        self.advance()
        await bot.poll_jellyfin()
        alert = self.channel.send.await_args.kwargs
        self.assertIn('Splatcloud+ Jellyfin is unavailable', alert['content'])
        self.assertNotIn('private relay diagnostics', alert['content'])
        self.assertTrue(alert['nonce'].startswith('jf-outage-'))
        self.assertEqual(alert['allowed_mentions'].to_dict(), {'users': [OWNER], 'parse': []})
        self.assertIsNone(bot.health_history.open_incident())

        restarted = await self.bot()
        self.assertEqual(restarted.services.jellyfin_state(self.now, True), 'Unavailable')
        self.advance()
        await restarted.poll_jellyfin()
        self.channel.send.assert_awaited_once()
        self.advance()
        self.response = httpx.Response(200, content=b'Healthy')
        await asyncio.gather(restarted.poll_jellyfin(), restarted.poll_jellyfin())
        self.assertEqual(self.channel.send.await_count, 2)
        recovery = self.channel.send.await_args.kwargs
        self.assertIn('Splatcloud+ Jellyfin recovered', recovery['content'])
        self.assertTrue(recovery['nonce'].startswith('jf-recovery-'))
        self.assertEqual(recovery['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIsNone(restarted.services.jellyfin_history.open_incident())

    async def test_nextcloud_only_failure_degrades_playback_without_jellyfin_alert(self):
        bot = await self.bot()
        bot.health_history.record(self.now - timedelta(minutes=5), 'failed', 5)
        bot.health_history.record(self.now, 'failed', 5)
        await bot.poll_jellyfin()
        states = dict(bot.services.states(self.now, True))
        self.assertEqual(states['Splatcloud Nextcloud'], 'Unavailable')
        self.assertEqual(states['Splatcloud+ Jellyfin (private health check)'], 'Operational')
        self.assertEqual(states['Splatcloud+ public playback'], 'Not verified · Nextcloud may affect playback')
        self.assertIn('Nextcloud may affect playback', bot.services.jellyfin_state(self.now, True))
        self.assertIsNone(bot.services.jellyfin_history.open_incident())
        self.channel.send.assert_not_awaited()

    async def test_briefing_is_cached_and_shared_archive_omits_operational_details(self):
        bot = await self.bot()
        history = bot.services.jellyfin_history
        history.record(self.now - timedelta(minutes=10), 'failed', None)
        history.record(self.now - timedelta(minutes=5), 'failed', None)
        history.record(self.now, 'reachable', None)
        views = await bot.briefing.build_views(self.now)
        owner = {field.name: field.value for field in views.owner.fields}
        shared = {field.name: field.value for field in views.shared.fields}
        self.assertIn('recovered <t:', owner[STREAMING_HEADING])
        self.assertEqual(shared[STREAMING_HEADING], 'Operational\nA recent outage recovered.')
        self.assertEqual(self.paths, [])
        bot.briefing_store.save(self.now.date(), self.now, views.owner, shared=views.shared)
        self.assertEqual(bot.briefing_store.get(self.now, shared=True).embed.to_dict(), views.shared.to_dict())

    async def test_quiet_outage_only_mentions_owner_in_private_morning_briefing(self):
        bot = await self.bot(separate=False)
        self.response = httpx.Response(503, content=b'Unavailable')
        for minute in (50, 55):
            self.now = local(25, 6, minute)
            await bot.poll_jellyfin()
        self.channel.send.assert_not_awaited()
        self.now = local(25, 7)
        await bot.poll_jellyfin()
        self.assertTrue(await bot.briefing.post_due(self.now, bot.briefing_channel))
        self.assertEqual(self.channel.send.await_args.kwargs['content'], '<@10>')
        self.assertIn(STREAMING_HEADING, [field.name for field in self.channel.send.await_args.kwargs['embed'].fields])
        self.advance()
        await bot.poll_jellyfin()
        self.channel.send.assert_awaited_once()

    async def test_uncertain_combined_briefing_suppresses_both_replays_after_restart(self):
        bot = await self.bot(separate=False)
        self.response = httpx.Response(503)
        bot.nextcloud_status.return_value = UNAVAILABLE
        for minute in (50, 55):
            self.now = local(25, 6, minute)
            await bot.poll_health()
            await bot.poll_jellyfin()
        self.now = local(25, 7)
        await bot.poll_health()
        await bot.poll_jellyfin()
        accepted = []

        async def accepted_then_timeout(**message):
            accepted.append(message["content"])
            raise TimeoutError()

        self.channel.send.side_effect = accepted_then_timeout
        with self.assertRaises(TimeoutError):
            await bot.briefing.post_due(self.now, bot.briefing_channel)
        bot = await self.bot(separate=False)
        bot.nextcloud_status.return_value = UNAVAILABLE
        self.advance()
        await bot.poll_health()
        await bot.poll_jellyfin()
        self.assertFalse(await bot.briefing.post_due(self.now, bot.briefing_channel))
        self.advance()
        self.response = httpx.Response(200, content=b"Healthy")
        bot.nextcloud_status.return_value = available()
        await bot.poll_health()
        await bot.poll_jellyfin()
        self.assertEqual(accepted, [f"<@{OWNER}>"])
        self.channel.send.assert_awaited_once()

    async def test_relay_failure_preserves_other_monitor_work_and_private_routing(self):
        bot = await self.bot()
        bot.briefing_channel.return_value = BriefingDestination(self.channel, owner_only=False)
        self.response = httpx.Response(503, content=b'Unavailable')
        await bot.poll_jellyfin()
        self.advance()
        await bot.poll_jellyfin()
        self.channel.send.assert_not_awaited()
        self.advance()
        bot.services.poll_jellyfin = AsyncMock(side_effect=RuntimeError('isolated failure'))
        bot.wait_until_ready = AsyncMock()
        bot.is_closed = Mock(side_effect=[False, True])
        bot.briefing_store.prune = Mock()
        with patch('app.asyncio.sleep', new_callable=AsyncMock), self.assertLogs('splatcloud', 'WARNING'):
            await bot.monitor()
        self.assertEqual(bot.health_history.current(self.now).state, 'reachable')
        bot.briefing_store.prune.assert_called_once_with(self.now)
