"""Exercise preparation and explicit adoption of pre-pointer migration journals."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from migration import Controller, Journal, canonical
from state_guard import Paths, Rejected


class LegacyAdoptionTests(unittest.TestCase):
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

    def publish(self, transaction='previous', phase='complete', *, first=False):
        journal = Journal(self.paths, self.authority, None if first else transaction)
        record = journal.create(self.permit, transaction, self.release, self.release,
                                mode='fenced' if first else 'rolling')
        if phase != 'prepared':
            record = journal.save(self.permit, record, phase)
        return journal, record

    def legacy(self, phase='complete', *, first=False, transaction='previous'):
        # Pre-pointer hosts only wrote a transaction-local initialization witness
        # and active journal. Do not simulate them by deleting a modern pointer.
        journal = Journal(self.paths, self.authority, None if first else transaction)
        journal.root.mkdir(mode=0o700, parents=True)
        record = {'schema': 'zhihui.writer-migration', 'version': 2, 'transaction': transaction,
                  'mode': 'fenced' if first else 'rolling', 'epoch': 2, 'phase': phase,
                  'candidate': 'one', 'candidate_sha256': 'a' * 64,
                  'predecessor': 'one', 'predecessor_sha256': 'a' * 64,
                  'failure': None, 'compensation_confirmed': False}
        journal._atomic(journal.root / 'initialized.json', canonical({
            'schema': 'zhihui.migration-initialized', 'transaction': transaction}))
        journal._atomic(journal.path, canonical(record))
        return journal, record

    def reject_preparation(self):
        with self.assertRaises(Rejected):
            self.new.previous_completion(self.permit)
        with self.assertRaises(Rejected):
            self.controller(self.new).prepare(self.permit, 'next', self.release.root)
        self.host.preflight.assert_not_called()
        with self.assertRaises(Rejected):
            self.new.create(self.permit, 'next', self.release, self.release)
        self.assertFalse(self.new.current_path.exists())
        self.assertFalse(self.new.root.exists())

    def reject_adoption(self, journal):
        with self.assertRaises(Rejected):
            self.controller(journal).adopt_complete(self.permit)
        self.assertFalse(journal.current_path.exists())

    def test_empty_state_allows_preparation(self):
        self.assertIsNone(self.new.previous_completion(self.permit))
        prepared = self.controller(self.new).prepare(self.permit, 'next', self.release.root)
        self.assertEqual(prepared['phase'], 'prepared')
        self.new.require_current(self.permit, prepared)

    def test_missing_pointer_after_adoption_cannot_rebind_an_old_release(self):
        old, record = self.legacy()
        self.controller(old).adopt_complete(self.permit)
        old.current_path.unlink()
        self.host.reset_mock()
        self.reject_adoption(old)
        self.reject_preparation()
        self.host.verify_complete.assert_not_called()
        self.assertEqual(old.load(self.permit), record)

    def test_losing_pointer_after_failed_successor_does_not_revive_previous_release(self):
        old, _ = self.publish()
        current, record = self.publish('failed-successor', 'prepared')
        current.save(self.permit, record, 'failed', failure='effect-or-persistence-unconfirmed',
                     compensation_confirmed=True)
        old.current_path.unlink()
        self.reject_adoption(old)
        self.host.verify_complete.assert_not_called()

    def test_adoption_crash_before_pointer_write_requires_inspection(self):
        old, record = self.legacy()
        write = old._atomic

        def fail_pointer(path, raw, **kwargs):
            if path == old.current_path:
                raise OSError('publish interrupted')
            return write(path, raw, **kwargs)

        with mock.patch.object(old, '_atomic', side_effect=fail_pointer), self.assertRaises(OSError):
            self.controller(old).adopt_complete(self.permit)
        self.reject_adoption(old)
        self.assertEqual(old.load(self.permit), record)
        self.host.verify_complete.assert_called_once()

    def test_legacy_prepared_blocks_preparation_and_adoption(self):
        old, record = self.legacy('prepared')
        self.reject_preparation()
        self.reject_adoption(old)
        self.assertEqual(old.load(self.permit), record)

    def test_legacy_failed_blocks_preparation_and_adoption(self):
        old, record = self.legacy('failed')
        self.reject_preparation()
        self.reject_adoption(old)
        self.assertEqual(old.load(self.permit), record)

    def test_legacy_completion_requires_explicit_adoption(self):
        old, record = self.legacy()
        self.reject_preparation()
        self.host.verify_complete.assert_not_called()
        self.assertEqual(old.load(self.permit), record)

    def test_version_one_journal_without_mode_still_counts_as_history(self):
        old, record = self.legacy()
        record['version'] = 1
        del record['mode']
        old._atomic(old.path, canonical(record))
        self.assertEqual(old.load(self.permit), record)
        self.reject_preparation()

    def test_first_install_cannot_be_implicitly_superseded_or_adopted(self):
        first, record = self.legacy(first=True)
        self.reject_preparation()
        self.reject_adoption(first)
        self.assertEqual(first.load(self.permit), record)

    def test_missing_active_journal_leaves_initialization_witness(self):
        old, _ = self.legacy()
        old.path.unlink()
        self.reject_preparation()
        self.assertTrue((old.root / 'initialized.json').is_file())

    def test_missing_witness_does_not_erase_history(self):
        old, _ = self.legacy()
        (old.root / 'initialized.json').unlink()
        self.reject_preparation()
        self.assertTrue(old.path.is_file())

    def test_adoption_verifies_and_binds_only_the_selected_named_completion(self):
        selected, record = self.legacy(transaction='selected')
        other, other_record = self.legacy(transaction='other')
        self.assertEqual(self.controller(selected).adopt_complete(self.permit), record)
        self.host.verify_complete.assert_called_once_with(record, self.release)
        selected.require_current(self.permit, record)
        with self.assertRaises(Rejected):
            other.require_current(self.permit, other_record)
        self.assertEqual(selected.load(self.permit), record)
        self.assertEqual(other.load(self.permit), other_record)
        prepared = self.controller(self.new).prepare(self.permit, 'next', self.release.root)
        self.new.require_current(self.permit, prepared)

    def test_adopting_mixed_history_leaves_all_prior_journals_intact(self):
        completed = [self.legacy(transaction='release-%02d' % index) for index in range(17)]
        for journal, record in completed[:3]:
            journal.save(self.permit, record, 'failed',
                         failure='effect-or-persistence-unconfirmed', compensation_confirmed=True)
        selected, record = completed[-1]
        def snapshot():
            return {path: path.read_bytes() for journal, _ in completed
                    for path in (journal.path, journal.root / 'initialized.json')}
        before = snapshot()
        self.assertEqual(self.controller(selected).adopt_complete(self.permit), record)
        selected.require_current(self.permit, record)
        self.assertEqual(snapshot(), before)
        self.assertEqual(len(before), 34)

    def test_unknown_name_cannot_fall_back_to_the_only_completion(self):
        old, record = self.legacy()
        self.reject_adoption(self.new)
        self.assertFalse(self.new.root.exists())
        self.host.verify_complete.assert_not_called()
        self.assertEqual(old.load(self.permit), record)

    def test_completion_with_failure_or_compensation_cannot_be_adopted(self):
        old, record = self.legacy()
        for failure, compensated in (('effect-or-persistence-unconfirmed', False), (None, True)):
            with self.subTest(failure=failure, compensated=compensated):
                record = old.save(self.permit, record, 'complete', failure=failure,
                                  compensation_confirmed=compensated)
                self.reject_adoption(old)
                self.assertEqual(old.load(self.permit), record)

    def reject_invalid_peer(self, phase, *, failure=None, compensation_confirmed=False):
        peer, prior = self.legacy(transaction='peer')
        selected, record = self.legacy()
        invalid = peer.save(self.permit, prior, phase, failure=failure,
                            compensation_confirmed=compensation_confirmed)
        self.reject_adoption(selected)
        self.host.verify_complete.assert_not_called()
        self.assertEqual(selected.load(self.permit), record)
        self.assertEqual(peer.load(self.permit), invalid)

    def test_failed_peer_without_confirmed_compensation_blocks_adoption(self):
        self.reject_invalid_peer('failed', failure='effect-or-persistence-unconfirmed')

    def test_failed_peer_without_failure_blocks_adoption(self):
        self.reject_invalid_peer('failed', compensation_confirmed=True)

    def test_complete_peer_with_failure_blocks_adoption(self):
        self.reject_invalid_peer('complete', failure='effect-or-persistence-unconfirmed')

    def test_complete_peer_with_compensation_blocks_adoption(self):
        self.reject_invalid_peer('complete', compensation_confirmed=True)

    def test_adoption_rejects_a_different_current_release(self):
        old, _ = self.legacy()
        self.host.current_release.return_value = self.paths.releases / 'other'
        self.reject_adoption(old)
        self.host.verify_complete.assert_not_called()

    def test_adoption_rejects_candidate_manifest_drift(self):
        old, _ = self.legacy()
        self.release.manifest_sha256 = 'b' * 64
        self.reject_adoption(old)
        self.host.verify_complete.assert_not_called()

    def test_failed_host_verification_never_publishes_a_pointer(self):
        old, record = self.legacy()
        self.host.verify_complete.side_effect = Rejected('host completion unconfirmed')
        self.reject_adoption(old)
        self.host.verify_complete.assert_called_once_with(record, self.release)
        self.assertEqual(old.load(self.permit), record)

    def test_candidate_must_remain_selected_during_host_verification(self):
        old, record = self.legacy()

        def switch_release(*args):
            self.assertFalse(old.current_path.exists())
            self.host.current_release.return_value = self.paths.releases / 'other'

        self.host.verify_complete.side_effect = switch_release
        self.reject_adoption(old)
        self.host.verify_complete.assert_called_once_with(record, self.release)

    def test_candidate_manifest_must_remain_bound_during_host_verification(self):
        old, record = self.legacy()

        def replace_manifest(*args):
            self.assertFalse(old.current_path.exists())
            changed = SimpleNamespace(**vars(self.release))
            changed.manifest_sha256 = 'b' * 64
            self.guard.inspect_release.return_value = changed

        self.host.verify_complete.side_effect = replace_manifest
        self.reject_adoption(old)
        self.host.verify_complete.assert_called_once_with(record, self.release)
        self.assertEqual(old.load(self.permit), record)

    def test_new_completed_peer_during_host_verification_blocks_adoption(self):
        peer, prior = self.legacy(transaction='peer')
        selected, record = self.legacy()
        staged = peer.root.rename(self.paths.floor.parent / 'staged-peer')

        def add_peer(*args):
            self.assertFalse(selected.current_path.exists())
            staged.rename(peer.root)

        self.host.verify_complete.side_effect = add_peer
        self.reject_adoption(selected)
        self.host.verify_complete.assert_called_once_with(record, self.release)
        self.assertEqual(selected.load(self.permit), record)
        self.assertEqual(peer.load(self.permit), prior)

    def test_pointer_created_at_last_instant_survives_adoption(self):
        old, _ = self.legacy()
        competing = b'{"transaction":"new-owner"}\n'
        publish = old._atomic

        def intervene(path, raw, **kwargs):
            if path == old.current_path:
                path.write_bytes(competing)
            return publish(path, raw, **kwargs)

        with mock.patch.object(old, '_atomic', side_effect=intervene), self.assertRaises(Rejected):
            self.controller(old).adopt_complete(self.permit)
        self.assertEqual(old.current_path.read_bytes(), competing)

    def test_adoption_cannot_replace_an_existing_pointer(self):
        old, _ = self.publish()
        current, record = self.publish('current')
        contents = current.current_path.read_bytes()
        for selected in (old, current):
            with self.subTest(selected=selected.transaction), self.assertRaises(Rejected):
                self.controller(selected).adopt_complete(self.permit)
            self.assertEqual(current.current_path.read_bytes(), contents)
            current.require_current(self.permit, record)

    def test_unfinished_peer_blocks_adoption_of_completed_journal(self):
        old, record = self.legacy()
        peer, pending = self.legacy('prepared', transaction='peer')
        self.reject_adoption(old)
        self.assertEqual(old.load(self.permit), record)
        self.assertEqual(peer.load(self.permit), pending)
