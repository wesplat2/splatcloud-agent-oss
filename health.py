"""Persistent service observations, incidents, and local-time notification policy."""

import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import discord

UTC = timezone.utc
ROME = ZoneInfo("Europe/Rome")
INTERVAL = 300
RETENTION = timedelta(days=30)
CHECKPOINT_TOLERANCE = 240
FRESHNESS = INTERVAL + 60
INDICATORS = {"reachable": "🟢 Reachable", "failed": "🔴 Check failed", "unknown": "⚪ No data"}


def utc_now() -> datetime:
    return datetime.now(UTC)


def slot_at(when: datetime) -> int:
    return int(when.timestamp()) // INTERVAL * INTERVAL


def read_health(status: dict) -> tuple[str, int | None]:
    """Classify the existing status.php observation without retaining its body."""
    code = status.get("http_status")
    latency = status.get("latency_ms")
    latency = latency if type(latency) is int and 0 <= latency <= 60_000 else None
    if type(code) is int:
        if 500 <= code <= 599:
            return "failed", latency
        if 200 <= code < 300:
            try:
                payload = json.loads(status.get("response", ""))
            except (TypeError, ValueError, RecursionError):
                payload = None
            if (isinstance(payload, dict) and type(payload.get("installed")) is bool
                    and type(payload.get("maintenance")) is bool):
                available = payload["installed"] and not (
                    payload.get("maintenance") is True or payload.get("needsDbUpgrade") is True
                )
                return ("reachable" if available else "failed"), latency
    elif status.get("message", "").startswith("Connection failed: "):
        if status["message"].split(": ", 1)[1] not in {"InvalidURL", "UnsupportedProtocol", "LocalProtocolError"}:
            return "failed", None
    return "unknown", latency


@dataclass(frozen=True)
class Check:
    slot: int
    checked_at: int
    state: str
    latency_ms: int | None


@dataclass(frozen=True)
class Incident:
    id: int
    first_failure: int
    confirmed_at: int
    recovered_at: int | None


@dataclass(frozen=True)
class Transition:
    kind: str
    incident: Incident


