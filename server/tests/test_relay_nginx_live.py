"""Offline Linux check via python -m unittest -v server.tests.test_relay_nginx_live.

Load the repository's inference and proof snippets in an isolated nginx prefix.
All listeners, logs and signals belong to the test's loopback servers and nginx.
"""
import json
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer

SNIPPETS = Path(__file__).resolve().parents[2] / 'deploy/nginx'
PROOF = SNIPPETS / 'zh-relay-proof.http.conf'
INFERENCE = SNIPPETS / 'zh-relay-inference.location.conf'
LOOPBACK = '127.0.0.1'
HOST = 'relay.test'
HEADER = 'X-Zhihui-Relay-Probe'
ROUTES = ('/v1/chat/completions', '/v2/chat/completions', '/v1/responses',
          '/v1/messages', '/v1/messages/count_tokens', '/v1/models', '/responses')


def _install_config(root, port, *, named):
    shutil.copyfile(PROOF, root / PROOF.name)
    # The site supplies its audit format and admission policy separately.
    (root / 'admission.conf').write_text('# Admission handled by the test backend.\n', encoding='ascii')
    location = INFERENCE.read_text(encoding='utf-8')
    replacements = {
        '/var/log/nginx/workbuddy-audit.log': 'audit.log',
        '/var/log/nginx/zhihui-relay-proof.log': 'proof.log',
        '/etc/nginx/snippets/zhihui-gateway-admission.location.conf': 'admission.conf',
    }
    target = 'http://zhihui_relay' if named else '$zhihui_relay_upstream'
    replacements['proxy_pass $zhihui_relay_upstream;'] = f'proxy_pass {target};'
    for original, local in replacements.items():
        if location.count(original) != 1:
            raise AssertionError(f'expected exactly one {original!r} in {INFERENCE.name}')
        location = location.replace(original, local)
    (root / INFERENCE.name).write_text(location, encoding='utf-8')
    (root / 'nginx.conf').write_text(f'''
daemon off;
master_process on;
worker_processes 1;
pid nginx.pid;
lock_file nginx.lock;
error_log stderr notice;
events {{ worker_connections 128; }}
http {{
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    log_format workbuddy_audit '$request_method $uri $status';
    include {PROOF.name};
    include zhihui-relay-upstream.conf;
    server {{
        listen {LOOPBACK}:{port};
        server_name {HOST};
        rewrite ^/wb(/.*)$ $1 last;
        location ~ ^({'|'.join(ROUTES)})$ {{
            include {INFERENCE.name};
        }}
        location / {{ return 404; }}
    }}
}}
''', encoding='ascii')


def _write_upstream(root, port, *, named):
    address = f'{LOOPBACK}:{port}'
    if named:
        upstream = f'upstream zhihui_relay {{ server {address} max_fails=0; keepalive 8; }}'
    else:
        upstream = f'map $host $zhihui_relay_upstream {{ default http://{address}; }}'
    (root / 'zhihui-relay-upstream.conf').write_text(upstream + '\n', encoding='ascii')


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        probe = self.headers.get(HEADER)
        self.server.calls.append((probe, self.command, self.path, self.client_address[1]))
        if self.headers.get('Accept') != 'text/event-stream':
            self.send_response(401)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return

        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        self._chunk(f'data: {self.server.server_port}/first\n\n'.encode())
        if not self.server.release.wait(30):
            self.close_connection = True
            return
        self._chunk(f'data: {self.server.server_port}/last\n\ndata: [DONE]\n\n'.encode())
        self.wfile.write(b'0\r\n\r\n')

    do_POST = do_GET

    def _chunk(self, data):
        self.wfile.write(b'%x\r\n' % len(data) + data + b'\r\n')
        self.wfile.flush()


@contextmanager
def _backend():
    # HTTPServer.server_bind does a reverse lookup, even for a numeric address.
    with ThreadingTCPServer((LOOPBACK, 0), _Handler) as server:
        server.daemon_threads = True
        server.server_port = server.server_address[1]
        server.calls = []
        server.release = threading.Event()
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


@contextmanager
def _request(port, method, path, probe, *, stream=False):
    headers = {'Host': HOST}
    if probe is not None:
        headers[HEADER] = probe
    if stream:
        headers['Accept'] = 'text/event-stream'
    conn = HTTPConnection(LOOPBACK, port, timeout=10)
    try:
        conn.request(method, path, headers=headers)
        with conn.getresponse() as response:
            yield response
    finally:
        conn.close()


