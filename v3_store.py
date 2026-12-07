"""Versioned, additive SQLite state for the v3 command workflows."""

import secrets
from dataclasses import dataclass

from access import AccessError
from ideas import Ideas

PAGE = 5
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class UploadRecord:
    reference: str
    uploader: str
    name: str
    size: int | None
    destination: str
    created_at: int
    sha256: str | None
    outcome: str
    etag: str | None
    file_id: str | None


@dataclass(frozen=True)
class Maintenance:
    reason: str
    started_at: int
    expected_end: int | None


class V3Store:
    def __init__(self, db):
        self.db = db
        self.migrate()

    def migrate(self):
        # Leave the legacy tables and their migrations owned by their original modules.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('''CREATE TABLE IF NOT EXISTS v3_migrations (
                version INTEGER PRIMARY KEY
            )''')
            version, = self.db.execute('SELECT coalesce(max(version), 0) FROM v3_migrations').fetchone()
            if version > SCHEMA_VERSION:
                raise ValueError('This agent cannot read the newer v3 database schema.')
            if version >= 1:
                return
            self.db.execute('INSERT INTO v3_migrations VALUES (1)')
            Ideas.migrate_workflow(self.db)
            self.db.execute('''CREATE TABLE upload_history (
                reference TEXT PRIMARY KEY, uploader TEXT NOT NULL, name TEXT NOT NULL,
                size INTEGER, destination TEXT NOT NULL, created_at INTEGER NOT NULL,
                sha256 TEXT, outcome TEXT NOT NULL
                    CHECK (outcome IN ('verified','failed','uncertain','unattempted')),
                etag TEXT, file_id TEXT
            )''')
            self.db.execute('CREATE INDEX upload_history_latest ON upload_history(created_at DESC)')
            self.db.execute('CREATE INDEX upload_history_author ON upload_history(uploader, created_at DESC)')
            self.db.execute('''CREATE TABLE upload_totals (
                outcome TEXT PRIMARY KEY, files INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0
            )''')
            self.db.executemany('INSERT INTO upload_totals(outcome) VALUES (?)',
                                [(value,) for value in ('verified', 'failed', 'uncertain', 'unattempted')])
            self.db.execute('''CREATE TRIGGER upload_count_insert AFTER INSERT ON upload_history BEGIN
                UPDATE upload_totals SET files=files+1, bytes=bytes+coalesce(new.size,0)
                WHERE outcome=new.outcome;
            END''')
            self.db.execute('''CREATE TRIGGER upload_count_update AFTER UPDATE OF outcome,size ON upload_history BEGIN
                UPDATE upload_totals SET files=files-1, bytes=bytes-coalesce(old.size,0)
                WHERE outcome=old.outcome;
                UPDATE upload_totals SET files=files+1, bytes=bytes+coalesce(new.size,0)
                WHERE outcome=new.outcome;
            END''')
            self.db.execute('''CREATE TRIGGER upload_count_delete AFTER DELETE ON upload_history BEGIN
                UPDATE upload_totals SET files=files-1, bytes=bytes-coalesce(old.size,0)
                WHERE outcome=old.outcome;
            END''')
            self.db.execute('''CREATE TABLE maintenance (
                id INTEGER PRIMARY KEY CHECK (id=1), reason TEXT NOT NULL,
                started_at INTEGER NOT NULL, expected_end INTEGER
            )''')
            self.db.execute('''CREATE TABLE changelog (
                id INTEGER PRIMARY KEY AUTOINCREMENT, version TEXT NOT NULL COLLATE NOCASE UNIQUE,
                published_at INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL
            )''')
            self.db.execute('''CREATE TABLE feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, created_at INTEGER NOT NULL,
                body TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
            )''')
            self.db.execute('CREATE INDEX feedback_rate ON feedback(author, created_at)')
            self.db.execute('CREATE INDEX feedback_recent ON feedback(created_at)')

    def start_upload(self, uploader, name, destination, size, now):
        reference = secrets.token_hex(8)
        with self.db:
            self.db.execute('''INSERT INTO upload_history VALUES (?, ?, ?, ?, ?, ?, NULL, 'unattempted', NULL, NULL)''',
                            (reference, str(uploader), name, size, destination, now))
        return reference

    def update_upload(self, result, *, outcome=None):
        with self.db:
            self.db.execute('''UPDATE upload_history SET size=coalesce(?, size),
                destination=coalesce(?, destination), sha256=?, outcome=?, etag=?, file_id=? WHERE reference=?''',
                (result.size, result.path, result.sha256, outcome or result.outcome, result.etag, result.file_id,
                 result.reference))

    def get_upload(self, reference, uploader=None):
        if uploader is None:
            row = self.db.execute('SELECT * FROM upload_history WHERE reference=?', (reference,)).fetchone()
        else:
            row = self.db.execute('SELECT * FROM upload_history WHERE reference=? AND uploader=?',
                                  (reference, str(uploader))).fetchone()
        return UploadRecord(*row) if row else None

    def uploads(self, page, uploader=None):
        clause, args = ('', ()) if uploader is None else ('WHERE uploader=?', (str(uploader),))
        rows = self.db.execute(f'''SELECT * FROM upload_history {clause}
            ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?''',
                               (*args, PAGE + 1, (page - 1) * PAGE)).fetchall()
        return [UploadRecord(*row) for row in rows[:PAGE]], len(rows) > PAGE

    def upload_totals(self):
        return {outcome: (count, size) for outcome, count, size in
                self.db.execute('SELECT outcome, files, bytes FROM upload_totals')}

    def maintenance(self):
        row = self.db.execute('SELECT reason, started_at, expected_end FROM maintenance').fetchone()
        return Maintenance(*row) if row else None

    def start_maintenance(self, reason, now, expected_end):
        with self.db:
            return self.db.execute('INSERT OR IGNORE INTO maintenance VALUES (1, ?, ?, ?)',
                                   (reason, now, expected_end)).rowcount == 1

    def end_maintenance(self):
        with self.db:
            return self.db.execute('DELETE FROM maintenance WHERE id=1').rowcount == 1

    def publish(self, version, now, title, description):
        with self.db:
            return self.db.execute('INSERT OR IGNORE INTO changelog VALUES (NULL, ?, ?, ?, ?)',
                                   (version, now, title, description)).rowcount == 1

    def changelog(self, page):
        rows = self.db.execute('''SELECT version, published_at, title, description FROM changelog
            ORDER BY id DESC LIMIT ? OFFSET ?''', (PAGE + 1, (page - 1) * PAGE)).fetchall()
        return rows[:PAGE], len(rows) > PAGE

    def add_feedback(self, author, now, body):
        with self.db:
            self.db.execute('''INSERT INTO feedback(author, created_at, body)
                SELECT ?, ?, ? WHERE
                (SELECT count(*) FROM feedback WHERE author=? AND created_at>?) < 3 AND
                (SELECT count(*) FROM feedback WHERE created_at>?) < 30''',
                            (str(author), now, body, str(author), now - 600, now - 600))
            row = self.db.execute('SELECT changes(), last_insert_rowid()').fetchone()
            if not row[0]:
                raise AccessError('Feedback is rate limited. Try again in a few minutes.')
            return row[1]

    def delivered(self, reference):
        with self.db:
            self.db.execute('UPDATE feedback SET delivered=1 WHERE id=?', (reference,))

    def feedback(self, page):
        rows = self.db.execute('''SELECT id, author, created_at, body, delivered FROM feedback
            ORDER BY id DESC LIMIT ? OFFSET ?''', (PAGE + 1, (page - 1) * PAGE)).fetchall()
        return rows[:PAGE], len(rows) > PAGE
