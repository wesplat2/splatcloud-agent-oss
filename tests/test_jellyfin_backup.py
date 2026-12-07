import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from ops import backup_jellyfin, publish_backup_status


class JellyfinBackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / 'live.db'
        self.live = self.enterContext(closing(sqlite3.connect(self.source)))
        self.live.execute('PRAGMA journal_mode=WAL')
        self.live.execute('CREATE TABLE playback (position INTEGER)')
        self.live.execute('INSERT INTO playback VALUES (420)')
        self.live.commit()

    def test_copies_live_wal_history_and_checks_integrity(self):
        saved = self.root / 'snapshot.db'
        backup_jellyfin.snapshot_database(self.source, saved)
        self.live.execute('UPDATE playback SET position=630')
        self.live.commit()
        with closing(sqlite3.connect(saved.as_uri() + '?mode=ro', uri=True)) as restored:
            self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(restored.execute('SELECT position FROM playback').fetchone(), (420,))
        self.assertFalse(saved.with_name('snapshot.db-wal').exists())

    def test_archive_uses_an_explicit_allowlist_and_removes_staged_database(self):
        settings = self.root / 'system.xml'
        settings.write_text('synthetic')
        media = self.root / 'media'
        media.mkdir()
        with patch.object(backup_jellyfin.subprocess, 'run') as archive:
            backup_jellyfin.backup(self.root, self.source, [settings], [self.root / 'absent'])
        expected = self.root / 'jellyfin-sqlite' / 'jellyfin.db'
        command = archive.call_args.args[0]
        self.assertEqual(command[0], 'restic')
        self.assertEqual(command[1:], ['backup', '--one-file-system', '--tag', 'splatcloud-jellyfin',
                                       '--', str(expected), str(settings)])
        self.assertFalse(expected.exists())

    def test_marker_tracks_only_successful_snapshots_and_preserves_agent_marker(self):
        directory = self.root / 'agent-status'
        directory.mkdir()
        previous = datetime(2026, 11, 28, tzinfo=timezone.utc)
        completed = datetime(2026, 11, 29, tzinfo=timezone.utc)
        publish_backup_status.publish(directory, completed_at=previous)
        publish_backup_status.publish_jellyfin(directory, completed_at=previous)
        agent = directory / 'backup-status.json'
        jellyfin = directory / 'jellyfin-backup-status.json'
        agent_before = agent.read_bytes()
        jellyfin_before = jellyfin.read_bytes()
        publish_jellyfin = publish_backup_status.publish_jellyfin

        def publish(destination):
            self.assertTrue(archive.called)
            publish_jellyfin(destination, completed_at=completed)

        with (patch.object(backup_jellyfin.subprocess, 'run') as archive,
              patch.object(publish_backup_status, 'publish_jellyfin', side_effect=publish) as publisher):
            for failure in (subprocess.CalledProcessError(1, 'restic'), subprocess.TimeoutExpired('restic', 240)):
                archive.side_effect = failure
                with self.assertRaises(type(failure)):
                    backup_jellyfin.backup(self.root, self.source, [], status_dir=directory)
                publisher.assert_not_called()
                self.assertEqual(jellyfin.read_bytes(), jellyfin_before)
                self.assertFalse((self.root / 'jellyfin-sqlite' / 'jellyfin.db').exists())
            archive.side_effect = None
            replace = os.replace

            def fail_marker_replace(source, target, **kwargs):
                if target == 'jellyfin-backup-status.json':
                    raise PermissionError
                return replace(source, target, **kwargs)

            with patch.object(publish_backup_status.os, 'replace', side_effect=fail_marker_replace):
                with patch('sys.stderr') as errors:
                    backup_jellyfin.backup(self.root, self.source, [], status_dir=directory)
                self.assertIn('backup succeeded but timestamp publication failed', errors.write.call_args_list[0].args[0])
                self.assertEqual(jellyfin.read_bytes(), jellyfin_before)
                self.assertEqual(set(directory.iterdir()), {agent, jellyfin})
            backup_jellyfin.backup(self.root, self.source, [], status_dir=directory)
        self.assertIn(completed.isoformat(), jellyfin.read_text())
        self.assertEqual(agent.read_bytes(), agent_before)
        self.assertEqual(jellyfin.stat().st_mode & 0o777, 0o640)

    def test_old_publisher_can_coexist_with_new_backup_hook(self):
        legacy_publisher = ModuleType('ops.publish_backup_status')
        legacy_publisher.publish = publish_backup_status.publish
        with (patch.object(backup_jellyfin.subprocess, 'run') as archive,
              patch.dict('sys.modules', {'ops.publish_backup_status': legacy_publisher}),
              patch('sys.stderr') as errors):
            backup_jellyfin.backup(self.root, self.source, [], status_dir=self.root)
        archive.assert_called_once()
        self.assertIn('backup succeeded but timestamp publication failed (ImportError)',
                      errors.write.call_args_list[0].args[0])
