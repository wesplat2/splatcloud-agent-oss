import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree as ET

import discord
import httpx
import httpx2
from google import genai

from app import GEMINI_HTTP_OPTIONS, Memory, SplatcloudBot, Workspace
from briefing import (
    AVAILABILITY_HEADING, NEWS_HEADING, WEATHER_HEADING, Briefing, BriefingConfigError, BriefingDestination,
    BriefingSettings, BriefingStore, BriefingViews, recommendation, select_news,
)
from briefing_sources import NEWS_FEEDS, UTC, Article, ForecastHour, Weather, read_feed, verified_link
from health import HealthLog
from test_app import department_message, gemini_response, ready_bot

NOW = datetime(2026, 11, 25, 6, 0, tzinfo=UTC)
CITY = "Private Test City"
LATITUDE = 47.123456
LONGITUDE = 12.456789


def settings(**overrides):
    return BriefingSettings.from_env({"BRIEFING_CHANNEL_ID": "20", "BRIEFING_ENABLED": "true", **overrides})


def rss_feed(*items):
    channel = ET.SubElement(root := ET.Element("rss"), "channel")
    for title, link, stamp, excerpt in items:
        item = ET.SubElement(channel, "item")
        for name, value in (("title", title), ("link", link), ("pubDate", stamp.isoformat()), ("description", excerpt)):
            ET.SubElement(item, name).text = value
    return httpx.Response(200, content=ET.tostring(root, encoding="utf-8"))


def atom_feed(title, link, stamp):
    atom = "{http://www.w3.org/2005/Atom}"
    entry = ET.SubElement(root := ET.Element(atom + "feed"), atom + "entry")
    ET.SubElement(entry, atom + "link", {"href": link})
    ET.SubElement(entry, atom + "updated").text = stamp.isoformat()
    ET.SubElement(entry, atom + "title").text = title
    ET.SubElement(entry, atom + "category", {"term": "Cloud Server"})
    return httpx.Response(200, content=ET.tostring(root, encoding="utf-8"))


