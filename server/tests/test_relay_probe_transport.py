"""用模拟的 curl 进程验证回环 HTTPS 探针，测试不访问网络。"""
import subprocess
import unittest
from unittest import mock

from deploy.relay_ingress_proof import ProofError, probe

TOKEN = '0123456789abcdef' * 2
HOST = 'zhihui.kaogong.art'


def curl_result(stdout, returncode=0):
    return subprocess.CompletedProcess(['/usr/bin/curl'], returncode, stdout, b'')


class RelayProbeTransportTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch('subprocess.run', autospec=True)
        self.run_curl = patcher.start()
        self.addCleanup(patcher.stop)

    def assert_request(self, method, uri, token):
        self.run_curl.assert_called_once()
        args, kwargs = self.run_curl.call_args
        argv = list(args[0])
        self.assertFalse(kwargs.get('shell'))
        self.assertIn(kwargs.get('input'), (None, b''))
        # -q 必须是第一个选项，才能禁用用户的 curl 配置。
        self.assertEqual(argv[:2], ['/usr/bin/curl', '-q'])
        self.assertEqual([arg for arg in argv if '://' in arg], [f'https://{HOST}{uri}'])

        def values(*names):
            return [argv[i + 1] for i, arg in enumerate(argv) if arg in names]

        self.assertEqual(values('--noproxy'), ['*'])
        self.assertEqual(values('--resolve'), [f'{HOST}:443:127.0.0.1'])
        self.assertEqual(values('-o', '--output'), ['/dev/null'])
        self.assertEqual(values('-w', '--write-out'), ['%{http_code}'])
        headers = [value.lower() for value in values('-H', '--header')]
        self.assertIn(f'x-zhihui-relay-probe: {token}', headers)
        if method == 'POST':
            self.assertEqual(values('--request', '-X'), ['POST'])
            self.assertIn('content-length: 0', headers)
        else:
            self.assertIn(values('--request', '-X'), ([], ['GET']))
        for header in headers:
            self.assertIn(header.split(':', 1)[0], {'x-zhihui-relay-probe', 'connection',
                                                    'content-length', 'content-type'})
        for arg in argv[2:]:
            self.assertNotRegex(arg, r'^-[^-]*[kLunbKdFT]')
            self.assertNotRegex(arg, r'^--(insecure|location|follow|retry|next|config|user|netrc|'
                                r'cookie|oauth2-bearer|cert|data|json|form|upload-file)(?:$|[-=])')

    def test_models_accepts_public_and_auth_required_responses(self):
        for status in (200, 401):
            with self.subTest(status=status):
                self.run_curl.reset_mock()
                self.run_curl.return_value = curl_result(str(status).encode('ascii'))
                result = probe('GET', '/v1/models', TOKEN)
                self.assertIs(type(result), int)
                self.assertEqual(result, status)
                self.assert_request('GET', '/v1/models', TOKEN)

    def test_each_post_uses_a_separate_empty_unauthenticated_request(self):
        self.run_curl.return_value = curl_result(b'401')
        for uri, token in (('/wb/v1/responses', TOKEN), ('/v1/chat/completions', 'a' * 32)):
            with self.subTest(uri=uri):
                self.run_curl.reset_mock()
                result = probe('POST', uri, token)
                self.assertIs(type(result), int)
                self.assertEqual(result, 401)
                self.assert_request('POST', uri, token)

    def test_unexpected_or_malformed_status_is_not_retried(self):
        for method, uri in (('GET', '/v1/models'), ('POST', '/wb/v1/responses')):
            invalid = (b'000', b'204', b'302', b'403', b'502', b'', b'401401', b'401\n401', b'\xff')
            if method == 'POST':
                invalid += (b'200',)
            for stdout in invalid:
                with self.subTest(method=method, stdout=stdout):
                    self.run_curl.reset_mock()
                    self.run_curl.return_value = curl_result(stdout)
                    with self.assertRaises(ProofError):
                        probe(method, uri, TOKEN)
                    self.run_curl.assert_called_once()

    def test_transport_error_overrides_an_accepted_status_without_retry(self):
        for failure in (curl_result(b'401', 28), curl_result(b'000', 60),
                        subprocess.TimeoutExpired('/usr/bin/curl', 5), FileNotFoundError()):
            with self.subTest(failure=failure):
                self.run_curl.reset_mock()
                self.run_curl.side_effect = [failure]
                with self.assertRaises(ProofError):
                    probe('POST', '/wb/v1/responses', TOKEN)
                self.run_curl.assert_called_once()
