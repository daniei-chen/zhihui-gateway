"""Exercise real WAL snapshots and the normal application backup entry point."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

from server import recoverystate


class OnlineSnapshotTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / 'live.db'
        self.writer = sqlite3.connect(self.database)
        self.addCleanup(self.writer.close)
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.writer.execute('CREATE TABLE facts(id INTEGER PRIMARY KEY, value TEXT)')
        self.writer.executemany('INSERT INTO facts(value) VALUES(?)', [('x' * 2048,)] * 1500)
        self.writer.commit()

    def test_busy_wal_database_finishes_without_blocking_writes(self):
        stop, began = threading.Event(), threading.Event()
        errors, commits = [], []
        def write():
            try:
                with closing(sqlite3.connect(self.database, timeout=1)) as writer:
                    began.set()
                    while not stop.is_set():
                        writer.execute('INSERT INTO facts(value) VALUES(?)', ('concurrent',))
                        writer.commit()
                        commits.append(1)
            except BaseException as error:
                errors.append(error)
        worker = threading.Thread(target=write)
        worker.start()
        try:
            self.assertTrue(began.wait(2))
            target = self.root / 'snapshot.db'
            recoverystate.snapshot_database(self.database, target,
                                            maximum_bytes=32 * 1024**2, timeout=5)
            with closing(sqlite3.connect(target)) as restored:
                self.assertEqual(restored.execute('PRAGMA quick_check').fetchall(), [('ok',)])
                self.assertGreaterEqual(restored.execute('SELECT count(*) FROM facts').fetchone()[0], 1500)
        finally:
            stop.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(commits, 'the snapshot must allow the WAL writer to progress')

    def test_snapshot_bounds_and_corruption_fail_closed(self):
        for bounds in ({'maximum_bytes': 1}, {'maximum_bytes': 32 * 1024**2, 'timeout': 0}):
            with self.subTest(bounds=bounds), self.assertRaises(RuntimeError):
                recoverystate.snapshot_database(self.database, self.root / 'refused.db', **bounds)
        corrupt = self.root / 'corrupt.db'
        corrupt.write_bytes(b'not a database')
        with self.assertRaises(sqlite3.DatabaseError):
            recoverystate.snapshot_database(corrupt, self.root / 'invalid.db', maximum_bytes=1024)


@unittest.skipUnless(os.name == 'posix', 'application backup requires the POSIX host lock')
class ApplicationBackupTest(unittest.TestCase):
    def test_normal_entry_restores_engine_wal_and_does_not_archive_sidecars(self):
        from server import backup_application as backup
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager, gateway, output = root / 'manager', root / 'gateway', root / 'backups'
            for subdir in ('data', 'engine/var', 'deploy', 'server', 'releases/current'):
                (manager / subdir).mkdir(parents=True, exist_ok=True)
            for subdir in ('data', 'auths'):
                (gateway / subdir).mkdir(parents=True, exist_ok=True)
            (manager / 'server/synthetic.py').write_text('# synthetic release\n')
            manifest = {'release_id': 'v1.6.34', 'files': {'server/synthetic.py': {
                'mode': 0o644, 'candidate_sha256': hashlib.sha256(b'# synthetic release\n').hexdigest()}}}
            (manager / 'server/synthetic.py').chmod(0o644)
            (manager / 'deploy/managed-release.json').write_text(json.dumps(manifest))
            (manager / 'releases/current/.version').write_text('v1.6.34\n')
            (manager / 'data/users.json').write_text('{}')
            (gateway / 'data/state.json').write_text('{}')
            (gateway / 'auths/synthetic.json.disabled').write_text('disabled bytes')
            with closing(sqlite3.connect(manager / 'data/manager.db')) as db:
                db.execute('CREATE TABLE request_logs(id INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO request_logs VALUES(1)')
                db.commit()
            engine_path = manager / 'engine/var/qtg.db'
            with closing(sqlite3.connect(engine_path)) as engine:
                engine.execute('PRAGMA journal_mode=WAL')
                engine.execute('PRAGMA wal_autocheckpoint=0')
                engine.execute('CREATE TABLE evidence(value TEXT)')
                engine.execute("INSERT INTO evidence VALUES('committed only in WAL')")
                engine.commit()
                with mock.patch.multiple(backup, BASE=output, MANAGER=manager, GATEWAY=gateway), \
                     mock.patch.object(backup, 'recovery_host_metadata', return_value={}), \
                     mock.patch.dict(os.environ, {'WB_BACKUP_STATUS_FILE': str(root / 'public.json')}), \
                     mock.patch('builtins.print'):
                    backup.main()
                result = json.loads((output / 'latest.json').read_text())
                self.assertTrue(result['state_coverage_complete'])
                self.assertEqual(result['sqlite_restore_checks']['manager/engine/var/qtg.db'], 'ok')
                with tarfile.open(result['path']) as archive:
                    self.assertNotIn('manager/engine/var/qtg.db-wal', archive.getnames())
                    self.assertNotIn('manager/engine/var/qtg.db-shm', archive.getnames())
                    restored = root / 'restored-engine.db'
                    restored.write_bytes(archive.extractfile('manager/engine/var/qtg.db').read())
                    with closing(sqlite3.connect(restored)) as checked:
                        self.assertEqual(checked.execute('SELECT value FROM evidence').fetchone()[0],
                                         'committed only in WAL')
            self.assertEqual(list(output.glob('snapshot-*')), [])
