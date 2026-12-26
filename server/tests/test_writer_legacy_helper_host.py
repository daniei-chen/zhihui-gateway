"""Legacy rolling completion may restore only a retired helper's start gate."""
import sys
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops/writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter
from migration import Journal, canonical
from service_gate import ServiceGate
from state_guard import Paths, Rejected
from systemd_adapter import HELPER, JOB, MAIN, TIMER


class LegacyHelperHostTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected process')))
        self.enterContext(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        self.route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value={'target': 'old', 'epoch': 8}))
        self.enterContext(mock.patch.object(host_adapter, '_switch_route',
                                            side_effect=AssertionError('unexpected route change')))
        # Bound any readiness retry and keep its diagnostic log in memory.
        self.enterContext(mock.patch.object(host_adapter, 'open', mock.mock_open(), create=True))
        clock = self.enterContext(mock.patch.object(host_adapter, 'time'))
        clock.monotonic.side_effect = count(0, 100)

        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        paths = self.paths = Paths.synthetic_tree(root)
        paths.floor.parent.mkdir(parents=True, mode=0o700)
        (paths.root / 'etc/systemd/system').mkdir(parents=True)
        permit = object()
        authority = SimpleNamespace(validate=lambda token: self.assertIs(token, permit))
        self.candidate = SimpleNamespace(release_id='new', manifest_sha256='a' * 64,
                                         root=paths.releases / 'new', capabilities=object())
        self.candidate.root.mkdir(parents=True)
        journal = self.journal = Journal(paths, authority, 'legacy')
        journal.root.mkdir(parents=True, mode=0o700)
        # Pre-pointer transactions wrote only the local witness and journal.
        self.record = {'schema': 'zhihui.writer-migration', 'version': 2, 'transaction': 'legacy',
                       'mode': 'rolling', 'epoch': 24, 'phase': 'complete', 'failure': None,
                       'compensation_confirmed': False, 'candidate': 'new', 'candidate_sha256': 'a' * 64,
                       'predecessor': 'old', 'predecessor_sha256': 'b' * 64}
        journal._atomic(journal.root / 'initialized.json', canonical({
            'schema': 'zhihui.migration-initialized', 'transaction': 'legacy'}))
        journal._atomic(journal.path, canonical(self.record))
        self.intent = {'schema': 'zhihui.writer-host', 'version': 1, 'mode': 'rolling',
                       'original_process': {'pid': 30, 'starttime': 6}, 'predecessor': 'old',
                       'candidate': 'new', 'candidate_sha256': 'a' * 64,
                       'job_previous_pid': 10, 'timer_active': True}
        journal._atomic(journal.root / 'host.json', canonical(self.intent))

        systemd = mock.Mock(spec=['show', 'conditions', 'command'])
        self.gate = ServiceGate(paths, authority, systemd.command)
        self.gate.install(permit)
        systemd.command.reset_mock()
        self.addCleanup(systemd.command.assert_not_called)
        conditions = {unit: ['ConditionPathExists=!' + str(self.gate.marker(unit))]
                      for unit in (MAIN, HELPER, JOB)}
        systemd.conditions.side_effect = conditions.__getitem__
        self.states = {
            MAIN: {'ActiveState': 'active', 'SubState': 'running', 'MainPID': '41',
                   'ControlGroup': '/system.slice/' + MAIN},
            HELPER: {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0', 'ControlGroup': ''},
            JOB: {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0',
                  'ExecMainPID': '11', 'ExecMainCode': '1', 'ExecMainStatus': '0'},
            TIMER: {'ActiveState': 'active', 'SubState': 'waiting'},
        }
        for unit, state in self.states.items():
            state.update(Id=unit, LoadState='loaded', NeedDaemonReload='no')
        systemd.show.side_effect = self.states.__getitem__
        guard = mock.Mock(paths=paths)
        guard.observe.return_value.capabilities = self.candidate.capabilities
        guard.inspect_release.return_value = self.candidate
        host = self.host = host_adapter.Host(
            guard=guard, lock=mock.Mock(), journal=journal, authority=authority, permit=permit,
            gate=self.gate, ingress=mock.Mock(spec=['verify', 'load']), systemd=systemd,
            inventory=mock.Mock(spec=['listeners', 'cgroup_members']), identity=mock.Mock(),
            maintenance_host=mock.Mock(spec=['listeners', 'http']), startup=mock.Mock(spec=['verify']),
            frontend=mock.Mock(spec=['verify']), retirement=mock.Mock(spec=['verify']))
        host.current_release = mock.Mock(return_value=self.candidate.root)
        host.lock.acquire.return_value = nullcontext(object())
        host.identity.verify.return_value = {'pid': 41, 'starttime': 7}
        host.http.http.side_effect = lambda port, path: {
            (7866, '/api/readyz'): (200, b'{"ok":true}'), (7867, '/v1/models'): (401, b'')
        }[port, path]
        host.inventory.cgroup_members.return_value = []
        host.inventory.listeners.return_value = [7866]
        host.ingress.load.return_value = {'phase': 'resumed', 'master': {'pid': 31, 'starttime': 6}}
        for verifier in (host.startup, host.ingress, host.frontend, host.retirement):
            verifier.verify.return_value = None

    def snapshot(self):
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in self.paths.root.rglob('*') if p.is_file()}

    def restore(self):
        states = deepcopy(self.states)
        try:
            self.assertIsNone(self.host.restore_legacy_helper(self.record, self.candidate))
        finally:
            self.assertEqual(self.states, states)

    def reject(self):
        before = self.snapshot()
        with self.assertRaises(Rejected):
            self.restore()
        self.assertEqual(self.snapshot(), before)

    def assert_only_helper_restored(self):
        before = self.snapshot()
        for service in (self.host.http, self.host.ingress, self.host.frontend):
            service.reset_mock()
        self.restore()
        helper = self.gate.marker(HELPER)
        self.assertEqual(helper.read_bytes(), b'zhihui.writer-start-blocked\n')
        after = self.snapshot()
        del after[helper]
        self.assertEqual(after, before)
        self.host.inventory.cgroup_members.assert_any_call('/system.slice/' + HELPER)
        self.host.http.http.assert_any_call(7866, '/api/readyz')
        self.host.http.listeners.assert_any_call({'pid': 41, 'starttime': 7}, allow_helper=False,
                                                 expected_port=7866)
        self.host.ingress.verify.assert_any_call(self.host.permit, fenced=False)
        self.host.frontend.verify.assert_any_call(self.candidate)
        self.host.verify_complete(self.record, self.candidate)

    def test_restores_helper_without_replaying_completion(self):
        with self.assertRaises(Rejected):
            self.host.verify_complete(self.record, self.candidate)
        self.assertFalse(self.gate.marker(HELPER).exists())
        self.assert_only_helper_restored()

    def test_originally_disabled_timer_stays_inactive(self):
        self.journal._atomic(self.host.intent, canonical(dict(self.intent, timer_active=False)))
        self.reject()  # An active timer conflicts with this intent.
        self.states[TIMER].update(ActiveState='inactive', SubState='dead')
        self.states[HELPER]['ControlGroup'] = '/system.slice/' + HELPER
        self.assert_only_helper_restored()

    def test_current_pointer_or_initialization_witness_blocks_repair(self):
        for path, value in ((self.journal.current_path, self.journal._binding(self.record)),
                            (self.journal.binding_witness, {'schema': 'zhihui.current-migration-initialized'})):
            with self.subTest(path=path):
                self.journal._atomic(path, canonical(value))
                self.reject()
                path.unlink()

    def during_gate_check(self, change):
        conditions = self.host.systemd.conditions.side_effect

        def read_conditions(unit):
            if unit == HELPER and not self.gate.marker(HELPER).exists():
                change()
            return conditions(unit)

        self.host.systemd.conditions.side_effect = read_conditions

    def test_binding_published_during_gate_check_survives_without_a_helper_write(self):
        def bind():
            self.journal.initialize_binding(self.host.permit, self.record)

        self.during_gate_check(bind)
        before = self.snapshot()
        with self.assertRaises(Rejected):
            self.restore()
        self.journal.require_current(self.host.permit, self.record)
        after = self.snapshot()
        del after[self.journal.current_path], after[self.journal.binding_witness]
        self.assertEqual(after, before)

    def test_only_clean_rolling_completion_is_eligible(self):
        for changes in ({'phase': 'resuming'}, {'phase': 'failed'}, {'compensation_confirmed': True},
                        {'failure': 'effect-or-persistence-unconfirmed'}, {'mode': 'fenced'}):
            with self.subTest(changes=changes), mock.patch.dict(self.record, changes):
                self.journal._atomic(self.journal.path, canonical(self.record))
                self.journal._atomic(self.host.intent, canonical(dict(self.intent, mode=self.record['mode'])))
                self.reject()

    def test_stale_record_cannot_authorize_repair(self):
        self.journal._atomic(self.journal.path, canonical(dict(self.record, epoch=25)))
        self.reject()

    def test_rejects_changed_host_intent(self):
        self.journal._atomic(self.host.intent, canonical(dict(self.intent, predecessor='different')))
        self.reject()

    def test_rejects_candidate_or_current_release_drift(self):
        with mock.patch.object(self.candidate, 'manifest_sha256', 'c' * 64):
            self.reject()
        self.host.current_release.return_value = self.paths.releases / 'old'
        self.reject()

    def test_route_must_already_select_primary(self):
        self.route.return_value = {'target': 'new', 'epoch': 9}
        self.reject()

    def test_primary_must_be_ready_before_repair(self):
        self.host.http.http.side_effect = None
        self.host.http.http.return_value = (503, b'{"ok":false}')
        self.reject()

    def test_unverified_ingress_or_frontend_blocks_repair(self):
        for name in ('ingress', 'frontend'):
            service = getattr(self.host, name)
            with self.subTest(service=name), mock.patch.object(service, 'verify', side_effect=Rejected(name)):
                self.reject()

    def test_helper_must_be_loaded_and_fully_stopped(self):
        for changes in ({'Id': MAIN}, {'LoadState': 'not-found'}, {'NeedDaemonReload': 'yes'},
                        {'ControlGroup': '/system.slice/' + MAIN}, {'ActiveState': 'failed'},
                        {'ActiveState': 'active', 'SubState': 'running'}, {'ActiveState': 'deactivating'},
                        {'SubState': 'stop-sigterm'}, {'MainPID': '42'}):
            with self.subTest(changes=changes), mock.patch.dict(self.states[HELPER], changes):
                self.reject()

    def test_empty_unit_control_group_does_not_hide_remaining_helper_processes(self):
        self.host.inventory.cgroup_members.side_effect = lambda name: (
            [42] if name == '/system.slice/' + HELPER else [])
        self.reject()

    def test_7865_listener_blocks_repair_even_without_a_helper_pid(self):
        self.host.inventory.listeners.return_value = [7865, 7866]
        self.reject()

    def test_new_listener_during_gate_check_blocks_the_write(self):
        def listen():
            self.host.inventory.listeners.return_value = [7865, 7866]

        self.during_gate_check(listen)
        self.reject()

    def test_route_round_trip_during_gate_check_blocks_the_write(self):
        def switch_back():
            self.route.return_value = {'target': 'old', 'epoch': 10}

        self.during_gate_check(switch_back)
        self.reject()

    def test_reused_primary_pid_during_gate_check_blocks_the_write(self):
        def replace_primary():
            self.host.identity.verify.return_value = {'pid': 41, 'starttime': 9}

        self.during_gate_check(replace_primary)
        self.reject()

    def test_updated_ingress_intent_during_gate_check_blocks_the_write(self):
        def replace_ingress():
            self.host.ingress.load.return_value = {'phase': 'resumed', 'master': {'pid': 32, 'starttime': 7}}

        self.during_gate_check(replace_ingress)
        self.reject()

    def test_new_listener_after_write_rejects_completion_and_keeps_helper_blocked(self):
        marker = self.gate.marker(HELPER)
        self.host.inventory.listeners.side_effect = lambda: [7865, 7866] if marker.exists() else [7866]
        before = self.snapshot()
        with self.assertRaises(Rejected):
            self.restore()
        self.assertEqual(marker.read_bytes(), b'zhihui.writer-start-blocked\n')
        after = self.snapshot()
        del after[marker]
        self.assertEqual(after, before)

    def test_failed_job_or_inactive_timer_blocks_repair(self):
        for unit, state in ((JOB, 'failed'), (TIMER, 'inactive')):
            with self.subTest(unit=unit), mock.patch.dict(self.states[unit], ActiveState=state):
                self.reject()


if __name__ == '__main__':
    unittest.main()
