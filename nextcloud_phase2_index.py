"""Bounded, restart-resumable index of verified owner Files candidates."""

import asyncio
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass

from nextcloud import has_invalid_characters
from nextcloud_beta_reader import InvalidQuery, MetadataLimit, MetadataMissing, MetadataUnavailable, _parts
from nextcloud_phase2_reader import FileVersion, OwnerFilesReader, UnverifiedFolder

SQLITE_BYTES = 32 * 1024**2
QUERY_WINDOW = 256
RECONCILE_BATCH = 256
FOLDERS_PER_STEP = 2
FRESH_SECONDS = 600


def path_key(parts):
    return "/" + "/".join(parts)


def _prefix(path):
    return path.rstrip("/") + "/"


@dataclass(frozen=True)
class IndexStatus:
    active: bool
    partial: bool
    capped: bool
    stale: bool
    paused: bool
    disk_full: bool = False


@dataclass(frozen=True)
class SearchPage:
    entries: tuple[FileVersion, ...]
    after: tuple[str, str] | None


class OwnerFilenameIndex:
    def __init__(self, db: sqlite3.Connection, owner_id: int, reader: OwnerFilesReader, *,
                 clock=time.time, disk_bytes=SQLITE_BYTES, scope=""):
        self.db = db
        self.reader = reader
        self.clock = clock
        self._refresh_lock = asyncio.Lock()
        self._disk_paused = False
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-2048")
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = disk_bytes // page_size
        if pages < 16 or db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] != pages:
            raise ValueError("Catalogue exceeds its configured disk budget")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS scan_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                owner TEXT NOT NULL,
                active INTEGER NOT NULL,
                partial INTEGER NOT NULL,
                capped INTEGER NOT NULL,
                paused INTEGER NOT NULL,
                complete_at REAL
            );
            CREATE TABLE IF NOT EXISTS folders (
                path TEXT PRIMARY KEY,
                depth INTEGER NOT NULL,
                pending INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidates (
                path TEXT PRIMARY KEY,
                name_key TEXT NOT NULL,
                file_id INTEGER NOT NULL,
                etag TEXT NOT NULL,
                size INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS candidates_order ON candidates(name_key, path);
            CREATE INDEX IF NOT EXISTS folders_pending ON folders(depth, path) WHERE pending=1;
            CREATE TABLE IF NOT EXISTS reconcile (
                scope TEXT PRIMARY KEY, cursor TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS observed (path TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS purges (path TEXT PRIMARY KEY, cursor TEXT NOT NULL);
        """)
        identity = f"{owner_id}:{scope}" if scope else str(owner_id)
        with db:
            db.execute("INSERT OR IGNORE INTO scan_state VALUES (1, ?, 0, 1, 0, 0, NULL)", (identity,))
            if db.execute("SELECT owner FROM scan_state").fetchone()[0] != identity:
                raise ValueError("Index owner mismatch")

    def status(self) -> IndexStatus:
        active, partial, capped, paused, complete = self.db.execute(
            "SELECT active, partial, capped, paused, complete_at FROM scan_state",
        ).fetchone()
        recent = complete is not None and 0 <= self.clock() - complete <= FRESH_SECONDS
        disk_full = self._disk_paused or paused == 2
        return IndexStatus(bool(active), bool(active or partial or capped or disk_full), bool(capped),
                           not recent, bool(paused or disk_full), disk_full)

    def search(self, fragment, folder, *, after=None, limit=5):
        if not fragment.strip() or len(fragment) > 128 or has_invalid_characters(fragment):
            raise InvalidQuery
        scope = _prefix(path_key(_parts(folder)))
        fragment = fragment.casefold()
        rows = self.db.execute("""
            SELECT name_key, path, file_id, etag, size FROM candidates
            WHERE (name_key, path) > (?, ?)
            ORDER BY name_key, path LIMIT ?
        """, (*(after or ("", "")), QUERY_WINDOW + 1)).fetchall()
        matches = []
        for offset, (name, path, file_id, etag, size) in enumerate(rows[:QUERY_WINDOW], 1):
            if path.startswith(scope) and fragment in name:
                matches.append(FileVersion(_parts(path), file_id, etag, size))
            if len(matches) == limit or offset == QUERY_WINDOW:
                return SearchPage(tuple(matches), (name, path) if offset < len(rows) else None)
        return SearchPage(tuple(matches), None)

    def forget(self, version):
        with self.db:
            removed = self.db.execute(
                "DELETE FROM candidates WHERE path = ? AND file_id = ? AND etag = ? AND size = ?",
                (path_key(version.parts), version.file_id, version.etag, version.size),
            )
            if removed.rowcount:
                self.db.execute("UPDATE scan_state SET partial=1")

    def _schedule_purge(self, path):
        self.db.execute("DELETE FROM candidates WHERE path=?", (path,))
        self.db.execute("INSERT OR IGNORE INTO purges VALUES (?, '')", (path,))

    def _schedule_reconcile(self, path, snapshot):
        if not snapshot.partial:
            self.db.executemany("INSERT INTO observed VALUES (?)", (
                (path_key(parts),) for parts in (*snapshot.folders, *(item.parts for item in snapshot.files))
            ))
            # An authoritative direct listing can invalidate any old descendant under an absent child.
            self.db.execute("INSERT INTO reconcile VALUES (?, '')", (path,))
        for missing in snapshot.revoked:
            self._schedule_purge(path_key(missing))

    def _cleanup_step(self):
        purge = self.db.execute("SELECT path, cursor FROM purges ORDER BY path LIMIT 1").fetchone()
        reconcile = self.db.execute("SELECT scope, cursor FROM reconcile").fetchone() if not purge else None
        if not purge and not reconcile:
            return False
        path, cursor = purge or reconcile
        prefix = _prefix(path)
        upper = prefix[:-1] + "0"
        rows = self.db.execute("""
            SELECT path FROM candidates WHERE path >= ? AND path < ? AND path > ?
            ORDER BY path LIMIT ?
        """, (prefix, upper, cursor, RECONCILE_BATCH)).fetchall()
        remove = rows
        if reconcile:
            remove = [(value,) for (value,) in rows if not self.db.execute(
                "SELECT 1 FROM observed WHERE path=?", (prefix + value[len(prefix):].split("/", 1)[0],),
            ).fetchone()]
        self.db.executemany("DELETE FROM candidates WHERE path=?", remove)
        if purge:
            if len(rows) == RECONCILE_BATCH:
                self.db.execute("UPDATE purges SET cursor=? WHERE path=?", (rows[-1][0], path))
            else:
                self.db.execute("DELETE FROM purges WHERE path=?", (path,))
        elif len(rows) == RECONCILE_BATCH:
            self.db.execute("UPDATE reconcile SET cursor=?", (rows[-1][0],))
        else:
            self.db.execute("DELETE FROM reconcile")
            self.db.execute("DELETE FROM observed")
        return True

    def _apply_folder(self, path, depth, snapshot):
        self._schedule_reconcile(path, snapshot)
        for child in snapshot.folders:
            key = path_key(child)
            self.db.execute("DELETE FROM candidates WHERE path=?", (key,))
            self.db.execute("INSERT OR IGNORE INTO folders VALUES (?, ?, 1)", (key, depth + 1))
        for version in snapshot.files:
            key = path_key(version.parts)
            # A file at this path rules out any old subtree at the same path.
            prefix = _prefix(key)
            if self.db.execute("SELECT 1 FROM candidates WHERE path >= ? AND path < ? LIMIT 1",
                               (prefix, prefix[:-1] + "0")).fetchone():
                self.db.execute("INSERT OR IGNORE INTO purges VALUES (?, '')", (key,))
            self.db.execute("""
                INSERT INTO candidates VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET name_key=excluded.name_key, file_id=excluded.file_id,
                    etag=excluded.etag, size=excluded.size
            """, (key, version.parts[-1].casefold(), version.file_id, version.etag, version.size))

    async def refresh(self) -> IndexStatus:
        if self._refresh_lock.locked():
            return self.status()
        async with self._refresh_lock:
            try:
                self._disk_paused = False
                with self.db:
                    self.db.execute("UPDATE scan_state SET paused=0 WHERE paused=2")
                return await self._refresh()
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_FULL:
                    raise
                self._disk_paused = True
                with suppress(sqlite3.Error), self.db:
                    self.db.execute("UPDATE scan_state SET paused=2")
                return self.status()

    async def _refresh(self):
        if not self.status().active:
            with self.db:
                self.db.execute("DELETE FROM folders")
                self.db.execute("INSERT INTO folders VALUES ('/', 0, 1)")
                self.db.execute("UPDATE scan_state SET active=1, partial=0, capped=0, paused=0")

        for _ in range(FOLDERS_PER_STEP):
            with self.db:
                if self._cleanup_step():
                    continue
            pending = self.db.execute(
                "SELECT path, depth FROM folders WHERE pending=1 ORDER BY depth, path LIMIT 1",
            ).fetchone()
            if pending is None:
                break
            path, depth = pending
            try:
                snapshot = await self.reader.scan_folder(_parts(path))
            except MetadataMissing:
                with self.db:
                    self._schedule_purge(path)
                    self._advance(path, partial=path == "/", capped=False)
            except MetadataLimit:
                with self.db:
                    self._advance(path, partial=True, capped=True)
            except UnverifiedFolder:
                with self.db:
                    self._advance(path, partial=True, capped=False)
            except (MetadataUnavailable, TimeoutError, OSError, InvalidQuery):
                with self.db:
                    self.db.execute("UPDATE scan_state SET paused=1")
                return self.status()
            else:
                with self.db:
                    self._apply_folder(path, depth, snapshot)
                    self._advance(path, partial=snapshot.partial, capped=False)
                    self._cleanup_step()

        with self.db:
            if not self.db.execute("""
                SELECT 1 FROM folders WHERE pending=1 UNION ALL
                SELECT 1 FROM reconcile UNION ALL SELECT 1 FROM purges LIMIT 1
            """).fetchone():
                self.db.execute("""
                    UPDATE scan_state SET active=0,
                        complete_at=CASE WHEN partial=0 AND capped=0 THEN ? ELSE complete_at END
                """, (self.clock(),))
        return self.status()

    def _advance(self, path, *, partial, capped):
        self.db.execute("DELETE FROM folders WHERE path=?", (path,))
        self.db.execute("UPDATE scan_state SET partial=(partial OR ?), capped=(capped OR ?), paused=0",
                        (partial, capped))


    async def auto_refresh(self, *, step_delay=1, idle_delay=60, pause_delay=600):
        while True:
            status = self.status()
            if status.active or status.stale:
                status = await self.refresh()
            if status.paused or (not status.active and status.partial):
                delay = pause_delay
            else:
                delay = step_delay if status.active else idle_delay
            await asyncio.sleep(delay)