class NginxTemplateTest(unittest.TestCase):
    def test_both_site_variants_use_repository_snippets(self):
        for named in (False, True):
            with self.subTest(named=named), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _install_config(root, 18080, named=named)
                main = (root / 'nginx.conf').read_text(encoding='ascii')
                self.assertIn('listen 127.0.0.1:18080;', main)
                for filename in (PROOF.name, INFERENCE.name, 'zhihui-relay-upstream.conf'):
                    self.assertEqual(main.count(f'include {filename};'), 1)
                self.assertNotIn('proxy_pass ', main)
                _write_upstream(root, 18081, named=named)
                mapping = root / 'zhihui-relay-upstream.conf'
                original = mapping.read_text(encoding='ascii')
                self.assertIn('upstream zhihui_relay' if named else 'map $host $zhihui_relay_upstream',
                              original)
                self.assertEqual(original.count('127.0.0.1:18081'), 1)
                _write_upstream(root, 18082, named=named)
                self.assertEqual(mapping.read_text(encoding='ascii'), original.replace(':18081', ':18082'))
                self.assertEqual((root / PROOF.name).read_bytes(), PROOF.read_bytes())
                location = (root / INFERENCE.name).read_text(encoding='utf-8')
                lines = [line.strip() for line in location.splitlines()]
                target = 'http://zhihui_relay' if named else '$zhihui_relay_upstream'
                self.assertEqual([line for line in lines if line.startswith('proxy_pass ')],
                                 [f'proxy_pass {target};'])
                self.assertIn('include admission.conf;', lines)
                self.assertTrue((root / 'admission.conf').is_file())
                self.assertIn('access_log audit.log workbuddy_audit;', lines)
                self.assertIn('access_log proof.log zhihui_relay_proof if=$zhihui_relay_proof_log;', lines)
                self.assertNotIn('/etc/nginx/', location)
                self.assertNotIn('/var/log/nginx/', location)


class SyntheticBackendTest(unittest.TestCase):
    def test_independently_controlled_streams(self):
        # Also exercise the wire fixture on hosts without a local nginx.
        with _backend() as a, _backend() as b:
            for server in (a, b):
                with _request(server.server_port, 'GET', '/v1/models', None) as reply:
                    self.assertEqual(reply.status, 401)
                    self.assertEqual(reply.read(), b'')
            with (_request(a.server_port, 'POST', '/responses', None, stream=True) as first,
                  _request(b.server_port, 'POST', '/responses', None, stream=True) as second):
                for server, stream in ((a, first), (b, second)):
                    self.assertEqual(stream.readline(), f'data: {server.server_port}/first\n'.encode())
                    self.assertEqual(stream.readline(), b'\n')
                for server, stream in ((b, second), (a, first)):
                    self.assertFalse(server.release.is_set())
                    server.release.set()
                    self.assertEqual(stream.read(),
                                     f'data: {server.server_port}/last\n\ndata: [DONE]\n\n'.encode())


