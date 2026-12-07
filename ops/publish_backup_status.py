"""Publish the completion time after the host's Restic backup reports success."""

import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path


def publish(directory, *, completed_at=None):
    _publish(directory, 'backup-status.json', completed_at)


def publish_jellyfin(directory, *, completed_at=None):
    _publish(directory, 'jellyfin-backup-status.json', completed_at)


def _publish(directory, marker, completed_at):
    completed_at = completed_at or datetime.now(timezone.utc)
    if completed_at.tzinfo is None:
        raise ValueError('Backup timestamp needs a UTC offset.')
    payload = json.dumps({'last_success_at': completed_at.astimezone(timezone.utc).isoformat()}) + '\n'
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temp_name = None
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError('The backup status directory must be owned by the publisher.')
        name = '.backup-status-' + secrets.token_hex(16)
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                             dir_fd=directory_fd)
        temp_name = name
        with os.fdopen(descriptor, 'w', encoding='ascii') as output:
            output.write(payload)
            output.flush()
            os.fchmod(output.fileno(), 0o640)
            os.fsync(output.fileno())
        os.replace(temp_name, marker, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        temp_name = None
        os.fsync(directory_fd)
    finally:
        if temp_name is not None:
            os.unlink(temp_name, dir_fd=directory_fd)
        os.close(directory_fd)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='existing private status directory')
    args = parser.parse_args()
    try:
        publish(args.directory)
    except (OSError, ValueError):
        sys.exit('Could not publish the successful Splatcloud backup timestamp.')
