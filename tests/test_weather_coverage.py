import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx

from app import Memory, SplatcloudBot, Workspace
from briefing import BriefingDestination, BriefingSettings, recommendation, weather_lines
from briefing_sources import SourceUnavailable, WeatherSource, day_bounds, hour_start, merge_weather, read_forecast
from test_app import department_message, ready_bot

UTC = timezone.utc
ROME = ZoneInfo("Europe/Rome")
NOW = datetime(2026, 12, 5, 6, 15, tzinfo=UTC)
CITY = "Coverage Fixture Private City"
COORDS = (1.12345, -2.13579)

def forecast(now, *, current=8, with_rain=True, humidity=75, full=True):
    start = hour_start(now, ROME)
    day_start, _ = day_bounds(now.astimezone(ROME).date(), ROME)
    return {
        "timezone": "Europe/Rome",
        "current": {"time": int(now.timestamp()), "temperature_2m": current, "apparent_temperature": current - 2,
                    "relative_humidity_2m": humidity, "wind_speed_10m": 0},
        "current_units": {"temperature_2m": "°C", "apparent_temperature": "°C",
                          "relative_humidity_2m": "%", "wind_speed_10m": "km/h"},
        "daily": {"time": [int(day_start.timestamp()), int((day_start + timedelta(days=1)).timestamp())],
                  "temperature_2m_min": [0, 3], "temperature_2m_max": [12, 16],
                  "precipitation_probability_max": [55, 45] if with_rain else [None,None]},
        "hourly": {
            "time": [int((start + timedelta(hours=i)).timestamp()) for i in range(32 if full else 7)],
            "temperature_2m": [7] * 32,
            "relative_humidity_2m": [60] * 32,
            "precipitation_probability": [99, 0, *([31] * 30)] if with_rain else [None] * 32,
            "precipitation": [99, .1, *([.2] * 30)] if with_rain else [None] * 32,
            "wind_speed_10m": [0] * 32,
        },
        "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%",
                         "precipitation_probability": "%", "precipitation": "mm", "wind_speed_10m": "km/h"},
    }

def text(embed):
    return embed.description + "\n" + "\n".join(f.value for f in embed.fields)

