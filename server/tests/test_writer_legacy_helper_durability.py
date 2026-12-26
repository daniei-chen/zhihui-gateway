"""A visible HELPER marker is not proof that its data and name are durable."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from service_gate import ServiceGate
from state_guard import Paths, Rejected
from systemd_adapter import HELPER

BLOCKED = b'zhihui.writer-start-blocked\n'


class LegacyHelperDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected process')))
        self.enterContext(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        paths = Paths.synthetic_tree(root)
        paths.floor.parent.mkdir(parents=True, mode=0o700)
        (paths.root / 'etc/systemd/system').mkdir(parents=True)
        self.permit = object()
        authority = mock.Mock()
        authority.validate.side_effect = lambda token: self.assertIs(token, self.permit)
        command = mock.Mock()
        self.gate = ServiceGate(paths, authority, command)
        self.gate.install(self.permit)
        command.reset_mock()
        self.addCleanup(command.assert_not_called)
        self.marker = self.gate.marker(HELPER)
        self.loaded = {unit: ['ConditionPathExists=!' + str(self.gate.marker(unit))]
                       for unit in self.gate.units}
        self.startup = mock.Mock()
        self.startup.verify.return_value = None

    def restore(self):
        self.assertIsNone(self.gate.restore_legacy_helper(
            self.permit, self.loaded.__getitem__, self.startup))

    def snapshot(self):
        info = self.marker.lstat()
        self.assertEqual(self.marker.read_bytes(), BLOCKED)
        return info.st_ino, info.st_mode, info.st_mtime_ns

    def assert_resynced(self, before):
        real_fsync = os.fsync
        synced = []

        def record_sync(fd):
            real_fsync(fd)
            info = os.fstat(fd)
            for path in (self.marker, self.marker.parent):
                if os.path.samestat(info, path.stat()):
                    synced.append(path)

        with mock.patch.object(os, 'fsync', side_effect=record_sync):
            self.restore()
        self.assertEqual(self.snapshot(), before)
        self.assertIn(self.marker, synced)
        if os.name == 'posix':
            self.assertIn(self.marker.parent, synced[synced.index(self.marker) + 1:])

    def check_retries(self, target, method, fail):
        self.assertFalse(self.marker.exists())
        with mock.patch.object(target, method, side_effect=fail) as fault:
            with self.assertRaises((OSError, Rejected)):
                self.restore()
            fault.assert_called_once()
            before = self.snapshot()
            fault.reset_mock()
            with self.assertRaises((OSError, Rejected)):
                self.restore()
            fault.assert_called_once()
            self.assertEqual(self.snapshot(), before)
        self.assert_resynced(before)

    def test_file_fsync_failure_requires_another_fsync_on_every_retry(self):
        def fail(fd):
            self.assertTrue(os.path.samestat(os.fstat(fd), self.marker.stat()))
            self.assertEqual(self.marker.read_bytes(), BLOCKED)
            raise OSError('marker fsync failed')

        self.check_retries(os, 'fsync', fail)

    def test_directory_sync_failure_requires_another_sync_on_every_retry(self):
        # Inject at the gate boundary even where the real directory sync is a no-op.
        def fail(parent):
            self.assertEqual(parent, self.marker.parent)
            self.assertEqual(self.marker.read_bytes(), BLOCKED)
            raise OSError('marker directory sync failed')

        self.check_retries(self.gate, '_sync', fail)

    def test_existing_complete_marker_is_resynced_without_rewriting(self):
        self.marker.write_bytes(BLOCKED)
        self.marker.chmod(0o600)
        os.utime(self.marker, (1_600_000_000, 1_600_000_000))
        self.assert_resynced(self.snapshot())


if __name__ == '__main__':
    unittest.main()
