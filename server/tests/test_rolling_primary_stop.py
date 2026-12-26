"""Rolling stop must recheck the drained predecessor and the live helper."""
from contextlib import nullcontext
from itertools import chain, count, repeat
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter  # noqa: E402
import systemd_adapter  # noqa: E402
import writer_inventory  # noqa: E402


class StoppedPrimaryEvidenceTests(unittest.TestCase):
    socket = (b'Accept=no\nListen=127.0.0.1:7866 (Stream)\nId=workbuddy-web.socket\n'
              b'Triggers=workbuddy-web.service\nLoadState=loaded\nActiveState=active\n'
              b'SubState=listening\nNeedDaemonReload=no\n')
    listener = b'LISTEN 0 2048 127.0.0.1:7866 0.0.0.0:* users:(("systemd",pid=1,fd=216))\n'

    def verify_socket(self, metadata, listeners):
        def runner(command, **kwargs):
            if command[0] == '/usr/bin/systemctl':
                self.assertEqual(command[1:3], ['show', 'workbuddy-web.socket'])
                return SimpleNamespace(returncode=0, stdout=metadata)
            self.assertEqual(command, ['/usr/bin/ss', '-H', '-lntp', 'sport = :7866'])
            return SimpleNamespace(returncode=0, stdout=listeners)
        systemd_adapter.Systemd(runner).verify_primary_socket()

    def test_accept_only_an_idle_socket_bound_to_main(self):
        self.verify_socket(self.socket, self.listener)
        self.verify_socket(self.socket, self.listener.rstrip() + b'  \n')
        for metadata in (self.socket.replace(b'listening', b'running'),
                         self.socket.replace(b'Accept=no', b'Accept=yes'),
                         self.socket.replace(b'Triggers=workbuddy-web.service', b'Triggers=other.service'),
                         self.socket.replace(b'NeedDaemonReload=no', b'NeedDaemonReload=yes'),
                         self.socket + b'Accept=no\n', b''):
            with self.subTest(metadata=metadata), self.assertRaises(host_adapter.Rejected):
                self.verify_socket(metadata, self.listener)

    def test_unknown_or_shared_listeners_cannot_authorize_a_handoff(self):
        for rows in (b'', self.listener * 2, self.listener.replace(b'pid=1,', b'pid=11,'),
                     self.listener.replace(b'127.0.0.1', b'0.0.0.0'),
                     self.listener.replace(b'users:((', b'users:(("python",pid=41,fd=5),('),
                     self.listener.partition(b'users:')[0]):
            with self.subTest(rows=rows), self.assertRaises(host_adapter.Rejected):
                self.verify_socket(self.socket, rows)

    def test_unreadable_cgroup_does_not_mean_no_processes(self):
        inventory = writer_inventory.LinuxInventory()
        group = '/system.slice/' + host_adapter.MAIN
        with tempfile.TemporaryDirectory() as folder:
            inventory.cgroup = Path(folder)
            root = inventory.cgroup / group.lstrip('/')
            root.mkdir(parents=True)
            (root / 'cgroup.procs').write_text('')
            self.assertEqual(inventory.cgroup_members(group), [])
            with mock.patch.object(writer_inventory.os, 'scandir', side_effect=PermissionError), \
                    self.assertRaises(host_adapter.Rejected):
                inventory.cgroup_members(group)


