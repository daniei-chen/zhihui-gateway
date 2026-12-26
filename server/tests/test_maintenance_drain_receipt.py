"""Exercise the maintenance client's drain receipts without a running manager."""
import json
from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[2] / 'ops' / 'container-maintenance' / 'maintenance.py'
IDLE = b'{"draining":true,"total_in_flight":0,"in_flight":{}}'
LIVE = b'{"draining":false,"total_in_flight":0,"in_flight":{}}'


class MaintenanceDrainReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The Linux script imports fcntl for file locking. Host.drain never locks files.
        with mock.patch.dict(sys.modules, fcntl=ModuleType('fcntl')):
            module = runpy.run_path(str(SCRIPT))
        cls.Host = module['Host']
        cls.Failure = module['Failure']

    def setUp(self):
        self.client = self.Host()
        self.client.http = mock.Mock()

    def test_get_and_post_preserve_valid_snapshots(self):
        busy = (b'{"draining":true,"total_in_flight":2,"in_flight":{"inference_stream":2},'
                b'"started_at":123.5,"shutdown_started":false,"extra":[{"value":null}]}')
        for action, raw in ((None, LIVE), (None, IDLE), ('begin', busy), ('resume', LIVE)):
            with self.subTest(action=action, raw=raw):
                self.client.http.return_value = (200, raw)
                self.assertEqual(self.client.drain(action, port=7865), json.loads(raw))
                self.client.http.assert_called_with(
                    7865, '/api/system/drain', 'POST' if action else 'GET',
                    {'action': action} if action else None, authenticated=True)

    def assert_invalid_json(self, raw):
        self.client.http.return_value = (200, raw)
        with self.assertRaisesRegex(self.Failure, '^invalid_manager_drain_json$'):
            self.client.drain()

    def test_rejects_duplicate_names_before_last_value_can_win(self):
        for raw in (b'{"draining":false,' + IDLE[1:],
                    b'{"total_in_flight":1,' + IDLE[1:],
                    b'{"in_flight":{"read":1},' + IDLE[1:],
                    IDLE[:-3] + br'{"read":1,"\u0072ead":0}}',
                    IDLE[:-1] + b',"extra":[{"n":1,"n":1}]}'):
            with self.subTest(raw=raw):
                self.assert_invalid_json(raw)

    def test_rejects_non_finite_numbers_even_in_extensions(self):
        for number in (b'NaN', b'Infinity', b'-Infinity', b'1e999', b'-1e999'):
            with self.subTest(number=number):
                self.assert_invalid_json(IDLE[:-1] + b',"extra":[' + number + b']}')

    def test_invalid_json_has_a_stable_error(self):
        for raw in (b'', IDLE[:-1], IDLE + b'{}', b'\xff', b'\xff\xfe{\x00',
                    b'[' * 30000 + b']' * 30000):
            with self.subTest(length=len(raw)):
                self.assert_invalid_json(raw)

    def test_rejects_mismatched_action_receipts(self):
        for action, raw in (('begin', LIVE), ('resume', IDLE)):
            with self.subTest(action=action):
                self.client.http.return_value = (200, raw)
                with self.assertRaisesRegex(self.Failure, '^manager_drain_action_mismatch$'):
                    self.client.drain(action)

    def test_invalid_actions_never_send_a_request(self):
        for action in ('', 'stop', False):
            with self.subTest(action=action):
                with self.assertRaisesRegex(self.Failure, '^invalid_manager_drain_action$'):
                    self.client.drain(action)
        self.client.http.assert_not_called()

    def test_http_error_takes_precedence_over_parsing(self):
        self.client.http.return_value = (409, b'not a receipt')
        with self.assertRaisesRegex(self.Failure, '^manager_drain_http_failed$'):
            self.client.drain('resume')

    def test_still_requires_consistent_integer_counters(self):
        for total, counts in ((0, {'read': 1}), (False, {}), (0, {'read': False}),
                              (0, {'read': -1, 'write': 1}), (0.0, {})):
            with self.subTest(total=total, counts=counts):
                self.client.http.return_value = (200, json.dumps({
                    'draining': True, 'total_in_flight': total, 'in_flight': counts,
                }).encode())
                with self.assertRaisesRegex(self.Failure, '^invalid_manager_inflight$'):
                    self.client.drain()


if __name__ == '__main__':
    unittest.main()
