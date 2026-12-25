"""Check inference fences and the socket proof used by smooth maintenance."""
import ast
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'ops/container-maintenance/maintenance.py'
RELAY_MAP = '''map $host $zhihui_relay_upstream {
    default http://127.0.0.1:7867;
}
'''
RELAY_GROUP = '''# One loopback hop, reused connections per worker.
upstream zhihui_relay {
    server 127.0.0.1:7867 max_fails=0;
    keepalive 64;
    keepalive_timeout 60s;
    keepalive_requests 100000;
}
'''


@unittest.skipUnless(os.name == 'posix' and shutil.which('bash'), 'Linux shell is required')
class RelayMaintenanceTest(unittest.TestCase):
    def run_maintenance(self, *, initial=RELAY_MAP, **overrides):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'bin').mkdir()
            (root / 'backup.lock').touch()
            mapping = root / 'map.conf'
            mapping.write_text(initial)
            mapping.chmod(0o600)
            source = (ROOT / 'deploy/relay-restart-safe.sh').read_text()
            source = source.replace('/etc/nginx/conf.d/zhihui-relay-upstream.conf', str(mapping))
            source = source.replace('/run/zh-release.lock', str(root / 'release.lock'))
            source = source.replace('/root/backups/zhihui-v2/backup.lock', str(root / 'backup.lock'))
            source = source.replace('/opt/zhihui-release/.relay-maintenance-', str(root / 'scratch-'))
            # The procfs proof is exercised below. Here the real shell driver
            # must respect its result before it may stop a service.
            source = re.sub(r'(?ms)^workers\(\) \{.*?^}', '''workers() {
    printf 'workers-%s\\n' "$1" >> "$TEST_EVENTS"
    if [ "$1" = drain ] && [ "$TEST_DRIFT" = 1 ]; then echo '# concurrent edit' >> "$TEST_MAP"; fi
    [ "$1" != drain ] || [ "${TEST_DRAIN_FAIL:-0}" != 1 ]
}''', source, count=1)
            commands = {
                'id': 'printf 0', 'flock': 'exit 0',
                'nginx': '''printf 'nginx-%s\\n' "$*" >> "$TEST_EVENTS"
if [ "$1" = -T ]; then
    cat "$TEST_MAP"
    if [ -n "$TEST_GROUP" ]; then echo 'proxy_pass http://zhihui_relay;'; else echo 'proxy_pass $zhihui_relay_upstream;'; fi
    if [ "$TEST_HARDCODED" = 1 ]; then echo 'proxy_pass http://127.0.0.1:7867;'; fi
fi
if [ "$1" = -s ] && [ "$TEST_RELOAD_FAIL" = 1 ]; then exit 1; fi
if [ "$1" = -t ] && [ "${TEST_CONFIG_FAIL:-0}" = 1 ]; then exit 1; fi''',
                'curl': '''case "$*" in
    *7866*) printf '%s' "${TEST_DIRECT_CODE:-200}" ;;
    *) printf '%s' "${TEST_RELAY_CODE:-401}" ;;
esac''',
                'systemctl': '''printf 'restart\\n' >> "$TEST_EVENTS"
cp -p "$TEST_MAP" "$TEST_MAP.during"
[ "${TEST_RESTART_FAIL:-0}" != 1 ]''',
                'seq': 'printf 1', 'sleep': 'exit 0',
            }
            for name, body in commands.items():
                command = root / 'bin' / name
                command.write_text('#!/bin/bash\n' + body + '\n')
                command.chmod(0o700)
            script = root / 'maintenance.sh'
            script.write_text(source)
            result = subprocess.run(['bash', str(script)], text=True, capture_output=True, timeout=10,
                                    env={**os.environ, 'PATH': str(root / 'bin') + ':' + os.environ['PATH'],
                                         'TEST_EVENTS': str(root / 'events'), 'TEST_MAP': str(mapping),
                                         'TEST_DRIFT': '0', 'TEST_RELOAD_FAIL': '0', 'TEST_HARDCODED': '0',
                                         'TEST_GROUP': '1' if 'upstream zhihui_relay' in initial else '', **overrides})
            if initial in (RELAY_GROUP, RELAY_MAP):
                self.assertEqual(mapping.stat().st_mode & 0o777, 0o600)
                during = root / 'map.conf.during'
                if during.exists():
                    self.assertEqual(during.read_bytes(), initial.replace(':7867', ':7866').encode())
                    self.assertEqual(during.stat().st_mode & 0o777, 0o600)
            return result, (root / 'events').read_text().splitlines(), mapping.read_text()

    def test_upstream_group_preserves_keepalive_and_restores_original(self):
        result, events, mapping = self.run_maintenance(initial=RELAY_GROUP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(events.index('workers-drain'), events.index('restart'))
        self.assertEqual(mapping, RELAY_GROUP)

    def test_group_drain_failure_keeps_direct_and_does_not_restart(self):
        result, events, mapping = self.run_maintenance(initial=RELAY_GROUP, TEST_DRAIN_FAIL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('workers-drain', events)
        self.assertIn('旧 nginx 代仍有连接', result.stderr)
        self.assertNotIn('restart', events)
        self.assertEqual(mapping, RELAY_GROUP.replace(':7867', ':7866'))

    def test_relay_restarts_only_after_the_old_connections_drain(self):
        result, events, mapping = self.run_maintenance()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(events.index('workers-drain'), events.index('restart'))
        self.assertEqual(mapping, RELAY_MAP)

    def test_failed_preconditions_keep_the_existing_relay_and_map(self):
        for failure in ({'TEST_HARDCODED': '1'}, {'TEST_DIRECT_CODE': '503'}, {'TEST_CONFIG_FAIL': '1'}):
            with self.subTest(failure=failure):
                result, events, mapping = self.run_maintenance(**failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('restart', events)
                self.assertEqual(mapping, RELAY_MAP)

    def test_group_reload_failure_restores_original_before_restart(self):
        result, events, mapping = self.run_maintenance(initial=RELAY_GROUP, TEST_RELOAD_FAIL='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('nginx--s reload', events)
        self.assertNotIn('restart', events)
        self.assertEqual(mapping, RELAY_GROUP)

    def test_concurrent_edit_while_draining_prevents_restart(self):
        result, events, mapping = self.run_maintenance(initial=RELAY_GROUP, TEST_DRIFT='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('排空时中继配置发生变化', result.stderr)
        self.assertNotIn('restart', events)
        self.assertEqual(mapping, RELAY_GROUP.replace(':7867', ':7866') + '# concurrent edit\n')

    def test_ambiguous_config_is_not_rewritten(self):
        for initial in ('unknown config\n', RELAY_GROUP.replace('keepalive 64;', 'server 127.0.0.1:7865;'),
                        RELAY_GROUP.replace('keepalive 64;', 'include extra.conf;'), RELAY_MAP + RELAY_GROUP):
            with self.subTest(initial=initial):
                result, events, mapping = self.run_maintenance(initial=initial)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('restart', events)
                self.assertEqual(mapping, initial)

    def test_failed_drain_or_restart_keeps_the_verified_direct_gateway(self):
        for failure in ({'TEST_DRAIN_FAIL': '1'}, {'TEST_RESTART_FAIL': '1'}, {'TEST_RELAY_CODE': '503'}):
            with self.subTest(failure=failure):
                result, events, mapping = self.run_maintenance(**failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('127.0.0.1:7866', mapping)
                if 'TEST_DRAIN_FAIL' in failure:
                    self.assertNotIn('restart', events)
                else:
                    self.assertIn('restart', events)


class InferenceFenceTest(unittest.TestCase):
    def test_local_fence_keeps_only_the_declared_inference_paths_and_probes(self):
        assignments = {node.targets[0].id: ast.literal_eval(node.value)
                       for node in ast.parse(SOURCE.read_text(encoding='utf8')).body
                       if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                       and node.targets[0].id in {'LOCAL_RULE'}}
        pattern = assignments['LOCAL_RULE'].decode().partition('!~ ')[2].rpartition(') {')[0]
        from server.rollingrelay import INFERENCE_PATHS
        for path in INFERENCE_PATHS | {'/healthz', '/readyz', '/api/healthz', '/api/readyz/'}:
            self.assertIsNotNone(re.fullmatch(pattern, path), path)
        for path in ('/api/keys', '/api/users', '/api/settings/gateway-body-limit',
                     '/v1/unknown', '/v1/models/extra', '/responses/extra', '/workbuddy/admin'):
            self.assertIsNone(re.fullmatch(pattern, path), path)


@unittest.skipUnless(os.name == 'posix', 'the nginx socket proof uses Linux procfs')
class RetiringWorkerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.proc = Path(temporary.name)
        spec = importlib.util.spec_from_file_location('handoff_maintenance', SOURCE)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        patcher = mock.patch.object(self.module, 'PROC', self.proc)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.proc / '42/fd').mkdir(parents=True)
        (self.proc / 'net').mkdir()
        (self.proc / '42/cmdline').write_bytes(b'nginx: worker process is shutting down\0')
        (self.proc / 'net/unix').write_text('header\n')
        (self.proc / 'net/tcp6').write_text('header\n')
        self.row = {'pid': 42, 'starttime': 123}
        self.host = self.module.Host()
        self.host.identity = mock.Mock(return_value=self.row)
        self.sockets()

    def sockets(self, *, remote='0100007F:1F91', state='01', extra=False):
        self.rows = ['0: 0100007F:9000 %s %s 0 0 0 0 0 101' % (remote, state),
                     '1: 0100007F:01BB 01020304:9001 01 0 0 0 0 0 102']
        (self.proc / 'net/tcp').write_text('header\n' + '\n'.join(self.rows))
        for descriptor, inode in (('10', '101'), ('11', '102')):
            path = self.proc / '42/fd' / descriptor
            path.unlink(missing_ok=True)
            path.symlink_to('socket:[' + inode + ']')
        if extra:
            (self.proc / '42/fd/12').symlink_to('socket:[999]')

    def test_only_the_proven_unrelated_stream_may_outlive_the_barrier(self):
        self.assertTrue(self.host.unrelated_retired_worker(self.row))
        journal = {'nginx_master': {'pid': 1, 'starttime': 1}, 'old_workers': [self.row]}
        self.host.workers = lambda: (journal['nginx_master'], [{**self.row, 'shutting_down': True}])
        self.host.barrier(journal, timeout=0)

    def test_live_gateway_connection_and_unknown_socket_remain_in_the_barrier(self):
        for remote in ('0100007F:1EBB', '0100007F:1EBA', '0100007F:1EB9'):
            with self.subTest(remote=remote):
                self.sockets(remote=remote)
                self.assertFalse(self.host.unrelated_retired_worker(self.row))
        self.sockets(extra=True)
        self.assertFalse(self.host.unrelated_retired_worker(self.row))

    def test_listener_changed_identity_and_nonretiring_worker_are_refused(self):
        self.sockets(state='0A')
        self.assertFalse(self.host.unrelated_retired_worker(self.row))
        self.sockets()
        self.host.identity.return_value = {'pid': 42, 'starttime': 124}
        self.assertFalse(self.host.unrelated_retired_worker(self.row))
        self.host.identity.return_value = self.row
        (self.proc / '42/cmdline').write_bytes(b'nginx: worker process\0')
        self.assertFalse(self.host.unrelated_retired_worker(self.row))
