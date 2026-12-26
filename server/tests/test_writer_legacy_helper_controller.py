"""Exercise explicit helper restoration against real, pre-binding journals."""
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from migration import Controller, Journal, canonical
from state_guard import Capabilities, Paths, Rejected, VerifiedRelease

FAILURE = 'effect-or-persistence-unconfirmed'


class LegacyHelperControllerTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(root)
        self.paths.floor.parent.mkdir(parents=True, mode=0o700)
        self.permit = object()
        self.authority = SimpleNamespace(validate=lambda token: self.assertIs(token, self.permit))
        self.candidate = VerifiedRelease(self.paths.releases / 'new', 'a' * 64, 'new',
                                         Capabilities(), object())
        self.guard = SimpleNamespace(paths=self.paths, lock=object(),
                                     inspect_release=mock.Mock(return_value=self.candidate))
        self.host = mock.Mock(spec_set=['current_release', 'restore_legacy_helper', 'verify_complete'])
        self.host.current_release.return_value = self.candidate.root
        self.host.restore_legacy_helper.return_value = self.host.verify_complete.return_value = None
        self.selected, self.record = self.legacy('selected')
        self.controller = self.controller_for(self.selected)

    def controller_for(self, journal):
        return Controller(self.guard, self.guard.lock, journal, self.host)

    def legacy(self, name, **changes):
        # Only the transaction-local witness and active record existed on these hosts.
        journal = Journal(self.paths, self.authority, name)
        journal.root.mkdir(mode=0o700, parents=True)
        witness = {'schema': 'zhihui.migration-initialized', 'transaction': name or 'first'}
        record = {'schema': 'zhihui.writer-migration', 'version': 2, 'transaction': name or 'first',
                  'mode': 'rolling', 'epoch': 12, 'phase': 'complete', 'failure': None,
                  'compensation_confirmed': False, 'candidate': 'new', 'candidate_sha256': 'a' * 64,
                  'predecessor': 'old', 'predecessor_sha256': 'b' * 64, **changes}
        journal._atomic(journal.root / 'initialized.json', canonical(witness))
        journal._atomic(journal.path, canonical(record))
        return journal, journal.load(self.permit)

    def snapshot(self):
        return {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                if path.is_file() else None for path in self.paths.root.rglob('*')}

    def assert_unbound(self):
        self.assertFalse(self.selected.current_path.exists())
        self.assertFalse(self.selected.binding_witness.exists())

    def reject_before_restore(self, controller=None, *, restore_helper=True):
        before = self.snapshot()
        with self.assertRaises(Rejected):
            (controller or self.controller).adopt_complete(self.permit, restore_helper=restore_helper)
        self.host.restore_legacy_helper.assert_not_called()
        self.host.verify_complete.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_restores_selected_completion_then_verifies_before_first_binding(self):
        self.legacy('other')
        self.legacy('compensated', phase='failed', failure=FAILURE, compensation_confirmed=True)
        before = self.snapshot()

        def restore(record, candidate):
            self.assert_unbound()
            self.host.verify_complete.assert_not_called()

        def verify(record, candidate):
            self.assert_unbound()
            self.host.restore_legacy_helper.assert_called_once_with(self.record, self.candidate)

        self.host.restore_legacy_helper.side_effect = restore
        self.host.verify_complete.side_effect = verify
        self.assertEqual(self.controller.adopt_complete(self.permit, restore_helper=True), self.record)
        self.host.verify_complete.assert_called_once_with(self.record, self.candidate)
        self.selected.require_current(self.permit, self.record)
        after = self.snapshot()
        del after[self.selected.current_path], after[self.selected.binding_witness]
        self.assertEqual(after, before)

    def test_ordinary_adoption_and_verification_never_restore_even_on_failure(self):
        for action in (self.controller.adopt_complete, self.controller.verify_complete):
            with self.subTest(action=action.__name__):
                before = self.snapshot()
                self.host.verify_complete.reset_mock()
                self.host.verify_complete.side_effect = Rejected('missing helper marker')
                with self.assertRaises(Rejected):
                    action(self.permit)
                self.host.verify_complete.assert_called_once_with(self.record, self.candidate)
                self.assertEqual(self.snapshot(), before)
                self.host.verify_complete.reset_mock(side_effect=True)
                self.assertEqual(action(self.permit), self.record)
                self.host.verify_complete.assert_called_once_with(self.record, self.candidate)
                self.host.restore_legacy_helper.assert_not_called()
                self.selected.require_current(self.permit, self.record)

    def test_pointer_or_binding_witness_alone_also_blocks_restoration(self):
        self.selected.initialize_binding(self.permit, self.record)
        self.reject_before_restore()
        pointer = self.selected.current_path
        raw = pointer.read_bytes()
        pointer.unlink()
        self.reject_before_restore()
        self.selected._atomic(pointer, raw)
        self.selected.binding_witness.unlink()
        self.reject_before_restore()

    def test_first_install_and_unknown_name_cannot_select_a_rolling_completion(self):
        first, _ = self.legacy(None)
        missing = Journal(self.paths, self.authority, 'missing')
        for journal in (first, missing):
            with self.subTest(name=journal.transaction):
                self.reject_before_restore(self.controller_for(journal))

    def test_requires_successful_explicitly_rolling_record(self):
        self.legacy('other')
        for changes in ({'version': 1}, {'mode': 'fenced'}, {'phase': 'rolling-helper-stopped'},
                        {'failure': FAILURE}, {'compensation_confirmed': True},
                        {'phase': 'failed', 'failure': FAILURE, 'compensation_confirmed': True}):
            with self.subTest(changes=changes):
                record = {**self.record, **changes}
                if record['version'] == 1:
                    del record['mode']
                self.selected._atomic(self.selected.path, canonical(record))
                self.assertEqual(self.selected.load(self.permit), record)
                self.reject_before_restore()

    def test_unfinished_uncompensated_or_partial_peer_blocks_restoration(self):
        peer, record = self.legacy('peer', phase='prepared')
        self.reject_before_restore()
        peer.save(self.permit, record, 'failed', failure=FAILURE)
        self.reject_before_restore()
        peer.path.unlink()
        self.reject_before_restore()

    def test_expired_authority_blocks_restoration(self):
        self.authority.validate = mock.Mock(side_effect=Rejected('expired permit'))
        self.reject_before_restore()

    def test_requires_boolean_opt_in(self):
        for flag in (1, 'true', 0, None):
            with self.subTest(restore_helper=flag):
                self.reject_before_restore(restore_helper=flag)

    def test_binding_published_during_restoration_survives_without_verification(self):
        other, record = self.legacy('other')

        def publish_other(*args):
            other.initialize_binding(self.permit, record)

        self.host.restore_legacy_helper.side_effect = publish_other
        with self.assertRaises(Rejected):
            self.controller.adopt_complete(self.permit, restore_helper=True)
        self.host.restore_legacy_helper.assert_called_once_with(self.record, self.candidate)
        self.host.verify_complete.assert_not_called()
        other.require_current(self.permit, record)

    def test_restore_or_verification_failure_never_publishes(self):
        for effect in (self.host.restore_legacy_helper, self.host.verify_complete):
            for result in (Rejected('host effect unconfirmed'), False):
                with self.subTest(effect=effect, result=result):
                    before = self.snapshot()
                    self.reject_at_effect(effect, [result])
                    self.assertEqual(self.snapshot(), before)

    def reject_at_effect(self, effect, side_effect):
        self.host.reset_mock(side_effect=True)
        effect.side_effect = side_effect
        with self.assertRaises(Rejected):
            self.controller.adopt_complete(self.permit, restore_helper=True)
        self.host.restore_legacy_helper.assert_called_once_with(self.record, self.candidate)
        if effect is self.host.restore_legacy_helper:
            self.host.verify_complete.assert_not_called()
        else:
            self.host.verify_complete.assert_called_once_with(self.record, self.candidate)
        self.assert_unbound()

    def test_history_is_rechecked_after_restoration_and_after_verification(self):
        peer, prior = self.legacy('peer')
        for effect in (self.host.restore_legacy_helper, self.host.verify_complete):
            with self.subTest(effect=effect):
                def advance_peer(*args):
                    peer.save(self.permit, prior, 'complete')

                self.reject_at_effect(effect, advance_peer)
                updated = peer.load(self.permit)
                self.assertEqual(updated, {**prior, 'epoch': prior['epoch'] + 1})
                self.assertEqual(self.selected.load(self.permit), self.record)
                prior = updated

    def test_candidate_identity_is_checked_before_and_after_each_host_effect(self):
        candidate = self.candidate
        other = self.paths.releases / 'other'
        for inspected, selected in ((replace(candidate, manifest_sha256='c' * 64), candidate.root),
                                    (replace(candidate, release_id='other'), candidate.root),
                                    (replace(candidate, root=other), candidate.root),
                                    (replace(candidate, root=other), other),
                                    (candidate, other)):
            def drift(*args):
                self.guard.inspect_release.return_value = inspected
                self.host.current_release.return_value = selected

            for effect in (None, self.host.restore_legacy_helper, self.host.verify_complete):
                with self.subTest(inspected=inspected, selected=selected, effect=effect):
                    self.guard.inspect_release.return_value = candidate
                    self.host.current_release.return_value = candidate.root
                    if effect is None:
                        self.host.reset_mock(side_effect=True)
                        drift()
                        self.reject_before_restore()
                    else:
                        before = self.snapshot()
                        self.reject_at_effect(effect, drift)
                        self.assertEqual(self.snapshot(), before)


if __name__ == '__main__':
    unittest.main()
