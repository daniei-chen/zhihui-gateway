"""Verify fresh, credential-free HTTPS requests against nginx's local upstream log."""
import json
import os
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path

HOST = 'zhihui.kaogong.art'
LOG = Path('/var/log/nginx/zhihui-relay-proof.log')
ROOTS = ('/v1/models', '/v1/chat/completions', '/v2/chat/completions', '/v1/responses',
         '/responses', '/v1/messages', '/v1/messages/count_tokens')
ROUTES = tuple(('GET' if path == '/v1/models' else 'POST', prefix + path)
               for path in ROOTS for prefix in ('', '/wb'))
FIELDS = {'probe', 'pid', 'host', 'method', 'uri', 'status', 'upstream', 'upstream_status'}
MAX_BYTES = 65536


class ProofError(RuntimeError):
    """The available evidence cannot authorize the next maintenance step."""


def _require(condition, reason):
    if not condition:
        raise ProofError(reason)


def _identity(row):
    _require(isinstance(row, dict) and type(row.get('pid')) is int and row['pid'] > 1
             and type(row.get('starttime')) is int and row['starttime'] > 0, 'invalid nginx identity')
    return row['pid'], row['starttime']


def _sample(value):
    _require(isinstance(value, (tuple, list)) and len(value) == 2, 'invalid worker snapshot')
    master, rows = value
    parent = _identity(master)
    _require(isinstance(rows, list) and rows, 'no nginx workers')
    workers = {}
    for row in rows:
        pid, start = _identity(row)
        _require(pid != parent[0] and pid not in workers and start >= parent[1]
                 and type(row.get('shutting_down')) is bool, 'ambiguous nginx worker')
        workers[pid] = (start, row['shutting_down'])
    return parent, workers


def eligible_workers(capture, before, after):
    """Require a stable serving pool outside the pre-reload generation."""
    master, first = _sample(before)
    current, last = _sample(after)
    _require(current == master, 'nginx master changed')
    pool = {pid for pid, (_, retiring) in first.items() if not retiring}
    _require(pool and pool == {pid for pid, (_, retiring) in last.items() if not retiring}
             and all(first[pid] == last[pid] for pid in pool), 'nginx serving generation changed')
    if capture is not None:
        _require(isinstance(capture, dict), 'missing reload snapshot')
        previous, old = _sample((capture.get('nginx_master'), capture.get('old_workers')))
        _require(previous == master and not pool.intersection(old), 'reload not confirmed')
    return pool


def _unique(pairs):
    row = dict(pairs)
    _require(len(row) == len(pairs), 'duplicate receipt field')
    return row


def validate_receipts(data, expected, port, workers):
    """Match every nonce exactly once. Reject retries, local replies and partial rows."""
    _require(port in (7866, 7867) and workers and expected, 'missing proof criteria')
    _require(len(data) <= MAX_BYTES and data.endswith(b'\n'), 'missing or truncated nginx log')
    pids = {str(pid) for pid in workers}
    seen = set()
    for line in data[:-1].split(b'\n'):
        _require(0 < len(line) <= 2048, 'invalid receipt length')
        try:
            row = json.loads(line.decode('utf-8'), object_pairs_hook=_unique)
        except (ValueError, RecursionError) as exc:
            raise ProofError('malformed nginx receipt') from exc
        _require(type(row) is dict and row.keys() == FIELDS
                 and all(type(x) is str for x in row.values()), 'invalid receipt shape')
        token = row['probe']
        _require(re.fullmatch('[a-f0-9]{32}', token), 'invalid probe id')
        if token not in expected:
            continue
        method, uri, status = expected[token]
        _require(token not in seen and row['pid'] in pids and row['host'] == HOST
                 and row['method'] == method and row['uri'] == uri
                 and row['status'] == row['upstream_status'] == str(status)
                 and row['upstream'] == f'127.0.0.1:{port}', 'mismatched or duplicate nginx receipt')
        seen.add(token)
    _require(seen == expected.keys(), 'missing nginx receipt')


