"""Free data sources for the daily briefing."""

import asyncio
import json
import logging
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time as clock_time, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

UTC = timezone.utc
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
WEATHERAPI_URL = "https://api.weatherapi.com/v1/forecast.json"
MAX_BODY_BYTES = 2 * 1024 * 1024
RUMOUR = re.compile(r"\b(?:rumou?rs?|unconfirmed|speculation|reportedly|leaks?|leaked|tipped)\b", re.I)
PLAIN_URL = re.compile(r"(?:https?://|www\.)[^\s<>]+", re.I)
WEATHER_HOSTS = {"geocoding-api.open-meteo.com", "api.open-meteo.com", "api.met.no", "api.weatherapi.com"}
MAX_MET_COOLDOWN = 24 * 3_600
LOG = logging.getLogger("splatcloud.weather")


def _met_user_agent_version() -> str:
    version = os.getenv("SPLATCLOUD_VERSION", "").strip()
    return version if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,39}", version) else "3.2.3"


class SourceUnavailable(Exception):
    """A source failed without exposing a URL or response body."""

    def __init__(self, reason="unavailable", *, retry_delay=None):
        super().__init__(reason)
        self.retry_delay = retry_delay


class WeatherRequestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # HTTPX logs request URLs as positional arguments, including their query strings.
        return not isinstance(record.args, tuple) or not any(
            isinstance(value, httpx.URL) and value.host in WEATHER_HOSTS for value in record.args
        )


WEATHER_LOG_FILTER = WeatherRequestLogFilter()


@dataclass(frozen=True)
class Feed:
    name: str
    topic: str
    url: str
    hosts: tuple[str, ...]
    official: bool = True
    path_prefix: str = "/"


NEWS_FEEDS = (
    Feed("Apple Newsroom", "Apple", "https://www.apple.com/newsroom/rss-feed.rss", ("www.apple.com",),
         path_prefix="/newsroom/"),
    Feed("MacRumors", "Apple", "https://feeds.macrumors.com/MacRumors-Front", ("www.macrumors.com", "macrumors.com"),
         official=False),
    Feed("OpenAI", "AI", "https://openai.com/news/rss.xml", ("openai.com",)),
    Feed("NVIDIA Blog", "NVIDIA", "https://blogs.nvidia.com/feed/", ("blogs.nvidia.com",), path_prefix="/blog/"),
    Feed("Windows Blog", "Windows", "https://blogs.windows.com/windowsexperience/feed/?format=rss",
         ("blogs.windows.com",)),
    Feed("Windows Central", "Windows", "https://www.windowscentral.com/feeds/tag/windows", ("www.windowscentral.com",),
         official=False),
    Feed("Ars Technica", "Tech", "https://arstechnica.com/feed/", ("arstechnica.com",), official=False),
)


@dataclass(frozen=True)
class Article:
    feed: Feed
    title: str
    link: str
    published: datetime
    excerpt: str
    updated_only: bool = False

    @property
    def confidence(self) -> str:
        if RUMOUR.search(self.title) or (not self.feed.official and RUMOUR.search(self.excerpt)):
            return "Rumour / unconfirmed"
        return "Confirmed" if self.feed.official else "Reported"


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"p", "br", "li", "div", "h1", "h2", "h3"}:
            self.parts.append(" ")


def plain_text(value: str) -> str:
    parser = HTMLText()
    parser.feed(value)
    parser.close()
    text = PLAIN_URL.sub("", "".join(parser.parts))
    clean = "".join(char for char in text if not unicodedata.category(char).startswith("C") or char.isspace())
    return " ".join(clean.split())


def verified_link(value: str, hosts: tuple[str, ...], prefix: str = "/") -> str | None:
    if len(value) > 320 or any(char.isspace() or char in '<>[]\\' or ord(char) < 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username is not None
                or parsed.port not in (None, 443) or not parsed.path.startswith(prefix) or parsed.path == "/"):
            return None
    except ValueError:
        return None
    return urlunsplit(("https", parsed.hostname, parsed.path, "", ""))


def parse_date(text: str) -> datetime | None:
    if not isinstance(text, str) or not text or len(text) > 64:
        return None
    try:
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            value = parsedate_to_datetime(text)
        return value.astimezone(UTC) if value.tzinfo else None
    except (ValueError, OverflowError, TypeError):
        return None


