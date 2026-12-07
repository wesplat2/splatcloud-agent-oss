#!/usr/bin/env python3
"""Archive Jellyfin state separately from the agent and the remote media library."""

import argparse
import fcntl
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def snapshot_database(source, destination):
    if source.is_symlink() or not source.is_file():
        raise ValueError('Jellyfin database is missing or is not a regular file.')
    deadline = time.monotonic() + 30

    def check_deadline(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError('Jellyfin SQLite backup exceeded 30 seconds.')

    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=3)) as live:
        with closing(sqlite3.connect(destination, timeout=3)) as snapshot:
            live.backup(snapshot, pages=64, progress=check_deadline, sleep=0.1)
            if snapshot.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('Jellyfin SQLite backup failed its integrity check.')
            if snapshot.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise ValueError('Jellyfin SQLite backup could not be detached from WAL mode.')


def backup(state, source, required, optional=(), *, restic='restic', status_dir=None):
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise ValueError('Missing Jellyfin backup input: ' + ', '.join(missing))

    os.umask(0o077)
    with (state / 'jellyfin-backup.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        directory = state / 'jellyfin-sqlite'
        directory.mkdir(mode=0o700, exist_ok=True)
        database = directory / 'jellyfin.db'
        with tempfile.TemporaryDirectory(prefix='copy-', dir=directory) as temporary:
            candidate = Path(temporary) / database.name
            snapshot_database(source, candidate)
            candidate.replace(database)
            try:
                paths = [database, *required, *(path for path in optional if path.exists())]
                subprocess.run([str(restic), 'backup', '--one-file-system',
                                '--tag', 'splatcloud-jellyfin', '--', *map(str, paths)],
                               check=True, timeout=240)
                if status_dir is not None:
                    try:
                        # Load the host-side publisher only after Restic succeeds.
                        if __package__:
                            from .publish_backup_status import publish_jellyfin
                        else:
                            from publish_backup_status import publish_jellyfin
                        publish_jellyfin(status_dir)
                    except Exception as error:
                        print(f'Jellyfin backup succeeded but timestamp publication failed ({type(error).__name__}).',
                              file=sys.stderr)
            finally:
                database.unlink()


def absolute_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError('use an absolute path')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=absolute_path, required=True,
                        help='existing private staging directory')
    parser.add_argument('--database', type=absolute_path, required=True,
                        help='live Jellyfin SQLite database')
    parser.add_argument('--include', type=absolute_path, action='append', required=True,
                        help='required archived path; repeat for each path')
    parser.add_argument('--include-if-present', type=absolute_path, action='append', default=[],
                        help='optional archived path; repeat for each path')
    parser.add_argument('--status-dir', type=absolute_path,
                        help='existing directory for publishing the successful Jellyfin backup timestamp')
    parser.add_argument('--restic', default='restic', help='Restic executable or wrapper')
    args = parser.parse_args()
    try:
        backup(args.state_dir, args.database, args.include, args.include_if_present,
               restic=args.restic, status_dir=args.status_dir)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'Jellyfin backup failed ({type(error).__name__}).', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
