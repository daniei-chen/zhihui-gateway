"""Exercise interrupted publication and supersession against real journal files."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from migration import Controller, Journal, canonical  # noqa: E402
from state_guard import Paths, Rejected  # noqa: E402


class TransactionBindingTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(root)
        self.paths.floor.parent.mkdir(parents=True, mode=0o700)
        self.permit = object()
        self.authority = SimpleNamespace(validate=lambda p: self.assertIs(p, self.permit))
        self.release = SimpleNamespace(release_id='one', manifest_sha256='a' * 64,
                                       root=self.paths.releases / 'one', capabilities=mock.Mock())
        self.guard = SimpleNamespace(paths=self.paths, lock=object(), load_floor=mock.Mock(),
                                     inspect_release=mock.Mock(return_value=self.release))
        self.host = mock.Mock()
        self.host.current_release.return_value = self.release.root
        self.host.migration_mode.return_value = 'rolling'
        self.host.preflight.return_value = self.host.verify_complete.return_value = None
        self.new = Journal(self.paths, self.authority, 'next')

    def controller(self, journal):
        return Controller(self.guard, self.guard.lock, journal, self.host)

    def start(self, *, first=False, phase='prepared'):
        old = Journal(self.paths, self.authority, None if first else 'previous')
        record = old.create(self.permit, 'previous', self.release, self.release,
                            mode='fenced' if first else 'rolling')
        if phase != 'prepared':
            record = old.save(self.permit, record, phase)
        return old, record

    def reject_while_active(self, old, record):
        contents = old.current_path.read_bytes()
        with self.assertRaises(Rejected):
            self.controller(self.new).prepare(self.permit, 'next', self.release.root)
        self.host.preflight.assert_not_called()
        with self.assertRaises(Rejected):
            self.new.create(self.permit, 'next', self.release, self.release)
        self.assertEqual(old.current_path.read_bytes(), contents)
        self.assertFalse(self.new.root.exists())
        self.assertEqual(old.load(self.permit), record)
        old.require_current(self.permit, record)

    def test_prepared_rolling_transaction_keeps_ownership(self):
        self.reject_while_active(*self.start())

    def test_first_install_floor_is_not_completion(self):
        self.reject_while_active(*self.start(first=True, phase='floor-persisted'))

    def test_failed_reconciliation_does_not_authorize_a_successor(self):
        self.reject_while_active(*self.start(phase='failed'))

    def test_first_install_can_hand_off_after_completion(self):
        old, record = self.start(first=True, phase='complete')
        prepared = self.controller(self.new).prepare(self.permit, 'next', self.release.root)
        self.new.require_current(self.permit, prepared)
        with self.assertRaises(Rejected):
            self.controller(old).run(self.permit)
        self.assertEqual(old.load(self.permit), record)

    def test_invalid_current_binding_cannot_be_overwritten(self):
        old, _ = self.start(phase='complete')
        for invalid in (b'{', b'[]', canonical({'transaction': '../broken'})):
            with self.subTest(invalid=invalid):
                old.current_path.write_bytes(invalid)
                with self.assertRaises(Rejected):
                    self.new.create(self.permit, 'next', self.release, self.release)
                self.assertEqual(old.current_path.read_bytes(), invalid)
                self.assertFalse(self.new.root.exists())

    def interrupted_publish(self, replaced):
        old, record = self.start(phase='complete')
        atomic = self.new._atomic

        def interrupt(path, raw):
            if path != self.new.current_path:
                return atomic(path, raw)
            if replaced:
                atomic(path, raw)
            raise OSError('publication interrupted')

        with mock.patch.object(self.new, '_atomic', side_effect=interrupt), self.assertRaises(OSError):
            self.new.create(self.permit, 'next', self.release, self.release, mode='rolling')
        prepared = self.new.load(self.permit)
        self.assertEqual(prepared['phase'], 'prepared')
        selected, stale = ((self.new, prepared), (old, record)) if replaced else ((old, record), (self.new, prepared))
        selected[0].require_current(self.permit, selected[1])
        with self.assertRaises(Rejected):
            self.controller(stale[0]).run(self.permit)
        self.assertEqual(self.host.mock_calls, [])
        if not replaced:
            self.assertEqual(self.controller(old).verify_complete(self.permit), record)

    def test_failed_publish_before_replace_preserves_previous_completion(self):
        self.interrupted_publish(False)

    def test_failed_publish_after_replace_keeps_new_prepared_transaction(self):
        self.interrupted_publish(True)
