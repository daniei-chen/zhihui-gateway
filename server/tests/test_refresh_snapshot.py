"""Snapshot tests with real, disposable SQLite ledgers and synthetic markers."""
from contextlib import closing
import json
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from server import portalrecovery as recovery, portalstore


class RefreshSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.auths = self.root / 'pool'
        self.auths.mkdir()
        self.main = self.root / 'main.db'
        self.portal = self.root / 'portal.db'
        with closing(sqlite3.connect(self.main)) as conn:
            conn.executescript('CREATE TABLE api_keys(id, key_hash, enabled);'
                               'CREATE TABLE api_tokens(enabled);')
        with closing(sqlite3.connect(self.portal)) as conn:
            conn.executescript(portalstore.SCHEMA)
        for db in (self.main, self.portal):
            with closing(sqlite3.connect(db)) as conn:
                conn.executescript('CREATE TABLE test_epoch(n); INSERT INTO test_epoch VALUES(1);')
        users = self.root / 'users.json'
        users.write_bytes(b'{}')
        self.dest = self.root / 'snapshot'
        self.args = dict(main_db=self.main, portal_db=self.portal, users=users, auths=self.auths,
                         isolated=self.root / 'isolated', spool=self.root / 'spool', destination=self.dest)
        self.state = 'workbuddy-fixture.json.refresh-state'
        self.marker = '.refresh-used-' + 'd' * 64
        self.files = {
            self.state: json.dumps(dict(generation='a' * 64, session_revoked=True,
                                       failures=2, retry_at=1000.5)).encode(),
            '.refresh-dispatch': b'1700000000.5', '.refresh-dispatch.refresh.lock': b'',
            self.marker: b'true', self.marker + '.refresh.lock': b'',
        }
        for name, raw in self.files.items():
            recovery._write(self.auths / name, raw)

    def test_state_and_empty_locks_stay_sealed_on_restore(self):
        result = recovery.create_paired_snapshot(**self.args)
        out = self.root / 'restore'
        with mock.patch.object(Path, 'read_bytes', side_effect=AssertionError('unbounded read')):
            recovery.restore_quarantine(self.dest, out, result['manifest_sha256'])
        self.assertFalse(list((out / 'auths').iterdir()))
        for name, raw in self.files.items():
            self.assertEqual((out / 'quarantined-credentials' / 'auths' / name).read_bytes(), raw)
            self.assertEqual((self.auths / name).read_bytes(), raw)

    def test_bounded_copy_propagates_read_failure_and_refuses_overwrite(self):
        class BrokenReader(io.BytesIO):
            def read(self, size=-1):
                if not 0 < size <= 1024 * 1024:
                    raise AssertionError('unbounded read')
                if self.tell():
                    raise OSError('synthetic read failure')
                return super().read(size)

        target = self.root / 'partial'
        with self.assertRaisesRegex(OSError, 'synthetic read failure'):
            recovery._write(target, BrokenReader(b'x' * (1024 * 1024 + 1)))
        self.assertEqual(target.stat().st_size, 1024 * 1024)
        with self.assertRaises(FileExistsError):
            recovery._write(target, b'overwrite')

    def test_wal_copy_releases_both_writers_but_uses_pinned_pair(self):
        with closing(sqlite3.connect(self.main)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode=wal').fetchone()[0], 'wal')
        original = recovery._copy_reader

        def copy(reader, destination, **kwargs):
            if destination.name == 'manager.db':
                self.assertTrue(reader.in_transaction)
                for db in (self.main, self.portal):
                    with closing(sqlite3.connect(db, timeout=0)) as writer, writer:
                        writer.execute('UPDATE test_epoch SET n=2')
            original(reader, destination, **kwargs)

        with mock.patch.object(recovery, '_copy_reader', side_effect=copy):
            result = recovery.create_paired_snapshot(**self.args)
        recovery.verify_snapshot(self.dest, result['manifest_sha256'])
        for db, copied in ((self.main, 'manager.db'), (self.portal, 'user-portal.sqlite3')):
            for path, expected in ((db, 2), (self.dest / copied, 1)):
                with closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(conn.execute('SELECT n FROM test_epoch').fetchone()[0], expected)

    def test_unexpected_names_are_rejected(self):
        for name in (self.state + '.tmp', '.refresh-used-' + 'g' * 64, self.marker[:-1],
                     '.refresh-dispatch.bak', self.marker + '.lock', 'other.json.refresh-state',
                     'sub/' + self.marker, self.state + '.refresh.lock'):
            self.assertFalse(recovery._allowed('auths/' + name))
        self.assertFalse(recovery._allowed('user-portal-auths/' + self.marker))
        self.assertFalse(recovery._allowed('spool/' + self.marker))

    def test_bad_marker_content_refuses_completion(self):
        for name, value in ((self.marker, b'false'), (self.marker, b'1'), (self.state, b'{}'),
                            (self.state, b'x' * 4097), (self.marker + '.refresh.lock', b'!'),
                            ('.refresh-dispatch', b'NaN'), ('.refresh-dispatch', b'true')):
            with self.subTest(name=name):
                (self.auths / name).write_bytes(value)
                with self.assertRaises(ValueError):
                    recovery.create_paired_snapshot(**self.args)
                self.assertFalse(self.dest.exists())
                (self.auths / name).write_bytes(self.files[name])

    def test_state_change_during_pair_is_not_silently_dropped(self):
        original = recovery._copy_database

        def change(*args, **kwargs):
            original(*args, **kwargs)
            (self.auths / '.refresh-dispatch').write_bytes(b'1700000010.0')

        with mock.patch.object(recovery, '_copy_database', side_effect=change):
            with self.assertRaisesRegex(ValueError, '变化'):
                recovery.create_paired_snapshot(**self.args)
        self.assertFalse((self.dest / 'manifest.json').exists())

    def test_marker_must_be_private_and_unlinked(self):
        path = self.auths / self.marker
        if os.name != 'nt':
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                recovery.create_paired_snapshot(**self.args)
            path.chmod(0o600)
        os.link(path, self.root / 'extra-link')
        with self.assertRaises(ValueError):
            recovery.create_paired_snapshot(**self.args)
