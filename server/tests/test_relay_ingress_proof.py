"""用合成的 nginx JSON 行验证入口切换回执，不发请求或读取运行日志。"""
import json
import unittest

from deploy.relay_ingress_proof import ProofError, validate_receipts


def log_line(record):
    return json.dumps(record, separators=(',', ':')).encode('utf-8') + b'\n'


class RelayIngressProofTests(unittest.TestCase):
    def setUp(self):
        self.workers = {4141, 4242}
        self.expected = {'a' * 32: ('POST', '/v1/chat/completions', 401)}
        self.receipt = {
            'probe': 'a' * 32, 'pid': '4141', 'host': 'zhihui.kaogong.art',
            'method': 'POST', 'uri': '/v1/chat/completions', 'status': '401',
            'upstream': '127.0.0.1:7867', 'upstream_status': '401',
        }

    def assert_rejected(self, data, port=7867):
        with self.assertRaises(ProofError):
            validate_receipts(data, self.expected, port, self.workers)

    def test_identical_401s_only_prove_the_port_actually_hit(self):
        for actual, other in ((7866, 7867), (7867, 7866)):
            with self.subTest(actual=actual):
                data = log_line(dict(self.receipt, upstream=f'127.0.0.1:{actual}'))
                self.assertIsNone(validate_receipts(data, self.expected, actual, self.workers))
                self.assert_rejected(data, other)

    def test_match_each_probe_by_id_even_with_interleaved_unrelated_receipts(self):
        self.expected['b' * 32] = ('GET', '/v1/models', 200)
        first = log_line(self.receipt)
        models = dict(self.receipt, probe='b' * 32, pid='4242', method='GET',
                      uri='/v1/models', status='200', upstream_status='200')
        second = log_line(models)
        unrelated = log_line(dict(self.receipt, probe='c' * 32, upstream='127.0.0.1:7866'))
        data = second + unrelated + first
        self.assertIsNone(validate_receipts(data, self.expected, 7867, self.workers))
        self.assert_rejected(first + unrelated)
        self.assert_rejected(second + unrelated + first + second)
        swapped = log_line(dict(self.receipt, probe=models['probe']))
        swapped += log_line(dict(models, probe=self.receipt['probe']))
        self.assert_rejected(swapped)

    def test_rewritten_alias_requires_its_own_receipt_for_the_same_uri(self):
        # /wb/v1/chat/completions 和主路径记录相同的 $uri。
        alias_id = '0123456789abcdef' * 2
        self.expected[alias_id] = self.expected[self.receipt['probe']]
        original = log_line(self.receipt)
        alias = log_line(dict(self.receipt, probe=alias_id))
        self.assertIsNone(validate_receipts(original + alias, self.expected, 7867, self.workers))
        self.assert_rejected(original + original)
        self.assert_rejected(alias)

    def test_malformed_unrelated_receipt_cannot_be_ignored(self):
        valid = log_line(self.receipt)
        unrelated = dict(self.receipt, probe='c' * 32)
        for changes in ({'probe': 'c' * 31}, {'probe': 'C' * 32}, {'probe': 'g' * 32},
                        {'pid': 4141}, {'status': None}, {'upstream_status': False}):
            with self.subTest(changes=changes):
                self.assert_rejected(valid + log_line(dict(unrelated, **changes)))

    def test_no_receipt_unrelated_only_or_duplicate(self):
        valid = log_line(self.receipt)
        unrelated = log_line(dict(self.receipt, probe='c' * 32))
        wrong_port = log_line(dict(self.receipt, upstream='127.0.0.1:7866'))
        for data in (b'', unrelated, valid + valid, valid + wrong_port, wrong_port + valid):
            with self.subTest(data=data):
                self.assert_rejected(data)

    def test_wrong_worker_host_request_or_status(self):
        for changes in (
            {'pid': '9090'}, {'host': 'wrong.example.test'}, {'method': 'GET'},
            {'uri': '/v1/responses'}, {'status': '200'}, {'upstream_status': '200'},
            {'status': '200', 'upstream_status': '200'}, {'upstream': '127.0.0.2:7867'},
        ):
            with self.subTest(changes=changes):
                self.assert_rejected(log_line(dict(self.receipt, **changes)))

    def test_retries_and_multiple_upstreams_are_ambiguous(self):
        for changes in (
            {'upstream': '127.0.0.1:7866, 127.0.0.1:7867'},
            {'upstream': '127.0.0.1:7867 : 127.0.0.1:7866'},
            {'upstream_status': '502, 401'},
            {'upstream': '127.0.0.1:7867, 127.0.0.1:7867', 'upstream_status': '401, 401'},
        ):
            with self.subTest(changes=changes):
                self.assert_rejected(log_line(dict(self.receipt, **changes)))

    def test_all_nginx_fields_are_required_strings(self):
        for field, value in self.receipt.items():
            with self.subTest(missing=field):
                incomplete = self.receipt.copy()
                del incomplete[field]
                self.assert_rejected(log_line(incomplete))
            with self.subTest(non_string=field):
                invalid = int(value) if value.isdigit() else [value]
                self.assert_rejected(log_line({**self.receipt, field: invalid}))

    def test_truncated_or_malformed_data_cannot_be_skipped(self):
        valid = log_line(self.receipt)
        for data in (valid[:-1], valid[:-2] + b'\n', valid + b'{"probe":',
                     valid.replace(b'POST', b'PO\xffST'), valid + b'[]\n', valid + b'null\n'):
            with self.subTest(data=data):
                self.assert_rejected(data)

    def test_duplicate_json_key_cannot_hide_a_wrong_upstream(self):
        # 普通 json.loads 会用后一个正确值覆盖前一个错误值。
        data = b'{"upstream":"127.0.0.1:7866",' + log_line(self.receipt)[1:]
        self.assert_rejected(data)