async def public_bytes(http: httpx.AsyncClient, url: str, *, params=None, timeout=10,
                       weather=False, headers=None, metadata=None) -> bytes:
    headers = {"Accept-Encoding": "gzip, deflate" if weather else "identity",
               "User-Agent": "Splatcloud Management Briefing", **(headers or {})}
    try:
        async with asyncio.timeout(timeout):
            for _ in range(3 if weather else 1):
                async with http.stream("GET", url, params=params, follow_redirects=False, headers=headers) as response:
                    status = response.status_code
                    if weather and response.has_redirect_location:
                        target = response.next_request.url
                        if (target.scheme != "https" or target.host != response.url.host
                                or target.port not in (None, 443) or target.userinfo):
                            raise SourceUnavailable("unsafe_redirect")
                        url, params = str(target), None
                        continue
                    if metadata is not None:
                        metadata.update({key.lower(): value for key, value in response.headers.items()})
                        metadata["status"] = status
                        if status == 304:
                            return b""
                    if status != 200:
                        delay = 0.5 if status in (408, 429) or 500 <= status < 600 else None
                        if (retry_after := response.headers.get("Retry-After")) and delay is not None:
                            delay = float(retry_after) if retry_after in ("0", "1") else None
                        raise SourceUnavailable(f"http_{status}", retry_delay=delay)
                    encoding = response.headers.get("Content-Encoding", "identity").lower()
                    if encoding not in (("identity", "gzip", "deflate") if weather else ("identity",)):
                        raise SourceUnavailable("encoding")
                    if response.is_stream_consumed:
                        if len(response.content) > MAX_BODY_BYTES:
                            raise SourceUnavailable("body_limit")
                        return response.content
                    body = bytearray()
                    stream = response.aiter_bytes() if weather else response.aiter_raw()
                    async for chunk in stream:
                        if len(body) + len(chunk) > MAX_BODY_BYTES:
                            raise SourceUnavailable("body_limit")
                        body.extend(chunk)
                    return bytes(body)
            raise SourceUnavailable("too_many_redirects")
    except (TimeoutError, httpx.TimeoutException):
        raise SourceUnavailable("timeout", retry_delay=0.5) from None
    except httpx.HTTPError:
        raise SourceUnavailable("transport", retry_delay=0.5) from None
    except httpx.InvalidURL:
        raise SourceUnavailable("invalid_url") from None


async def public_json(http: httpx.AsyncClient, url: str, **options):
    try:
        body = await public_bytes(http, url, **options)
        return None if (options.get("metadata") or {}).get("status") == 304 else json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise SourceUnavailable("invalid_json", retry_delay=0.5) from None


async def read_feed(http: httpx.AsyncClient, feed: Feed) -> list[Article]:
    try:
        xml = (await public_bytes(http, feed.url)).decode("utf-8-sig")
        if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
            raise SourceUnavailable
        root = ET.fromstring(xml)
    except (ET.ParseError, UnicodeError):
        raise SourceUnavailable from None
    if root.tag == "rss":
        rows = root.findall("channel/item")
    elif root.tag == "{http://www.w3.org/2005/Atom}feed":
        rows = root.findall("{*}entry")
    else:
        raise SourceUnavailable
    articles = []
    for row in rows[:60]:
        published = parse_date(row.findtext("{*}published", "").strip()) or parse_date(
            row.findtext("{*}pubDate", "").strip(),
        )
        updated = parse_date(row.findtext("{*}updated", "").strip())
        from_update = updated is not None and published is None
        stamp = updated if from_update else published
        title = plain_text(row.findtext("{*}title", ""))[:180]
        if stamp is None or not title:
            continue
        for element in row.findall("{*}link"):
            if element.get("rel", "alternate") != "alternate":
                continue
            url = element.get("href") or (element.text or "").strip()
            link = verified_link(url, feed.hosts, feed.path_prefix)
            if link:
                break
        else:
            continue
        excerpt = ""
        for tag in ("summary", "description", "content"):
            element = row.find("{*}" + tag)
            if element is not None:
                excerpt = " ".join(element.itertext())
                if excerpt.strip():
                    break
        articles.append(Article(feed, title, link, stamp, plain_text(excerpt)[:500], from_update))
    return articles


def numeric(value, low: float, high: float) -> float | None:
    if type(value) in (int, float) and low <= value <= high and math.isfinite(value):
        return float(value)
    return None


def at(group: dict, field: str, index: int):
    values = group.get(field)
    if isinstance(values, list) and index is not None and index < len(values):
        return values[index]
    return None


MAX_OPEN_METEO_ROWS = 200


def epoch_rows(group: dict):
    values = group.get("time")
    if not isinstance(values, list):
        return
    for index, value in enumerate(values[:MAX_OPEN_METEO_ROWS]):
        if type(value) is int and 0 <= value < 4_102_444_800:
            yield index, datetime.fromtimestamp(value, UTC)


@dataclass(frozen=True)
class ForecastHour:
    when: datetime
    temperature: float | None
    rain: float | None
    wind: float | None
    rain_mm: float | None = None
    rain_chance: float | None = None
    snow_chance: float | None = None
    origins: dict[str, str] = field(default_factory=dict)
    humidity: float | None = None
    cached_fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Weather:
    temperature: float | None
    feels_like: float | None
    low: float | None
    high: float | None
    hours: tuple[ForecastHour, ...]
    cached_at: datetime | None = None
    provider: str = "open-meteo"
    issued_at: datetime | None = None
    day_rain: float | None = None
    day_snow: float | None = None
    peak_hourly_precipitation: float | None = None
    origins: dict[str, str] = field(default_factory=dict)
    estimates: dict[str, float] = field(default_factory=dict)
    calculated: frozenset[str] = frozenset()
    humidity: float | None = None
    wind: float | None = None
    cached_fields: frozenset[str] = frozenset()