class HealthLog:
    def __init__(self, db: sqlite3.Connection, service: str = "nextcloud"):
        if service not in {"nextcloud", "jellyfin"}:
            raise ValueError("Unsupported monitored service.")
        self.db = db
        self.checks_table = f"{service}_health_checks"
        self.incidents_table = f"{service}_incidents"
        self.open_index = f"{service}_open_incident"
        self.deliveries_table = f"{service}_outage_deliveries"
        with db:
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.deliveries_table} (
                    incident_id INTEGER PRIMARY KEY,
                    attempts INTEGER NOT NULL,
                    destination INTEGER NOT NULL,
                    result TEXT NOT NULL
                )
            """)
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.checks_table} (
                    slot INTEGER PRIMARY KEY,
                    checked_at INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('reachable', 'failed', 'unknown')),
                    latency_ms INTEGER
                )
            """)
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.incidents_table} (
                    id INTEGER PRIMARY KEY,
                    first_failure INTEGER NOT NULL,
                    confirmed_at INTEGER NOT NULL,
                    recovered_at INTEGER,
                    owner_notified_at INTEGER
                )
            """)
            db.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS {self.open_index}
                ON {self.incidents_table} ((1)) WHERE recovered_at IS NULL
            """)

    def prune(self, now: datetime) -> None:
        with self.db:
            self._prune(now)

    def _prune(self, now: datetime) -> None:
        cutoff = int((now - RETENTION).timestamp())
        self.db.execute(f"DELETE FROM {self.checks_table} WHERE slot < ? AND checked_at < ?", (cutoff, cutoff))
        self.db.execute(f"""
            DELETE FROM {self.deliveries_table} WHERE incident_id IN (
                SELECT id FROM {self.incidents_table} WHERE recovered_at < ?
            )
        """, (cutoff,))
        self.db.execute(f"DELETE FROM {self.incidents_table} WHERE recovered_at < ?", (cutoff,))

    def has_check(self, when: datetime) -> bool:
        return self.db.execute(
            f"SELECT 1 FROM {self.checks_table} WHERE slot = ?", (slot_at(when),),
        ).fetchone() is not None

    def record(self, when: datetime, state: str, latency: int | None) -> Transition | None:
        stamp, slot = int(when.timestamp()), slot_at(when)
        with self.db:
            inserted = self.db.execute(f"""
                INSERT OR IGNORE INTO {self.checks_table} (slot, checked_at, state, latency_ms)
                VALUES (?, ?, ?, ?)
            """, (slot, stamp, state, latency))
            if inserted.rowcount != 1:
                return None
            self._prune(when)
            if self.db.execute(f"SELECT 1 FROM {self.checks_table} WHERE slot > ? LIMIT 1", (slot,)).fetchone():
                return None
            incident = self.open_incident()
            if state == "reachable" and incident is not None:
                self.db.execute(f"UPDATE {self.incidents_table} SET recovered_at = ? WHERE id = ?", (stamp, incident.id))
                return Transition("recovery", Incident(incident.id, incident.first_failure, incident.confirmed_at, stamp))
            if state != "failed" or incident is not None:
                return None
            prior = self.db.execute(f"""
                SELECT checked_at FROM {self.checks_table} WHERE slot = ? AND state = 'failed'
            """, (slot - INTERVAL,)).fetchone()
            if prior is None:
                return None
            self.db.execute(f"""
                INSERT INTO {self.incidents_table} (id, first_failure, confirmed_at) VALUES (?, ?, ?)
            """, (slot, prior[0], stamp))
            return Transition("outage", Incident(slot, prior[0], stamp, None))

    def open_incident(self) -> Incident | None:
        row = self.db.execute(f"""
            SELECT id, first_failure, confirmed_at, recovered_at
            FROM {self.incidents_table} WHERE recovered_at IS NULL
        """).fetchone()
        return Incident(*row) if row else None

    def latest_incident(self, now: datetime) -> Incident | None:
        row = self.db.execute(f"""
            SELECT id, first_failure, confirmed_at, recovered_at FROM {self.incidents_table}
            WHERE confirmed_at<=? ORDER BY confirmed_at DESC LIMIT 1
        """, (int(now.timestamp()),)).fetchone()
        return Incident(*row) if row else None

    def claim_ping(self, incident_id: int, now: datetime, destination: int) -> bool:
        with self.db:
            claim = self.db.execute(f"""
                UPDATE {self.incidents_table} SET owner_notified_at = ?
                WHERE id = ? AND recovered_at IS NULL AND owner_notified_at IS NULL
            """, (int(now.timestamp()), incident_id))
            if claim.rowcount != 1:
                return False
            self.db.execute(f"""
                INSERT INTO {self.deliveries_table} VALUES (?, 1, ?, 'uncertain')
                ON CONFLICT(incident_id) DO UPDATE SET attempts = attempts + 1,
                    destination = excluded.destination, result = 'uncertain'
            """, (incident_id, destination))
        return True

    def finish_ping(self, incident_id: int, sent: bool) -> None:
        with self.db:
            self.db.execute(f"""
                UPDATE {self.deliveries_table} SET result = ?
                WHERE incident_id = ? AND result = 'uncertain'
            """, ("sent" if sent else "not_sent", incident_id))
            if not sent:
                self.db.execute(f"""
                    UPDATE {self.incidents_table} SET owner_notified_at = NULL
                    WHERE id = ? AND recovered_at IS NULL AND EXISTS (
                        SELECT 1 FROM {self.deliveries_table}
                        WHERE incident_id = ? AND result = 'not_sent' AND attempts < 3
                    )
                """, (incident_id, incident_id))

    def was_notified(self, incident_id: int, destination: int) -> bool:
        return self.db.execute(
            f"SELECT 1 FROM {self.deliveries_table} WHERE incident_id = ? AND destination = ? AND result = 'sent'",
            (incident_id, destination),
        ).fetchone() is not None

    def current(self, now: datetime) -> Check | None:
        row = self.db.execute(f"""
            SELECT slot, checked_at, state, latency_ms FROM {self.checks_table}
            WHERE slot <= ? ORDER BY slot DESC LIMIT 1
        """, (slot_at(now),)).fetchone()
        if row is not None and 0 <= now.timestamp() - row[1] <= FRESHNESS:
            return Check(*row)
        return None

    def ongoing_failure(self, now: datetime) -> Incident | None:
        latest = self.current(now)
        incident = self.open_incident() if latest and latest.state == "failed" else None
        if incident is not None and incident.confirmed_at <= now.timestamp():
            return incident
        return None

    def pending_outage(self, now: datetime, *, retry_only: bool = False) -> Incident | None:
        incident = self.ongoing_failure(now)
        if incident and retry_only and not self.db.execute(
            f"SELECT 1 FROM {self.deliveries_table} WHERE incident_id = ? AND result = 'not_sent'",
            (incident.id,),
        ).fetchone():
            return None
        if incident and self.db.execute(
            f"SELECT 1 FROM {self.incidents_table} WHERE id = ? AND owner_notified_at IS NULL",
            (incident.id,),
        ).fetchone():
            return incident
        return None

    def checks(self, start: int, end: int) -> list[Check]:
        return [Check(*row) for row in self.db.execute(f"""
            SELECT slot, checked_at, state, latency_ms FROM {self.checks_table}
            WHERE slot BETWEEN ? AND ? ORDER BY slot
        """, (start, end))]

    def incidents(self, start: int, end: int) -> list[Incident]:
        return [Incident(*row) for row in self.db.execute(f"""
            SELECT id, first_failure, confirmed_at, recovered_at FROM {self.incidents_table}
            WHERE confirmed_at <= ? AND (recovered_at IS NULL OR recovered_at > ?)
            ORDER BY first_failure
        """, (end, start))]


