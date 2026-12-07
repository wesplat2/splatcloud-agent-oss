import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
import httpx

import briefing_sources as w

NOW = datetime(2026, 12, 2, 6, tzinfo=timezone.utc)
ZONE = ZoneInfo('Europe/Rome')

def payload(now, valid_at=None):
    return {'properties': {'meta': {'updated_at': now.isoformat()}, 'timeseries': [{
        'time': w.hour_start(valid_at or now, ZONE).isoformat(),
        'data': {'instant': {'details': {'air_temperature': 9, 'wind_speed': 2}}}
    }]}}

class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def drive(self, met_handler, execute):
        tick = [1_000.0]
        calls = []
        def handler(req):
            if req.url.host != 'api.met.no':
                return httpx.Response(400)
            calls.append(req)
            return met_handler(len(calls))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            s = w.WeatherSource(client, 'Synthetic City', 'IT', ZONE,
                                coordinates=(1.12345, -2.13579), met_contact='weather@example.org')
            with patch.object(w, 'time', type('Clock', (), {'monotonic': staticmethod(lambda: tick[0])})):
                await execute(s, tick, calls)

    async def test_transient_503_recovers_on_next_demand_after_five_minutes(self):
        async def run(s, tick, calls):
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW)
            tick[0] += 299
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW + timedelta(seconds=299))
            self.assertEqual(len(calls), 1)
            tick[0] += 1
            self.assertEqual((await s.forecast(NOW + timedelta(minutes=5))).temperature, 9)
            self.assertEqual(len(calls), 2)
        await self.drive(lambda n: httpx.Response(503) if n == 1 else
                         httpx.Response(200, json=payload(NOW)), run)

    async def test_retry_after_seconds_and_http_date(self):
        for header in ['1800', format_datetime(NOW + timedelta(minutes=30), usegmt=True)]:
            with self.subTest(header=header):
                async def run(s, tick, calls):
                    with self.assertRaises(w.SourceUnavailable):
                        await s.forecast(NOW)
                    tick[0] += 1799
                    with self.assertRaises(w.SourceUnavailable):
                        await s.forecast(NOW + timedelta(seconds=1799))
                    self.assertEqual(len(calls), 1)
                    tick[0] += 1
                    self.assertEqual((await s.forecast(NOW + timedelta(minutes=30))).temperature, 9)
                await self.drive(lambda n: httpx.Response(429, headers={'Retry-After': header}) if n == 1
                                 else httpx.Response(200, json=payload(NOW)), run)

    async def test_refresh_failure_reuses_valid_model_on_same_call(self):
        async def run(s, tick, calls):
            self.assertIsNotNone((await s.met(NOW, 41.9, 12.5)).issued_at)
            self.assertEqual(s.met_next_request, tick[0] + 4 * 3600)
            tick[0] += 4 * 3600
            self.assertEqual((await s.forecast(NOW + timedelta(hours=4))).temperature, 9)
            self.assertEqual(calls[-1].headers.get('If-Modified-Since'), format_datetime(NOW, usegmt=True))
        await self.drive(lambda n: httpx.Response(200, json=payload(NOW, NOW + timedelta(hours=4)), headers={
            'Expires': format_datetime(NOW + timedelta(hours=4), usegmt=True),
            'Last-Modified': format_datetime(NOW, usegmt=True)}) if n == 1 else httpx.Response(503), run)

    async def test_expired_cached_model_is_not_reported(self):
        async def run(s, tick, calls):
            await s.met(NOW, 41.9, 12.5)
            tick[0] += 19 * 3600
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW + timedelta(hours=19))
            self.assertEqual(len(calls), 2)
        await self.drive(lambda n: httpx.Response(200, json=payload(NOW)) if n == 1 else httpx.Response(503), run)

    async def test_invalid_http_200_payload_keeps_three_hour_minimum(self):
        for bad in (lambda: httpx.Response(200, json={'properties': {}}),
                    lambda: httpx.Response(200, text='{invalid json')):
            async def run(s, tick, calls):
                with self.assertRaises(w.SourceUnavailable):
                    await s.forecast(NOW)
                tick[0] += 3 * 3600 - 1
                with self.assertRaises(w.SourceUnavailable):
                    await s.forecast(NOW + timedelta(seconds=3 * 3600 - 1))
                self.assertEqual(len(calls), 1)
                tick[0] += 1
                self.assertEqual((await s.forecast(NOW + timedelta(hours=3))).temperature, 9)
            await self.drive(lambda n: bad() if n == 1
                             else httpx.Response(200, json=payload(NOW, NOW + timedelta(hours=3))), run)

    async def test_transient_expires_and_retry_after_apply_the_later_deadline(self):
        headers = {'Expires': format_datetime(NOW + timedelta(minutes=45), usegmt=True), 'Retry-After': '1800'}
        async def run(s, tick, calls):
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW)
            tick[0] += 2699
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW + timedelta(seconds=2699))
            self.assertEqual(len(calls), 1)
            tick[0] += 1
            self.assertEqual((await s.forecast(NOW + timedelta(minutes=45))).temperature, 9)
        await self.drive(lambda n: httpx.Response(503, headers=headers) if n == 1
                         else httpx.Response(200, json=payload(NOW)), run)

    async def test_permanent_rejection_is_not_retried_after_five_minutes(self):
        async def run(s, tick, calls):
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW)
            tick[0] += 300
            with self.assertRaises(w.SourceUnavailable):
                await s.forecast(NOW + timedelta(minutes=5))
            self.assertEqual(len(calls), 1)
        await self.drive(lambda n: httpx.Response(403), run)

if __name__ == '__main__':
    unittest.main()
