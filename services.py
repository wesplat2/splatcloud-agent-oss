"""Cached service observations and bounded, private operational telemetry."""

import asyncio
import ipaddress
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_ISREG
from urllib.parse import urlsplit

import httpx

from health import INTERVAL, HealthLog, slot_at

BACKUP_MARKER = Path('/run/splatcloud/backup-status.json')
JELLYFIN_BACKUP_MARKER = BACKUP_MARKER.with_name('jellyfin-backup-status.json')
BACKUP_STALE_AFTER = timedelta(hours=30).total_seconds()


def channel_id(env, key):
    value = env.get(key, '').strip()
    if not value:
        return None
    if not re.fullmatch(r'[1-9][0-9]{0,19}', value) or int(value) >= 2**64:
        raise ValueError(f'{key} must be a positive Discord channel ID.')
    return int(value)


@dataclass(frozen=True)
class V3Settings:
    ideas_channel: int | None = None
    announcements_channel: int | None = None
    jellyfin_health: str = ''
    version: str = 'Unavailable'

    @classmethod
    def from_env(cls, env):
        url = env.get('JELLYFIN_HEALTH_URL', '').strip()
        if url:
            try:
                parsed = urlsplit(url)
                if (len(url) > 300 or not re.fullmatch(r'https?://[A-Za-z0-9.:\[\]-]+(?:/[A-Za-z0-9_-]+)*/health', url)
                        or not parsed.hostname or parsed.port == 0):
                    raise ValueError
                host = parsed.hostname.rstrip('.')
                try:
                    address = ipaddress.ip_address(host)
                except ValueError:
                    address = None
                if address is not None:
                    address = getattr(address, 'ipv4_mapped', None) or address
                if (host in {'metadata', 'metadata.google.internal'} or
                        address and (address.is_link_local or address.is_multicast or address.is_unspecified)):
                    raise ValueError
            except ValueError:
                raise ValueError('JELLYFIN_HEALTH_URL must identify the fixed Jellyfin /health endpoint.') from None
        version = env.get('SPLATCLOUD_VERSION', '').strip() or 'Unavailable'
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}', version):
            raise ValueError('SPLATCLOUD_VERSION must be a short version or revision identifier.')
        return cls(channel_id(env, 'IDEAS_CHANNEL_ID'), channel_id(env, 'ANNOUNCEMENTS_CHANNEL_ID'), url, version)


