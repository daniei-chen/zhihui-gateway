"""Restart the rolling primary only while the candidate helper serves traffic."""
from itertools import chain, repeat
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter  # noqa: E402


class RollingPrimaryStartTests(unittest.TestCase):
    def setUp(self):
        self.candidate = SimpleNamespace(release_id='next', manifest_sha256='a' * 64,
                                         root=Path('/releases/next'))
        self.record = {'mode': 'rolling', 'phase': 'rolling-main-starting',
                       'predecessor': 'old', 'candidate': 'next',
                       'candidate_sha256': self.candidate.manifest_sha256}
        host = self.host = host_adapter.Host.__new__(host_adapter.Host)
        host._load = mock.Mock(return_value={**self.record,
                                            'original_process': {'pid': 41, 'starttime': 7}})
        host.owned = mock.Mock()
        host.permit = object()
        host.current_release = mock.Mock(return_value=self.candidate.root)
        host.retirement, host.ingress, host.startup = mock.Mock(), mock.Mock(), mock.Mock()
        host.gate, host.systemd = mock.Mock(), mock.Mock()
        host.inventory = mock.Mock()
        host.inventory.cgroup_members.return_value = []
        host.inventory.listeners.return_value = [7865]
        self.enterContext(mock.patch.object(host_adapter, 'process_identity', return_value=None))
        self.marker = host.gate.marker.return_value
        self.marker.exists.return_value = True
        self.marker.is_symlink.return_value = False
        self.main = {'MainPID': '0', 'ActiveState': 'inactive', 'SubState': 'dead',
                     'ControlGroup': '/system.slice/' + host_adapter.MAIN,
                     'KillMode': 'control-group'}
        host.systemd.show.side_effect = {host_adapter.MAIN: self.main}.__getitem__
        self.route = {'epoch': 9, 'target': 'new'}
        self.helper = {'pid': 42, 'starttime': 8}
        host._serving_helper = mock.Mock(return_value=(self.route, self.helper))
        self.read_route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value=self.route))
        self.start_main = mock.call(['start', host_adapter.MAIN])

    def assert_start_rejected(self):
        with self.assertRaises(host_adapter.Rejected):
            self.host.start(self.record, self.candidate)
        self.host.systemd.command.assert_not_called()

    def test_inactive_primary_starts_without_reset(self):
        self.host.start(self.record, self.candidate)
        self.assertEqual(self.host.systemd.command.call_args_list, [self.start_main])
        self.host._serving_helper.assert_any_call(self.record, self.candidate)
        self.host.gate.release.assert_called_once_with(
            self.host.permit, host_adapter.MAIN, self.host.startup)

    def test_failed_primary_with_zero_pid_is_reset_before_start(self):
        self.main.update(ActiveState='failed', SubState='failed')
        self.host.start(self.record, self.candidate)
        self.assertEqual(self.host.systemd.command.call_args_list,
                         [mock.call(['reset-failed', host_adapter.MAIN]), self.start_main])

    def test_running_primary_is_not_started_again(self):
        self.marker.exists.return_value = False
        self.main.update(ActiveState='active', SubState='running', MainPID='43')
        self.host.start(self.record, self.candidate)
        self.host.systemd.command.assert_not_called()
        self.host.gate.release.assert_not_called()

    def test_nonzero_pid_blocks_reset_and_start_even_for_stopped_states(self):
        for state, substate in (('failed', 'failed'), ('inactive', 'dead')):
            with self.subTest(state=state):
                self.main.update(ActiveState=state, SubState=substate, MainPID='41')
                self.assert_start_rejected()
                self.host.gate.release.assert_not_called()

    def test_transitioning_primary_with_zero_pid_is_not_started(self):
        self.main.update(ActiveState='activating', SubState='start-pre')
        self.assert_start_rejected()
        self.host.gate.release.assert_not_called()

    def test_retry_after_marker_removal_reestablishes_gate_before_release(self):
        def interrupt_after_unlink(permit, unit, startup):
            self.marker.exists.return_value = False
            raise InterruptedError('interrupted after marker unlink')

        self.host.gate.release.side_effect = interrupt_after_unlink
        with self.assertRaises(InterruptedError):
            self.host.start(self.record, self.candidate)
        self.host.systemd.command.assert_not_called()
        self.host._serving_helper.reset_mock()
        self.host.gate.block.side_effect = lambda permit: setattr(self.marker.exists, 'return_value', True)
        self.host.gate.release.side_effect = None
        self.host.start(self.record, self.candidate)
        self.host._serving_helper.assert_any_call(self.record, self.candidate)
        self.host.gate.block.assert_called_once_with(self.host.permit)
        self.assertEqual(self.host.gate.release.call_count, 2)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.host.systemd.command.call_args_list, [self.start_main])

    def test_primary_reappears_during_reset_or_release(self):
        for point in ('reset', 'release'):
            with self.subTest(point=point):
                self.main.update(ActiveState='failed', SubState='failed', MainPID='0')
                def activate(*args):
                    self.main.update(ActiveState='active', SubState='running', MainPID='77')
                self.host.systemd.command.reset_mock()
                self.host.gate.release.reset_mock()
                self.host.systemd.command.side_effect = activate if point == 'reset' else None
                self.host.gate.release.side_effect = activate if point == 'release' else None
                with self.assertRaises(host_adapter.Rejected):
                    self.host.start(self.record, self.candidate)
                self.assertEqual(self.host.systemd.command.call_args_list,
                                 [mock.call(['reset-failed', host_adapter.MAIN])])
                self.assertEqual(self.host.gate.release.call_count, int(point == 'release'))

    def test_candidate_manifest_differs_from_host_intent(self):
        self.candidate.manifest_sha256 = 'b' * 64
        self.assert_start_rejected()
        self.host.gate.release.assert_not_called()

    def test_current_release_no_longer_points_to_candidate(self):
        self.host.current_release.return_value = Path('/releases/old')
        self.assert_start_rejected()
        self.host.gate.release.assert_not_called()

    def test_helper_no_longer_serving_blocks_release(self):
        self.host._serving_helper.side_effect = host_adapter.Rejected('route no longer on helper')
        self.assert_start_rejected()
        self.host.gate.release.assert_not_called()

    def test_route_round_trip_after_helper_check_blocks_start(self):
        changed = {'epoch': 11, 'target': 'new'}
        self.host._serving_helper.side_effect = chain(
            [(self.route, self.helper)], repeat((changed, self.helper)))
        self.read_route.return_value = changed
        self.assert_start_rejected()
