"""Bounded SQLite suggestion storage."""

from dataclasses import dataclass

from access import AccessError

STATUSES = {
    'submitted': 'Submitted', 'review': 'Under review', 'accept': 'Accepted',
    'develop': 'In development', 'complete': 'Completed', 'decline': 'Declined',
    'approve': 'Accepted', 'reject': 'Declined',
}
LEGACY_STATES = {'Pending review': 'Submitted', 'Approved': 'Accepted', 'Rejected': 'Declined'}
MAX_DESCRIPTION = 1_500
PAGE_SIZE = 5
PENDING_REVIEW = {'Submitted', 'Under review'}
REVIEW_DECISIONS = {'Accepted', 'Declined'}


@dataclass(frozen=True)
class Idea:
    id: int
    author: str
    description: str
    created_at: int
    modified_at: int
    status: str
    revision: int
    response: str | None


@dataclass(frozen=True)
class Review:
    idea_id: int
    channel_id: str
    message_id: str | None
    attempted_at: int | None
    rendered_revision: int


class Ideas:
    def __init__(self, db, review_channel=None):
        self.db = db
        self.review_channel = str(review_channel) if review_channel is not None else None

    @staticmethod
    def idea(row):
        return Idea(*row[:5], LEGACY_STATES.get(row[5], row[5]), *row[6:])

    @staticmethod
    def migrate(db):
        db.execute('''CREATE TABLE IF NOT EXISTS ideas (
            id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, description TEXT NOT NULL,
            created_at INTEGER NOT NULL, modified_at INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('Pending review', 'Approved', 'Rejected', 'Completed')),
            revision INTEGER NOT NULL DEFAULT 0
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS ideas_author_id ON ideas(author, id DESC)')
        db.execute('CREATE INDEX IF NOT EXISTS ideas_author_submitted ON ideas(author, created_at)')
        db.execute('CREATE INDEX IF NOT EXISTS ideas_submitted ON ideas(created_at)')
        db.execute('''CREATE TABLE IF NOT EXISTS idea_reviews (
            idea_id INTEGER PRIMARY KEY, channel_id TEXT NOT NULL, message_id TEXT UNIQUE,
            attempted_at INTEGER, rendered_revision INTEGER NOT NULL DEFAULT -1
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS idea_notices (
            idea_id INTEGER NOT NULL, decision TEXT NOT NULL CHECK (decision IN ('Accepted', 'Declined')),
            revision INTEGER NOT NULL, delivery TEXT NOT NULL DEFAULT 'pending'
                CHECK (delivery IN ('pending', 'claimed', 'delivered', 'failed')),
            PRIMARY KEY (idea_id, decision)
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idea_notices_pending ON idea_notices(delivery)')

    @staticmethod
    def migrate_workflow(db):
        db.execute('''CREATE TABLE idea_decisions (
            idea_id INTEGER PRIMARY KEY, status TEXT NOT NULL CHECK (
                status IN ('Submitted','Under review','Accepted','In development','Completed','Declined')
            ), response TEXT
        )''')

    def add(self, author, description, now):
        with self.db:
            result = self.db.execute('''INSERT INTO ideas(author, description, created_at, modified_at, status)
                SELECT ?, ?, ?, ?, 'Pending review' WHERE
                (SELECT count(*) FROM (SELECT 1 FROM ideas WHERE author=? AND created_at>? LIMIT 8)) < 8 AND
                (SELECT count(*) FROM (SELECT 1 FROM ideas WHERE created_at>? LIMIT 60)) < 60''',
                (str(author), description, now, now, str(author), now - 600, now - 600))
            if result.rowcount != 1:
                raise AccessError('Idea submissions are rate limited. Try again in a few minutes.')
            if self.review_channel is not None:
                self.db.execute('INSERT INTO idea_reviews(idea_id, channel_id) VALUES (?, ?)',
                                (result.lastrowid, self.review_channel))
            return result.lastrowid

    def get(self, idea_id, author=None):
        query = '''SELECT i.id, i.author, i.description, i.created_at, i.modified_at,
            coalesce(d.status, i.status), i.revision, d.response
            FROM ideas i LEFT JOIN idea_decisions d ON d.idea_id=i.id WHERE i.id=?'''
        params = (idea_id,)
        if author is not None:
            query += ' AND author=?'
            params += (str(author),)
        row = self.db.execute(query, params).fetchone()
        return self.idea(row) if row else None

    def list(self, page, author=None):
        query = '''SELECT i.id, i.author, substr(i.description, 1, 220), i.created_at, i.modified_at,
            coalesce(d.status, i.status), i.revision, NULL
            FROM ideas i LEFT JOIN idea_decisions d ON d.idea_id=i.id'''
        params = ()
        if author is not None:
            query += ' WHERE author=?'
            params += (str(author),)
        rows = self.db.execute(query + ' ORDER BY id DESC LIMIT ? OFFSET ?',
                               params + (PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)).fetchall()
        return [self.idea(row) for row in rows[:PAGE_SIZE]], len(rows) > PAGE_SIZE

    def status(self, idea_id, status, now, response=None, *, revision=None):
        legacy = {'Accepted': 'Approved', 'Declined': 'Rejected', 'Completed': 'Completed'}
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            previous = self.get(idea_id)
            if previous is None or (revision is not None and previous.revision != revision):
                return False
            if previous.status == status and previous.response == response:
                return True
            changed = self.db.execute('''UPDATE ideas SET status=?, modified_at=?, revision=revision+1
                WHERE id=? AND revision=?''',
                (legacy.get(status, 'Pending review'), now, idea_id, previous.revision)).rowcount == 1
            if changed:
                self.db.execute('''INSERT INTO idea_decisions VALUES (?, ?, ?) ON CONFLICT(idea_id)
                    DO UPDATE SET status=excluded.status, response=excluded.response''', (idea_id, status, response))
                if self.review_channel is not None and status in REVIEW_DECISIONS and previous.status != status:
                    self.db.execute('INSERT OR IGNORE INTO idea_notices(idea_id, decision, revision) VALUES (?, ?, ?)',
                                    (idea_id, status, previous.revision + 1))
            return changed

    def pending_reviews(self):
        rows = self.db.execute('''SELECT r.* FROM idea_reviews r LEFT JOIN ideas i ON r.idea_id=i.id
            WHERE r.channel_id=? AND coalesce(i.revision, -2) != r.rendered_revision ORDER BY r.idea_id LIMIT 20''',
            (self.review_channel,)).fetchall()
        return [Review(*row) for row in rows]

    def review_for_message(self, message_id):
        row = self.db.execute('SELECT * FROM idea_reviews WHERE channel_id=? AND message_id=?',
                              (self.review_channel, str(message_id))).fetchone()
        return Review(*row) if row else None

    def claim_review(self, idea_id, now):
        with self.db:
            return self.db.execute('''UPDATE idea_reviews SET attempted_at=?
                WHERE idea_id=? AND channel_id=? AND attempted_at IS NULL''',
                (now, idea_id, self.review_channel)).rowcount == 1

    def render_review(self, idea_id, message_id, revision):
        with self.db:
            self.db.execute('''UPDATE idea_reviews SET message_id=?, rendered_revision=?
                WHERE idea_id=? AND channel_id=?''',
                (str(message_id) if message_id is not None else None, revision, idea_id, self.review_channel))

    def pending_notices(self):
        return self.db.execute('''SELECT idea_id, decision FROM idea_notices WHERE delivery='pending'
            ORDER BY idea_id, revision LIMIT 20''').fetchall()

    def claim_notice(self, idea_id, decision):
        with self.db:
            return self.db.execute('''UPDATE idea_notices SET delivery='claimed'
                WHERE idea_id=? AND decision=? AND delivery='pending'
                ''', (idea_id, decision)).rowcount == 1

    def finish_notice(self, idea_id, decision, delivered):
        with self.db:
            self.db.execute('''UPDATE idea_notices SET delivery=?
                WHERE idea_id=? AND decision=? AND delivery='claimed' ''',
                            ('delivered' if delivered else 'failed', idea_id, decision))

    def delete(self, idea_id, revision):
        with self.db:
            deleted = self.db.execute('DELETE FROM ideas WHERE id=? AND revision=?',
                                      (idea_id, revision)).rowcount == 1
            if deleted:
                self.db.execute('DELETE FROM idea_decisions WHERE idea_id=?', (idea_id,))
                self.db.execute('DELETE FROM idea_notices WHERE idea_id=?', (idea_id,))
            return deleted