class Services:
    _NEXTCLOUD_PLAYBACK_RISK = frozenset({'Degraded', 'Unavailable', 'Under maintenance'})

    def __init__(self, http, settings, history, store):
        self.http = http
        self.settings = settings
        self.history = history
        self.store = store
        self.jellyfin_history = HealthLog(history.db, 'jellyfin') if settings.jellyfin_health else None
        self.jellyfin_lock = asyncio.Lock()

    async def poll_jellyfin(self, now):
        history = self.jellyfin_history
        if history is None:
            return None
        async with self.jellyfin_lock:
            if history.has_check(now):
                return None
            return history.record(now, await self._probe_jellyfin(), None)

    async def _probe_jellyfin(self):
        try:
            async with asyncio.timeout(4):
                async with self.http.stream('GET', self.settings.jellyfin_health, follow_redirects=False,
                                            headers={'Accept-Encoding': 'identity'}) as response:
                    if response.status_code >= 500:
                        return 'failed'
                    if (response.status_code != 200
                            or response.headers.get('content-encoding', 'identity').lower() != 'identity'):
                        return 'unknown'
                    if response.is_stream_consumed:
                        body = response.content[:65]
                    else:
                        body = bytearray()
                        async for chunk in response.aiter_raw():
                            body.extend(chunk[:65 - len(body)])
                            if len(body) > 64:
                                break
                    return 'reachable' if len(body) <= 64 and body.strip() == b'Healthy' else 'unknown'
        except (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError):
            return 'unknown'
        except (TimeoutError, httpx.HTTPError):
            return 'failed'

    def nextcloud_state(self, now, configured):
        latest = self.history.current(now)
        if self.store.maintenance():
            return 'Under maintenance'
        if not configured:
            return 'Not configured'
        if latest is None or latest.state == 'unknown':
            return 'Unknown'
        if latest.state == 'reachable':
            return 'Operational'
        return 'Unavailable' if self.history.ongoing_failure(now) else 'Degraded'

    def _jellyfin_check_state(self, now):
        history = self.jellyfin_history
        if history is None:
            return 'Not configured'
        check = history.current(now)
        if check is None or check.state == 'unknown':
            return 'Unknown'
        if check.state == 'failed':
            return 'Unavailable' if history.ongoing_failure(now) else 'Degraded'
        return 'Operational'

    def jellyfin_state(self, now, nextcloud_configured):
        state = self._jellyfin_check_state(now)
        if (state == 'Operational'
                and self.nextcloud_state(now, nextcloud_configured) in self._NEXTCLOUD_PLAYBACK_RISK):
            return 'Degraded · Jellyfin responds, Nextcloud may affect playback'
        return state

    def jellyfin_briefing(self, now, nextcloud_configured, *, shared):
        history = self.jellyfin_history
        if history is None:
            return []
        lines = [self.jellyfin_state(now, nextcloud_configured)]
        incident = history.latest_incident(now)
        if incident is None:
            return lines
        if incident.recovered_at is None or incident.recovered_at > now.timestamp():
            if shared:
                lines.append('An outage remains open.')
            else:
                lines.append(f'Outage confirmed <t:{incident.confirmed_at}:f> · recovery unverified.')
        elif incident.recovered_at >= (now - timedelta(days=1)).timestamp():
            if shared:
                lines.append('A recent outage recovered.')
            else:
                lines.append(f'Outage confirmed <t:{incident.confirmed_at}:f> · recovered <t:{incident.recovered_at}:f>.')
        return lines

    def states(self, now, nextcloud_configured):
        nextcloud = self.nextcloud_state(now, nextcloud_configured)
        jellyfin = self._jellyfin_check_state(now)
        playback = 'Not verified'
        if jellyfin == 'Operational' and nextcloud in self._NEXTCLOUD_PLAYBACK_RISK:
            playback += ' · Nextcloud may affect playback'
        return (
            ('Splatcloud Nextcloud', nextcloud),
            ('Splatcloud Management (Discord agent)', 'Responding to this command'),
            ('Splatcloud+ Jellyfin (private health check)', jellyfin),
            ('Splatcloud+ public playback', playback),
        )

    def availability(self, now, seconds):
        end = slot_at(now)
        expected = seconds // INTERVAL
        start = end - (expected - 1) * INTERVAL
        counts = dict(self.history.db.execute('''SELECT state, count(*) FROM nextcloud_health_checks
            WHERE slot BETWEEN ? AND ? AND checked_at<=? GROUP BY state''', (start, end, int(now.timestamp()))))
        successes = counts.get('reachable', 0)
        known = successes + counts.get('failed', 0)
        coverage = f'{known}/{expected} observed'
        if not known:
            return f'Unavailable · {coverage}'
        if known == expected:
            return f'{successes / expected:.2%} · {coverage}'
        return f'{successes / expected:.2%}–{(successes + expected - known) / expected:.2%} possible · {coverage}'


def backup_status(now, path=BACKUP_MARKER, *, owner_uid=0):
    """Read one optional fixed, read-only operator-provided status marker."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), 'rb') as file:
            info = os.fstat(file.fileno())
            if (not S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022
                    or info.st_nlink != 1):
                return 'Unknown'
            data = file.read(1025)
        if len(data) > 1024:
            return 'Unknown'
        payload = json.loads(data)
        confirmed = datetime.fromisoformat(payload['last_success_at'])
        if confirmed.tzinfo and 0 < confirmed.timestamp() <= now.timestamp():
            stamp = confirmed.timestamp()
            freshness = 'Stale' if now.timestamp() - stamp > BACKUP_STALE_AFTER else 'Fresh'
            return f'{freshness} · <t:{int(stamp)}:f>'
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    return 'Unknown'
