"""Persistent authorization and short-lived guards for asynchronous operations."""

import logging
import re
import secrets
from dataclasses import dataclass

from nextcloud import NextcloudError, path_parts

LOG = logging.getLogger('splatcloud.audit')
DEFAULT = frozenset({
    'ai', 'status', 'health', 'briefing', 'briefing_archive', 'nc_browse', 'nc_search',
    'nc_metadata', 'nc_link', 'nc_share', 'upload', 'idea_submit', 'idea_view',
    'upload_history', 'services', 'feedback',
})
USER_PERMISSIONS = DEFAULT | {'nc_quota', 'nc_download'}
OWNER_PERMISSIONS = USER_PERMISSIONS | {'manage_users', 'manage_ideas', 'confirm_shares', 'manage_service', 'reset'}
NC_COMMANDS = {
    'ls': 'nc_browse', 'find': 'nc_search', 'stat': 'nc_metadata', 'link': 'nc_link',
    'share': 'nc_share', 'quota': 'nc_quota',
}


class AccessError(NextcloudError):
    """A denial safe to display without exposing private state."""


class AccessChanged(AccessError):
    pass


def discord_id(value):
    match = re.fullmatch(r'(?:<@!?([1-9][0-9]{0,19})>|([1-9][0-9]{0,19}))', value)
    if match:
        result = int(match[1] or match[2])
        if result < 2**64:
            return result
    raise AccessError('Use a Discord user ID or user mention.')


def canonical(path):
    parts = path_parts(path)
    return '/' + '/'.join(parts)


def audit(event, actor, **details):
    # Callers pass only controlled labels, IDs, counters and generated reservation references.
    LOG.info('%s actor=%s %s', event, actor, ' '.join(f'{key}={value}' for key, value in details.items()))


@dataclass(frozen=True)
class Lease:
    access: 'Access'
    user: int
    revision: int | None
    permissions: frozenset[str]
    roots: tuple[tuple[str, ...], ...]
    default_path: str | None
    gemini_rpm: int | None

    @property
    def owner(self):
        return self.user == self.access.owner

    def current(self):
        if not self.owner:
            row = self.access.db.execute(
                'SELECT revision FROM authorized_users WHERE user_id=? AND active=1', (str(self.user),),
            ).fetchone()
            if row != (self.revision,):
                raise AccessChanged('Your access changed. Run the command again if it is still available.')

    def require(self, permission):
        self.current()
        if permission not in self.permissions:
            raise AccessError('You do not have permission to use this command.')

    def path(self, permission, path):
        self.require(permission)
        parts = path_parts(path)
        if not self.owner and not any(parts[:len(root)] == root for root in self.roots):
            raise AccessError('This Nextcloud directory is outside your authorized paths.')
        return '/' + '/'.join(parts)