class Coverage(unittest.IsolatedAsyncioTestCase):
    def parser(self,data):
        return read_forecast(data,NOW,ROME)

    def test_hourly_amount_probability_following_boundary_and_units(self):
        data=forecast(NOW)
        w=self.parser(data)
        self.assertEqual((w.temperature,w.feels_like,w.humidity,w.wind), (8,6,75,0))
        self.assertEqual((w.hours[0].rain,w.hours[0].rain_mm,w.hours[0].humidity,w.hours[0].wind),(0,.1,60,0))
        self.assertEqual(w.hours[1].rain,31)
        data["current_units"].update(relative_humidity_2m="fraction", wind_speed_10m="m/s")
        data["hourly_units"].update(precipitation="inch",relative_humidity_2m="fraction")
        w=self.parser(data)
        self.assertIsNone(w.humidity)
        self.assertIsNone(w.wind)
        self.assertIsNone(w.hours[0].rain_mm)
        self.assertIsNone(w.hours[0].humidity)
        self.assertEqual(w.hours[0].rain,0)
        data["current"]["time"]=int((NOW-timedelta(minutes=40)).timestamp())
        self.assertIsNone(self.parser(data).temperature)

    def test_cached_dry_odds_do_not_make_fresh_negative_umbrella_claim(self):
        boundary=hour_start(NOW,ROME)
        cached=read_forecast(forecast(boundary),boundary,ROME,cached_at=boundary-timedelta(hours=2))
        w=merge_weather([cached],use_estimates=True)
        self.assertEqual(len(w.hours),6)
        self.assertIn("some hourly chances are cached",recommendation(w))
        self.assertNotIn("umbrella unlikely",recommendation(w))
        fresh=merge_weather([read_forecast(forecast(boundary),boundary,ROME)],use_estimates=True)
        self.assertIn("umbrella unlikely",recommendation(fresh))

    async def test_live_amount_survives_cached_odds_and_primary_recovers(self):
        calls = []
        available = True

        def provider(request):
            calls.append(request.url.host)
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(200, json=forecast(NOW)) if available else httpx.Response(503)
            rows = [{
                "time": (hour_start(NOW, ROME) + timedelta(hours=i)).isoformat(),
                "data": {
                    "instant": {"details": {"air_temperature": 11, "relative_humidity": 78, "wind_speed": 3}},
                    "next_1_hours": {"details": {"precipitation_amount": 1.2}},
                },
            } for i in range(6)]
            return httpx.Response(200, json={"properties": {
                "meta": {"updated_at": NOW.isoformat()}, "timeseries": rows,
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source = WeatherSource(http, CITY, "IT", ROME, coordinates=COORDS, met_contact="qa@example.org")
            await source.forecast(NOW)
            available = False
            fallback = await source.forecast(NOW)
            available = True
            recovered = await source.forecast(NOW)

        om = "api.open-meteo.com"
        self.assertEqual(calls, [om, om, om, "api.met.no", om])
        self.assertEqual(fallback.provider, "met")
        self.assertEqual([h.rain_mm for h in fallback.hours], [1.2] * 6)
        self.assertTrue(all(h.rain is None and h.origins["rain_mm"] == "met" for h in fallback.hours))
        self.assertIn("waterproof layer", recommendation(fallback))
        self.assertEqual(recovered.provider, "open-meteo")
        self.assertIsNone(recovered.cached_at)
        self.assertEqual(len(recovered.hours), 6)
        self.assertTrue(all(None not in (h.temperature, h.humidity, h.rain, h.wind) for h in recovered.hours))

    async def test_humidity_only_uses_configured_met_without_substituting_precipitation_amount(self):
        d=forecast(NOW,humidity=None)
        met={"properties":{"meta":{"updated_at":NOW.isoformat()},"timeseries":[{
            "time":hour_start(NOW,ROME).isoformat(),"data":{"instant":{"details":{
                "air_temperature":9,"relative_humidity":80,"wind_speed":5,
            }}}}
        ]}}
        requests=[]
        def provider(req):
            requests.append(req.url.host)
            if req.url.host=="api.open-meteo.com":
                self.assertIn("relative_humidity_2m",req.url.params["current"])
                self.assertIn("wind_speed_10m",req.url.params["current"])
                return httpx.Response(200,json=d)
            return httpx.Response(200,json=met)
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            source=WeatherSource(http,CITY,"IT",ROME,coordinates=COORDS,met_contact="weather@example.org")
            with self.assertLogs("splatcloud.weather","INFO") as logs:
                w=await source.forecast(NOW)
        self.assertEqual(requests,["api.open-meteo.com","api.met.no"])
        self.assertEqual((w.humidity,w.wind,w.temperature),(80,0,8))
        self.assertEqual(w.origins["humidity"],"met")
        self.assertIn("primary_gaps=humidity","\n".join(logs.output))

    async def test_partial_live_manual_preview_and_scheduled_embed_keep_new_current_and_label_cache(self):
        # Warm at 06:00 local then build the 07:15 catch-up. The 07:00
        # cached interval has already begun and must not be replayed.
        old=NOW-timedelta(hours=1,minutes=15)
        mode="warm"
        requests=[]
        def provider(req):
            if req.url.host!="api.open-meteo.com":
                return httpx.Response(503)
            requests.append(req.url)
            return httpx.Response(200,json=forecast(old,current=28) if mode=="warm"
                                  else forecast(NOW,current=8,humidity=74,with_rain=False))
        settings=BriefingSettings.from_env({
            "BRIEFING_ENABLED":"true","BRIEFING_CHANNEL_ID":"20","WEATHER_CITY":CITY,
            "WEATHER_LATITUDE":str(COORDS[0]),"WEATHER_LONGITUDE":str(COORDS[1]),
        })
        with tempfile.TemporaryDirectory() as root,sqlite3.connect(":memory:") as db:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                bot=ready_bot(SplatcloudBot(10,"",None,Memory(db,10),Workspace(Path(root)),http,"",
                                            briefing_settings=settings,clock=lambda:NOW))
                await bot.briefing.weather.forecast(old)
                mode="partial"
                with self.assertLogs("splatcloud.weather","INFO") as logs:
                    preview=department_message("!briefing")
                    await bot.on_message(preview)
                    owner=preview.private_reply.await_args.kwargs["embed"]
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM briefing_archive").fetchone(),(0,))
                    preview.channel.send.assert_not_awaited()
                    channel=SimpleNamespace(send=AsyncMock())
                    posted=await bot.briefing.post_due(NOW,AsyncMock(return_value=BriefingDestination(channel,owner_only=False)))
                self.assertTrue(posted)
                shared=channel.send.await_args.kwargs["embed"]
                self.assertEqual(bot.briefing_store.get(NOW,shared=True).embed.to_dict(),shared.to_dict())
        for embed in (owner,shared):
            rendered=text(embed)
            self.assertIn("**Current forecast** 8°C · Feels like 6°C · Humidity 74% · Wind 0 km/h",rendered)
            self.assertIn("peak hourly precipitation chance today 55% (cached)",rendered)
            self.assertIn("Precipitation —",next(line for line in rendered.splitlines() if line.startswith("`07:00")))
            self.assertEqual(rendered.count("Precipitation 31% (cached)"),5)
            self.assertNotIn("28°C",rendered)
            self.assertNotIn(CITY,rendered)
            self.assertNotIn(str(COORDS[0]),rendered)
            self.assertLessEqual(len(embed),6000)
        self.assertIn("primary_gaps=peak_hourly_precipitation,hourly_precipitation:6","\n".join(logs.output))
        self.assertIn("CET",text(owner))
        self.assertNotIn("CET",text(shared))
        self.assertEqual(len(requests),3)

    async def test_cache_window_and_same_location_bindings(self):
        old=NOW-timedelta(hours=1)
        mode="healthy"
        def provider(req):
            if mode=="healthy":
                return httpx.Response(200,json=forecast(old))
            return httpx.Response(403)
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            s=WeatherSource(http,CITY,"IT",ROME,coordinates=COORDS)
            await s.forecast(old)
            mode="offline"
            w=await s.forecast(NOW)
            self.assertIsNone(w.temperature)
            self.assertIsNone(w.humidity)
            self.assertIsNone(w.wind)
            self.assertEqual(w.cached_at,old)
            self.assertTrue(all(h.when >= NOW for h in w.hours))
            self.assertIn("Current conditions unavailable.","\n".join(weather_lines(w,True)))
            self.assertEqual(list(s.cached_open_meteo(old+timedelta(hours=31),s.forecast_cache)),[])
            self.assertEqual(list(s.cached_open_meteo(old-timedelta(seconds=1),s.forecast_cache)),[])
            s.coordinates=(2.0,3.0)
            with self.assertRaises(SourceUnavailable):
                await s.forecast(NOW)

    async def test_cached_combined_odds_do_not_mask_fresh_source_rain_and_snow(self):
        old=NOW-timedelta(hours=1)
        mode="healthy"
        next_hour=hour_start(NOW,ROME)+timedelta(hours=1)
        live={"forecast":{"forecastday":[{"hour":[{"time_epoch":int(next_hour.timestamp()),
            "chance_of_rain":45,"chance_of_snow":5}]}]}}
        def provider(req):
            if req.url.host=="api.weatherapi.com":
                return httpx.Response(200,json=live)
            return httpx.Response(200,json=forecast(old)) if mode=="healthy" else httpx.Response(403)
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            s=WeatherSource(http,CITY,"IT",ROME,coordinates=COORDS,weatherapi_key="test-key")
            await s.forecast(old)
            mode="offline"
            w=await s.forecast(NOW)
            hour=next(x for x in w.hours if x.when==next_hour)
            self.assertIsNone(hour.rain)
            self.assertEqual((hour.rain_chance,hour.snow_chance),(45,5))
            self.assertEqual(hour.origins["rain_chance"],"weatherapi")
            self.assertNotIn("rain_chance",hour.cached_fields)
