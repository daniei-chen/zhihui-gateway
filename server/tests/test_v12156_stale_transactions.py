"""Cleanup may inspect the current successful migration without changing host state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from host_adapter import Host  # noqa: E402
from migration import Controller, Journal  # noqa: E402
from service_gate import ServiceGate  # noqa: E402
from state_guard import Paths, Rejected  # noqa: E402
from systemd_adapter import HELPER, JOB, MAIN, TIMER  # noqa: E402


class TransactionEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(temp)
        self.state = self.paths.floor.parent
        self.state.mkdir(parents=True, mode=0o700)
        (self.paths.root / 'etc/systemd/system').mkdir(parents=True)
        self.permit = object()
        self.authority = SimpleNamespace(validate=lambda permit: self.assertIs(permit, self.permit))
        self.candidate = SimpleNamespace(release_id='same', manifest_sha256='a' * 64,
                                         root=self.paths.releases / 'same')
        self.guard = SimpleNamespace(paths=self.paths, lock=object(),
                                     inspect_release=mock.Mock(return_value=self.candidate))
        self.old = self.create('v12155d-complete')
        self.current = self.create('v12155a-current')
        self.completed = self.current.load(self.permit)
        for name in ('v12155b-empty', 'v12155c-prepared', 'v12154a-prepared', 'foreign-name'):
            path = self.current.root.parent / name
            path.mkdir()
            (path / 'active.json').write_bytes(b'' if name.endswith('empty') else b'{"phase":"prepared"}')
            (path / 'evidence.bin').write_bytes(b'preserve-exactly\x00' + name.encode())

        # Exercise real gate checks with a permanently blocked helper and no live systemd.
        self.services = {JOB: 'inactive', TIMER: 'active'}
        self.systemd = mock.Mock()
        self.systemd.show.side_effect = lambda unit: {'ActiveState': self.services[unit]}
        self.gate = ServiceGate(self.paths, self.authority, self.systemd.command)
        self.gate.install(self.permit)
        self.gate.block(self.permit)
        self.systemd.reset_mock()
        self.systemd.conditions.side_effect = lambda unit: ['ConditionPathExists=!' + str(self.gate.marker(unit))]
        self.gate.marker(MAIN).unlink()
        self.gate.marker(JOB).unlink()
        self.host = Host.__new__(Host)
        self.host.permit, self.host.gate, self.host.systemd = self.permit, self.gate, self.systemd
        self.host.current_release = mock.Mock(return_value=self.candidate.root)
        self.host._bound = mock.Mock(return_value={'timer_active': True})
        self.host.rolling, self.host.ready_identity = False, None
        self.host.ingress, self.host.startup, self.host.frontend = mock.Mock(), mock.Mock(), mock.Mock()
        self.host._retry_ready = mock.Mock()
        self.host.verify_complete = mock.Mock(wraps=self.host.verify_complete)

    def create(self, transaction):
        journal = Journal(self.paths, self.authority, transaction)
        predecessor = SimpleNamespace(release_id='previous', manifest_sha256='b' * 64)
        prepared = journal.create(self.permit, transaction, self.candidate, predecessor)
        journal.save(self.permit, prepared, 'complete')
        return journal

    def snapshot(self):
        # Include witnesses, the current binding, live gates, drop-ins and abandoned history.
        result = {}
        for path in self.paths.root.rglob('*'):
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                content = path.readlink()
            else:
                content = path.read_bytes() if path.is_file() else None
            result[path] = (info.st_ino, info.st_mode, info.st_mtime_ns, content)
        return result

    def verify(self, journal=None):
        controller = Controller(self.guard, self.guard.lock, journal or self.current, self.host)
        before = self.snapshot()
        try:
            return controller.verify_complete(self.permit)
        finally:
            self.systemd.command.assert_not_called()
            self.assertEqual(self.snapshot(), before)

    def assert_rejected_before_host(self, journal=None, reason=''):
        with self.assertRaisesRegex(Rejected, reason):
            self.verify(journal)
        self.host.current_release.assert_not_called()
        self.host.verify_complete.assert_not_called()
        self.assertEqual(self.systemd.mock_calls, [])

    def test_old_completion_of_same_release_cannot_clear_live_gates(self):
        self.assertEqual(self.old.load(self.permit), {**self.completed, 'transaction': self.old.transaction})
        self.gate.block(self.permit)
        self.systemd.reset_mock()
        self.assert_rejected_before_host(self.old, 'superseded')
        self.guard.inspect_release.assert_not_called()

    def test_success_preserves_own_other_versions_and_abandoned_evidence(self):
        self.assertEqual(self.verify(), self.completed)
        self.guard.inspect_release.assert_called_once_with(self.candidate.root)
        self.host.verify_complete.assert_called_once_with(self.completed, self.candidate)
        self.host._retry_ready.assert_called_once()
        self.assertTrue(self.gate.marker(HELPER).exists())
        self.assertEqual(self.systemd.show.call_args_list, [mock.call(JOB), mock.call(TIMER)])

    def test_failed_service_verification_preserves_every_transaction(self):
        for unit, state, reason in ((JOB, 'failed', 'reconciliation'), (TIMER, 'inactive', 'timer')):
            with self.subTest(unit=unit), mock.patch.dict(self.services, {unit: state}):
                with self.assertRaisesRegex(Rejected, reason):
                    self.verify()
                self.systemd.show.assert_called_with(unit)

    def test_still_blocked_primary_is_never_unblocked_by_verification(self):
        self.gate.block(self.permit)
        self.systemd.reset_mock()
        with self.assertRaisesRegex(Rejected, 'still blocked'):
            self.verify()

    def test_prepared_empty_failed_and_compensated_never_open_start_gates(self):
        for changes in ({'phase': 'prepared'}, {'phase': ''}, {'failure': 'effect-or-persistence-unconfirmed'},
                        {'compensation_confirmed': True}):
            with self.subTest(changes=changes):
                self.current.path.write_bytes(json.dumps({**self.completed, **changes}).encode())
                self.assert_rejected_before_host()

    def test_missing_or_mismatched_current_binding_is_rejected(self):
        path = self.current.current_path
        binding = json.loads(path.read_bytes())
        for changes in ({'candidate': 'other'}, {'candidate_sha256': 'b' * 64}, {'mode': 'rolling'}):
            with self.subTest(changes=changes):
                path.write_bytes(json.dumps({**binding, **changes}).encode())
                self.assert_rejected_before_host(reason='superseded')
        path.unlink()
        self.assert_rejected_before_host()

    def test_embedded_complete_text_and_malformed_json_are_not_completion(self):
        for value in (b'{"phase":"prepared","nested":{"phase":"complete"}}',
                      b'{broken "phase":"complete"', b'{"phase":"complete"}', b'[]', b'', b'\xff'):
            with self.subTest(value=value):
                self.current.path.write_bytes(value)
                self.assert_rejected_before_host()

    def test_missing_or_abandoned_transaction_cannot_verify(self):
        for name in ('missing', 'v12155b-empty', 'v12155c-prepared'):
            with self.subTest(name=name):
                self.assert_rejected_before_host(Journal(self.paths, self.authority, name))

    def check_symlink(self, path):
        # Move the valid evidence intact so only the symlink makes it unacceptable.
        outside = self.paths.root / ('outside-' + path.name)
        path.rename(outside)
        try:
            path.symlink_to(outside, target_is_directory=outside.is_dir())
        except OSError as error:
            if getattr(error, 'winerror', None) != 1314:
                raise
            # Windows without SeCreateSymbolicLinkPrivilege. Keep real evidence
            # in place and present just the link type to the protected path walk.
            outside.rename(path)
            original = Path.lstat

            def lstat(current):
                info = original(current)
                if current == path:
                    return os.stat_result((stat.S_IFLNK | 0o777, *info[1:]))
                return info

            self.enterContext(mock.patch.object(Path, 'lstat', lstat))
        self.assert_rejected_before_host(reason='unsafe runtime path')

    def test_symlink_transaction_cannot_borrow_external_completion(self):
        self.check_symlink(self.current.root)

    def test_symlink_journal_cannot_borrow_external_completion(self):
        self.check_symlink(self.current.path)

    def test_symlink_current_binding_cannot_borrow_external_completion(self):
        self.check_symlink(self.current.current_path)

    def test_duplicate_phase_is_invalid_in_either_order(self):
        raw = self.current.path.read_bytes()
        complete, prepared = b'"phase":"complete"', b'"phase":"prepared"'
        for phases in (complete + b',' + prepared, prepared + b',' + complete):
            with self.subTest(phases=phases):
                self.current.path.write_bytes(raw.replace(complete, phases))
                self.assert_rejected_before_host(reason='duplicate JSON key')

    def test_oversized_complete_journal_is_rejected_before_cleanup(self):
        raw = self.current.path.read_bytes().ljust(16385, b' ')
        self.assertEqual(json.loads(raw), self.completed)
        self.current.path.write_bytes(raw)
        self.assert_rejected_before_host(reason='unsafe migration journal|oversized')


if __name__ == '__main__':
    unittest.main()