class ScheduleTests(unittest.TestCase):
    def test_default_weekdays_sunday_and_dst(self):
        config = settings()
        summer = config.slot(date(2026, 7, 4))
        winter = config.slot(date(2026, 11, 25))
        sunday = config.slot(date(2026, 11, 29))
        self.assertEqual(summer.strftime("%H:%M %Z"), "07:00 CEST")
        self.assertEqual(summer.astimezone(UTC).hour, 5)
        self.assertEqual(winter.strftime("%H:%M %Z"), "07:00 CET")
        self.assertEqual(winter.astimezone(UTC).hour, 6)
        self.assertEqual(sunday.strftime("%H:%M %Z"), "09:00 CET")
        self.assertIsNone(config.due_slot(NOW - timedelta(seconds=1)))
        self.assertEqual(config.due_slot(NOW + timedelta(minutes=59)), winter)
        self.assertIsNone(config.due_slot(NOW + timedelta(hours=1)))
        self.assertAlmostEqual(config.delay(NOW - timedelta(seconds=10)), 10)

    def test_custom_time_across_dst_gap_and_fold(self):
        config = settings(BRIEFING_SUNDAY_TIME="02:30")
        self.assertEqual(config.slot(date(2026, 3, 29)).strftime("%H:%M %Z"), "03:30 CEST")
        self.assertEqual(config.slot(date(2026, 10, 25)).strftime("%H:%M %Z"), "02:30 CEST")
        self.assertIsNone(config.due_slot(datetime(2026, 10, 25, 1, 30, tzinfo=UTC)))

    def test_late_custom_time_can_catch_up_across_midnight(self):
        config = settings(BRIEFING_TIME="23:45")
        restarted = datetime(2026, 11, 25, 23, 10, tzinfo=UTC)
        self.assertEqual(config.due_slot(restarted), config.slot(date(2026, 11, 25)))

    def test_invalid_config_errors_omit_values(self):
        for overrides in (
            {"BRIEFING_TIMEZONE": CITY}, {"BRIEFING_TIME": CITY}, {"BRIEFING_CHANNEL_ID": CITY},
            {"WEATHER_COUNTRY": CITY}, {"BRIEFING_ENABLED": CITY},
        ):
            with self.assertRaises(BriefingConfigError) as error:
                settings(**overrides)
            self.assertNotIn(CITY, str(error.exception))

    def test_alert_destination_is_optional_and_can_be_configured_by_itself(self):
        fallback = settings(ALERT_CHANNEL_ID=" ")
        self.assertIsNone(fallback.alert_channel_id)
        self.assertEqual(fallback.alert_destination, fallback.channel_id)
        standalone = BriefingSettings.from_env({"ALERT_CHANNEL_ID": "42"})
        self.assertFalse(standalone.enabled)
        self.assertIsNone(standalone.channel_id)
        self.assertEqual(standalone.alert_destination, 42)
        for val in (CITY, "18446744073709551616", "20"):
            with self.assertRaisesRegex(BriefingConfigError, "ALERT_CHANNEL_ID") as error:
                settings(ALERT_CHANNEL_ID=val)
            self.assertNotIn(CITY, str(error.exception))

    def test_obsolete_storage_settings_are_ignored(self):
        self.assertEqual(settings(BRIEFING_LEGACY_CAPACITY_GB="bad", BRIEFING_NEXTCLOUD_SHARED_PATHS="bad"), settings())

    def test_recommendations_use_available_readings(self):
        rain = ForecastHour(NOW, 7, 67, 12)
        self.assertIn("Wear a coat · take an umbrella", recommendation(Weather(8, 6, 3, 15, (rain,))))
        dry = ForecastHour(NOW, 13, 3, 12)
        self.assertIn("Take a jacket", recommendation(Weather(13, 12, 8, 20, (dry,))))
        self.assertIn("No coat or jacket needed", recommendation(Weather(21, 20, 18, 24, ())))
        self.assertIn("unavailable", recommendation(Weather(None, None, None, None, ())))

    def test_selection_prioritizes_fresh_news_and_labels_uncertainty(self):
        apple, rumors, ai = NEWS_FEEDS[:3]
        fresh = Article(ai, "New research", "https://openai.com/index/new", NOW - timedelta(hours=2), "")
        old = Article(apple, "Older hardware release", "https://www.apple.com/newsroom/old",
                      NOW - timedelta(days=2), "")
        rumor = Article(rumors, "A leak suggests a new update", "https://www.macrumors.com/news",
                        NOW - timedelta(hours=4), "")
        expired = Article(apple, "Stale", "https://www.apple.com/newsroom/stale", NOW - timedelta(days=4), "")
        duplicate = Article(ai, fresh.title, fresh.link, NOW - timedelta(hours=5), "")
        self.assertEqual(select_news([old, duplicate, rumor, expired, fresh], NOW), [fresh, rumor, old])
        self.assertEqual(fresh.confidence, "Confirmed")
        self.assertEqual(rumor.confidence, "Rumour / unconfirmed")
        self.assertIsNone(verified_link("https://openai.com@other.example/article", ai.hosts))
        self.assertIsNone(verified_link("https://openai.com.other.example/article", ai.hosts))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_refresh_failure_does_not_block_briefing(self):
        with closing(sqlite3.connect(":memory:")) as db:
            store = BriefingStore(db)
            brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: NOW)
            brief.build_views = AsyncMock(return_value=BriefingViews(discord.Embed(title="Owner"), discord.Embed(title="Shared")))
            channel = SimpleNamespace(send=AsyncMock())
            refresh = AsyncMock(side_effect=TimeoutError)
            with self.assertLogs("splatcloud.briefing", "WARNING"):
                self.assertTrue(await brief.post_due(NOW, AsyncMock(return_value=BriefingDestination(channel, False)),
                                                     refresh_health=refresh))
            channel.send.assert_awaited_once()
            self.assertEqual(channel.send.await_args.kwargs["embed"].title, "Shared")
            self.assertEqual(store.get(NOW).delivery_status, "confirmed")

    async def test_expired_catchup_after_channel_lookup_leaves_archive_without_send_claim(self):
        with closing(sqlite3.connect(":memory:")) as db:
            now = NOW + timedelta(minutes=59)
            store = BriefingStore(db)
            brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: now)
            brief.build_views = AsyncMock(return_value=BriefingViews(discord.Embed(title="Owner"), discord.Embed(title="Shared")))
            channel = SimpleNamespace(send=AsyncMock())

            async def resolve(_channel_id):
                nonlocal now
                now = NOW + timedelta(hours=1)
                return BriefingDestination(channel, True)

            self.assertFalse(await brief.post_due(now, resolve))
            self.assertEqual(store.get(now).delivery_status, "pending")
            self.assertFalse(store.has_claim(NOW.date()))
            channel.send.assert_not_awaited()

    async def test_persistent_claim_survives_restart_and_uncertain_send(self):
        with tempfile.TemporaryDirectory() as directory:
            db_file = Path(directory) / "memory.db"
            channel = SimpleNamespace(send=AsyncMock(side_effect=TimeoutError))
            resolve = AsyncMock(return_value=BriefingDestination(channel, owner_only=True))
            with closing(sqlite3.connect(db_file)) as db:
                store = BriefingStore(db)
                brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: NOW)
                brief.build_views = AsyncMock(return_value=BriefingViews(discord.Embed(title="test preview"), discord.Embed(title="safe")))
                with self.assertRaises(TimeoutError):
                    await brief.post_due(NOW, resolve)
                self.assertTrue(store.has_claim(date(2026, 11, 25)))
                self.assertEqual(store.get(NOW).delivery_status, "uncertain")
                Memory(db).clear_public(10, 20)
            with closing(sqlite3.connect(db_file)) as db:
                store = BriefingStore(db)
                brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: NOW)
                brief.build_views = AsyncMock(return_value=BriefingViews(discord.Embed(title="test preview"), discord.Embed(title="safe")))
                self.assertFalse(await brief.post_due(NOW + timedelta(minutes=5), resolve))
                brief.build_views.assert_not_awaited()
                self.assertEqual(store.get(NOW).delivery_status, "uncertain")
            channel.send.assert_awaited_once()
            self.assertEqual(channel.send.await_args.kwargs["nonce"], "briefing-2026-11-25")

    async def test_concurrent_instances_share_one_send_and_next_day_is_independent(self):
        with tempfile.TemporaryDirectory() as directory:
            db_file = Path(directory) / "memory.db"
            with closing(sqlite3.connect(db_file)) as db_a, closing(sqlite3.connect(db_file)) as db_b:
                now = NOW
                a, b = [Briefing(settings(), BriefingStore(db), None, None, None, HealthLog(db), str,
                                 owner_id=10, clock=lambda: now)
                        for db in (db_a, db_b)]

                async def build(title, *_args, **_kwargs):
                    await asyncio.sleep(0)
                    return BriefingViews(discord.Embed(title=title), discord.Embed(title="safe"))

                a.build_views = lambda *args, **kwargs: build("First generated", *args, **kwargs)
                b.build_views = lambda *args, **kwargs: build("Second generated", *args, **kwargs)
                channel = SimpleNamespace(send=AsyncMock())
                resolve = AsyncMock(return_value=BriefingDestination(channel, owner_only=True))
                results = await asyncio.gather(a.post_due(NOW, resolve), b.post_due(NOW, resolve))
                self.assertEqual(sorted(results), [False, True])
                saved = a.store.get(NOW)
                self.assertEqual(saved.embed.title, "First generated")
                self.assertEqual(channel.send.await_args.kwargs["embed"].to_dict(), saved.embed.to_dict())
                self.assertEqual(saved.delivery_status, "confirmed")
                now = NOW + timedelta(days=1)
                self.assertTrue(await b.post_due(now, resolve))
                self.assertEqual(channel.send.await_count, 2)

    async def test_archive_is_committed_before_lookup_and_reused_when_delivery_becomes_available(self):
        with tempfile.TemporaryDirectory() as directory:
            db_file = Path(directory) / "memory.db"
            day = date(2026, 11, 25)
            original = discord.Embed(
                title="☀️ Splatcloud Daily Briefing", description="Wednesday, 25 November 2026\nMorning edition · 07:00 CET",
                colour=discord.Colour.orange(), timestamp=NOW,
            )
            original.add_field(name="🌦️ Weather", value="6°C · **Jacket**", inline=False)
            original.add_field(name="💻 Technology news", value="[Source](<https://example.com/story>)", inline=False)
            original.add_field(name="🖥️ Splatcloud intelligence", value="07:00 — 🟢 Reachable", inline=False)
            original.set_footer(text="Prepared by Splatcloud Management™")

            async def unavailable(_channel):
                with closing(sqlite3.connect(db_file)) as reader:
                    store = BriefingStore(reader)
                    self.assertFalse(store.has_claim(day))
                    saved = store.get(NOW, day)
                    self.assertEqual(saved.delivery_status, "pending")
                    self.assertEqual(saved.embed.to_dict(), original.to_dict())
                return None

            with closing(sqlite3.connect(db_file)) as db:
                store = BriefingStore(db)
                brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: NOW)
                brief.build_views = AsyncMock(return_value=BriefingViews(original, discord.Embed(title="safe")))
                self.assertFalse(await brief.post_due(NOW, unavailable))
                brief.build_views.assert_awaited_once()

            resumed = NOW + timedelta(minutes=5)

            async def deliver(**message):
                with closing(sqlite3.connect(db_file)) as reader:
                    store = BriefingStore(reader)
                    self.assertTrue(store.has_claim(day))
                    self.assertEqual(store.get(resumed, day).delivery_status, "uncertain")
                self.assertEqual(message["embed"].to_dict(), original.to_dict())

            with closing(sqlite3.connect(db_file)) as db:
                store = BriefingStore(db)
                brief = Briefing(settings(), store, None, None, None, HealthLog(db), str,
                                 owner_id=10, clock=lambda: resumed)
                brief.build_views = AsyncMock(side_effect=AssertionError("Archived report must be reused"))
                channel = SimpleNamespace(send=AsyncMock(side_effect=deliver))
                self.assertTrue(await brief.post_due(resumed, AsyncMock(return_value=BriefingDestination(channel, owner_only=True))))
                brief.build_views.assert_not_awaited()
                self.assertEqual(store.get(resumed, day).delivery_status, "confirmed")
                self.assertEqual(store.get(resumed, day).embed.to_dict(), original.to_dict())

    async def test_scheduled_delivery_labels_an_outage_missing_from_the_archived_snapshot(self):
        with closing(sqlite3.connect(":memory:")) as db:
            now = NOW
            history = HealthLog(db)
            store = BriefingStore(db)
            brief = Briefing(settings(), store, None, None, None, history, str, owner_id=10, clock=lambda: now)
            original = discord.Embed(title="First failed check · unconfirmed")
            brief.build_views = AsyncMock(return_value=BriefingViews(original, discord.Embed(title="safe")))
            history.record(now, "failed", None)
            self.assertFalse(await brief.post_due(now, AsyncMock(return_value=None)))

            now += timedelta(minutes=5)
            self.assertIsNotNone(history.record(now, "failed", None))
            channel = SimpleNamespace(send=AsyncMock())
            self.assertTrue(await brief.post_due(now, AsyncMock(return_value=BriefingDestination(channel, owner_only=True))))
            sent = channel.send.await_args.kwargs
            self.assertIn("<@10> 🔴 A confirmed Splatcloud outage is ongoing as of delivery.", sent["content"])
            self.assertEqual(sent["allowed_mentions"].to_dict(), {"users": [10], "parse": []})
            self.assertEqual(sent["embed"].to_dict(), original.to_dict())
            self.assertEqual(store.get(now).embed.to_dict(), original.to_dict())
            brief.build_views.assert_awaited_once()

    async def test_pre_archive_delivery_claim_still_prevents_scheduled_delivery(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE briefing_deliveries (local_date TEXT PRIMARY KEY)")
            db.execute("INSERT INTO briefing_deliveries VALUES ('2026-11-25')")
            db.commit()
            store = BriefingStore(db)
            brief = Briefing(settings(), store, None, None, None, HealthLog(db), str, owner_id=10, clock=lambda: NOW)
            brief.build_views = AsyncMock(side_effect=AssertionError("Already claimed"))
            resolve = AsyncMock()
            self.assertFalse(await brief.post_due(NOW, resolve))
            self.assertIsNone(store.get(NOW))
            resolve.assert_not_awaited()

    async def test_owner_manual_preview_works_while_schedule_is_disabled(self):
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as db:
            workspace = Workspace(Path(directory) / "workspace")
            bot = SplatcloudBot(10, "test-model", None, Memory(db), workspace, None, "",
                                briefing_settings=settings(BRIEFING_ENABLED="false"))
            bot.briefing.build = AsyncMock(return_value=discord.Embed(title="test preview"))
            async with bot:
                await bot.setup_hook()
                self.assertIsNone(bot.briefing_task)
                other = department_message("!briefing", owner_id=11)
                await ready_bot(bot).on_message(other)
                other.private_reply.assert_not_awaited()
                owner = department_message("!briefing")
                await ready_bot(bot).on_message(owner)
                self.assertEqual(owner.private_reply.await_args.kwargs["embed"].title, "test preview")
                bot.briefing.build.assert_awaited_once()
                self.assertEqual(db.execute("SELECT count(*) FROM briefing_deliveries").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM briefing_archive").fetchone()[0], 0)

    async def test_setup_starts_one_scheduler_and_shutdown_cancels_it(self):
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as db:
            workspace = Workspace(Path(directory) / "workspace")
            bot = SplatcloudBot(10, "test-model", None, Memory(db), workspace, None, "",
                                briefing_settings=settings())
            started = asyncio.Event()

            async def schedule():
                started.set()
                await asyncio.Future()

            bot.schedule_briefing = schedule
            async with bot:
                await bot.setup_hook()
                task = bot.briefing_task
                await bot.setup_hook()
                self.assertIs(bot.briefing_task, task)
                await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(task.cancelled())


class ArchiveCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.now = NOW + timedelta(hours=17)
        self.bot = SplatcloudBot(10, "unused", None, Memory(self.db), Workspace(directory / "workspace"),
                                None, "", briefing_settings=settings(BRIEFING_ENABLED="false"), clock=lambda: self.now)
        self.store = self.bot.briefing_store

    async def test_retrieval_is_owner_only_silent_and_read_only(self):
        earlier = date(2026, 11, 24)
        latest = date(2026, 11, 25)
        early = discord.Embed(title="Earlier edition", colour=discord.Colour.orange())
        original = discord.Embed(title="Latest edition", description="Original date and formatting")
        original.add_field(name="Infrastructure", value="🔴 Incident · <@10> @everyone", inline=False)
        self.store.save(earlier, NOW - timedelta(days=1), early)
        self.store.save(latest, NOW, original)
        self.assertTrue(self.store.claim(latest))
        self.store.record_attempt_result(latest, True)
        self.bot.health_history.record(self.now - timedelta(minutes=5), "failed", None)
        incident = self.bot.health_history.record(self.now, "failed", None).incident
        db_changes = self.db.total_changes
        self.bot.briefing.build = AsyncMock(side_effect=AssertionError("Archive lookup must not generate a briefing"))
        self.bot.nextcloud_status = AsyncMock(side_effect=AssertionError("Archive lookup must not check Nextcloud"))

        for command, embed, status in (
            ("!briefing last", original, "confirmed"), ("!briefing 2026-11-24", early, "pending"),
        ):
            visitor = department_message(command, owner_id=11)
            await ready_bot(self.bot).on_message(visitor)
            visitor.private_reply.assert_not_awaited()

            owner = department_message(command)
            owner.channel.typing = Mock(side_effect=AssertionError("Archive lookup must not start typing"))
            await ready_bot(self.bot).on_message(owner)
            result = owner.private_reply.await_args
            self.assertEqual(result.kwargs["embed"].to_dict(), embed.to_dict())
            self.assertIn(f"Delivery {status}", result.args[0])
            self.assertEqual(result.kwargs["allowed_mentions"].to_dict(), {"parse": []})
            self.assertTrue(result.kwargs["silent"])
            owner.channel.typing.assert_not_called()

        self.assertEqual(self.db.total_changes, db_changes)
        self.assertIsNone(self.db.execute("SELECT owner_notified_at FROM nextcloud_incidents WHERE id = ?",
                                         (incident.id,)).fetchone()[0])
        self.bot.briefing.build.assert_not_awaited()
        self.bot.nextcloud_status.assert_not_awaited()

    async def test_missing_invalid_or_corrupt_archive_reports_clearly(self):
        for command, explanation in (
            ("!briefing last", "No archived morning briefings"),
            ("!briefing 2026-11-25", "No archived morning briefing for 2026-11-25"),
            ("!briefing 2026-02-29", "Use `!briefing last` or `!briefing YYYY-MM-DD`"),
            ("!briefing 20261125", "Use `!briefing last` or `!briefing YYYY-MM-DD`"),
        ):
            with self.subTest(command=command):
                owner = department_message(command)
                await ready_bot(self.bot).on_message(owner)
                self.assertIn(explanation, owner.private_reply.await_args.args[0])
                self.assertTrue(owner.private_reply.await_args.kwargs["silent"])
        with self.db:
            self.db.execute("INSERT INTO briefing_archive(local_date, report_at, embed_json) VALUES (?, ?, ?)",
                            ("2026-11-25", int(NOW.timestamp()), "unreadable payload"))
        owner = department_message("!briefing last")
        with self.assertLogs("splatcloud", level="WARNING") as logs:
            await ready_bot(self.bot).on_message(owner)
        self.assertIn("could not be read", owner.private_reply.await_args.args[0])
        self.assertNotIn("unreadable payload", "".join(logs.output))

    async def test_expired_editions_are_hidden_then_removed_without_pruning_claims(self):
        stale = self.now - timedelta(days=31)
        boundary = self.now - timedelta(days=30)
        stale_day, boundary_day = stale.date(), boundary.date()
        self.store.save(stale_day, stale, discord.Embed(title="Expired edition"))
        self.store.save(boundary_day, boundary, discord.Embed(title="Edition within retention"))
        self.assertTrue(self.store.claim(stale_day))
        self.store.record_attempt_result(stale_day, True)
        owner = department_message(f"!briefing {stale_day.isoformat()}")
        await ready_bot(self.bot).on_message(owner)
        self.assertIn("No archived morning briefing", owner.private_reply.await_args.args[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM briefing_archive").fetchone()[0], 2)

        with (
            patch.object(self.bot, "wait_until_ready", new_callable=AsyncMock),
            patch.object(self.bot, "is_closed", side_effect=[False, True]),
            patch("app.asyncio.sleep", new_callable=AsyncMock),
        ):
            await self.bot.monitor()
        self.assertEqual(self.db.execute("SELECT count(*) FROM briefing_archive").fetchone()[0], 1)
        self.assertEqual(self.store.get(self.now).embed.title, "Edition within retention")
        self.assertTrue(self.store.has_claim(stale_day))

    async def test_retrieval_works_without_automatic_briefing_configuration(self):
        self.store.save(date(2026, 11, 25), NOW, discord.Embed(title="Earlier saved edition"))
        bot = SplatcloudBot(10, "unused", None, Memory(self.db), self.bot.workspace, None, "", clock=lambda: self.now)
        owner = department_message("!briefing last")
        await ready_bot(bot).on_message(owner)
        self.assertIsNone(bot.briefing)
        self.assertEqual(owner.private_reply.await_args.kwargs["embed"].title, "Earlier saved edition")


class BriefingIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def init_storage(self):
        return self.enterContext(closing(sqlite3.connect(":memory:")))

    def provider(self, request, calls):
        url = request.url
        calls.append(url.host)
        if url.host == "geocoding-api.open-meteo.com":
            self.assertEqual(url.params["name"], CITY)
            self.assertEqual(url.params["countryCode"], "IT")
            return httpx.Response(200, json={"results": [
                {"name": CITY, "latitude": 3, "longitude": 8, "country_code": "US", "population": 10 ** 6},
                {"name": CITY, "latitude": LATITUDE, "longitude": LONGITUDE, "country_code": "IT"},
            ]})
        if url.host == "api.open-meteo.com":
            self.assertEqual(float(url.params["latitude"]), LATITUDE)
            self.assertEqual(float(url.params["longitude"]), LONGITUDE)
            self.assertEqual(url.params["timeformat"], "unixtime")
            return httpx.Response(200, json={
                "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "Europe/Rome",
                "private_metadata": "private timezone",
                "current": {"time": int(NOW.timestamp()), "temperature_2m": 8, "apparent_temperature": 5,
                            "relative_humidity_2m": 74, "wind_speed_10m": 8},
                "daily": {"time": [int((NOW - timedelta(hours=7)).timestamp())],
                          "temperature_2m_min": [3], "temperature_2m_max": [15],
                          "precipitation_probability_max": [65]},
                "hourly": {"time": [int((NOW + timedelta(hours=i)).timestamp()) for i in range(7)],
                           "temperature_2m": [8, 9, 10, 12, 14, 15, 16],
                           "precipitation_probability": [0, 65, 10, 10, 10, 10, 10],
                           "wind_speed_10m": [12, 13, 15, 14, 12, 12, 12]},
            })
        self.assertNotIn("Authorization", request.headers)
        if url.host == "www.apple.com":
            return rss_feed(("Apple adds a new developer tool", "https://www.apple.com/newsroom/story/?utm_source=abc",
                             NOW - timedelta(hours=1), "The developer tool is available now."))
        if url.host == "feeds.macrumors.com":
            return rss_feed((f"Rumour about a product near {CITY}", "https://www.macrumors.com/new-rumour/",
                             NOW - timedelta(hours=2), f"Reported from {CITY} at {LATITUDE:.7f}, {LONGITUDE}."))
        if url.host == "openai.com":
            return rss_feed(("Article with a private URL", "https://openai.com/index/private-test-city/",
                             NOW - timedelta(hours=3), "This article should be skipped."),
                            ("Untrusted link", "https://other.example/tracker/", NOW - timedelta(hours=1), "bad"))
        return httpx.Response(503, text=f"Provider error {CITY}")

    async def test_atom_source_with_only_updated_date_has_a_distinct_label(self):
        db = self.init_storage()
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(lambda request: atom_feed(
            "Apple announces an update", "https://www.apple.com/newsroom/story/", NOW - timedelta(hours=2),
        ))))
        articles = await read_feed(http, NEWS_FEEDS[0])
        self.assertTrue(articles[0].updated_only)
        brief = Briefing(settings(), BriefingStore(db), http, None, None, HealthLog(db), str, owner_id=10)
        lines = await brief.news_lines([articles], NOW)
        self.assertIn("updated 25 Nov", lines[0].render())

    async def test_full_embed_privacy_source_links_and_gemini_fallback(self):
        db = self.init_storage()
        destinations, ai_requests = [], []
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: self.provider(request, destinations),
        )))

        def generation(request):
            ai_requests.append(request.content.decode())
            body = json.loads(request.content)
            self.assertNotIn("tools", body)
            actual = json.loads(body["contents"][0]["parts"][0]["text"])
            self.assertEqual(len(actual), 2)
            self.assertEqual(set(actual[0]), {"title", "excerpt"})
            for private in (CITY, str(LATITUDE), str(LONGITUDE), "status.hetzner.com", "maintenance"):
                self.assertNotIn(private, ai_requests[-1])
            return gemini_response({"text": json.dumps([
                "The developer tool is available now.", "A fabricated product date is 2027.",
            ])})

        gemini_http = await self.enterAsyncContext(httpx2.AsyncClient(transport=httpx2.MockTransport(generation)))
        model = self.enterContext(genai.Client(
            api_key="fake-test-key", vertexai=False,
            http_options=GEMINI_HTTP_OPTIONS.model_copy(update={"httpx_async_client": gemini_http}),
        ))
        ai = await self.enterAsyncContext(model.aio)
        history = HealthLog(db)
        for minutes in range(0, 541, 5):
            history.record(NOW - timedelta(minutes=minutes), "reachable", 37)
        config = settings(WEATHER_CITY=CITY, WEATHER_COUNTRY="IT")
        brief = Briefing(config, BriefingStore(db), http, ai, "gemini-flash-latest", history, str, owner_id=10)
        with self.assertNoLogs("splatcloud", level="INFO"), self.assertLogs("httpx", level="INFO") as http_logs:
            embed = await brief.build(NOW, slot=config.slot(NOW.astimezone(config.zone).date()))
            await brief.build(NOW)
        for line in http_logs.output:
            for private in ("open-meteo", CITY, str(LATITUDE), str(LONGITUDE)):
                self.assertNotIn(private, line)
        output = json.dumps(embed.to_dict(), ensure_ascii=False)
        self.assertEqual(embed.title, "☀️ Splatcloud Daily Briefing")
        self.assertTrue(embed.description.startswith("Wednesday, 25 November 2026\nMorning edition · 07:00 CET"))
        self.assertEqual(embed.footer.text, "Prepared by Splatcloud Management™")
        for text in ("Feels like 5°C", "Low 3°C", "High 15°C", "peak hourly precipitation chance today 65%",
                     "Precipitation 65%", "Wind 12 km/h", "take an umbrella",
                     "Confirmed", "Rumour / unconfirmed", "The developer tool is available now.",
                     "https://www.apple.com/newsroom/story/", "🟢 Splatcloud reachable", "07:00 — 🟢 Reachable",
                     "**Problems during the night:** None detected", "**Monitoring coverage:** 100%",
                     "**Current latency:** 37 ms"):
            self.assertIn(text, output)
        for private in (CITY, str(LATITUDE), str(LONGITUDE), "other.example", "utm_source",
                        "private-test-city", "private timezone", "A fabricated product date", "**Confirmed incidents:**"):
            self.assertNotIn(private, output)
        self.assertEqual(len(ai_requests), 1)
        self.assertEqual(destinations.count("geocoding-api.open-meteo.com"), 1)
        self.assertEqual(destinations.count("api.open-meteo.com"), 2)
        self.assertNotIn("status.hetzner.com", destinations)
        self.assertNotIn("api.github.com", destinations)

    async def test_every_source_unavailable_still_builds_embed_without_gemini(self):
        db = self.init_storage()
        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(503, text=CITY),
        )))
        ai = SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock()))
        brief = Briefing(settings(WEATHER_CITY=CITY), BriefingStore(db), http, ai, "test-model",
                         HealthLog(db), str, owner_id=10)
        result = await brief.build(NOW)
        values = [field.value for field in result.fields]
        self.assertIn("Weather data unavailable.", result.description)
        self.assertIn("Technology news feeds unavailable.", result.description)
        fields = "\n".join(values)
        self.assertIn("⚪ Splatcloud status unknown", fields)
        self.assertIn("**Monitoring coverage:** 0%", fields)
        self.assertIn("**Problems during the night:** Unknown · incomplete coverage", fields)
        self.assertNotIn("None detected", fields)
        self.assertNotIn(CITY, json.dumps(result.to_dict(), ensure_ascii=False))
        ai.models.generate_content.assert_not_awaited()


class SharedBriefingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.history = HealthLog(self.db)
        self.store = BriefingStore(self.db)
        self.briefing = Briefing(
            settings(WEATHER_CITY=CITY, WEATHER_COUNTRY="IT"), self.store, None, None, None,
            self.history, lambda text: text.replace("synthetic credential", "[redacted]"),
            owner_id=10, clock=lambda: NOW,
        )
        weather = Weather(8, 6, 3, 15, (ForecastHour(NOW, 7, 67, 12),))
        self.briefing.weather.forecast = AsyncMock(return_value=weather)
        self.briefing.weather.coordinates = LATITUDE, LONGITUDE
        self.briefing.news = AsyncMock(return_value=[[]])
        self.briefing.news_lines = AsyncMock(return_value=[
            f"Public technology news mentioning {CITY} {LATITUDE} synthetic credential",
        ])

    async def test_shared_post_and_archive_are_the_same_safe_edition(self):
        self.history.record(NOW - timedelta(minutes=15), "failed", 80)
        self.history.record(NOW - timedelta(minutes=10), "failed", 90)
        self.history.record(NOW, "reachable", 733)
        channel = SimpleNamespace(send=AsyncMock())
        resolve = AsyncMock(return_value=BriefingDestination(channel, owner_only=False))
        self.assertTrue(await self.briefing.post_due(NOW, resolve))
        public = channel.send.await_args.kwargs["embed"]
        self.assertEqual(public.to_dict(), self.store.get(NOW, shared=True).embed.to_dict())
        values = {field.name: field.value for field in public.fields}
        self.assertEqual(set(values), {AVAILABILITY_HEADING})
        self.assertIn(WEATHER_HEADING, public.description)
        self.assertIn(NEWS_HEADING, public.description)
        self.assertIn("Wear a coat", public.description)
        self.assertIn("Precipitation 67%", public.description)
        self.assertIn("Public technology news", public.description)
        self.assertEqual(values[AVAILABILITY_HEADING], "🟢 Available")
        forbidden = (CITY, str(LATITUDE), str(LONGITUDE), "synthetic credential", "733 ms", "Monitoring coverage",
                     "Confirmed incidents", "Estimated downtime", "Current latency", "CET")
        for text in forbidden:
            self.assertNotIn(text, str(public.to_dict()))
        owner = self.store.get(NOW).embed
        self.assertIn("733 ms", str(owner.to_dict()))
        self.assertIn("Confirmed incidents", str(owner.to_dict()))
        self.assertIsNone(channel.send.await_args.kwargs["content"])
        self.briefing.weather.forecast.assert_awaited_once()

    async def test_simplified_status_has_no_incident_or_unconfirmed_detail(self):
        self.assertEqual(self.briefing.availability(NOW), "⚪ Status unknown")
        self.history.record(NOW, "failed", 17)
        self.assertEqual(self.briefing.availability(NOW), "⚪ Status unknown")
        next_slot = NOW + timedelta(minutes=5)
        self.history.record(next_slot, "failed", 19)
        self.assertEqual(self.briefing.availability(next_slot), "🔴 Unavailable")
        self.assertEqual(self.briefing.availability(next_slot + timedelta(minutes=20)), "⚪ Status unknown")

    async def test_legacy_unpaired_archive_cannot_be_delivered_to_shared_destination(self):
        self.store.save(NOW.date(), NOW, discord.Embed(title="Private legacy payload"))
        channel = SimpleNamespace(send=AsyncMock())
        self.assertFalse(await self.briefing.post_due(
            NOW, AsyncMock(return_value=BriefingDestination(channel, owner_only=False)),
        ))
        channel.send.assert_not_awaited()
        self.assertFalse(self.store.has_claim(NOW.date()))
        self.briefing.weather.forecast.assert_not_awaited()
        self.assertEqual(self.store.get(NOW).embed.title, "Private legacy payload")

    async def test_transactional_archive_migration_preserves_legacy_but_never_projects_it(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("""CREATE TABLE briefing_archive (
                local_date TEXT PRIMARY KEY, report_at INTEGER NOT NULL, embed_json TEXT NOT NULL
            )""")
            db.execute("INSERT INTO briefing_archive VALUES (?, ?, ?)",
                       (NOW.date().isoformat(), int(NOW.timestamp()), json.dumps({"title": "Owner historical"})))
            db.commit()
            store = BriefingStore(db)
            earlier = NOW - timedelta(days=1)
            store.save(earlier.date(), earlier, discord.Embed(title="Owner paired"), shared=discord.Embed(title="Shared"))
            self.assertEqual(store.get(NOW).embed.title, "Owner historical")
            self.assertIsNone(store.get(NOW, NOW.date(), shared=True))
            self.assertEqual(store.get(NOW, shared=True).embed.title, "Shared")


class NewsLayoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.store = BriefingStore(self.db)
        self.history = HealthLog(self.db)
        self.brief = Briefing(settings(), self.store, None, None, None, self.history, str, owner_id=10,
                              clock=lambda: NOW)
        self.brief.weather.forecast = AsyncMock(return_value=Weather(
            11, 9, 4, 15, tuple(ForecastHour(NOW + timedelta(hours=i), 9, 50, 12) for i in range(6)),
        ))
        self.brief.news = AsyncMock(return_value=[[]])

    def stories(self):
        from briefing import NewsStory

        return [
            NewsStory("Tech · Reported", f"Headline {i}", f"https://arstechnica.com/article/{i}",
                      f"Publisher {i}", f"This is summary {i}.")
            for i in range(1, 6)
        ]

    async def test_continuous_uniform_spacing_for_owner_shared_and_preview(self):
        self.brief.news_lines = AsyncMock(return_value=self.stories())
        scheduled = await self.brief.build_views(NOW, slot=NOW)
        manual = await self.brief.build_views(NOW)
        for embed in (scheduled.owner, scheduled.shared, manual.owner, manual.shared):
            body = embed.description.split(f"**{NEWS_HEADING}**\n", 1)[1]
            self.assertEqual(len(body.split("\n\n")), 5)
            for i, item in enumerate(body.split("\n\n"), 1):
                self.assertIn(f"[Headline {i}](<https://arstechnica.com/article/{i}>)", item)
                self.assertIn(f"(Publisher {i})\nThis is summary {i}.", item)
                self.assertIn("**Tech · Reported**", item)
            self.assertNotIn("\n\n\n", body)
            self.assertNotIn("\u200b", body)
            self.assertTrue(all(field.name != NEWS_HEADING for field in embed.fields))

    async def test_pathologically_long_urls_headlines_and_summaries_retain_every_article(self):
        from briefing import NewsStory, width

        stories = [
            NewsStory("NVIDIA · Rumour / unconfirmed", "🚀" * 145 + " *** long [title]",
                      "https://blogs.nvidia.com/blog/" + "🟢" * 282 + str(i),
                      f"Publisher {i} · updated 25 Nov (older)", "$**" * 250 + " extra summary")
            for i in range(1, 6)
        ]
        self.brief.weather.forecast = AsyncMock(return_value=Weather(
            -10, -21, -25, -11, tuple(ForecastHour(
                NOW + timedelta(hours=i), -10, None, 30, rain_mm=0.8, snow_chance=69,
                origins={"temperature": "open-meteo", "wind": "met", "rain_mm": "met", "snow_chance": "weatherapi"},
            ) for i in range(6)), day_rain=65, day_snow=70, peak_hourly_precipitation=95, issued_at=NOW,
            origins={"temperature": "open-meteo", "feels_like": "met", "low": "met", "high": "met",
                     "day_rain": "weatherapi", "day_snow": "weatherapi", "peak_hourly_precipitation": "open-meteo"},
            calculated=frozenset(("feels_like", "low", "high")),
        ))
        self.brief.news_lines = AsyncMock(return_value=stories)
        views = await self.brief.build_views(NOW, slot=NOW)
        for embed in (views.owner, views.shared):
            self.assertLessEqual(width(embed.description), 4096)
            self.assertLessEqual(len(embed.fields), 25)
            self.assertLessEqual(width(embed.title), 256)
            self.assertLessEqual(width(embed.footer.text), 2048)
            for field in embed.fields:
                self.assertLessEqual(width(field.name), 256)
                self.assertLessEqual(width(field.value), 1024)
            total = width(embed.title) + width(embed.description) + width(embed.footer.text)
            total += sum(width(field.name) + width(field.value) for field in embed.fields)
            self.assertLessEqual(total, 6000)
            payload = str(embed.to_dict())
            self.assertEqual(payload.count("Rain — · Snow 69% (WA) · Amount 0.8 mm (MET)"), 6)
            self.assertIn("peak hourly precipitation chance today 95% (OM)", payload)
            self.assertIn("MET Norway", payload)
            self.assertIn("Weather data by Open-Meteo", payload)
            self.assertIn("WeatherAPI.com", payload)
            self.assertNotIn("More details omitted", payload)
            body = embed.description.split(f"**{NEWS_HEADING}**\n", 1)[1]
            self.assertEqual(len(body.split("\n\n")), 5)
            for i, item in enumerate(body.split("\n\n"), 1):
                self.assertIn(f"<{stories[i - 1].link}>", item)
                self.assertIn(f"Publisher {i} · updated 25 Nov (older)", item)
                self.assertIn("NVIDIA · Rumour / unconfirmed", item)
                self.assertIn("…", item)
        self.assertIn("clothing recommendations", str(views.owner.to_dict()))

    async def test_old_archive_json_keeps_original_field_spacing(self):
        original = discord.Embed(title="Historical", description="Old title and time")
        original.add_field(name=NEWS_HEADING, value="Article one\nArticle two", inline=False)
        original.add_field(name="\u200b", value="Article three", inline=False)
        older = NOW - timedelta(days=1)
        self.store.save(older.date(), older, original, shared=original)
        saved = self.db.execute("SELECT embed_json, shared_embed_json FROM briefing_archive").fetchone()
        self.brief.news_lines = AsyncMock(return_value=self.stories())
        channel = SimpleNamespace(send=AsyncMock())
        self.assertTrue(await self.brief.post_due(
            NOW, AsyncMock(return_value=BriefingDestination(channel, owner_only=False)),
        ))
        self.assertEqual(self.store.get(NOW, older.date()).embed.to_dict(), original.to_dict())
        self.assertEqual(self.store.get(NOW, older.date(), shared=True).embed.to_dict(), original.to_dict())
        self.assertEqual(self.db.execute("SELECT embed_json, shared_embed_json FROM briefing_archive WHERE local_date=?",
                                         (older.date().isoformat(),)).fetchone(), saved)
        self.assertIn("\n\n**Tech · Reported**", channel.send.await_args.kwargs["embed"].description)
