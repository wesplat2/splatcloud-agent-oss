import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

import briefing_sources as bs
from app import Memory, SplatcloudBot, Workspace
from briefing import BriefingDestination, BriefingSettings, weather_lines
from gemini_limits import GeminiLimits
from health import HealthLog, active_until, overnight_lines
from jellyfin_health_relay import interrupt
from nextcloud import protected_segment
from test_weather import full_local_day_open_meteo

UTC = timezone.utc
ROME = ZoneInfo("Europe/Rome")
TOKYO = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")


class AuditWeatherRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_dst_complete_open_meteo_does_not_call_met_norway(self):
        for now in (datetime(2026, 3, 29, 7, tzinfo=UTC), datetime(2026, 10, 25, 8, tzinfo=UTC)):
            with self.subTest(now=now):
                calls = []

                def provider(request):
                    calls.append(request.url.host)
                    return httpx.Response(200, json=full_local_day_open_meteo(now))

                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                    source = bs.WeatherSource(
                        http, "Synthetic City", "IT", ROME,
                        coordinates=(1.1, 2.2), met_contact="weather@example.org",
                        weatherapi_key="synthetic-key",
                    )
                    weather = await source.forecast(now)
                self.assertEqual(calls, ["api.open-meteo.com"])
                self.assertEqual((weather.low, weather.high, weather.peak_hourly_precipitation), (20, 20, 0))
                self.assertEqual(weather.calculated, {"low", "high", "peak_hourly_precipitation"})

    async def test_met_extreme_retry_after_and_expires_are_capped_and_user_agent_uses_version(self):
        now = datetime(2026, 12, 2, 6, tzinfo=UTC)
        tick = [1_000.0]
        seen_agents = []

        def payload(stamp):
            return {
                "properties": {
                    "meta": {"updated_at": stamp.isoformat()},
                    "timeseries": [{
                        "time": bs.hour_start(stamp, ROME).isoformat(),
                        "data": {"instant": {"details": {"air_temperature": 11, "wind_speed": 2}}},
                    }],
                },
            }

        calls = 0

        def handler(request):
            nonlocal calls
            if request.url.host != "api.met.no":
                return httpx.Response(400)
            calls += 1
            seen_agents.append(request.headers["user-agent"])
            if calls == 1:
                return httpx.Response(429, headers={"Retry-After": "9999999999"})
            far_future = format_datetime(now + timedelta(days=3650), usegmt=True)
            return httpx.Response(200, json=payload(now + timedelta(hours=24)), headers={"Expires": far_future})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            source = bs.WeatherSource(http, "Synthetic City", "IT", ROME,
                                      coordinates=(1.1, 2.2), met_contact="weather@example.org")
            with (
                patch.dict(os.environ, {"SPLATCLOUD_VERSION": "3.2.3"}),
                patch.object(bs, "time", type("Clock", (), {"monotonic": staticmethod(lambda: tick[0])})),
            ):
                with self.assertRaises(bs.SourceUnavailable):
                    await source.forecast(now)
                self.assertEqual(source.met_next_request, tick[0] + bs.MAX_MET_COOLDOWN)
                tick[0] += bs.MAX_MET_COOLDOWN
                weather = await source.forecast(now + timedelta(hours=24))
                self.assertEqual(weather.temperature, 11)
                self.assertEqual(source.met_next_request, tick[0] + bs.MAX_MET_COOLDOWN)
        self.assertTrue(all(agent.startswith("Splatcloud-Management/3.2.3 ") for agent in seen_agents))
        self.assertTrue(all("3.1.2" not in agent for agent in seen_agents))

    async def test_coordinate_only_weather_fetches_redacts_and_reports_unavailable_on_outage(self):
        now = datetime(2026, 12, 5, 6, 15, tzinfo=UTC)
        online = True

        def handler(request):
            if not online:
                return httpx.Response(503)
            return httpx.Response(200, json=full_local_day_open_meteo(now))

        settings = BriefingSettings.from_env({
            "BRIEFING_ENABLED": "false",
            "WEATHER_LATITUDE": "41.12345",
            "WEATHER_LONGITUDE": "12.54321",
        })
        self.assertTrue(settings.weather_configured)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            source = bs.WeatherSource(http, settings.city, settings.country, settings.zone,
                                      coordinates=settings.weather_coordinates)
            self.assertTrue(source.configured)
            weather = await source.forecast(now)
            self.assertEqual(weather.temperature, 18)
            self.assertNotIn("41.12345", source.redact("lat=41.12345 lon=12.54321"))
            online = False
            source.forecast_cache.clear()
            with self.assertRaises(bs.SourceUnavailable) as err:
                await source.forecast(now)
            self.assertEqual(weather_lines(err.exception, settings.weather_configured), ["Weather data unavailable."])

    def test_merge_weather_prefers_live_provider_and_weatherapi_extracts_precip_mm(self):
        now = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)
        cached = bs.Weather(None, None, 4, 12, (), cached_at=now - timedelta(hours=2), provider="open-meteo")
        live = bs.Weather(10, 9, None, None, (), provider="met")
        merged = bs.merge_weather([cached, live], use_estimates=True)
        self.assertEqual(merged.provider, "met")

        stamp = int(now.timestamp())
        api_data = {
            "location": {"tz_id": ROME.key},
            "forecast": {"forecastday": [{"hour": [
                {"time_epoch": stamp, "temp_c": 12, "wind_kph": 10, "precip_mm": 1.4},
            ]}]},
        }
        parsed = bs.weatherapi_forecast(api_data, now, ROME)
        self.assertEqual(parsed.hours[0].rain_mm, 1.4)


class AuditTimezoneAndSchedulingRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_tokyo_morning_briefing_delivers_during_rome_quiet_hours_and_uses_tokyo_overnight(self):
        # 2026-11-26 07:00 Asia/Tokyo == 2026-11-25 22:00 UTC == 2026-11-25 23:00 Europe/Rome (quiet in Rome).
        tokyo_morning = datetime(2026, 11, 26, 7, 0, tzinfo=TOKYO)
        self.assertIsNone(active_until(tokyo_morning, zone=ROME))
        self.assertIsNotNone(active_until(tokyo_morning, zone=TOKYO))

        config = BriefingSettings.from_env({
            "BRIEFING_ENABLED": "true",
            "BRIEFING_CHANNEL_ID": "20",
            "BRIEFING_TIMEZONE": "Asia/Tokyo",
            "BRIEFING_TIME": "07:00",
        })
        self.assertEqual(config.due_slot(tokyo_morning), tokyo_morning)
        self.assertEqual(config.alert_deadline(tokyo_morning), datetime(2026, 11, 26, 22, 0, tzinfo=TOKYO).astimezone(UTC))

        channel = SimpleNamespace(send=AsyncMock())
        with tempfile.TemporaryDirectory() as root, closing(sqlite3.connect(":memory:")) as db:
            bot = SplatcloudBot(10, "unused", None, Memory(db, 10), Workspace(Path(root) / "ws"), None,
                                "https://cloud.example", briefing_settings=config, clock=lambda: tokyo_morning)
            bot.briefing.news = AsyncMock(return_value=[])
            # Record a check at 22:00 Tokyo the previous night and at 07:00 Tokyo morning.
            bot.health_history.record(datetime(2026, 11, 25, 22, 0, tzinfo=TOKYO).astimezone(UTC), "reachable", 50)
            bot.health_history.record(tokyo_morning.astimezone(UTC), "reachable", 60)
            posted = await bot.briefing.post_due(
                tokyo_morning, AsyncMock(return_value=BriefingDestination(channel, owner_only=True)),
            )
        self.assertTrue(posted)
        embed = channel.send.await_args.kwargs["embed"]
        intel = next(field.value for field in embed.fields if "intelligence" in field.name)
        self.assertIn("22:00 — 🟢 Reachable", intel)
        self.assertIn("07:00 — 🟢 Reachable", intel)

    def test_delay_near_midnight_targets_next_day_slot(self):
        config = BriefingSettings.from_env({
            "BRIEFING_ENABLED": "true",
            "BRIEFING_CHANNEL_ID": "20",
            "BRIEFING_TIMEZONE": "UTC",
            "BRIEFING_TIME": "00:00",
        })
        before_midnight = datetime(2026, 11, 25, 23, 59, 48, tzinfo=UTC)
        self.assertAlmostEqual(config.delay(before_midnight), 12.0, places=2)

    def test_new_york_overnight_lines_render_incident_clock_in_configured_zone(self):
        with closing(sqlite3.connect(":memory:")) as db:
            history = HealthLog(db)
            start = datetime(2026, 11, 25, 2, 0, tzinfo=NEW_YORK).astimezone(UTC)
            history.record(start, "failed", None)
            history.record(start + timedelta(minutes=5), "failed", None)
            history.record(start + timedelta(minutes=10), "reachable", 40)
            morning = datetime(2026, 11, 25, 7, 0, tzinfo=NEW_YORK)
            lines = "\n".join(overnight_lines(history, morning, morning, zone=NEW_YORK))
        self.assertIn("Confirmed 02:05 · recovered 02:10", lines)


class AuditSecurityAndResilienceRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_retry_after_caps_at_one_hour_and_rejects_non_ascii_digits(self):
        clock = [100.0]
        limits = GeminiLimits(clock=lambda: clock[0])
        await limits.observe_response(SimpleNamespace(status_code=429, headers={"Retry-After": "999999999"}))
        self.assertEqual(limits.retry_at, 100.0 + 3_600)

        limits2 = GeminiLimits(clock=lambda: clock[0])
        await limits2.observe_response(SimpleNamespace(status_code=429, headers={"Retry-After": "\u0669\u0669\u0669"}))
        self.assertEqual(limits2.retry_at, 100.0 + 60)

    def test_workspace_isolates_private_namespace_from_owner_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory) / "workspace")
            ns = workspace.root / (".splatcloud-users-" + "a" * 32)
            workspace.private_subtree = ns
            (ns / "999").mkdir(parents=True)
            (ns / "999" / "secret.txt").write_text("other-user")
            workspace.create_file("real.txt", "hello")
            (workspace.root / "escape.txt").symlink_to(ns / "999" / "secret.txt")
            self.assertEqual(workspace.list_files(), "real.txt")
            with self.assertRaises(ValueError):
                workspace.read_file("escape.txt")

    def test_relay_interrupt_handles_none_safely_and_protected_segment_ignores_empty(self):
        interrupt(None)
        with patch.dict(os.environ, {"NEXTCLOUD_BACKUP_DIR_NAME": ""}, clear=False):
            self.assertFalse(protected_segment(""))

    async def test_verify_upload_route_disables_env_proxies(self):
        import verify_upload_route

        seen = {}

        class StopClient:
            def __init__(self, **kwargs):
                seen.update(kwargs)

            async def __aenter__(self):
                raise ValueError("stop")

            async def __aexit__(self, *args):
                return False

        with (
            patch.dict(os.environ, {
                "NEXTCLOUD_URL": "https://cloud.example",
                "NEXTCLOUD_USERNAME": "bot",
                "NEXTCLOUD_APP_PASSWORD": "secret",
            }),
            patch.object(verify_upload_route.httpx, "AsyncClient", StopClient),
            self.assertRaises(SystemExit),
        ):
            await verify_upload_route.main("/Uploads")
        self.assertIs(seen.get("trust_env"), False)


if __name__ == "__main__":
    unittest.main()
