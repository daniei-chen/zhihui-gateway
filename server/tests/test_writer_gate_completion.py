"""Persistent start gates during rolling and first-install completion."""
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter
from service_gate import ServiceGate
from state_guard import Paths, Rejected
from systemd_adapter import HELPER, JOB, MAIN, TIMER

BLOCKED = b'zhihui.writer-start-blocked\n'


class WriterGateCompletionTests(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value={'target': 'old', 'epoch': 8}))
        # A failed readiness check must never open the host retry log.
        self.enterContext(mock.patch.object(host_adapter, 'open', create=True,
                                            side_effect=AssertionError('unexpected retry')))

    def prepare(self, *, rolling=True, timer_active=True, during_job=None):
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        paths = Paths.synthetic_tree(root)
        paths.floor.parent.mkdir(parents=True)
        (paths.root / 'etc/systemd/system').mkdir(parents=True)
        permit = object()
        authority = SimpleNamespace(validate=lambda token: self.assertIs(token, permit))
        units = (MAIN, HELPER, JOB) if rolling else (MAIN, JOB)
        self.loaded = {}
        self.commands = []
        self.states = {TIMER: {'ActiveState': 'active' if timer_active else 'inactive'},
                       JOB: {'ActiveState': 'inactive', 'MainPID': '0', 'ExecMainPID': '10'}}
        if rolling:
            self.states[HELPER] = {'ActiveState': 'inactive', 'MainPID': '0'}

        def command(argv):
            self.commands.append(argv)
            if argv == ['daemon-reload']:
                # Subsequent edits on disk must not affect the loaded conditions.
                for unit in units:
                    lines = gate.dropin(unit).read_text(encoding='utf-8').splitlines()
                    self.loaded[unit] = lines[1:]
            elif argv == ['stop', TIMER]:
                self.states[TIMER]['ActiveState'] = 'inactive'
            elif argv == ['start', JOB]:
                self.assertFalse(gate.marker(JOB).exists())
                if during_job is not None:
                    during_job()
                self.states[JOB].update(ExecMainPID='11', ExecMainCode='1', ExecMainStatus='0')
            elif argv == ['start', TIMER]:
                self.states[TIMER]['ActiveState'] = 'active'
            else:
                self.fail(f'unexpected systemd mutation: {argv}')

        systemd = SimpleNamespace(command=command, show=self.states.__getitem__,
                                  conditions=self.loaded.__getitem__)
        self.gate = gate = ServiceGate(paths, authority, command, include_helper=rolling)
        startup = mock.Mock()
        startup.verify.side_effect = lambda unit: self.assertIn(unit, units)
        gate.install(permit)
        gate.block(permit)
        gate.verify_blocked(permit, systemd.conditions)
        gate.release(permit, MAIN, startup)
        self.commands.clear()
        startup.reset_mock()

        self.record = {'mode': 'rolling' if rolling else 'fenced', 'phase': 'resuming',
                       'candidate': 'new', 'candidate_sha256': 'a' * 64, 'predecessor': 'old'}
        self.candidate = SimpleNamespace(release_id='new', manifest_sha256='a' * 64)
        self.host = host_adapter.Host(
            guard=None, lock=None, journal=SimpleNamespace(root=paths.floor.parent),
            authority=authority, permit=permit, gate=gate, ingress=mock.Mock(), systemd=systemd,
            inventory=None, identity=None, maintenance_host=None, startup=startup,
            frontend=mock.Mock(), retirement=None)
        self.host._load = lambda: dict(self.record, job_previous_pid=10, timer_active=timer_active)
        self.host._ready = mock.Mock(return_value={'pid': 41, 'starttime': 7})

    def resume(self):
        self.host.resume(self.record, self.candidate)

    def verify(self):
        self.host.verify_complete(dict(self.record, phase='complete'), self.candidate)

    def test_rolling_releases_main_and_job_but_keeps_helper_blocked(self):
        for active in (True, False):
            with self.subTest(timer_active=active):
                self.prepare(timer_active=active)
                self.resume()
                self.assertFalse(self.gate.marker(MAIN).exists())
                self.assertFalse(self.gate.marker(JOB).exists())
                self.assertEqual(self.gate.marker(HELPER).read_bytes(), BLOCKED)
                self.host.ingress.apply.assert_called_once_with(self.host.permit, 'original')
                self.host.ready_identity = None  # Simulate a fresh completion check.
                self.verify()
                expected = [['start', JOB]] + ([['start', TIMER]] if active else [])
                self.assertEqual(self.commands, expected)
                self.states[TIMER]['ActiveState'] = 'inactive' if active else 'active'
                with self.assertRaisesRegex(Rejected, 'timer state'):
                    self.verify()

    def test_compensated_rolling_resume_revalidates_before_releasing_main(self):
        self.prepare()
        self.gate.block(self.host.permit)

        def check_ingress(permit, *, fenced):
            if fenced:
                self.assertTrue(self.gate.marker(MAIN).exists())

        self.host.ingress.verify.side_effect = check_ingress
        self.resume()
        self.host.ingress.verify.assert_any_call(self.host.permit, fenced=True)
        self.host.startup.verify.assert_any_call(MAIN)
        self.assertFalse(self.gate.marker(MAIN).exists())
        self.verify()

    def test_first_install_needs_no_helper_unit_or_route(self):
        self.prepare(rolling=False, timer_active=False)
        self.resume()
        self.verify()
        self.assertEqual(self.commands, [['start', JOB]])
        self.assertFalse((self.gate.state / (HELPER + '.start-blocked')).exists())
        self.assertFalse((self.gate.paths.root / 'etc/systemd/system' / (HELPER + '.d')).exists())
        self.route.assert_not_called()
        with self.assertRaises(Rejected):
            self.gate.verify_released(self.host.permit, self.host.systemd.conditions,
                                      rolling=True, job_released=True)

    def test_reblocked_main_requires_confirmed_rolling_fence(self):
        for rolling in (True, False):
            with self.subTest(rolling=rolling):
                self.prepare(rolling=rolling)
                self.gate.block(self.host.permit)
                self.commands.clear()
                if rolling:
                    self.host.ingress.verify.side_effect = Rejected('unconfirmed public fence')
                with self.assertRaises(Rejected):
                    self.resume()
                self.assertEqual(self.gate.marker(MAIN).read_bytes(), BLOCKED)
                self.host.frontend.activate.assert_not_called()
                self.assertEqual(self.commands, [])

    def drift(self, unit, kind):
        marker = self.gate.marker(unit)
        if kind == 'marker':
            if marker.exists():
                marker.unlink()
            else:
                marker.write_bytes(BLOCKED)
                marker.chmod(0o600)
        elif kind == 'corrupt':
            marker.write_bytes(b'changed\n')
        elif kind == 'dropin':
            self.gate.dropin(unit).write_bytes(b'[Unit]\nConditionPathExists=\n')
        elif kind == 'live':
            self.loaded[unit] = ['ConditionPathExists=' + str(marker)]
        else:
            self.fail(f'unknown drift: {kind}')

    def test_resume_rejects_gate_drift_before_publication_or_dispatch(self):
        for unit in (MAIN, HELPER, JOB):
            for kind in ('marker', 'corrupt', 'dropin', 'live'):
                if unit == MAIN and kind == 'marker':
                    continue  # Compensation restores a valid MAIN marker.
                with self.subTest(unit=unit, kind=kind):
                    self.prepare()
                    self.drift(unit, kind)
                    with self.assertRaises(Rejected):
                        self.resume()
                    self.host.frontend.activate.assert_not_called()
                    self.host.ingress.apply.assert_not_called()
                    self.assertEqual(self.commands, [])

    def test_resume_rechecks_gates_after_job_release_before_dispatch(self):
        def release_and_drift(unit, kind, permit, released, startup):
            self.assertEqual(released, JOB)
            ServiceGate.release(self.gate, permit, released, startup)
            self.drift(unit, kind)

        for unit in (MAIN, HELPER, JOB):
            for kind in ('marker', 'dropin', 'live'):
                with self.subTest(unit=unit, kind=kind):
                    self.prepare()
                    self.gate.release = partial(release_and_drift, unit, kind)
                    with self.assertRaises(Rejected):
                        self.resume()
                    self.host.ingress.apply.assert_not_called()
                    self.assertEqual(self.commands, [])

    def test_drift_during_job_blocks_ingress_and_timer_restoration(self):
        for unit in (MAIN, HELPER, JOB):
            for kind in ('marker', 'dropin', 'live'):
                with self.subTest(unit=unit, kind=kind):
                    self.prepare(during_job=partial(self.drift, unit, kind))
                    with self.assertRaises(Rejected):
                        self.resume()
                    self.host.ingress.apply.assert_not_called()
                    self.assertEqual(self.commands, [['start', JOB]])
                    self.assertEqual(self.states[TIMER]['ActiveState'], 'inactive')

    def test_completion_rejects_drift_without_repairing_or_replaying(self):
        for unit in (MAIN, HELPER, JOB):
            for kind in ('marker', 'corrupt', 'dropin', 'live'):
                with self.subTest(unit=unit, kind=kind):
                    self.prepare()
                    self.resume()
                    self.verify()
                    self.drift(unit, kind)
                    with self.assertRaises(Rejected):
                        self.verify()
                    self.assertEqual(self.commands, [['start', JOB], ['start', TIMER]])
                    self.host.ingress.apply.assert_called_once_with(self.host.permit, 'original')


if __name__ == '__main__':
    unittest.main()