def probe(method, uri, token):
    _require((method, uri) in ROUTES and re.fullmatch('[a-f0-9]{32}', token), 'invalid probe')
    command = ['/usr/bin/curl', '-q', '--silent', '--noproxy', '*', '--http1.1',
               '--resolve', f'{HOST}:443:127.0.0.1', '--connect-timeout', '2', '--max-time', '5',
               '--header', 'Connection: close', '--header', f'X-Zhihui-Relay-Probe: {token}',
               '--request', method, '--output', '/dev/null', '--write-out', '%{http_code}']
    if method == 'POST':
        command += ['--header', 'Content-Length: 0']
    try:
        response = subprocess.run([*command, f'https://{HOST}{uri}'], check=False, timeout=7, capture_output=True,
                                  stdin=subprocess.DEVNULL, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProofError('local HTTPS transport failed') from exc
    allowed = (b'401', b'200') if method == 'GET' else (b'401',)
    _require(response.returncode == 0 and response.stdout in allowed, f'ingress probe failed for {uri}')
    return int(response.stdout)


def _check_log(path, stream):
    info = os.fstat(stream.fileno())
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and os.path.samestat(info, path.lstat()), 'unsafe or rotated proof log')
    if os.name == 'posix':
        _require(not info.st_mode & 0o027, 'unsafe proof log permissions')
        if path == LOG:
            import pwd
            _require(info.st_uid in (0, pwd.getpwnam('www-data').pw_uid), 'unexpected proof log owner')
    return info.st_size


def verify_ingress(host, capture, port, *, log_path=LOG):
    """Only read bytes appended to a single log inode during this probe batch."""
    _require(port in (7866, 7867), 'unknown destination')
    path = Path(log_path)
    before = host.workers()
    eligible_workers(capture, before, before)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        with os.fdopen(os.open(path, flags), 'rb', buffering=0) as stream:
            offset = _check_log(path, stream)
            # Include the nonce at the start of the last complete receipt.
            start = max(0, offset - 2049)
            stream.seek(start)
            boundary = stream.read(offset - start)
            _require(len(boundary) == offset - start and (not offset or boundary.endswith(b'\n')),
                     'partial nginx log before probing')
            def read_append(previous):
                end = _check_log(path, stream)
                _require(0 <= end - offset <= MAX_BYTES, 'proof log truncated or too large')
                stream.seek(start)
                _require(stream.read(len(boundary)) == boundary, 'proof log boundary changed')
                current = stream.read(end - offset)
                _require(len(current) == end - offset, 'short proof log read')
                _require(current.startswith(previous), 'proof log receipt prefix changed')
                return current

            expected = {}
            data = b''
            for method, uri in ROUTES:
                token = secrets.token_hex(16)
                _require(token not in expected, 'duplicate probe id')
                status = probe(method, uri, token)
                expected[token] = (method, uri.removeprefix('/wb'), status)
                # Pin even a partial line while the remaining requests are in flight.
                data = read_append(data)
            # nginx logs in its request finalizer. Poll the file, never replay a request.
            deadline = time.monotonic() + 1
            while not (data.endswith(b'\n') and all(token.encode() in data for token in expected)):
                _require(time.monotonic() < deadline, 'missing nginx receipts')
                time.sleep(.025)
                data = read_append(data)
            after = host.workers()
            workers = eligible_workers(capture, before, after)
            if capture is not None:
                # A worker can be spawned after capture, then start retiring
                # while probes are in progress. It must also be drained.
                for row in after[1]:
                    if row['shutting_down']:
                        _require(host.unrelated_retired_worker(row) is True,
                                 'retiring nginx worker may still hold gateway traffic')
            _require(read_append(data) == data and _check_log(path, stream) == offset + len(data),
                     'proof log changed during verification')
            validate_receipts(data, expected, port, workers)
    except OSError as exc:
        raise ProofError('cannot inspect nginx proof log') from exc