class Access:
    def __init__(self, db, owner):
        self.db = db
        self.owner = owner

    @staticmethod
    def migrate(db):
        db.execute('''CREATE TABLE IF NOT EXISTS authorized_users (
            user_id TEXT PRIMARY KEY, active INTEGER NOT NULL, revision INTEGER NOT NULL,
            upload_dir TEXT, gemini_rpm INTEGER CHECK (gemini_rpm BETWEEN 1 AND 600)
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS permission_overrides (
            user_id TEXT NOT NULL, permission TEXT NOT NULL, allowed INTEGER NOT NULL,
            PRIMARY KEY (user_id, permission)
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS authorized_paths (
            user_id TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY (user_id, path)
        )''')
        db.execute('CREATE TABLE IF NOT EXISTS agent_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        if not db.execute("SELECT 1 FROM agent_settings WHERE key='workspace_namespace'").fetchone():
            db.execute('INSERT INTO agent_settings VALUES (?, ?)',
                       ('workspace_namespace', '.splatcloud-users-' + secrets.token_hex(16)))

    def lease(self, user):
        if user == self.owner:
            return Lease(self, user, None, OWNER_PERMISSIONS, (), None, None)
        key = str(user)
        account = self.db.execute(
            'SELECT revision, upload_dir, gemini_rpm FROM authorized_users WHERE user_id=? AND active=1', (key,),
        ).fetchone()
        if account is None:
            return None
        permissions = set(DEFAULT)
        for permission, allowed in self.db.execute(
            'SELECT permission, allowed FROM permission_overrides WHERE user_id=?', (key,),
        ):
            if permission in USER_PERMISSIONS:
                (permissions.add if allowed else permissions.discard)(permission)
        roots = tuple(path_parts(row[0]) for row in self.db.execute(
            'SELECT path FROM authorized_paths WHERE user_id=? ORDER BY path', (key,),
        ))
        return Lease(self, user, account[0], frozenset(permissions), roots, account[1], account[2])

    def list_users(self, page):
        return [row[0] for row in self.db.execute(
            'SELECT user_id FROM authorized_users WHERE active=1 ORDER BY length(user_id), user_id LIMIT 11 OFFSET ?',
            ((page - 1) * 10,),
        )]

    def change(self, actor, action, user, value=None):
        if actor != self.owner or user == self.owner:
            raise AccessError('The owner role is protected.')
        key = str(user)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if action == 'add':
                result = self.db.execute('''INSERT INTO authorized_users(user_id, active, revision) VALUES (?, 1, 1)
                    ON CONFLICT(user_id) DO UPDATE SET active=1, revision=revision+1, upload_dir=NULL, gemini_rpm=NULL
                    WHERE active=0''', (key,))
                if result.rowcount != 1:
                    raise AccessError('This user is already authorized.')
            else:
                account = self.lease(user)
                if not account:
                    raise AccessError('This user is not authorized.')
                self._change_existing(action, account, key, value)
                self.db.execute('UPDATE authorized_users SET revision=revision+1 WHERE user_id=?', (key,))
        audit('authorization_' + action, actor, target=user,
              permission=value if action in ('grant', 'revoke') else '-')

    def _change_existing(self, action, account, key, value):
        if action == 'remove':
            self.db.execute('UPDATE authorized_users SET active=0, upload_dir=NULL, gemini_rpm=NULL WHERE user_id=?', (key,))
            self.db.execute('DELETE FROM permission_overrides WHERE user_id=?', (key,))
            self.db.execute('DELETE FROM authorized_paths WHERE user_id=?', (key,))
        elif action in ('grant', 'revoke'):
            if value not in USER_PERMISSIONS:
                raise AccessError('Unknown or owner-only permission. See `!user info` for permission names.')
            self.db.execute('INSERT OR REPLACE INTO permission_overrides VALUES (?, ?, ?)',
                            (key, value, action == 'grant'))
        elif action == 'allowpath':
            path = canonical(value)
            if path == '/':
                raise AccessError('Authorize a specific directory instead of the account root.')
            if len(account.roots) >= 32:
                raise AccessError('This user has reached the limit of 32 authorized directories.')
            self.db.execute('INSERT OR IGNORE INTO authorized_paths VALUES (?, ?)', (key, path))
        elif action == 'denypath':
            self.db.execute('DELETE FROM authorized_paths WHERE user_id=? AND path=?', (key, canonical(value)))
            account = self.lease(account.user)
            if account.default_path is not None:
                parts = path_parts(account.default_path)
                if not any(parts[:len(root)] == root for root in account.roots):
                    self.db.execute('UPDATE authorized_users SET upload_dir=NULL WHERE user_id=?', (key,))
        elif action == 'geminirpm':
            if value is not None and (type(value) is not int or not 1 <= value <= 600):
                raise AccessError('Use a Gemini limit from 1 to 600 requests per minute or `--clear`.')
            self.db.execute('UPDATE authorized_users SET gemini_rpm=? WHERE user_id=?', (value, key))
        elif action == 'uploadpath':
            path = None if value is None else canonical(value)
            if path is not None:
                parts = path_parts(path)
                if not any(parts[:len(root)] == root for root in account.roots):
                    raise AccessError('Authorize this directory before setting it as the upload default.')
            self.db.execute('UPDATE authorized_users SET upload_dir=? WHERE user_id=?', (path, key))
        else:
            raise AccessError('Unknown user management command.')
