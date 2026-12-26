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

    def test_reusing_first_id_is_rejected_before_preflight_and_does_not_shadow_it(self):
        first, complete = self.start(first=True, phase='complete')
        duplicate = Journal(self.paths, self.authority, 'previous')
        before = first.current_path.read_bytes()
        with self.assertRaises(Rejected):
            self.controller(duplicate).prepare(self.permit, 'previous', self.release.root)
        self.host.preflight.assert_not_called()
        with self.assertRaises(Rejected):
            duplicate.create(self.permit, 'previous', self.release, self.release)
        self.assertFalse(duplicate.root.exists())
        self.assertEqual(first.current_path.read_bytes(), before)
        self.assertEqual(self.controller(first).verify_complete(self.permit), complete)
        self.assertEqual(self.controller(self.new).prepare(self.permit, 'next', self.release.root)['phase'], 'prepared')

    def test_first_id_stays_reserved_after_an_intervening_release(self):
        self.start(first=True, phase='complete')
        now = self.new.create(self.permit, 'next', self.release, self.release)
        self.new.save(self.permit, now, 'complete')
        duplicate = Journal(self.paths, self.authority, 'previous')
        with self.assertRaises(Rejected):
            duplicate.create(self.permit, 'previous', self.release, self.release)
        self.assertFalse(duplicate.root.exists())

    def test_repeated_named_prepare_is_rejected_before_host_preflight(self):
        old, record = self.start(phase='complete')
        with self.assertRaises(Rejected):
            self.controller(old).prepare(self.permit, 'previous', self.release.root)
        self.host.preflight.assert_not_called()
        old.require_current(self.permit, record)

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


class MigrationEntryPrepareTests(unittest.TestCase):
    """Run the CLI dispatch with real journals and isolated host adapters."""

    def setUp(self):
        import migration_entry as cli
        from state_guard import Guard

        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(root)
        self.paths.floor.parent.mkdir(parents=True, mode=0o700)
        self.release = SimpleNamespace(release_id='one', manifest_sha256='a' * 64,
                                       capabilities=mock.Mock())
        self.enterContext(mock.patch.object(Paths, 'production', return_value=self.paths))
        self.enterContext(mock.patch.object(Guard, 'inspect_release', return_value=self.release))
        self.enterContext(mock.patch.object(Guard, 'load_floor'))

        # Keep installed-entry checks, imports and process settings local to main().
        class InstalledPath(type(OPS)):
            def lstat(self):
                return SimpleNamespace(st_uid=0, st_mode=0o755)

            def is_symlink(self):
                return False

        isolated = SimpleNamespace(flags=SimpleNamespace(isolated=True, no_site=True),
                                   dont_write_bytecode=True, pycache_prefix=cli.CACHE, modules={}, path=[])
        maintenance = self.paths.root / 'maintenance.py'
        maintenance.write_bytes(b'')
        self.enterContext(mock.patch.multiple(
            cli, INSTALL=InstalledPath(OPS), sys=isolated, os=mock.Mock(**{'geteuid.return_value': 0}),
            importlib=mock.Mock(), MAINTENANCE=maintenance, MAINTENANCE_SHA=cli.hashlib.sha256(b'').hexdigest(),
            runpy=mock.Mock(**{'run_path.return_value': {'Host': mock.Mock()}})))
        adapters = {name: mock.MagicMock() for name in (
            'coordination', 'service_gate', 'systemd_adapter', 'startup', 'ingress', 'writer_inventory',
            'runtime_identity', 'host_adapter', 'frontend_adapter', 'retire_legacy')}
        self.enterContext(mock.patch.dict(sys.modules, adapters))
        self.authority = adapters['coordination'].Coordination.return_value
        self.permit = object()
        self.authority.acquire.return_value.__enter__.return_value = self.permit
        self.authority.validate.side_effect = lambda p: self.assertIs(p, self.permit)
        self.effects = mock.Mock()
        adapters['startup'].Startup.return_value.verify_tools = self.effects.verify_tools
        adapters['service_gate'].ServiceGate.return_value.install = self.effects.install
        host = adapters['host_adapter'].Host.return_value
        host.preflight = self.effects.preflight
        host.preflight.return_value = None
        host.migration_mode.return_value = 'rolling'
        self.main = cli.main

    def reject_duplicate(self, previous):
        old = Journal(self.paths, self.authority, previous)
        record = old.create(self.permit, 'used', self.release, self.release)
        complete = old.save(self.permit, record, 'complete')
        before = old.current_path.read_bytes()
        for command in ('prepare', 'prepare-first'):
            with self.subTest(command=command):
                self.effects.reset_mock()
                with self.assertRaisesRegex(Rejected, 'already used'):
                    self.main([command, 'one', 'used'])
                self.assertEqual(self.effects.mock_calls, [mock.call.verify_tools()])
                self.assertEqual(old.current_path.read_bytes(), before)
                self.assertEqual(old.load(self.permit), complete)
                other = Journal(self.paths, self.authority, None if previous else 'used')
                self.assertFalse(other.root.exists())

    def test_both_commands_reject_first_id_before_gate_and_preflight(self):
        self.reject_duplicate(None)

    def test_both_commands_reject_named_id_before_gate_and_preflight(self):
        self.reject_duplicate('used')

    def assert_dispatch(self, command, named):
        with mock.patch('builtins.print'):
            self.main([command, 'one', 'fresh'])
        self.assertEqual(self.effects.mock_calls, [mock.call.verify_tools(), mock.call.install(self.permit),
                                                  mock.call.preflight(self.release, self.release, named)])
        journal = Journal(self.paths, self.authority, 'fresh' if named else None)
        prepared = journal.load(self.permit)
        self.assertEqual((prepared['transaction'], prepared['phase']), ('fresh', 'prepared'))
        journal.require_current(self.permit, prepared)

    def test_prepare_keeps_named_dispatch_order(self):
        self.assert_dispatch('prepare', True)

    def test_prepare_first_keeps_first_dispatch_order(self):
        self.assert_dispatch('prepare-first', False)
