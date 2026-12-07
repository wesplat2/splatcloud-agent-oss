import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

import discord

from app import Memory, SplatcloudBot, Workspace
from briefing import BriefingDestination, BriefingSettings, recommendation, weather_lines
from briefing_sources import (
    FORECAST_URL, GEOCODING_URL, ForecastHour, SourceUnavailable, Weather, WeatherSource,
    day_bounds, hour_start, merge_weather, met_forecast, read_forecast, weatherapi_forecast,
)
from test_app import department_message, ready_bot

NOW = datetime(2026, 11, 27, 6, tzinfo=timezone.utc)
CITY = 'Synthetic private location'
ZONE = ZoneInfo('Europe/Rome')


def forecast_data():
    stamp = int(NOW.timestamp())
    return {
        'current': {'time': stamp, 'temperature_2m': 13, 'apparent_temperature': 11},
        'daily': {'time': [int(day_bounds(NOW.astimezone(ZONE).date(), ZONE)[0].timestamp())], 'temperature_2m_min': [9], 'temperature_2m_max': [16]},
        'hourly': {'time': [stamp + 3600, stamp + 86400], 'temperature_2m': [14, 15],
                   'precipitation_probability': [None, None]},
    }


class WeatherTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_transient_geocoding_with_sanitized_logs(self):
        paths = []

        def provider(request):
            paths.append(request.url.path)
            if request.url.path == '/v1/forecast':
                return httpx.Response(200, json=forecast_data())
            if paths.count('/v1/search') == 1:
                return httpx.Response(503, text=CITY)
            return httpx.Response(200, json={'results': [
                {'name': CITY, 'country_code': 'IT', 'latitude': 1.1, 'longitude': 2.2},
            ]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            with patch('briefing_sources.asyncio.sleep'), self.assertLogs('splatcloud.weather', level='WARNING') as logs:
                weather = await WeatherSource(http, CITY, 'IT', ZONE).forecast(NOW)
        self.assertEqual(paths, ['/v1/search', '/v1/search', '/v1/forecast'])
        self.assertEqual(weather.temperature, 13)
        self.assertIn('geocoding attempt 1 failed (http_503)', logs.output[0])
        self.assertNotIn(CITY, '\n'.join(logs.output))

    async def test_fallback_labels_recent_forecast_and_withholds_current_conditions(self):
        online = True
        calls = []

        def provider(request):
            calls.append(request.url.path)
            if str(request.url).startswith(GEOCODING_URL):
                return httpx.Response(200, json={'results': [
                    {'name': CITY, 'country_code': 'IT', 'latitude': 1.1, 'longitude': 2.2},
                ]})
            self.assertTrue(str(request.url).startswith(FORECAST_URL))
            if not online:
                raise httpx.ReadTimeout(CITY)
            return httpx.Response(200, json=forecast_data())

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, 'IT', ZONE)
            await source.forecast(NOW)
            online = False
            with patch('briefing_sources.asyncio.sleep'), self.assertLogs('splatcloud.weather', level='WARNING') as logs:
                weather = await source.forecast(NOW + timedelta(hours=1))
                next_morning = await source.forecast(NOW + timedelta(hours=24))
                with self.assertRaises(SourceUnavailable):
                    await source.forecast(NOW + timedelta(hours=31))
        self.assertEqual(calls.count('/v1/forecast'), 7)
        self.assertNotIn(CITY, '\n'.join(logs.output))
        self.assertEqual(weather.cached_at, NOW)
        self.assertIsNone(weather.temperature)
        self.assertIsNone(weather.feels_like)
        self.assertEqual(len(weather.hours), 1)
        self.assertEqual(next_morning.hours[0].temperature, 15)
        self.assertIsNone(next_morning.temperature)
        rendered = '\n'.join(weather_lines(weather, True))
        self.assertIn('Cached forecast', rendered)
        self.assertIn('Current conditions unavailable', rendered)
        self.assertNotIn('**Now**', rendered)

    def test_stale_provider_current_sample_is_not_rendered_as_now(self):
        data = forecast_data()
        data['current']['time'] = int((NOW - timedelta(hours=2)).timestamp())
        weather = read_forecast(data, NOW, ZONE)
        self.assertIsNone(weather.temperature)
        self.assertIn('Current conditions unavailable.', weather_lines(weather, True))
        self.assertEqual(len(weather.hours), 1)

    async def test_primary_rate_limit_recovers_in_real_preview_embed_with_compressed_met_data(self):
        met_requests = []
        data = {"properties": {"meta": {"updated_at": NOW.isoformat()}, "timeseries": [
            {"time": (NOW + timedelta(hours=i)).isoformat(), "data": {
                "instant": {"details": {"air_temperature": 10 + i, "wind_speed": 5}},
                "next_1_hours": {"details": {"precipitation_amount": 0.4}},
            }}
            for i in range(6)
        ]}}

        def provider(request):
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(429, headers={"Retry-After": "120"})
            if request.url.host == "api.met.no":
                met_requests.append(request)
                return httpx.Response(200, content=gzip.compress(json.dumps(data).encode()),
                                      headers={"Content-Encoding": "gzip", "Last-Modified": "Fri, 27 Nov 2026 06:00:00 GMT"})
            return httpx.Response(503)

        config = BriefingSettings.from_env({
            "WEATHER_CITY": CITY, "WEATHER_LATITUDE": "1.12345", "WEATHER_LONGITUDE": "-2.12345",
            "WEATHER_MET_CONTACT": "weather@example.com",
        })
        with tempfile.TemporaryDirectory() as root, sqlite3.connect(":memory:") as db:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
                bot = ready_bot(SplatcloudBot(10, "", None, Memory(db, 10), Workspace(Path(root)), client, "",
                                             briefing_settings=config, clock=lambda: NOW))
                for _ in range(2):
                    message = department_message("!briefing")
                    await bot.on_message(message)
                    embed = message.private_reply.await_args.kwargs["embed"]
                    text = embed.description + "\n" + "\n".join(field.value for field in embed.fields)
                    self.assertIn("**Current forecast** 10°C", text)
                    self.assertIn("MET Norway", text)
                    self.assertIn("Amount 0.4 mm · Wind 18 km/h", text)
                    self.assertEqual(text.count("Amount 0.4 mm"), 6)
                    self.assertIn("consider a waterproof layer (precipitation amount forecast)", text)
                    self.assertIn("Precipitation — · Amount 0.4 mm", text)
                    self.assertNotIn("Weather data unavailable.", text)
                    self.assertLessEqual(len(embed), 6000)
                    message.channel.send.assert_not_awaited()
                self.assertEqual(db.execute("SELECT count(*) FROM briefing_archive").fetchone(), (0,))
        request, = met_requests
        self.assertEqual(request.url.params["lat"], "1.1234")
        self.assertEqual(request.url.params["lon"], "-2.1234")
        self.assertIn("weather@example.com", request.headers["user-agent"])
        self.assertIn("gzip", request.headers["accept-encoding"])

    async def test_invalid_primary_and_missing_met_fail_over_only_with_weatherapi_key(self):
        calls = []
        stamp = int(NOW.timestamp())

        def provider(request):
            calls.append(request.url.host)
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json={"current": []})
            if request.url.host == "api.met.no":
                return httpx.Response(503)
            self.assertEqual(request.url.params["key"], "synthetic-key")
            return httpx.Response(200, json={
                "current": {"last_updated_epoch": stamp, "temp_c": 14, "feelslike_c": 13},
                "forecast": {"forecastday": [{"day": {"mintemp_c": 8, "maxtemp_c": 16}, "hour": [
                    {"time_epoch": stamp + i * 3600, "temp_c": 14, "wind_kph": 10, "chance_of_rain": 25}
                    for i in range(6)
                ]}]},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            source = WeatherSource(client, CITY, 'IT', ZONE, coordinates=(1.1, 2.2), met_contact="weather@example.com")
            with self.assertRaises(SourceUnavailable):
                await source.forecast(NOW)
            self.assertEqual(calls, ["api.open-meteo.com", "api.met.no"])
            source.weatherapi_key = "synthetic-key"
            weather = await source.forecast(NOW)
            self.assertEqual((weather.provider, weather.temperature, len(weather.hours)), ("weatherapi", 14, 6))
            self.assertNotIn("synthetic-key", source.redact("synthetic-key"))
            self.assertIn("WeatherAPI.com", "\n".join(weather_lines(weather, True)))

    async def test_archived_weather_reply_identifies_fresh_preview_without_editing_archive(self):
        with tempfile.TemporaryDirectory() as root, sqlite3.connect(":memory:") as db:
            bot = ready_bot(SplatcloudBot(10, "", None, Memory(db, 10), Workspace(Path(root)), None, "", clock=lambda: NOW))
            archived = discord.Embed(title="Morning edition", description="Weather data unavailable.")
            bot.briefing_store.save(NOW.date(), NOW, archived)
            message = department_message("!briefing last")
            await bot.on_message(message)
            reply = message.private_reply.await_args
            self.assertIn("Use `!briefing` for a fresh forecast.", reply.args[0])
            self.assertEqual(reply.kwargs["embed"].to_dict(), archived.to_dict())
            self.assertEqual(bot.briefing_store.get(NOW).embed.to_dict(), archived.to_dict())

def hourly_open_meteo(now=NOW):
    start = hour_start(now, ZONE)
    day_start, _ = day_bounds(now.astimezone(ZONE).date(), ZONE)
    return {
        "timezone": ZONE.key,
        "current": {"time": int(now.timestamp()), "temperature_2m": 18, "apparent_temperature": 17,
                    "relative_humidity_2m": 65, "wind_speed_10m": 10},
        "daily": {"time": [int(day_start.timestamp())], "temperature_2m_min": [10],
                  "temperature_2m_max": [20], "precipitation_probability_max": [95]},
        "hourly": {
            "time": [int((start + timedelta(hours=i)).timestamp()) for i in range(7)],
            "temperature_2m": [20] * 7,
            "precipitation_probability": [99, 0, 4, 10, 20, 25, 30],
            "wind_speed_10m": [10] * 7,
        },
    }


def full_local_day_open_meteo(now):
    data = hourly_open_meteo(now)
    start, end = day_bounds(now.astimezone(ZONE).date(), ZONE)
    count = (end - start) // timedelta(hours=1)
    data["hourly"] = {
        "time": [int((start + timedelta(hours=i)).timestamp()) for i in range(count + 1)],
        "temperature_2m": [20] * (count + 1),
        "precipitation_probability": [0] * (count + 1),
        "wind_speed_10m": [10] * (count + 1),
    }
    data["hourly_units"] = {"precipitation_probability": "%"}
    return data


def met_row(when, *, temp=12, wind=5, humidity=65, chance=25, amount=0.2):
    return {"time": when.isoformat(), "data": {
        "instant": {"details": {"air_temperature": temp, "wind_speed": wind, "relative_humidity": humidity}},
        "next_1_hours": {"details": {"probability_of_precipitation": chance, "precipitation_amount": amount}},
        "next_6_hours": {"details": {"probability_of_precipitation": 95}},
    }}


def met_payload(rows, now=NOW):
    return {"properties": {"meta": {"updated_at": now.isoformat()}, "timeseries": rows}}


def weatherapi_payload(now=NOW):
    stamp = int(now.timestamp())
    return {
        "location": {"name": CITY, "tz_id": ZONE.key},
        "current": {"last_updated_epoch": stamp, "temp_c": 23, "feelslike_c": 16},
        "forecast": {"forecastday": [{
            "date": now.astimezone(ZONE).date().isoformat(),
            "day": {"mintemp_c": 4, "maxtemp_c": 24, "daily_chance_of_rain": 0,
                    "daily_chance_of_snow": 18, "totalprecip_mm": 50},
            "hour": [{"time_epoch": stamp + i * 3600, "temp_c": 22, "wind_kph": 20,
                      "chance_of_rain": 45, "chance_of_snow": 5} for i in range(6)],
        }]},
    }


class WeatherMergeTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_open_meteo_uses_one_request_with_or_without_weatherapi_key(self):
        for key in ("", "synthetic-key"):
            with self.subTest(weatherapi_configured=bool(key)):
                calls = []

                def provider(request):
                    calls.append(request.url.host)
                    self.assertEqual(request.url.params["timeformat"], "unixtime")
                    self.assertEqual(request.url.params["timezone"], "Europe/Rome")
                    self.assertIn("precipitation_probability_max", request.url.params["daily"].split(","))
                    return httpx.Response(200, json=hourly_open_meteo())

                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                    source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.1, 2.2),
                                           met_contact="weather@example.com", weatherapi_key=key)
                    with self.assertNoLogs("splatcloud.weather", level="INFO"):
                        weather = await source.forecast(NOW)
                self.assertEqual(calls, ["api.open-meteo.com"])
                self.assertEqual((weather.temperature, weather.feels_like, weather.low, weather.high), (18, 17, 10, 20))
                self.assertEqual([hour.rain for hour in weather.hours], [0, 4, 10, 20, 25, 30])
                self.assertIsNone(weather.day_rain)
                output = "\n".join(weather_lines(weather, True))
                self.assertIn("Precipitation 0%", output)
                self.assertIn("**Today** Low 10°C · High 20°C · peak hourly precipitation chance today 95%", output)
                self.assertNotIn("99%", output)

    def test_peak_requires_valid_probability_unit_and_same_local_day(self):
        for value in (None, "0", False, -1, 101):
            with self.subTest(value=value):
                data = hourly_open_meteo()
                data["daily"]["precipitation_probability_max"] = [value]
                weather = read_forecast(data, NOW, ZONE)
                self.assertIsNone(weather.peak_hourly_precipitation)
                self.assertEqual(weather.low, 10)
        for unit in ("mm", "%"):
            with self.subTest(unit=unit):
                data = hourly_open_meteo()
                data["daily_units"] = {"precipitation_probability_max": unit}
                data["daily"]["precipitation_probability_max"] = [0]
                data["daily"]["time"].append(data["daily"]["time"][0] + 86_400)
                data["daily"]["precipitation_probability_max"].append(100)
                weather = read_forecast(data, NOW, ZONE)
                self.assertEqual(weather.peak_hourly_precipitation, 0 if unit == "%" else None)
                if unit == "%":
                    lines = weather_lines(weather, True)
                    self.assertIn("peak hourly precipitation chance today 0%", "\n".join(lines))
                data["daily"]["time"][0] += 3_600
                self.assertIsNone(read_forecast(data, NOW, ZONE).peak_hourly_precipitation)
        data = hourly_open_meteo()
        data["timezone"] = "UTC"
        self.assertIsNone(read_forecast(data, NOW, ZONE).peak_hourly_precipitation)

    async def test_positive_met_amount_survives_snow_only_overlap(self):
        primary = hourly_open_meteo()
        primary["hourly"]["precipitation_probability"][1:3] = [None, 0]
        met = met_payload([met_row(NOW, chance=None, amount=0.6)])
        api = weatherapi_payload()
        hour = api["forecast"]["forecastday"][0]["hour"][0]
        hour.pop("chance_of_rain")
        hour["chance_of_snow"] = 0
        calls = []

        def provider(request):
            calls.append(request.url.host)
            return httpx.Response(200, json={"api.open-meteo.com": primary, "api.met.no": met,
                                             "api.weatherapi.com": api}[request.url.host])

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.12345, -2.12345),
                                   met_contact="weather@example.com", weatherapi_key="synthetic-key")
            weather = await source.forecast(NOW)
        self.assertEqual(calls, ["api.open-meteo.com", "api.met.no", "api.weatherapi.com"])
        self.assertEqual((weather.hours[0].rain, weather.hours[0].rain_chance, weather.hours[0].snow_chance,
                          weather.hours[0].rain_mm), (None, None, 0, 0.6))
        self.assertEqual(weather.hours[1].rain, 0)
        for shared in (False, True):
            text = "\n".join(weather_lines(weather, True, shared=shared))
            self.assertIn("Rain — · Snow 0% (WA) · Amount 0.6 mm (MET)", text)
            self.assertIn("consider a waterproof layer (precipitation amount forecast)", text)
            for private in (CITY, "1.12345", "-2.12345", "weather@example.com", "synthetic-key"):
                self.assertNotIn(private, text)

    def test_met_amount_requires_correct_unit_and_aligned_next_one_hour(self):
        hourly = met_row(NOW, chance=None, amount=0.6)
        longer = met_row(NOW + timedelta(hours=1), chance=None, amount=None)
        del longer["data"]["next_1_hours"]
        longer["data"]["next_6_hours"]["details"]["precipitation_amount"] = 12
        payload = met_payload([
            met_row(NOW - timedelta(hours=1), chance=None, amount=8.5), hourly, longer,
            met_row(NOW + timedelta(hours=2, minutes=30), chance=None, amount=9.5),
            met_row(NOW + timedelta(hours=6), chance=None, amount=10.5),
        ])
        payload["properties"]["meta"]["units"] = {"precipitation_amount": "mm"}
        weather = met_forecast(payload, NOW, ZONE)
        self.assertEqual([hour.rain_mm for hour in weather.hours], [0.6, None])
        self.assertTrue(all(hour.rain is None for hour in weather.hours))
        payload["properties"]["meta"]["units"]["precipitation_amount"] = "inch"
        self.assertTrue(all(hour.rain_mm is None for hour in met_forecast(payload, NOW, ZONE).hours))

    async def test_one_private_summary_for_partial_or_failed_primary(self):
        for primary_fails in (False, True):
            with self.subTest(primary_fails=primary_fails):
                primary = hourly_open_meteo()
                primary["current"]["apparent_temperature"] = "synthetic-invalid-reading"
                primary["hourly"]["precipitation_probability"][1] = None
                met = met_payload([met_row(NOW + timedelta(hours=i)) for i in range(6)])
                calls = []

                def provider(request):
                    calls.append(request.url.host)
                    if request.url.host == "api.open-meteo.com":
                        if primary_fails:
                            return httpx.Response(429, headers={"Retry-After": "120"}, text=CITY)
                        return httpx.Response(200, json=primary)
                    self.assertEqual(request.url.host, "api.met.no")
                    return httpx.Response(200, json=met)

                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                    source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.12345, -2.12345),
                                           met_contact="weather@example.com",
                                           weatherapi_key="" if primary_fails else "synthetic-key")
                    with self.assertLogs("splatcloud.weather", level="INFO") as logs:
                        weather = await source.forecast(NOW)
                self.assertEqual(calls, ["api.open-meteo.com", "api.met.no"])
                self.assertEqual(weather.calculated, {"feels_like"})
                summaries = [line for line in logs.output if "Weather forecast coverage" in line]
                self.assertEqual(len(summaries), 1)
                self.assertIn("derived=feels_like", summaries[0])
                if primary_fails:
                    self.assertIn("providers=met reasons=primary_unavailable,derived,fallback", summaries[0])
                    self.assertIn("http_429", "\n".join(logs.output))
                else:
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn("providers=open-meteo,met reasons=primary_missing_or_invalid,derived,fallback", summaries[0])
                    self.assertIn("primary_gaps=feels_like,hourly_precipitation:1", summaries[0])
                for private in (CITY, "1.12345", "-2.12345", "weather@example.com", "synthetic-key",
                                "synthetic-invalid-reading", "http://", "https://"):
                    self.assertNotIn(private, "\n".join(logs.output))

    async def test_missing_peak_can_use_configured_weatherapi_for_daily_odds(self):
        primary = hourly_open_meteo()
        del primary["daily"]["precipitation_probability_max"]
        calls = []

        def provider(request):
            calls.append(request.url.host)
            data = primary if request.url.host == "api.open-meteo.com" else weatherapi_payload()
            return httpx.Response(200, json=data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.1, 2.2),
                                   met_contact="weather@example.com", weatherapi_key="synthetic-key")
            weather = await source.forecast(NOW)
        self.assertEqual(calls, ["api.open-meteo.com", "api.weatherapi.com"])
        self.assertEqual((weather.peak_hourly_precipitation, weather.day_rain, weather.day_snow), (None, 0, 18))
        self.assertIn("Rain chance 0% (WA) · Snow chance 18% (WA)", "\n".join(weather_lines(weather, True)))

    async def test_field_level_merge_in_private_preview_shared_render_and_scheduled_archive(self):
        primary = hourly_open_meteo()
        primary["current"]["apparent_temperature"] = None
        primary["daily"]["temperature_2m_max"][0] = "unknown"
        primary["hourly"]["temperature_2m"][1] = False
        primary["hourly"]["wind_speed_10m"][2] = None
        primary["hourly"]["precipitation_probability"][2] = None
        primary["hourly"]["precipitation_probability"][4] = None
        met = met_payload([
            met_row(NOW, chance=88), met_row(NOW + timedelta(hours=1), chance=77),
            met_row(NOW + timedelta(hours=2)), met_row(NOW + timedelta(hours=3, minutes=30), chance=99),
        ])
        api = weatherapi_payload()
        requests = []

        def provider(request):
            if request.url.host not in ("api.open-meteo.com", "api.met.no", "api.weatherapi.com"):
                return httpx.Response(503)
            requests.append(request.url.host)
            return httpx.Response(200, json={
                "api.open-meteo.com": primary, "api.met.no": met, "api.weatherapi.com": api,
            }[request.url.host])

        config = BriefingSettings.from_env({
            "BRIEFING_ENABLED": "true", "BRIEFING_CHANNEL_ID": "20",
            "WEATHER_CITY": CITY, "WEATHER_LATITUDE": "1.12345", "WEATHER_LONGITUDE": "-2.12345",
            "WEATHER_MET_CONTACT": "weather@example.com", "WEATHERAPI_KEY": "synthetic-key",
        })
        with tempfile.TemporaryDirectory() as root, sqlite3.connect(":memory:") as db:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                bot = ready_bot(SplatcloudBot(10, "", None, Memory(db, 10), Workspace(Path(root)), http, "",
                                             briefing_settings=config, clock=lambda: NOW))
                preview = department_message("!briefing")
                await bot.on_message(preview)
                embed = preview.private_reply.await_args.kwargs["embed"]
                self.assertEqual(db.execute("SELECT count(*) FROM briefing_archive").fetchone(), (0,))
                preview.channel.send.assert_not_awaited()

                channel = SimpleNamespace(send=AsyncMock())
                resolve = AsyncMock(return_value=BriefingDestination(channel, owner_only=False))
                self.assertTrue(await bot.briefing.post_due(NOW, resolve))
                public = channel.send.await_args.kwargs["embed"]
                saved = bot.briefing_store.get(NOW, shared=True).embed
                owner_saved = bot.briefing_store.get(NOW).embed
                self.assertEqual(public.to_dict(), saved.to_dict())
                self.assertTrue(bot.briefing_store.has_claim(NOW.astimezone(ZONE).date()))
                self.assertEqual(db.execute("SELECT count(*) FROM briefing_archive").fetchone(), (1,))

        for embed in (embed, public):
            output = embed.description + "\n" + "\n".join(field.value for field in embed.fields)
            self.assertIn("18°C (OM) · Feels like 16°C (WA)", output)
            self.assertIn("Low 10°C (OM) · High 24°C (WA)", output)
            self.assertIn("peak hourly precipitation chance today 95% (OM)", output)
            self.assertIn("Rain chance 0% (WA) · Snow chance 18% (WA)", output)
            self.assertIn("Precipitation 0% (OM)", output)
            self.assertIn("12°C (MET) · Precipitation 77% (MET)", output)
            self.assertIn("Wind 18 km/h (MET)", output)
            self.assertIn("Rain 45% (WA) · Snow 5% (WA)", output)
            for private in (CITY, "1.12345", "-2.12345", "weather@example.com", "synthetic-key", "99%"):
                self.assertNotIn(private, output)
            self.assertIn("Weather data by Open-Meteo", output)
            self.assertIn("MET Norway", output)
            self.assertIn("WeatherAPI.com", output)
            self.assertNotIn("estimated", output)
            self.assertLessEqual(len(embed), 6000)
            self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertIn("07:00 CET", owner_saved.description)
        self.assertNotIn("CET", public.description)
        self.assertEqual(requests, ["api.open-meteo.com", "api.met.no", "api.weatherapi.com",
                                    "api.open-meteo.com", "api.weatherapi.com"])

    def test_independent_groups_bad_units_and_duplicate_times(self):
        data = hourly_open_meteo()
        data["daily"] = None
        data["current"]["temperature_2m"] = True
        data["hourly_units"] = {"wind_speed_10m": "mph"}
        data["hourly"]["time"][1] = data["hourly"]["time"][0]
        data["hourly"]["precipitation_probability"][2:4] = [False, "0"]
        data["hourly"]["temperature_2m"][2:4] = [float("nan"), "20"]
        weather = read_forecast(data, NOW, ZONE)
        self.assertIsNone(weather.temperature)
        self.assertEqual(weather.feels_like, 17)
        self.assertTrue(all(hour.wind is None for hour in weather.hours))
        self.assertIsNone(weather.low)
        self.assertNotIn(NOW, [hour.when.astimezone(timezone.utc) for hour in weather.hours])
        self.assertTrue(all(hour.rain is None or hour.rain in (20, 25, 30) for hour in weather.hours))
        for data in ([], {"current": [], "daily": [], "hourly": {"time": "00:00"}},
                     {"daily": {"time": [int(NOW.timestamp())], "temperature_2m_min": [9]}}):
            with self.subTest(data=data), self.assertRaises(SourceUnavailable):
                read_forecast(data, NOW, ZONE)

    def test_met_keeps_amount_and_longer_probabilities_out_of_hourly_chances(self):
        payload = met_payload([met_row(NOW, humidity=50, temp=10, wind=4, chance=None, amount=0.0),
                               met_row(NOW + timedelta(hours=1), chance=0)])
        weather = merge_weather([met_forecast(payload, NOW, ZONE)], use_estimates=True)
        self.assertAlmostEqual(weather.feels_like, 5.22, places=1)
        self.assertEqual(weather.calculated, {"feels_like"})
        self.assertIsNone(weather.hours[0].rain)
        self.assertEqual(weather.hours[0].rain_mm, 0)
        self.assertEqual(weather.hours[1].rain, 0)
        self.assertIsNone(weather.day_rain)
        output = "\n".join(weather_lines(weather, True))
        self.assertIn("Feels like 5°C (estimated)", output)
        self.assertIn("Precipitation — · Amount 0 mm", output)
        self.assertNotIn("95%", output)
        payload["properties"]["timeseries"][0]["data"]["instant"]["details"]["relative_humidity"] = None
        weather = merge_weather([met_forecast(payload, NOW, ZONE)], use_estimates=True)
        self.assertIsNone(weather.feels_like)

    def test_weatherapi_daily_requires_matching_local_date_and_bounds(self):
        data = weatherapi_payload()
        day = data["forecast"]["forecastday"][0]
        day["day"]["daily_chance_of_snow"] = True
        self.assertEqual(weatherapi_forecast(data, NOW, ZONE).day_rain, 0)
        self.assertIsNone(weatherapi_forecast(data, NOW, ZONE).day_snow)
        for invalid_zone in ("UTC", "unavailable", ["Europe/Rome"], None):
            with self.subTest(invalid_zone=invalid_zone):
                data["location"]["tz_id"] = invalid_zone
                weather = weatherapi_forecast(data, NOW, ZONE)
                self.assertIsNone(weather.day_rain)
                self.assertIsNone(weather.low)
                self.assertEqual(weather.hours[0].rain_chance, 45)
        data["location"]["tz_id"] = ZONE.key
        day["date"] = (NOW.astimezone(ZONE).date() + timedelta(days=1)).isoformat()
        self.assertIsNone(weatherapi_forecast(data, NOW, ZONE).high)
        self.assertIsNone(weatherapi_forecast(data, NOW, ZONE).day_rain)

    def test_dst_day_estimates_need_full_23_or_25_hours_and_keep_repeated_hour_unique(self):
        for day, count in ((datetime(2026, 3, 29).date(), 23), (datetime(2026, 10, 25).date(), 25)):
            with self.subTest(day=day):
                start, end = day_bounds(day, ZONE)
                self.assertEqual(end - start, timedelta(hours=count))
                now = start + timedelta(hours=1)
                stamps = [int((start + timedelta(hours=i)).timestamp()) for i in range(-1, count + 2)]
                temps = [-50, 5, 6, 7] + [8] * (count - 3) + [50, 51]
                probabilities = [100, 99, *range(2, count + 1), 73, 100]
                data = {
                    "timezone": ZONE.key,
                    "daily": {"time": [stamps[1]], "temperature_2m_min": [-50], "temperature_2m_max": [50],
                              "precipitation_probability_max": [95]},
                    "hourly": {"time": stamps, "temperature_2m": temps,
                               "precipitation_probability": probabilities},
                }
                raw = read_forecast(data, now, ZONE)
                weather = merge_weather([raw], use_estimates=True)
                self.assertEqual((weather.low, weather.high), (5, 8))
                self.assertEqual(weather.calculated, {"low", "high", "peak_hourly_precipitation"})
                self.assertEqual(weather.peak_hourly_precipitation, 73)
                self.assertEqual(weather.origins["peak_hourly_precipitation"], "open-meteo")
                self.assertIn("peak hourly precipitation chance today 73% (calculated)",
                              "\n".join(weather_lines(weather, True)))
                self.assertEqual(len(weather.hours), 6)
                self.assertEqual([hour.rain for hour in weather.hours], [3, 4, 5, 6, 7, 8])
                if count == 25:
                    folds = [hour.when for hour in weather.hours if hour.when.hour == 2]
                    self.assertEqual([when.fold for when in folds], [0, 1])
                    self.assertEqual(folds[1].timestamp() - folds[0].timestamp(), 3600)
                else:
                    self.assertNotIn(2, [hour.when.hour for hour in weather.hours])
                data["hourly"]["temperature_2m"][count] = None
                weather = merge_weather([read_forecast(data, now, ZONE)], use_estimates=True)
                self.assertIsNone(weather.low)
                self.assertIsNone(weather.high)

    async def test_dst_calculated_zero_completes_daily_representation_without_extra_provider(self):
        for now in (datetime(2026, 3, 29, 7, tzinfo=timezone.utc), datetime(2026, 10, 25, 8, tzinfo=timezone.utc)):
            with self.subTest(now=now):
                calls = []

                def provider(request):
                    calls.append(request.url.host)
                    return httpx.Response(200, json=full_local_day_open_meteo(now))

                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                    source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.1, 2.2),
                                           weatherapi_key="synthetic-key")
                    weather = await source.forecast(now)

                self.assertEqual(calls, ["api.open-meteo.com"])
                self.assertEqual(weather.peak_hourly_precipitation, 0)
                self.assertIsNone(weather.day_rain)
                self.assertIsNone(weather.day_snow)
                self.assertIn("peak hourly precipitation chance today 0% (calculated)",
                              "\n".join(weather_lines(weather, True)))

    def test_dst_peak_rejects_invalid_missing_duplicate_off_hour_and_wrong_unit_intervals(self):
        now = datetime(2026, 10, 25, 8, tzinfo=timezone.utc)
        for invalid in ("null", "non_numeric", "out_of_range", "missing_midnight", "non_hour",
                        "duplicate", "wrong_unit", "ragged_array", "wrong_zone"):
            with self.subTest(invalid=invalid):
                data = full_local_day_open_meteo(now)
                stamps = data["hourly"]["time"]
                chances = data["hourly"]["precipitation_probability"]
                if invalid == "null":
                    chances[-1] = None
                elif invalid == "non_numeric":
                    chances[-1] = False
                elif invalid == "out_of_range":
                    chances[-1] = 101
                elif invalid == "missing_midnight":
                    stamps.pop()
                    chances.pop()
                elif invalid == "non_hour":
                    stamps[-1] -= 1800
                elif invalid == "duplicate":
                    stamps.append(stamps[-1])
                    chances.append(70)
                elif invalid == "wrong_unit":
                    data["hourly_units"]["precipitation_probability"] = "mm"
                elif invalid == "ragged_array":
                    chances.pop(3)
                elif invalid == "wrong_zone":
                    data["timezone"] = "UTC"

                forecast = merge_weather([read_forecast(data, now, ZONE)], use_estimates=True)
                self.assertIsNone(forecast.peak_hourly_precipitation)
                self.assertNotIn("peak_hourly_precipitation", forecast.calculated)

    def test_peak_derivation_stays_within_dst_day_and_one_provider(self):
        data = full_local_day_open_meteo(NOW)
        del data["daily"]["precipitation_probability_max"]
        normal = merge_weather([read_forecast(data, NOW, ZONE)], use_estimates=True)
        self.assertIsNone(normal.peak_hourly_precipitation)

        now = datetime(2026, 3, 29, 7, tzinfo=timezone.utc)
        data = full_local_day_open_meteo(now)
        day_start, _ = day_bounds(now.astimezone(ZONE).date(), ZONE)
        index = (now - day_start) // timedelta(hours=1) + 1
        data["hourly"]["precipitation_probability"][index] = None
        primary = read_forecast(data, now, ZONE)
        secondary = met_forecast(met_payload([met_row(now, chance=90)], now), now, ZONE)
        weather = merge_weather([primary, secondary], use_estimates=True)
        self.assertEqual(weather.hours[0].rain, 90)
        self.assertIsNone(weather.peak_hourly_precipitation)

    def test_ambiguous_or_cross_source_inconsistent_day_bounds_preserve_valid_primary_value(self):
        data = hourly_open_meteo()
        data["daily"]["temperature_2m_max"] = None
        valid = read_forecast(data, NOW, ZONE)
        other = weatherapi_payload()
        other["forecast"]["forecastday"][0]["day"].update(mintemp_c=1, maxtemp_c=8)
        weather = merge_weather([valid, weatherapi_forecast(other, NOW, ZONE)], use_estimates=True)
        self.assertEqual(weather.low, 10)
        self.assertIsNone(weather.high)
        self.assertEqual(weather.day_rain, 0)

    async def test_total_failure_returns_unavailable_and_logs_only_sanitized_details(self):
        requests = []

        def provider(request):
            requests.append(request.url.host)
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(429, headers={"Retry-After": "120"}, text=CITY)
            if request.url.host == "api.met.no":
                raise httpx.ReadTimeout(str(request.url))
            return httpx.Response(503, text="synthetic-key")

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.12345, -2.12345),
                                   met_contact="weather@example.com", weatherapi_key="synthetic-key")
            with self.assertLogs("splatcloud.weather", level="WARNING") as logs:
                with self.assertRaises(SourceUnavailable) as error:
                    await source.forecast(NOW)
            rendered = weather_lines(error.exception, True)
            self.assertEqual(rendered, ["Weather data unavailable."])
        self.assertEqual(requests, ["api.open-meteo.com", "api.met.no", "api.weatherapi.com"])
        for text in (CITY, "1.12345", "-2.12345", "synthetic-key", "weather@example.com"):
            self.assertNotIn(text, "\n".join(logs.output))
        self.assertIn("http_429", "\n".join(logs.output))
        self.assertIn("timeout", "\n".join(logs.output))
        self.assertIn("http_503", "\n".join(logs.output))

    async def test_overall_timeout_preserves_fresh_primary_fields(self):
        real_timeout = asyncio.timeout
        calls = []

        async def provider(request):
            calls.append(request.url.host)
            if request.url.host == "api.open-meteo.com":
                primary = hourly_open_meteo()
                del primary["daily"]["precipitation_probability_max"]
                return httpx.Response(200, json=primary)
            await asyncio.sleep(5)
            raise AssertionError("Fallback should have been cancelled")

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.1, 2.2), weatherapi_key="synthetic-key")
            with patch("briefing_sources.asyncio.timeout", side_effect=lambda delay: real_timeout(0.15 if delay == 14 else delay)):
                weather = await source.forecast(NOW)
        self.assertEqual(calls, ["api.open-meteo.com", "api.weatherapi.com"])
        self.assertIsNone(weather.cached_at)
        self.assertEqual(weather.temperature, 18)
        self.assertEqual(weather.hours[0].rain, 0)

    def test_advice_distinguishes_known_risk_from_incomplete_coverage(self):
        dry = ForecastHour(NOW, 21, 0, 5)
        sparse = Weather(21, 20, None, None, (dry,))
        self.assertIn("Consider a layer", recommendation(sparse))
        self.assertIn("hourly chances incomplete", recommendation(sparse))
        self.assertNotIn("umbrella unlikely", recommendation(sparse))
        six = tuple(replace(dry, when=NOW + timedelta(hours=i)) for i in range(6))
        full = replace(sparse, hours=six)
        self.assertIn("No coat or jacket needed in the next few hours", recommendation(full))
        self.assertIn("No coat or jacket needed in the next few hours. Consider a coat during cooler hours",
                      recommendation(replace(full, low=5)))
        self.assertIn("umbrella unlikely", recommendation(full))
        self.assertIn("consider an umbrella today", recommendation(replace(full, day_rain=65)))
        self.assertIn("umbrella if winds permit", recommendation(replace(sparse, hours=(replace(dry, rain=70, wind=None),))))
        self.assertIn("waterproof layer in strong winds", recommendation(replace(sparse, hours=(replace(dry, rain=70, wind=35),))))
        self.assertIn("Consider a coat", recommendation(replace(sparse, hours=(), low=5)))
        zero_mm_only = tuple(replace(hour, rain=None, rain_mm=0) for hour in six)
        zero_mm_advice = recommendation(replace(full, hours=zero_mm_only))
        self.assertIn("umbrella guidance unavailable", zero_mm_advice)
        self.assertNotIn("umbrella unlikely", zero_mm_advice)
        wet_amount = replace(dry, rain=None, rain_mm=0.4, wind=35)
        self.assertIn("waterproof layer in strong winds", recommendation(replace(sparse, hours=(wet_amount,))))
        self.assertIn("Precipitation <1%", "\n".join(weather_lines(replace(sparse, hours=(replace(dry, rain=0.1),)), True)))

    async def test_new_geocoded_location_does_not_inherit_previous_provider_caches(self):
        locations = []
        met_calls = []

        def provider(request):
            if request.url.host == "geocoding-api.open-meteo.com":
                latitude = 1.1 + len(locations)
                locations.append(latitude)
                return httpx.Response(200, json={"results": [
                    {"name": CITY, "country_code": "IT", "latitude": latitude, "longitude": 2.2},
                ]})
            if request.url.host == "api.met.no":
                met_calls.append(request.url.params["lat"])
            if len(locations) > 1:
                return httpx.Response(429, headers={"Retry-After": "120"})
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json=forecast_data())
            return httpx.Response(200, json=met_payload([met_row(NOW)]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, met_contact="weather@example.com")
            first = await source.forecast(NOW)
            self.assertIsNotNone(source.last_forecast)
            self.assertIsNotNone(source.met_data)
            self.assertEqual(first.temperature, 13)
            source.geocache_until = 0
            with self.assertRaises(SourceUnavailable):
                await source.forecast(NOW)
        self.assertEqual(met_calls, ["1.1000", "2.1000"])

    async def test_met_reuses_cache_and_sends_conditional_request_after_cooldown(self):
        calls = []
        last_modified = "Fri, 27 Nov 2026 06:00:00 GMT"

        def provider(request):
            calls.append(request.headers.get("If-Modified-Since"))
            expires = "Fri, 27 Nov 2026 12:00:00 GMT"
            if len(calls) == 1:
                return httpx.Response(200, json=met_payload([met_row(NOW, chance=0)]),
                                      headers={"Expires": expires, "Last-Modified": last_modified})
            return httpx.Response(304, headers={"Expires": expires})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ZONE, coordinates=(1.1, 2.2), met_contact="weather@example.com")
            first = await source.met(NOW, 1.1, 2.2)
            self.assertGreater(source.met_next_request - time.monotonic(), 5.9 * 3600)
            self.assertEqual(first, await source.met(NOW, 1.1, 2.2))
            self.assertEqual(calls, [None])
            source.met_next_request = 0
            self.assertEqual(first, await source.met(NOW, 1.1, 2.2))
        self.assertEqual(calls, [None, last_modified])