def active_until(now: datetime, morning: datetime | None = None, zone: ZoneInfo = ROME) -> datetime | None:
    local = now.astimezone(zone)
    day = local.date()
    opening = datetime.combine(day, time(9 if day.weekday() == 6 else 7), zone).astimezone(UTC)
    closing = datetime.combine(day, time(22), zone).astimezone(UTC)
    if morning is not None and morning.astimezone(zone).date() == day:
        scheduled = morning.astimezone(UTC)
        if scheduled < closing:
            opening = max(opening, scheduled)
    return closing if opening <= now.astimezone(UTC) < closing else None


def owner_mentions(owner_id: int) -> discord.AllowedMentions:
    return discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(id=owner_id)], replied_user=False)


async def send_before(channel, deadline: datetime, clock, **message) -> bool:
    remaining = (deadline - clock()).total_seconds()
    if remaining <= 0:
        return False
    # False means the SDK was never invoked. Every SDK exception is ambiguous.
    async with asyncio.timeout(min(15, remaining)):
        await channel.send(**message)
    return True


def local_clock(stamp: int, zone: ZoneInfo = ROME) -> str:
    return datetime.fromtimestamp(stamp, zone).strftime("%H:%M")


def overnight_lines(history: HealthLog, morning: datetime, now: datetime, zone: ZoneInfo = ROME) -> list[str]:
    local_end = morning.astimezone(zone)
    day = local_end.date()
    start = datetime.combine(day - timedelta(days=1), time(22), zone)
    end = min(local_end.astimezone(UTC), now.astimezone(UTC))
    start_stamp = int(start.timestamp())
    first_slot = (start_stamp + INTERVAL - 1) // INTERVAL * INTERVAL
    end_slot = slot_at(end)
    expected = max(0, (end_slot - first_slot) // INTERVAL + 1)
    checks = history.checks(first_slot, end_slot)
    known = sum(check.state != "unknown" for check in checks)
    latest = history.current(now)
    incident = history.open_incident()
    if latest and latest.state == "reachable":
        current = "🟢 Splatcloud reachable"
    elif latest and latest.state == "failed":
        current = "🔴 Splatcloud outage ongoing" if incident else "🔴 Splatcloud check failed · unconfirmed"
    else:
        current = "⚪ Splatcloud status unknown"

    lines = [current, ""]
    targets = dict.fromkeys((start, datetime.combine(day, time(3), zone), datetime.combine(day, time(5), zone), local_end))
    for target in targets:
        if target.astimezone(UTC) > local_end.astimezone(UTC):
            continue
        stamp = target.timestamp()
        nearest = min(checks, key=lambda check: abs(check.checked_at - stamp), default=None)
        state = nearest.state if nearest and abs(nearest.checked_at - stamp) <= CHECKPOINT_TOLERANCE else "unknown"
        lines.append(f"{target:%H:%M} — {INDICATORS[state]}")

    # Include a measurement taken just after the scheduled minute in its five-minute slot.
    evidence_end = max([int(end.timestamp()), *(check.checked_at for check in checks)])
    incidents = history.incidents(start_stamp, evidence_end) if expected else []
    failed = sum(check.state == "failed" for check in checks)
    if failed:
        problems = "Detected" if incidents else "Failed checks · outage unconfirmed"
        if known < expected:
            problems += " · incomplete coverage"
    elif incidents:
        problems = "Incident recorded" + (" · incomplete coverage" if known < expected else "")
    elif expected and known == expected:
        problems = "None detected"
    else:
        problems = "Unknown · incomplete coverage"
    coverage = f"{known * 100 // expected}%" if expected else "Unavailable"
    latency = f"{latest.latency_ms} ms" if latest and latest.state == "reachable" and latest.latency_ms is not None else "Unavailable"
    lines.extend(["", f"**Problems during the night:** {problems}", f"**Monitoring coverage:** {coverage}",
                  f"**Current latency:** {latency}"])
    if failed or incidents:
        seconds = sum(
            max(0, min(later.checked_at, evidence_end) - max(earlier.checked_at, start_stamp))
            for earlier, later in zip(checks, checks[1:])
            if later.slot - earlier.slot == INTERVAL and earlier.state == later.state == "failed"
        )
        downtime = f"~{max(1, round(seconds / 60))} min observed" if seconds else "Unavailable"
        lines.append(f"**Confirmed incidents:** {len(incidents)} · **Estimated downtime:** {downtime}")
        for event in incidents[-2:]:
            outcome = "recovery unverified at cutoff"
            if event.recovered_at is not None and event.recovered_at <= evidence_end:
                outcome = f"recovered {local_clock(event.recovered_at, zone)}"
            lines.append(f"• Confirmed {local_clock(event.confirmed_at, zone)} · {outcome}")
        if len(incidents) > 2:
            lines.append(f"• {len(incidents) - 2} earlier incident(s)")
    return lines
