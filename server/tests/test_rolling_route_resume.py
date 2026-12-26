"""Revalidate the candidate before replaying a rolling main-route cutover."""
from contextlib import nullcontext
from itertools import count
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter  # noqa: E402


class RollingRouteResumeTests(unittest.TestCase):
    def setUp(self):
        self.candidate = SimpleNamespace(root=Path('releases/next'), release_id='next',
                                         manifest_sha256='a' * 64, capabilities=object())
        self.record = {'mode': 'rolling', 'phase': 'rolling-routing-main',
                       'predecessor': 'previous', 'candidate': 'next',
                       'candidate_sha256': self.candidate.manifest_sha256}
        host = self.host = host_adapter.Host.__new__(host_adapter.Host)
        host._load = mock.Mock(return_value=self.record.copy())
        host.current_release = mock.Mock(return_value=self.candidate.root)
        host.permit, host.ingress = object(), mock.Mock()
        host.startup, host.retirement = mock.Mock(), mock.Mock()
        host.lock, host.guard = mock.Mock(), mock.Mock()
        host.lock.acquire.return_value = nullcontext(object())
        host.guard.observe.return_value.capabilities = self.candidate.capabilities
        host.ready_identity = None  # A new controller has only the journal phase.
        host.systemd, host.identity, host.http = mock.Mock(), mock.Mock(), mock.Mock()
        host.systemd.show.return_value = {
            'MainPID': '42', 'ActiveState': 'active', 'SubState': 'running',
            'ControlGroup': '/system.slice/' + host_adapter.MAIN}
        host.identity.verify.return_value = {'pid': 42, 'starttime': 9}
        self.ready = (200, b'{"ok":true}')
        self.relay = (401, b'')
        self.events = []
        host.http.http.side_effect = self._http
        self.route = {'epoch': 9, 'target': 'new'}
        self.enterContext(mock.patch.object(host_adapter, '_read_route',
                                            side_effect=lambda: self.route.copy()))
        self.switch = self.enterContext(mock.patch.object(
            host_adapter, '_switch_route', side_effect=self._switch))
        # Exhaust a failed readiness retry window immediately, with no log writes.
        self.clock = self.enterContext(mock.patch.object(host_adapter, 'time'))
        self.clock.monotonic.side_effect = count(0, 100)
        self.enterContext(mock.patch.object(host_adapter, 'open', mock.mock_open(), create=True))

    def _http(self, port, path):
        self.events.append((port, path))
        return {(7866, '/api/readyz'): self.ready, (7867, '/v1/models'): self.relay}[port, path]

    def _switch(self, target):
        self.events.append(('switch', target))
        if self.route['target'] != target:
            self.route = {'epoch': self.route['epoch'] + 1, 'target': target}
        return self.route.copy()

    def assert_route_rejected(self):
        before = self.route.copy()
        with self.assertRaises(host_adapter.Rejected):
            self.host.route_main(self.record, self.candidate)
        self.switch.assert_not_called()
        self.assertEqual(self.route, before)

    def test_resume_revalidates_primary_before_switch_and_probes_relay_after(self):
        self.host.route_main(self.record, self.candidate)
        self.host.identity.verify.assert_any_call(42, self.candidate)
        self.host.http.listeners.assert_any_call(
            {'pid': 42, 'starttime': 9}, allow_helper=True, expected_port=7866)
        self.assertEqual(self.events, [(7866, '/api/readyz'), ('switch', 'old'),
                                       (7867, '/v1/models')])
        self.assertEqual(self.route, {'epoch': 10, 'target': 'old'})

    def test_unavailable_primary_keeps_traffic_on_helper(self):
        self.ready = (503, b'{"ok":false}')
        self.assert_route_rejected()
        self.host.http.http.assert_any_call(7866, '/api/readyz')

    def test_transient_failure_defers_cutover_until_readiness_recovers(self):
        self.clock.monotonic.side_effect = count(0, 1)
        self.ready = (503, b'{"ok":false}')

        def recover(_delay):
            self.switch.assert_not_called()
            self.ready = (200, b'{"ok":true}')

        self.clock.sleep.side_effect = recover
        self.host.route_main(self.record, self.candidate)
        self.assertEqual(self.events, [(7866, '/api/readyz'), (7866, '/api/readyz'),
                                       ('switch', 'old'), (7867, '/v1/models')])

    def test_reused_pid_is_not_the_previously_ready_generation(self):
        self.host.ready_identity = {'pid': 42, 'starttime': 8}
        self.assert_route_rejected()
        self.host.identity.verify.assert_any_call(42, self.candidate)

    def test_readiness_response_cannot_authorize_a_replacement_process(self):
        for pid in (42, 43):
            with self.subTest(pid=pid):
                self.host.ready_identity = None
                self.host.systemd.show.return_value['MainPID'] = '42'
                self.host.identity.verify.return_value = {'pid': 42, 'starttime': 9}

                def replace_after_probe(port, path):
                    response = self._http(port, path)
                    self.host.systemd.show.return_value['MainPID'] = str(pid)
                    self.host.identity.verify.return_value = {'pid': pid, 'starttime': 10}
                    return response

                self.host.http.http.side_effect = replace_after_probe
                self.assert_route_rejected()
                self.assertNotIn((7867, '/v1/models'), self.events)

    def test_wrong_release_pointer_blocks_switch(self):
        self.host.current_release.return_value = Path('releases/previous')
        self.assert_route_rejected()

    def test_pointer_change_during_readiness_blocks_switch(self):
        def repoint(port, path):
            self.host.current_release.return_value = Path('releases/previous')
            return self._http(port, path)

        self.host.http.http.side_effect = repoint
        self.assert_route_rejected()
        self.host.http.http.assert_any_call(7866, '/api/readyz')

    def test_already_routed_primary_still_needs_readiness(self):
        self.route = {'epoch': 10, 'target': 'old'}
        self.ready = (503, b'{"ok":false}')
        self.assert_route_rejected()
        self.host.http.http.assert_any_call(7866, '/api/readyz')

    def test_retry_after_failed_relay_probe_does_not_advance_epoch_again(self):
        self.relay = (503, b'')
        with self.assertRaises(host_adapter.Rejected):
            self.host.route_main(self.record, self.candidate)
        self.assertEqual(self.route, {'epoch': 10, 'target': 'old'})
        self.host.ready_identity = None
        self.events.clear()
        self.relay = (401, b'')
        self.host.route_main(self.record, self.candidate)
        self.assertEqual(self.events, [(7866, '/api/readyz'), (7867, '/v1/models')])
        self.switch.assert_called_once_with('old')
        self.assertEqual(self.route, {'epoch': 10, 'target': 'old'})