@unittest.skipUnless(sys.platform == 'linux', 'real nginx reload requires Linux and procfs')
@unittest.skipUnless(shutil.which('nginx'), 'nginx executable missing from PATH')
class RelayNginxLiveTest(unittest.TestCase):
    def _start(self, *, named):
        self.named = named
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.relay = self.enterContext(_backend())
        self.direct = self.enterContext(_backend())
        self.expected_calls = {self.relay: [], self.direct: []}
        self.receipts = []
        self.log = self.root / 'proof.log'
        self.errors = self.root / 'stderr.log'
        self.audit = self.root / 'audit.log'
        self.cmd = [shutil.which('nginx'), '-p', str(self.root) + '/', '-c', 'nginx.conf',
                    '-e', 'stderr']
        with socket.socket() as listener:
            listener.bind((LOOPBACK, 0))
            self.port = listener.getsockname()[1]
            for port in (self.port, self.relay.server_port, self.direct.server_port):
                self.assertGreaterEqual(port, 1024)
        _install_config(self.root, self.port, named=named)
        self._configure(self.relay)
        with self.errors.open('wb') as errors:
            self.master = subprocess.Popen(self.cmd, cwd=self.root, env={}, stderr=errors,
                                           start_new_session=True)
        self.addCleanup(self._stop)

    def _configure(self, backend):
        _write_upstream(self.root, backend.server_port, named=self.named)
        check = subprocess.run([*self.cmd, '-t'], cwd=self.root, env={}, capture_output=True,
                               timeout=10, text=True, check=False)
        self.assertEqual(check.returncode, 0, check.stderr)

    def _stop(self):
        self.relay.release.set()
        self.direct.release.set()
        if self.master.poll() is None:
            self.master.send_signal(signal.SIGQUIT)
            try:
                self.master.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.master.terminate()
                self.master.wait(timeout=5)
                self.fail('nginx did not shut down gracefully')

    def _wait(self, predicate, description):
        deadline = time.monotonic() + 10
        while self.master.poll() is None and time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.02)
        self.fail(f'waiting for {description}\n{self.errors.read_text(errors="replace")}')

    def _worker(self, retiring=None):
        # Wait until the old worker stops accepting connections, using only
        # children of the test's foreground master as independent PID evidence.
        pid = self.master.pid
        children = Path(f'/proc/{pid}/task/{pid}/children')

        def ready():
            try:
                titles = {int(child): Path(f'/proc/{child}/cmdline').read_bytes()
                          for child in children.read_text().split()}
            except FileNotFoundError:
                return None
            active = [child for child, title in titles.items()
                      if b'worker process' in title and b'shutting down' not in title]
            if retiring is not None and b'shutting down' not in titles.get(retiring, b''):
                return None
            if len(active) == 1:
                return active[0]

        return self._wait(ready, f'one active worker, retiring={retiring}')

    def _expect(self, backend, worker, probe, method, path, status):
        self.receipts.append({
            'probe': probe, 'pid': str(worker), 'host': HOST, 'method': method,
            'uri': path, 'status': str(status), 'upstream_status': str(status),
            'upstream': f'{LOOPBACK}:{backend.server_port}',
        })

    def _check(self):
        self._wait(lambda: self.log.read_bytes().count(b'\n') >= len(self.receipts),
                   f'{len(self.receipts)} proof records')
        rows = [json.loads(line) for line in self.log.read_bytes().splitlines()]
        self.assertCountEqual(rows, self.receipts)
        # Invalid probes still reach the backend and the normal audit log.
        audit = [f"{row['method']} {row['uri']} {row['status']}" for row in self.receipts]
        self.assertCountEqual(self.audit.read_text(encoding='ascii').splitlines(),
                              self.invalid_audit + audit)
        for backend, expected in self.expected_calls.items():
            self.assertEqual([call[:3] for call in backend.calls], expected)

    def _probe(self, backend, worker):
        start = len(backend.calls)
        for prefix in ('', '/wb'):
            for path in ROUTES:
                probe = secrets.token_hex(16)
                method = 'GET' if path == '/v1/models' else 'POST'
                with _request(self.port, method, prefix + path, probe) as response:
                    self.assertEqual(response.status, 401)
                    self.assertEqual(response.read(), b'')
                self.expected_calls[backend].append((probe, method, path))
                self._expect(backend, worker, probe, method, path, 401)
        self._check()
        self.assertEqual(len(backend.calls) - start, 14)
        if self.named:
            # Each client was new, but the named pool reused one upstream connection.
            self.assertEqual(len({call[3] for call in backend.calls[start:]}), 1)

    def test_reload_to_direct_and_back_with_inflight_sse(self):
        self._start(named=True)
        self._exercise_reload()

    def test_template_map_reload_to_direct_and_back_with_inflight_sse(self):
        self._start(named=False)
        self._exercise_reload()

    def _exercise_reload(self):
        worker = self._worker()
        self.invalid_audit = []
        for invalid in (None, 'A' * 32, 'a' * 31):
            with _request(self.port, 'GET', '/v1/models', invalid) as response:
                self.assertEqual(response.status, 401)
                response.read()
            self.expected_calls[self.relay].append((invalid, 'GET', '/v1/models'))
            self.invalid_audit.append('GET /v1/models 401')
        self._probe(self.relay, worker)

        for old, new in ((self.relay, self.direct), (self.direct, self.relay)):
            probe = secrets.token_hex(16)
            with _request(self.port, 'POST', '/v1/responses', probe, stream=True) as stream:
                self.assertEqual(stream.status, 200)
                self.assertEqual(stream.getheader('Content-Type'), 'text/event-stream')
                self.assertEqual(stream.readline(), f'data: {old.server_port}/first\n'.encode())
                self.assertEqual(stream.readline(), b'\n')
                self.expected_calls[old].append((probe, 'POST', '/v1/responses'))

                self._configure(new)
                self.master.send_signal(signal.SIGHUP)
                previous, worker = worker, self._worker(retiring=worker)
                self.assertNotEqual(previous, worker)
                self._probe(new, worker)
                old.release.set()
                self.assertEqual(stream.read(),
                                 f'data: {old.server_port}/last\n\ndata: [DONE]\n\n'.encode())
                self._expect(old, previous, probe, 'POST', '/v1/responses', 200)
            self._wait(lambda pid=previous: not Path(f'/proc/{pid}').exists(), 'old worker exit')
            self._check()


if __name__ == '__main__':
    unittest.main()