PRIMARY_FIELDS = ("temperature", "feels_like", "low", "high", "peak_hourly_precipitation")
WEATHER_FIELDS = (*PRIMARY_FIELDS, "day_rain", "day_snow", "humidity", "wind")
HOUR_FIELDS = ("temperature", "rain", "wind", "rain_mm", "rain_chance", "snow_chance", "humidity")
ONE_HOUR = timedelta(hours=1)
BRIEFING_HOURS = 6


def mapping(value):
    return value if isinstance(value, dict) else {}


def hour_start(now, zone):
    return now.astimezone(zone).replace(minute=0, second=0, microsecond=0).astimezone(UTC)


def day_bounds(day, zone):
    return (datetime.combine(day, clock_time.min, zone).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), clock_time.min, zone).astimezone(UTC))


def unique_rows(rows):
    indices, duplicates = {}, set()
    for when, row in rows:
        if when in indices:
            duplicates.add(when)
        indices[when] = row
    for when in duplicates:
        del indices[when]
    return indices


def day_estimates(temperatures, now, zone):
    start, end = day_bounds(now.astimezone(zone).date(), zone)
    duration = end - start
    if duration % ONE_HOUR:
        return {}
    samples = [temperatures.get(start + step * ONE_HOUR) for step in range(duration // ONE_HOUR)]
    if samples and all(value is not None for value in samples):
        return {"low": min(samples), "high": max(samples)}
    return {}


def weather_result(current, daily, hours, *, provider, cached_at=None, issued_at=None, estimates=None,
                   peak_hourly_precipitation=None, humidity=None, wind=None):
    low, high, day_rain, day_snow = daily
    if low is not None and high is not None and low > high:
        low = high = None
    readings = (*current, low, high, day_rain, day_snow, peak_hourly_precipitation, humidity, wind)
    if all(value is None for value in readings) and not hours and not estimates:
        raise SourceUnavailable("forecast_has_no_fresh_values")
    return Weather(*current, low, high, tuple(hours), cached_at=cached_at, provider=provider, issued_at=issued_at,
                   day_rain=day_rain, day_snow=day_snow, estimates=estimates or {},
                   peak_hourly_precipitation=peak_hourly_precipitation, humidity=humidity, wind=wind)


def belongs_to_hour(when, start):
    elapsed = when - start
    return timedelta() <= elapsed < BRIEFING_HOURS * ONE_HOUR and elapsed % ONE_HOUR == timedelta()


def fresh_current(stamp, now):
    stamp = numeric(stamp, 0, 4_102_444_800)
    return stamp is not None and -900 <= now.timestamp() - stamp <= 1_800


def open_meteo_values(data, section, values, key, unit):
    units = mapping(data.get(f"{section}_units"))
    return values.get(key) if units.get(key, unit) == unit else None


def read_forecast(data, now: datetime, zone: ZoneInfo, *, cached_at=None) -> Weather:
    if not isinstance(data, dict) or data.get("error"):
        raise SourceUnavailable("forecast_payload")
    current, daily, hourly = (mapping(data.get(key)) for key in ("current", "daily", "hourly"))
    temperature = feels_like = humidity = current_wind = None
    if cached_at is None and fresh_current(current.get("time"), now):
        temperature = numeric(open_meteo_values(data, "current", current, "temperature_2m", "°C"), -90, 65)
        feels_like = numeric(open_meteo_values(data, "current", current, "apparent_temperature", "°C"), -100, 80)
        humidity = numeric(open_meteo_values(data, "current", current, "relative_humidity_2m", "%"), 0, 100)
        current_wind = numeric(open_meteo_values(data, "current", current, "wind_speed_10m", "km/h"), 0, 500)

    # Open-Meteo groups daily values in 24-hour buckets at a fixed offset.
    # A real local day can be 23 or 25 hours. Use exact local hourly coverage there.
    day_start, day_end = day_bounds(now.astimezone(zone).date(), zone)
    day_duration = day_end - day_start
    matching_zone = data.get("timezone", zone.key) == zone.key
    low = high = peak = None
    daily_rows = unique_rows((when, index) for index, when in epoch_rows(daily))
    if day_duration == timedelta(days=1) and matching_zone:
        index = daily_rows.get(day_start)
        if index is not None:
            values = {key: open_meteo_values(data, "daily", daily, key, unit) for key, unit in (
                ("temperature_2m_min", "°C"), ("temperature_2m_max", "°C"), ("precipitation_probability_max", "%"),
            )}
            low = numeric(at(values, "temperature_2m_min", index), -90, 65)
            high = numeric(at(values, "temperature_2m_max", index), -90, 65)
            peak = numeric(at(values, "precipitation_probability_max", index), 0, 100)

    values = {key: open_meteo_values(data, "hourly", hourly, key, unit) for key, unit in (
        ("temperature_2m", "°C"), ("precipitation_probability", "%"), ("wind_speed_10m", "km/h"),
        ("relative_humidity_2m", "%"), ("precipitation", "mm"),
    )}
    rows = unique_rows((when, index) for index, when in epoch_rows(hourly))
    temperatures = {when: numeric(at(values, "temperature_2m", index), -90, 65) for when, index in rows.items()}
    probabilities = {when: numeric(at(values, "precipitation_probability", index), 0, 100)
                     for when, index in rows.items()}
    estimates = day_estimates(temperatures, now, zone)
    stamps, chances = hourly.get("time"), values["precipitation_probability"]
    if (matching_zone and day_duration in (23 * ONE_HOUR, 25 * ONE_HOUR)
            and isinstance(stamps, list) and isinstance(chances, list)
            and len(stamps) == len(chances) <= MAX_OPEN_METEO_ROWS):
        # The preceding-hour labels run from the first hour's end through
        # next local midnight. Missing or duplicate stamps leave a gap.
        day_probabilities = [probabilities.get(day_start + step * ONE_HOUR)
                             for step in range(1, day_duration // ONE_HOUR + 1)]
        if all(chance is not None for chance in day_probabilities):
            estimates["peak_hourly_precipitation"] = max(day_probabilities)

    start = hour_start(now, zone)
    hours = []
    for step in range(BRIEFING_HOURS):
        when = start + step * ONE_HOUR
        if cached_at is not None and when < now:
            continue
        index = rows.get(when)
        # Open-Meteo labels probability with the end of the preceding hour.
        rain = probabilities.get(when + ONE_HOUR)
        wind = numeric(at(values, "wind_speed_10m", index), 0, 500)

        temp = temperatures.get(when)
        rh = numeric(at(values, "relative_humidity_2m", index), 0, 100)
        # Like probability, the amount at the end stamp represents the prior hour.
        amount = numeric(at(values, "precipitation", rows.get(when + ONE_HOUR)), 0, 500)
        if any(value is not None for value in (temp, rain, wind, rh, amount)):
            hours.append(ForecastHour(when.astimezone(zone), temp, rain, wind, rain_mm=amount, humidity=rh))
    return weather_result((temperature, feels_like), (low, high, None, None), hours, provider="open-meteo",
                          cached_at=cached_at, estimates=estimates, peak_hourly_precipitation=peak,
                          humidity=humidity, wind=current_wind)


def apparent_temperature(temperature, humidity, wind):
    if any(value is None for value in (temperature, humidity, wind)):
        return None
    # Steadman's shade approximation: temperature in Celsius, humidity in
    # percent, and 10 m wind speed in metres per second.
    vapour_pressure = humidity / 100 * 6.105 * math.exp(17.27 * temperature / (237.7 + temperature))
    return numeric(temperature + 0.33 * vapour_pressure - 0.70 * wind - 4, -100, 80)


def met_forecast(data, now, zone):
    properties = mapping(mapping(data).get("properties"))
    meta = mapping(properties.get("meta"))
    issued = parse_date(meta.get("updated_at", ""))
    if issued is None or not -timedelta(minutes=15) <= now - issued <= timedelta(hours=18):
        raise SourceUnavailable("met_model_timestamp")
    series = properties.get("timeseries")
    if not isinstance(series, list):
        raise SourceUnavailable("met_series")
    candidates = ((parse_date(mapping(row).get("time")), mapping(row).get("data")) for row in series[:200])
    rows = unique_rows((when, mapping(values)) for when, values in candidates if when is not None)
    units = mapping(meta.get("units"))

    def met_value(values, key, unit, low, high):
        return numeric(values.get(key), low, high) if units.get(key, unit) == unit else None

    start = hour_start(now, zone)
    temperature = feels_like = shade = humidity = current_wind = None
    temperatures, hours = {}, []
    for when, values in sorted(rows.items()):
        instant = mapping(mapping(values.get("instant")).get("details"))
        temp = met_value(instant, "air_temperature", "celsius", -90, 65)
        temperatures[when] = temp
        if not belongs_to_hour(when, start):
            continue
        upcoming = mapping(mapping(values.get("next_1_hours")).get("details"))
        wind = met_value(instant, "wind_speed", "m/s", 0, 138)
        chance = met_value(upcoming, "probability_of_precipitation", "%", 0, 100)
        amount = met_value(upcoming, "precipitation_amount", "mm", 0, 500)
        rh = met_value(instant, "relative_humidity", "%", 0, 100)
        wind_kph = wind * 3.6 if wind is not None else None
        if when == start:
            temperature = temp
            feels_like = met_value(instant, "apparent_air_temperature", "celsius", -100, 80)
            humidity, current_wind = rh, wind_kph
            shade = apparent_temperature(temp, humidity, wind)
        if any(value is not None for value in (temp, wind, chance, amount, rh)):
            hours.append(ForecastHour(when.astimezone(zone), temp, chance, wind_kph, amount, humidity=rh))
    estimates = day_estimates(temperatures, now, zone)
    if shade is not None:
        estimates["feels_like"] = shade
    return weather_result((temperature, feels_like), (None, None, None, None), hours, provider="met",
                          issued_at=issued, estimates=estimates, humidity=humidity, wind=current_wind)


def weatherapi_day_matches(day, source_zone, now, zone):
    local_day = now.astimezone(zone).date()
    if day.get("date") != local_day.isoformat() or not isinstance(source_zone, str) or len(source_zone) > 100:
        return False
    try:
        return day_bounds(local_day, ZoneInfo(source_zone)) == day_bounds(local_day, zone)
    except (ZoneInfoNotFoundError, ValueError):
        return False


def weatherapi_forecast(data, now, zone):
    data = mapping(data)
    if data.get("error"):
        raise SourceUnavailable("weatherapi_payload")
    current = mapping(data.get("current"))
    temperature = feels_like = humidity = current_wind = None
    if fresh_current(current.get("last_updated_epoch"), now):
        temperature = numeric(current.get("temp_c"), -90, 65)
        feels_like = numeric(current.get("feelslike_c"), -100, 80)
        humidity = numeric(current.get("humidity"), 0, 100)
        current_wind = numeric(current.get("wind_kph"), 0, 500)
    day_values = []
    rows = []
    days = mapping(data.get("forecast")).get("forecastday")
    if isinstance(days, list):
        for entry in days[:2]:
            entry = mapping(entry)
            if weatherapi_day_matches(entry, mapping(data.get("location")).get("tz_id"), now, zone):
                day_values.append(mapping(entry.get("day")))
            entries = entry.get("hour")
            if isinstance(entries, list):
                for row in entries[:26]:
                    row = mapping(row)
                    stamp = row.get("time_epoch")
                    if type(stamp) is int and 0 <= stamp < 4_102_444_800:
                        rows.append((datetime.fromtimestamp(stamp, UTC), row))
    day = day_values[0] if len(day_values) == 1 else {}
    daily = (numeric(day.get("mintemp_c"), -90, 65), numeric(day.get("maxtemp_c"), -90, 65),
             numeric(day.get("daily_chance_of_rain"), 0, 100), numeric(day.get("daily_chance_of_snow"), 0, 100))
    start = hour_start(now, zone)
    hours = []
    for when, row in sorted(unique_rows(rows).items()):
        if not belongs_to_hour(when, start):
            continue
        temp = numeric(row.get("temp_c"), -90, 65)
        wind = numeric(row.get("wind_kph"), 0, 500)
        rain = numeric(row.get("chance_of_rain"), 0, 100)
        snow = numeric(row.get("chance_of_snow"), 0, 100)
        rh = numeric(row.get("humidity"), 0, 100)
        amount = numeric(row.get("precip_mm"), 0, 500)
        if any(value is not None for value in (temp, wind, rain, snow, rh, amount)):
            hours.append(ForecastHour(when.astimezone(zone), temp, None, wind, rain_mm=amount, rain_chance=rain,
                                      snow_chance=snow, humidity=rh))
    return weather_result((temperature, feels_like), daily, hours, provider="weatherapi",
                          humidity=humidity, wind=current_wind)


def merge_weather(forecasts, *, use_estimates=False):
    daily, origins, calculated = {}, {}, set()
    daily_cache = {}
    slots = {}

    def add_value(key, value, weather, *, estimate=False):
        if value is None or key in daily:
            return
        if key == "low" and value > daily.get("high", math.inf):
            return
        if key == "high" and value < daily.get("low", -math.inf):
            return
        daily[key], origins[key] = value, weather.provider
        if weather.cached_at is not None:
            daily_cache[key] = weather.cached_at
        if estimate:
            calculated.add(key)

    # Live measurements and valid model-derived values win over older snapshots.
    # A cached current sample is never accepted; read_forecast also withholds it.
    current_keys = {"temperature", "feels_like", "humidity", "wind"}
    live = [sample for sample in forecasts if sample.cached_at is None]
    cached = [sample for sample in forecasts if sample.cached_at is not None]
    for group in (live, cached):
        for weather in group:
            for key in WEATHER_FIELDS:
                if weather.cached_at is None or key not in current_keys:
                    add_value(key, getattr(weather, key), weather)
            for hour in weather.hours:
                # A fall-back day may display two 02:00 slots; key by UTC instant.
                readings, hour_origins, cache, when = slots.setdefault(
                    hour.when.astimezone(UTC), ({}, {}, {}, hour.when),
                )
                for key in HOUR_FIELDS:
                    value = getattr(hour, key)
                    if value is None or key in readings:
                        continue
                    if (key == "rain" and weather.cached_at is not None
                            and any(k in readings and k not in cache for k in ("rain_chance", "snow_chance", "rain_mm"))):
                        continue  # Keep live amounts and specific odds ahead of cached probabilities.
                    readings[key], hour_origins[key] = value, weather.provider
                    if weather.cached_at is not None:
                        cache[key] = weather.cached_at
        if use_estimates:
            for weather in group:
                for key, value in weather.estimates.items():
                    if weather.cached_at is None or key not in current_keys:
                        add_value(key, value, weather, estimate=True)

    hours, used_stamps = [], list(daily_cache.values())
    for readings, hour_origins, cache, when in (slots[stamp] for stamp in sorted(slots)):
        if "rain" in readings:
            hidden = ("rain_mm", "rain_chance", "snow_chance")
        elif "rain_chance" in readings:
            hidden = ("rain_mm",)
        else:
            hidden = ()
        for key in hidden:
            readings.pop(key, None)
            hour_origins.pop(key, None)
            cache.pop(key, None)
        if readings:
            hours.append(ForecastHour(when, readings.pop("temperature", None), readings.pop("rain", None),
                                      readings.pop("wind", None), origins=hour_origins,
                                      cached_fields=frozenset(cache), **readings))
            used_stamps.extend(cache.values())
    met_used = "met" in origins.values() or any("met" in hour.origins.values() for hour in hours)
    primary_source = (live or cached)[0]
    return Weather(*(daily.get(key) for key in WEATHER_FIELDS[:4]), tuple(hours),
                   cached_at=min(used_stamps) if used_stamps else None, provider=primary_source.provider,
                   issued_at=next((item.issued_at for item in forecasts if item.provider == "met"), None) if met_used else None,
                   day_rain=daily.get("day_rain"), day_snow=daily.get("day_snow"),
                   peak_hourly_precipitation=daily.get("peak_hourly_precipitation"),
                   humidity=daily.get("humidity"), wind=daily.get("wind"),
                   origins=origins, calculated=frozenset(calculated), cached_fields=frozenset(daily_cache))


def has_core_gaps(weather):
    return (weather.temperature is None or weather.feels_like is None or weather.low is None or weather.high is None
            or weather.humidity is None or weather.wind is None
            or len(weather.hours) < BRIEFING_HOURS
            or any(None in (hour.temperature, hour.rain, hour.wind) for hour in weather.hours))


def log_forecast_coverage(primary, forecast):
    reasons, gaps = [], []
    if forecast.cached_at is not None:
        reasons.append("cached")
    if primary is None:
        if forecast.cached_at is None:
            reasons.append("primary_unavailable")
    else:
        gaps.extend(key for key in (*PRIMARY_FIELDS, "humidity", "wind") if getattr(primary, key) is None)
        for field_name, attribute in (("hourly_temperature", "temperature"),
                                      ("hourly_precipitation", "rain"), ("hourly_wind", "wind")):
            missing = BRIEFING_HOURS - sum(getattr(hour, attribute) is not None for hour in primary.hours)
            if missing:
                gaps.append(f"{field_name}:{missing}")
        if gaps:
            reasons.append("primary_missing_or_invalid")
    if forecast.calculated:
        reasons.append("derived")
    if reasons:
        origins = set(forecast.origins.values())
        for hour in forecast.hours:
            origins.update(hour.origins.values())
        providers = [provider for provider in ("open-meteo", "met", "weatherapi") if provider in origins]
        if any(provider != "open-meteo" for provider in providers):
            reasons.append("fallback")
        LOG.info("Weather forecast coverage providers=%s reasons=%s primary_gaps=%s derived=%s",
                 ",".join(providers), ",".join(reasons), ",".join(gaps) or "-",
                 ",".join(sorted(forecast.calculated)) or "-")


class WeatherSource:
    def __init__(self, http: httpx.AsyncClient, city: str, country: str, zone: ZoneInfo, *,
                 coordinates=None, met_contact="", weatherapi_key=""):
        self.http = http
        self.city = city
        self.country = country
        self.zone = zone
        self.location_names = {city, city.split(",", 1)[0].strip()} - {""}
        self.coordinates = coordinates
        self.fixed_coordinates = coordinates is not None
        self.met_contact = met_contact
        self.weatherapi_key = weatherapi_key
        self.met_data = self.met_modified = None
        self.met_next_request = 0.0
        self.geocache_until = 0.0
        self.last_forecast = None
        self.forecast_cache = []
        if self.configured:
            logging.getLogger("httpx").addFilter(WEATHER_LOG_FILTER)

    @property
    def configured(self) -> bool:
        return bool(self.city or self.coordinates)

    def redact(self, text: str) -> str:
        if self.weatherapi_key:
            text = text.replace(self.weatherapi_key, "[credential hidden]")
        for name in sorted(self.location_names, key=len, reverse=True):
            # A flexible separator also matches city names in publisher URL slugs.
            pattern = r"[\s_\-]+".join(re.escape(part) for part in name.split())
            text = re.sub(rf"(?<!\w){pattern}(?!\w)", "[location hidden]", text, flags=re.I)
        if self.coordinates:
            for value in self.coordinates:
                text = re.sub(rf"(?<![\d.]){re.escape(str(value))}0*(?!\d|\.\d)", "[coordinate hidden]", text)
        return text

    async def request(self, stage, url, params, *, retry=True, **options):
        for attempt in (1, 2) if retry else (1,):
            try:
                return await public_json(self.http, url, params=params, weather=True,
                                         timeout=2.5 if attempt == 1 else 1.5, **options)
            except SourceUnavailable as error:
                again = retry and attempt == 1 and error.retry_delay is not None and error.retry_delay <= 0.5
                LOG.warning("Weather %s attempt %d failed (%s), retry=%s", stage, attempt, error, again)
                if not again:
                    raise
                await asyncio.sleep(error.retry_delay)

    async def geocode(self) -> tuple[float, float]:
        if self.fixed_coordinates or (self.coordinates and time.monotonic() < self.geocache_until):
            return self.coordinates
        params = {"name": self.city, "count": 10, "language": "en"}
        if self.country:
            params["countryCode"] = self.country
        data = await self.request("geocoding", GEOCODING_URL, params)
        candidates = data.get("results", []) if isinstance(data, dict) else []
        if not isinstance(candidates, list):
            raise SourceUnavailable("geocoding_payload")
        valid = []
        for row in candidates[:10]:
            if not isinstance(row, dict) or (self.country and row.get("country_code") != self.country):
                continue
            latitude = numeric(row.get("latitude"), -90, 90)
            longitude = numeric(row.get("longitude"), -180, 180)
            name = row.get("name")
            if (latitude is not None and longitude is not None and isinstance(name, str)
                    and 0 < len(name.strip()) <= 120 and isinstance(row.get("country_code"), str)):
                valid.append((row, latitude, longitude))
        city = self.city.split(",", 1)[0].strip().casefold()
        exact = [entry for entry in valid if entry[0]["name"].casefold() == city]
        if not self.country and "," not in self.city and len({entry[0].get("country_code") for entry in exact}) > 1:
            raise SourceUnavailable("geocoding_ambiguous")
        if exact:
            best = max(exact, key=lambda entry: numeric(entry[0].get("population"), 0, 1e9) or 0)
        elif len(valid) == 1:
            best = valid[0]
        else:
            raise SourceUnavailable("geocoding_no_unique_match")
        row, latitude, longitude = best
        self.location_names.update((row["name"].strip(), self.city.split(",", 1)[0].strip()))
        self.location_names.discard("")
        if self.coordinates is not None and self.coordinates != (latitude, longitude):
            self.last_forecast = self.met_data = self.met_modified = None
            self.forecast_cache.clear()
            self.met_next_request = 0.0
        self.coordinates = latitude, longitude
        self.geocache_until = time.monotonic() + 7 * 24 * 3_600
        return self.coordinates

    def cached_open_meteo(self, now, snapshots):
        for key, fetched, data in reversed(snapshots):
            if key != (self.coordinates, self.zone.key):
                continue
            if not timedelta() <= now.astimezone(UTC) - fetched.astimezone(UTC) <= timedelta(hours=30):
                continue
            try:
                yield read_forecast(data, now, self.zone, cached_at=fetched)
            except SourceUnavailable:
                continue

    async def forecast(self, now: datetime) -> Weather:
        if not self.configured:
            raise SourceUnavailable
        try:
            return await self.fresh_forecast(now)
        except (SourceUnavailable, TimeoutError) as error:
            LOG.warning("Weather forecast unavailable (%s)", error if isinstance(error, SourceUnavailable) else "budget")
            cached = list(self.cached_open_meteo(now, self.forecast_cache))
            if not cached:
                raise
            forecast = merge_weather(cached, use_estimates=True)
            log_forecast_coverage(None, forecast)
            return forecast

    async def fresh_forecast(self, now: datetime) -> Weather:
        forecasts = []
        previous = tuple(self.forecast_cache)
        try:
            async with asyncio.timeout(14):
                await self.collect_forecasts(now, forecasts)
        except TimeoutError:
            if not forecasts:
                raise
            LOG.warning("Weather fallback budget exhausted")
        if not forecasts:
            raise SourceUnavailable("all_providers")
        primary = forecasts[0] if forecasts[0].provider == "open-meteo" else None
        # A partial later response must not erase the remaining forecast for this location.
        forecasts.extend(self.cached_open_meteo(now, previous))
        forecast = merge_weather(forecasts, use_estimates=True)
        log_forecast_coverage(primary, forecast)
        return forecast

    async def collect_forecasts(self, now, forecasts):
        try:
            latitude, longitude = await self.geocode()
        except SourceUnavailable:
            if not self.coordinates or time.monotonic() >= self.geocache_until + 23 * 24 * 3_600:
                raise
            latitude, longitude = self.coordinates
            LOG.info("Weather using previously verified geocoding")
        try:
            forecasts.append(await self.open_meteo(now, latitude, longitude))
        except SourceUnavailable as error:
            LOG.warning("Weather primary unavailable (%s)", error)
        if self.met_contact and (not forecasts or has_core_gaps(merge_weather(forecasts, use_estimates=True))):
            try:
                forecasts.append(await self.met(now, latitude, longitude))
            except SourceUnavailable as error:
                LOG.warning("Weather MET Norway unavailable (%s)", error)
        if not self.weatherapi_key:
            return
        if forecasts:
            available = merge_weather(forecasts, use_estimates=True)
            if available.peak_hourly_precipitation is not None and not has_core_gaps(available):
                return
        try:
            data = await self.request("WeatherAPI.com", WEATHERAPI_URL, {
                "q": f"{latitude},{longitude}", "key": self.weatherapi_key, "days": 2,
                "aqi": "no", "alerts": "no",
            }, retry=False)
            forecasts.append(weatherapi_forecast(data, now, self.zone))
        except SourceUnavailable as error:
            LOG.warning("Weather WeatherAPI.com unavailable (%s)", error)

    async def open_meteo(self, now, latitude, longitude):
        data = await self.request("Open-Meteo forecast", FORECAST_URL, {
            "latitude": latitude, "longitude": longitude, "timezone": self.zone.key, "timeformat": "unixtime",
            "forecast_days": 2, "temperature_unit": "celsius", "wind_speed_unit": "kmh",
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m",
            "daily": "temperature_2m_min,temperature_2m_max,precipitation_probability_max",
            "hourly": "temperature_2m,precipitation_probability,precipitation,wind_speed_10m,relative_humidity_2m",
            "precipitation_unit": "mm",
        })
        weather = read_forecast(data, now, self.zone)
        self.last_forecast = now, data
        self.forecast_cache = [*self.forecast_cache[-2:], (((latitude, longitude), self.zone.key), now, data)]
        return weather

    async def met(self, now, latitude, longitude):
        tick = time.monotonic()
        if tick < self.met_next_request:
            if self.met_data is None:
                raise SourceUnavailable("met_cooldown")
            return met_forecast(self.met_data, now, self.zone)
        self.met_next_request = tick + 3 * 3_600
        headers = {"User-Agent": f"Splatcloud-Management/{_met_user_agent_version()} {self.met_contact}", "Accept": "application/json"}
        if self.met_modified:
            headers["If-Modified-Since"] = self.met_modified
        metadata = {}
        try:
            data = await self.request("MET Norway", MET_URL, {
                "lat": f"{math.trunc(latitude * 10_000) / 10_000:.4f}",
                "lon": f"{math.trunc(longitude * 10_000) / 10_000:.4f}",
            }, retry=False, headers=headers, metadata=metadata)
            data = self.met_data if data is None else data
            weather = met_forecast(data, now, self.zone)
        except SourceUnavailable as error:
            status = metadata.get("status")
            if status in (408, 429) or (isinstance(status, int) and 500 <= status < 600) or (
                str(error) in {"timeout", "transport", "invalid_json", "met_model_timestamp", "met_series",
                               "forecast_has_no_fresh_values"} and (status is None or status in (200, 304))
            ):
                # A successful HTTP transfer remains subject to MET's 3-hour cache
                # minimum even if its payload cannot be used. Pure failures may retry
                # on demand sooner, but never before either server deadline.
                delay = 3 * 3_600 if status in (200, 304) else 300
                expiry = parse_date(metadata.get("expires", ""))
                if expiry is not None:
                    delay = max(delay, (expiry - now).total_seconds())
                header = metadata.get("retry-after", "")
                if isinstance(header, str):
                    if header.isascii() and header.isdecimal() and len(header) <= 10:
                        delay = max(delay, int(header))
                    elif (retry_at := parse_date(header)) is not None:
                        delay = max(delay, (retry_at - now).total_seconds())
                self.met_next_request = tick + min(delay, MAX_MET_COOLDOWN)
                if self.met_data is not None:
                    try:
                        cached = met_forecast(self.met_data, now, self.zone)
                    except SourceUnavailable:
                        pass  # Keep the original refresh error for diagnostics.
                    else:
                        LOG.info("Weather using previously validated MET model after refresh failure")
                        return cached
            raise
        expiry = parse_date(metadata.get("expires", ""))
        if expiry is not None:
            self.met_next_request = max(self.met_next_request, tick + min((expiry - now).total_seconds(), MAX_MET_COOLDOWN))
        self.met_data = data
        self.met_modified = metadata.get("last-modified", self.met_modified)
        return weather
