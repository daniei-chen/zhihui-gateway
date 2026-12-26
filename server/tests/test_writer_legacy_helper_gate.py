"""Restore the missing legacy helper marker in an isolated, synthetic host."""
import os
import stat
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
from systemd_adapter import HELPER, JOB, MAIN

BLOCKED = b'zhihui.writer-start-blocked\n'
WRITERS = (MAIN, HELPER, JOB)


class LegacyHelperGateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected process')))
        self.enterContext(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(root)
        self.paths.floor.parent.mkdir(parents=True, mode=0o700)
        (self.paths.root / 'etc/systemd/system').mkdir(parents=True)
        self.permit = object()
        self.authority = mock.Mock(spec=['validate'])
        self.authority.validate.side_effect = lambda token: self.assertIs(token, self.permit)
        self.command = mock.Mock()
        self.gate = ServiceGate(self.paths, self.authority, self.command)
        self.gate.install(self.permit)
        self.command.reset_mock()
        self.addCleanup(self.command.assert_not_called)
        # Keep systemd's loaded configuration independent of subsequent disk edits.
        self.loaded = {unit: ['ConditionPathExists=!' + str(self.gate.marker(unit))]
                       for unit in WRITERS}
        self.conditions = mock.Mock(side_effect=self.loaded.__getitem__)
        self.startup = mock.Mock(spec=['verify'])
        self.startup.verify.return_value = None

    def restore(self):
        self.startup.verify.reset_mock()
        self.conditions.reset_mock()
        self.assertIsNone(self.gate.restore_legacy_helper(self.permit, self.conditions, self.startup))
        for unit in WRITERS:
            self.startup.verify.assert_any_call(unit)
            self.conditions.assert_any_call(unit)

    def snapshot(self):
        files = {}
        for path in self.paths.root.rglob('*'):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                files[path] = (info.st_ino, info.st_mode, info.st_mtime_ns, path.read_bytes())
            elif stat.S_ISLNK(info.st_mode):
                files[path] = (info.st_ino, path.readlink())
        return files

    def reject_without_changes(self):
        before = self.snapshot()
        with self.assertRaises(Rejected):
            self.restore()
        self.assertEqual(self.snapshot(), before)

    def test_restores_only_helper_and_leaves_main_and_job_released(self):
        before = self.snapshot()
        self.restore()
        helper = self.gate.marker(HELPER)
        self.assertEqual(helper.read_bytes(), BLOCKED)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o600)
        self.assertFalse(self.gate.marker(MAIN).exists())
        self.assertFalse(self.gate.marker(JOB).exists())
        after = self.snapshot()
        del after[helper]
        self.assertEqual(after, before)
        self.gate.verify_released(self.permit, self.loaded.__getitem__, rolling=True, job_released=True)

    def test_valid_helper_is_rechecked_without_rewriting_it(self):
        self.restore()
        os.utime(self.gate.marker(HELPER), (1_600_000_000, 1_600_000_000))
        before = self.snapshot()
        self.restore()
        self.assertEqual(self.snapshot(), before)
        for unit in WRITERS:
            with self.subTest(unit=unit), mock.patch.dict(self.loaded, {unit: []}):
                self.reject_without_changes()

    def test_blocked_main_or_job_is_not_released_or_repaired(self):
        for unit in (MAIN, JOB):
            with self.subTest(unit=unit):
                marker = self.gate.marker(unit)
                marker.write_bytes(BLOCKED)
                marker.chmod(0o600)
                self.reject_without_changes()
                marker.unlink()

    def test_corrupt_helper_marker_is_not_overwritten(self):
        marker = self.gate.marker(HELPER)
        marker.write_bytes(b'unknown\n')
        marker.chmod(0o600)
        self.reject_without_changes()

    def test_linked_helper_marker_is_not_accepted_as_valid(self):
        marker = self.gate.marker(HELPER)
        other = marker.with_name('other')
        other.write_bytes(BLOCKED)
        other.chmod(0o600)
        marker.hardlink_to(other)
        self.reject_without_changes()

    def test_dangling_helper_symlink_is_not_treated_as_missing(self):
        marker = self.gate.marker(HELPER)
        try:
            marker.symlink_to(marker.with_name('missing'))
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1314:
                self.skipTest('Windows symlink privilege unavailable')
            raise
        self.reject_without_changes()

    def test_requires_intact_gate_dropin_for_each_writer(self):
        for unit in WRITERS:
            with self.subTest(unit=unit):
                path = self.gate.dropin(unit)
                original = path.read_bytes()
                path.write_bytes(b'[Unit]\nConditionPathExists=\n')
                self.reject_without_changes()
                path.write_bytes(original)

    def test_requires_live_negative_condition_for_each_writer(self):
        for unit in WRITERS:
            with self.subTest(unit=unit):
                positive = 'ConditionPathExists=' + str(self.gate.marker(unit))
                with mock.patch.dict(self.loaded, {unit: [positive]}):
                    self.reject_without_changes()

    def test_rechecks_live_conditions_after_restoring_helper(self):
        helper = self.gate.marker(HELPER)

        def conditions(unit):
            if unit == JOB and helper.exists():
                return []
            return self.loaded[unit]

        self.conditions.side_effect = conditions
        with self.assertRaises(Rejected):
            self.restore()
        self.assertEqual(helper.read_bytes(), BLOCKED)
        self.assertFalse(self.gate.marker(MAIN).exists())
        self.assertFalse(self.gate.marker(JOB).exists())

    def test_requires_guarded_startup_for_each_writer_before_writing(self):
        for unit in WRITERS:
            with self.subTest(unit=unit):
                def verify(current, invalid=unit):
                    if current == invalid:
                        raise Rejected('unexpected ExecStart')

                self.startup.verify.side_effect = verify
                self.reject_without_changes()

    def test_guarded_startup_must_raise_on_failure(self):
        self.startup.verify.return_value = False
        self.reject_without_changes()

    def test_requires_authorization(self):
        self.authority.validate.side_effect = Rejected('expired permit')
        self.reject_without_changes()

    def test_requires_helper_in_gate_scope(self):
        self.gate = ServiceGate(self.paths, self.authority, self.command, include_helper=False)
        self.reject_without_changes()


if __name__ == '__main__':
    unittest.main()
