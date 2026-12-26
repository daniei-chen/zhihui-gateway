"""Exercise explicit legacy helper restoration through the isolated migration CLI."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import migration_entry as cli
from state_guard import Paths, Rejected

RESTORE = 'adopt-complete-restore-helper'
TXN = 'release-1.2_3+4'


class LegacyHelperCliTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected process')))
        self.enterContext(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        self.paths = Paths.synthetic_tree(root)
        self.enterContext(mock.patch.object(Paths, 'production', return_value=self.paths))

        # Keep installed-entry checks and process settings local to main().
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
            'coordination', 'migration', 'first_install', 'service_gate', 'systemd_adapter', 'startup',
            'ingress', 'writer_inventory', 'runtime_identity', 'host_adapter', 'frontend_adapter', 'retire_legacy')}
        self.enterContext(mock.patch.dict(sys.modules, adapters))
        self.authority = adapters['coordination'].Coordination.return_value
        self.locks = self.authority.acquire.return_value
        self.permit = object()
        self.locks.__enter__.return_value = self.permit
        self.migration = adapters['migration']
        self.gate = adapters['service_gate'].ServiceGate
        # Only the controller may decide when the gate can be repaired.
        self.addCleanup(self.gate.return_value.restore_legacy_helper.assert_not_called)
        self.journal = self.migration.Journal.return_value
        self.controller = self.migration.Controller.return_value
        self.result = {'transaction': TXN, 'phase': 'complete', 'epoch': 2, 'candidate': 'one',
                       'candidate_sha256': 'a' * 64, 'failure': None, 'compensation_confirmed': False}
        self.controller.adopt_complete.side_effect = self.adopt_locked

    def adopt_locked(self, permit, **kwargs):
        self.locks.__enter__.assert_called_once_with()
        self.locks.__exit__.assert_not_called()
        self.assertIs(permit, self.permit)
        return self.result

    def assert_adoption(self, command, **kwargs):
        with mock.patch('builtins.print') as output:
            cli.main([command, TXN])
        self.authority.acquire.assert_called_once_with()
        self.migration.Journal.assert_called_once_with(self.paths, self.authority, TXN)
        self.migration.Controller.assert_called_once_with(mock.ANY, mock.ANY, self.journal, mock.ANY,
                                                          first_install=None)
        self.assertEqual(self.controller.method_calls, [mock.call.adopt_complete(self.permit, **kwargs)])
        self.journal.load.assert_not_called()
        self.locks.__exit__.assert_called_once_with(None, None, None)
        output.assert_called_once()
        self.assertEqual(json.loads(output.call_args.args[0]), self.result)

    def test_explicit_restore_forwards_opt_in_under_both_locks(self):
        self.assert_adoption(RESTORE, restore_helper=True)

    def test_plain_adoption_keeps_original_call(self):
        self.assert_adoption('adopt-complete')

    def test_restore_rejection_never_retries_plain_adoption(self):
        self.controller.adopt_complete.side_effect = Rejected('helper restoration refused')
        with self.assertRaisesRegex(Rejected, 'restoration refused'):
            cli.main([RESTORE, TXN])
        self.controller.adopt_complete.assert_called_once_with(self.permit, restore_helper=True)
        self.journal.load.assert_not_called()
        self.locks.__exit__.assert_called_once()

    def test_restore_rejects_invalid_arguments_before_host_setup(self):
        invalid = [[RESTORE], [RESTORE, TXN, 'extra'], ['adopt-complete', TXN, '--restore-helper'],
                   ['supports', RESTORE], ['restore-helper', TXN]]
        invalid.extend([RESTORE, txn] for txn in ('', '../escape', 'a/b', 'a b', '-flag', 'a' * 129))
        for argv in invalid:
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                cli.main(argv)
        cli.os.geteuid.assert_not_called()
        self.authority.acquire.assert_not_called()

    def test_ordinary_commands_never_adopt(self):
        with mock.patch('builtins.print') as output:
            cli.main(['supports', 'verify-complete'])
        output.assert_called_once_with('verify-complete')
        self.authority.acquire.assert_not_called()
        self.controller.adopt_complete.assert_not_called()
        for argv, method in ((['status'], self.journal.load), (['status', TXN], self.journal.load),
                             (['verify-complete', TXN], self.controller.verify_complete),
                             (['run', TXN], self.controller.run), (['run-first'], self.controller.run),
                             (['prepare', 'one', TXN], self.controller.prepare),
                             (['prepare-first', 'one', TXN], self.controller.prepare)):
            with self.subTest(argv=argv), mock.patch('builtins.print'):
                method.reset_mock()
                method.return_value = self.result
                cli.main(argv)
                method.assert_called_once()
                self.controller.adopt_complete.assert_not_called()

    def test_lock_failure_prevents_journal_and_gate_changes(self):
        self.locks.__enter__.side_effect = Rejected('publication or backup operation is already active')
        with self.assertRaisesRegex(Rejected, 'already active'):
            cli.main([RESTORE, TXN])
        self.authority.acquire.assert_called_once_with()
        self.migration.Journal.assert_not_called()
        self.migration.Controller.assert_not_called()
        self.gate.assert_not_called()
        self.assertEqual(list(self.paths.root.rglob('*')), [cli.MAINTENANCE])
