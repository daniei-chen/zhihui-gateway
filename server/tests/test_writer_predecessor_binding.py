"""A successor must start from the exact release last published as complete."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from migration import Controller, Journal  # noqa: E402
from state_guard import Capabilities, Paths, Rejected, VerifiedRelease  # noqa: E402


class PredecessorBindingTests(unittest.TestCase):
    def prepare_history(self, store, *, selected='A', release_id=None, digest='a' * 64, inspected_dir=None):
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        paths = Paths.synthetic_tree(root)
        paths.floor.parent.mkdir(parents=True, mode=0o700)
        self.permit = object()
        authority = SimpleNamespace(validate=lambda token: self.assertIs(token, self.permit))
        issuer = object()

        def release(name, sha256, directory=None):
            return VerifiedRelease(paths.releases / (directory or name), sha256, name, Capabilities(), issuer)

        published = release('A', 'a' * 64)
        prior = release('prior', '0' * 64)
        self.previous = Journal(paths, authority, None if store == 'first' else 'previous')
        record = self.previous.create(self.permit, 'previous', published, prior,
                                      mode='fenced' if store == 'first' else 'rolling')
        self.complete = self.previous.save(self.permit, record, 'complete')

        selected_root = paths.releases / selected
        self.current = release(release_id or selected, digest, inspected_dir or selected)
        self.candidate = release('B', 'b' * 64)
        releases = {item.root: item for item in (published, prior, self.candidate)}
        # Inspect the bytes now at the current path, even if that path is still A.
        releases[selected_root] = self.current
        floor = SimpleNamespace(capabilities=Capabilities())
        guard = SimpleNamespace(paths=paths, lock=object(), inspect_release=releases.__getitem__,
                                load_floor=mock.Mock(return_value=floor))
        self.host = mock.Mock()
        self.host.current_release.return_value = selected_root
        self.host.preflight.return_value = None
        self.host.migration_mode.return_value = 'rolling'
        self.successor = Journal(paths, authority, 'next')
        self.controller = Controller(guard, guard.lock, self.successor, self.host)

    def assert_rejected_before_preflight(self, **drift):
        for store in ('first', 'named'):
            with self.subTest(previous=store):
                self.prepare_history(store, **drift)
                before = self.previous.current_path.read_bytes()
                with self.assertRaises(Rejected):
                    self.controller.prepare(self.permit, 'next', self.candidate.root)
                self.host.preflight.assert_not_called()
                self.assertFalse(self.successor.root.exists())
                self.assertEqual(self.previous.current_path.read_bytes(), before)
                self.assertEqual(self.previous.load(self.permit), self.complete)
                self.previous.require_current(self.permit, self.complete)

    def test_rejects_different_selected_path_even_with_same_id_and_digest(self):
        self.assert_rejected_before_preflight(selected='other', release_id='A')

    def test_rejects_inspected_root_different_from_selected_path(self):
        self.assert_rejected_before_preflight(inspected_dir='other')

    def test_rejects_different_release_id_at_same_path_with_same_digest(self):
        self.assert_rejected_before_preflight(release_id='other')

    def test_rejects_same_release_name_with_different_digest(self):
        self.assert_rejected_before_preflight(digest='c' * 64)

    def test_rejects_rollback_to_previous_predecessor(self):
        self.assert_rejected_before_preflight(selected='prior', digest='0' * 64)

    def test_completed_a_allows_preparing_b_from_a(self):
        for store in ('first', 'named'):
            with self.subTest(previous=store):
                self.prepare_history(store)
                prepared = self.controller.prepare(self.permit, 'next', self.candidate.root)
                self.host.preflight.assert_called_once_with(self.candidate, self.current, True)
                self.assertEqual(prepared['phase'], 'prepared')
                self.assertEqual((prepared['predecessor'], prepared['predecessor_sha256']), ('A', 'a' * 64))
                self.assertEqual((prepared['candidate'], prepared['candidate_sha256']), ('B', 'b' * 64))
                self.assertEqual(self.successor.load(self.permit), prepared)
                self.successor.require_current(self.permit, prepared)
                self.assertEqual(self.previous.load(self.permit), self.complete)


if __name__ == '__main__':
    unittest.main()