class RollingPrimaryStopTests(unittest.TestCase):
    def setUp(self):
        self.candidate = SimpleNamespace(release_id='next', manifest_sha256='a' * 64,
                                         capabilities=object(), root=Path('releases/next'))
        self.record = {'mode': 'rolling', 'phase': 'rolling-stopping-primary',
                       'predecessor': 'old', 'candidate': 'next',
                       'candidate_sha256': self.candidate.manifest_sha256}
        self.primary = {'pid': 41, 'starttime': 7}
        self.helper = {'pid': 42, 'starttime': 8}
        host = self.host = host_adapter.Host.__new__(host_adapter.Host)
        intent = {**self.record, 'original_process': self.primary.copy()}
        host._load = mock.Mock(return_value=intent)
        host.current_release = mock.Mock(return_value=self.candidate.root)
        host.owned = mock.Mock()
        host.permit = object()
        host.gate, host.ingress = mock.Mock(), mock.Mock()
        host.startup, host.retirement = mock.Mock(), mock.Mock()
        host.lock, host.guard = mock.Mock(), mock.Mock()
        host.lock.acquire.return_value = nullcontext(object())
        host.guard.observe.return_value.capabilities = self.candidate.capabilities
        host.inventory, host.identity = mock.Mock(), mock.Mock()
        host.identity.verify.return_value = self.helper
        self.processes = {41: self.primary, 42: self.helper}
        host.inventory.cgroup_members.side_effect = lambda name: (
            [41] if 41 in self.processes and name == '/system.slice/' + host_adapter.MAIN else [])
        host.inventory.listeners.return_value = [7865]
        self.enterContext(mock.patch.object(
            host_adapter, 'process_identity',
            side_effect=lambda proc, pid: self.processes.get(pid)))
        self.route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value={'epoch': 9, 'target': 'new'}))
        # Keep readiness retries and their diagnostic log entirely in memory.
        self.enterContext(mock.patch.object(host_adapter, 'open', mock.mock_open(), create=True))
        clock = self.enterContext(mock.patch.object(host_adapter, 'time'))
        clock.monotonic.side_effect = count(0, 100)
        host.http = mock.Mock()
        host.http.drain.return_value = {'draining': True, 'total_in_flight': 0}
        self.ready = (200, b'{"ok":true}')
        host.http.http.side_effect = lambda port, path: {
            (7865, '/api/readyz'): self.ready, (7867, '/v1/models'): (401, b'')
        }[port, path]
        host.systemd = mock.Mock()
        self.stopped = {'MainPID': '0', 'ActiveState': 'inactive', 'SubState': 'dead'}
        self.units = {
            unit: {'MainPID': str(pid), 'ActiveState': 'active', 'SubState': 'running',
                   'ControlGroup': '/system.slice/' + unit, 'KillMode': 'control-group'}
            for unit, pid in ((host_adapter.MAIN, 41), (host_adapter.HELPER, 42))
        }
        host.systemd.show.side_effect = self.units.__getitem__
        host.systemd.command.side_effect = self._command
        self.stop_main = mock.call(['stop', host_adapter.MAIN])

    def _command(self, command):
        if command == ['stop', host_adapter.MAIN]:
            self.units[host_adapter.MAIN] = self.stopped
            self.processes.pop(41, None)

    def assert_stop_rejected(self):
        with self.assertRaises(host_adapter.Rejected):
            self.host.stop_primary_rolling(self.record, self.candidate)
        self.assertNotIn(self.stop_main, self.host.systemd.command.call_args_list)

    def test_reused_primary_pid_is_not_the_drained_process(self):
        self.primary['starttime'] += 1
        self.assert_stop_rejected()

    def test_new_systemd_main_pid_blocks_stop_even_if_old_process_is_alive(self):
        self.units[host_adapter.MAIN]['MainPID'] = '43'
        self.processes[43] = {'pid': 43, 'starttime': 9}
        self.assert_stop_rejected()

    def test_primary_replaced_while_reading_drain_snapshot(self):
        def snapshot(*, port=7866):
            self.assertEqual(port, 7866)
            self.processes[41] = {'pid': 41, 'starttime': 9}
            return {'draining': True, 'total_in_flight': 0}

        self.host.http.drain.side_effect = snapshot
        self.assert_stop_rejected()
        self.host.http.drain.assert_called()

    def test_lost_drain_blocks_stop_even_with_zero_requests(self):
        self.host.http.drain.return_value['draining'] = False
        self.assert_stop_rejected()

    def test_new_in_flight_request_blocks_stop(self):
        self.host.http.drain.return_value['total_in_flight'] = 1
        self.assert_stop_rejected()

    def test_running_but_unready_helper_blocks_stop(self):
        self.ready = (503, b'{"ok":false}')
        self.assert_stop_rejected()
        self.host.http.http.assert_any_call(7865, '/api/readyz')

    def test_route_still_on_primary_blocks_stop(self):
        self.route.return_value = {'epoch': 8, 'target': 'old'}
        self.assert_stop_rejected()

    def test_route_round_trip_during_checks_blocks_stop(self):
        changed = {'epoch': 11, 'target': 'new'}
        self.route.side_effect = chain([self.route.return_value], repeat(changed))
        self.assert_stop_rejected()

    def test_resume_after_primary_stopped_skips_drain_and_duplicate_stop(self):
        self._command(['stop', host_adapter.MAIN])
        self.host.stop_primary_rolling(self.record, self.candidate)
        self.host.http.drain.assert_not_called()
        self.assertNotIn(self.stop_main, self.host.systemd.command.call_args_list)

    def test_stopped_unit_cannot_hide_a_surviving_predecessor(self):
        self.units[host_adapter.MAIN] = self.stopped
        self.host.inventory.cgroup_members.side_effect = None
        self.host.inventory.cgroup_members.return_value = []
        self.assert_stop_rejected()
        self.host.retirement.retire.assert_not_called()

    def test_stopped_unit_with_another_cgroup_member_is_not_quiet(self):
        self._command(['stop', host_adapter.MAIN])
        self.host.inventory.cgroup_members.side_effect = None
        self.host.inventory.cgroup_members.return_value = [99]
        self.assert_stop_rejected()
        self.host.retirement.retire.assert_not_called()

    def test_only_the_verified_activation_socket_can_remain_on_primary_port(self):
        self._command(['stop', host_adapter.MAIN])
        self.host.inventory.listeners.return_value = [7865, 7866]
        self.host.systemd.verify_primary_socket.side_effect = host_adapter.Rejected('other listener')
        self.assert_stop_rejected()
        self.host.retirement.retire.assert_not_called()
        self.host.systemd.verify_primary_socket.side_effect = None
        self.host.systemd.verify_primary_socket.return_value = None
        self.host.stop_primary_rolling(self.record, self.candidate)
        self.host.retirement.retire.assert_called_once_with(self.host.permit)
        self.host.http.drain.assert_not_called()
        self.assertNotIn(self.stop_main, self.host.systemd.command.call_args_list)

    def test_stops_only_the_drained_primary_once(self):
        self.host.stop_primary_rolling(self.record, self.candidate)
        commands = self.host.systemd.command.call_args_list
        self.assertEqual(commands.count(self.stop_main), 1)
        self.assertNotIn(mock.call(['stop', host_adapter.HELPER]), commands)
        self.host.identity.verify.assert_any_call(42, self.candidate, helper=True)
        self.host.http.listeners.assert_any_call(
            self.primary, allow_helper=True, expected_port=7866)
        self.host.retirement.retire.assert_called_once_with(self.host.permit)
