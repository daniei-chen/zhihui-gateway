"""Check inference fences and the socket proof used by smooth maintenance."""
import ast
import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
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
            source, replaced = re.subn(r'(?ms)^workers\(\) \{.*?^}', '''workers() {
    if [ -f "$TEST_MAP.during" ]; then
        echo "direct-$1" >> "$TEST_EVENTS"
        if [ "$1" = capture ]; then
            cmp -s "$TEST_MAP.during" "$TEST_MAP" || return 1
        elif [ "$TEST_RETURN_FAIL" = drift ]; then
            echo '# concurrent edit' >> "$TEST_MAP"
        fi
        [ "$TEST_RETURN_FAIL" != "$1" ]
        return
    fi
    printf 'workers-%s\\n' "$1" >> "$TEST_EVENTS"
    if [ "$1" = drain ] && [ "$TEST_DRIFT" = 1 ]; then echo '# concurrent edit' >> "$TEST_MAP"; fi
    [ "$1" != drain ] || [ "${TEST_DRAIN_FAIL:-0}" != 1 ]
}''', source)
            self.assertEqual(replaced, 1)
            # Refuse to run the shell unless the live ingress probe is stubbed.
            source, replaced = re.subn(r'(?ms)^ingress_proof\(\) \{.*?^}', '''ingress_proof() {
    [ "$#" -eq 2 ] || return 1
    echo "ingress $1 $2" >> "$TEST_EVENTS"
    [ "$1" != "$TEST_MISROUTE" ] || return 1
    touch "$TEST_MAP.proved-$1"
}''', source)
            self.assertEqual(replaced, 1)
            commands = {
                'id': 'printf 0', 'flock': 'exit 0',
                'nginx': '''printf 'nginx-%s\\n' "$*" >> "$TEST_EVENTS"
if [ "$1" = -T ]; then
    echo "# configuration file $TEST_MAP:"
    cat "$TEST_MAP"
    echo '# configuration file /etc/nginx/snippets/zh-relay-inference.location.conf:'
    if [ -n "$TEST_GROUP" ]; then echo 'proxy_pass http://zhihui_relay;'; else echo 'proxy_pass $zhihui_relay_upstream;'; fi
    if [ "$TEST_HARDCODED" = 1 ]; then echo 'proxy_pass http://127.0.0.1:7867;'; fi
fi
if [ "$1" = -s ] && [ "$TEST_RELOAD_FAIL" = 1 ]; then exit 1; fi
if [ -f "$TEST_MAP.during" ] && ! cmp -s "$TEST_MAP.during" "$TEST_MAP"; then
    if [ "$1" = -s ] && [ "$TEST_RETURN_FAIL" = reload ]; then exit 1; fi
    if [ "$1" = -t ] && [ "$TEST_RETURN_FAIL" = config ]; then exit 1; fi
fi
if [ "$1" = -t ] && [ "${TEST_CONFIG_FAIL:-0}" = 1 ]; then exit 1; fi''',
                'curl': '''check_after_proof() {
    [ -f "$TEST_MAP.proved-$1" ] || return 0
    case "$TEST_POST_PROOF_FAIL" in
        "$1-unready") printf 503; exit 0 ;;
        "$1-transport") printf 200; exit 28 ;;
    esac
}
case "$*" in
    *7866/readyz*)
        echo direct-probe >> "$TEST_EVENTS"
        check_after_proof direct
        printf '%s' "${TEST_DIRECT_CODE:-200}"
        if [ -f "$TEST_MAP.probed" ]; then phase=second; else phase=first; fi
        touch "$TEST_MAP.probed"
        if [ "$TEST_DIRECT_TIMEOUT" = "$phase" ]; then exit 28; fi ;;
    *7867/v1/models*)
        echo relay-probe >> "$TEST_EVENTS"
        check_after_proof relay-after
        if ! cmp -s "$TEST_MAP.during" "$TEST_MAP"; then
            if [ "$TEST_RETURN_FAIL" = unready ]; then printf 503; exit 0; fi
            if [ "$TEST_RETURN_FAIL" = transport ]; then printf 200; exit 28; fi
        fi
        printf '%s' "${TEST_RELAY_CODE:-401}" ;;
    *) exit 1 ;;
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
            result = subprocess.run(['bash', str(script)], check=False, text=True, capture_output=True, timeout=10,
                                    env={**os.environ, 'PATH': str(root / 'bin') + ':' + os.environ['PATH'],
                                         'TEST_EVENTS': str(root / 'events'), 'TEST_MAP': str(mapping),
                                         'TEST_DRIFT': '0', 'TEST_RELOAD_FAIL': '0', 'TEST_HARDCODED': '0',
                                         'TEST_RETURN_FAIL': '', 'TEST_DIRECT_TIMEOUT': '', 'TEST_MISROUTE': '',
                                         'TEST_POST_PROOF_FAIL': '',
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
        self.assertIn('完成：', result.stdout)
        self.assertEqual(events, ['nginx--T', 'direct-probe', 'ingress relay-before 7867',
                                  'workers-capture', 'nginx--t', 'nginx--s reload', 'workers-drain',
                                  'direct-probe', 'ingress direct 7866', 'direct-probe',
                                  'restart', 'relay-probe', 'relay-probe',
                                  'direct-capture', 'nginx--t', 'nginx--s reload', 'direct-drain',
                                  'relay-probe', 'ingress relay-after 7867', 'relay-probe'])
        self.assertEqual(mapping, RELAY_MAP)

    def test_direct_readiness_lost_after_ingress_proof_keeps_direct_without_restart(self):
        for initial in (RELAY_MAP, RELAY_GROUP):
            for failure in ('unready', 'transport'):
                with self.subTest(initial=initial, failure=failure):
                    result, events, mapping = self.run_maintenance(
                        initial=initial, TEST_POST_PROOF_FAIL=f'direct-{failure}')
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('完成：', result.stdout)
                    self.assertEqual(events[-4:], ['workers-drain', 'direct-probe',
                                                   'ingress direct 7866', 'direct-probe'])
                    self.assertNotIn('restart', events)
                    self.assertEqual(events.count('nginx--s reload'), 1)
                    self.assertEqual(mapping, initial.replace(':7867', ':7866'))

    def test_relay_readiness_lost_after_final_ingress_proof_stops_rollout(self):
        for initial in (RELAY_MAP, RELAY_GROUP):
            for failure in ('unready', 'transport'):
                with self.subTest(initial=initial, failure=failure):
                    result, events, mapping = self.run_maintenance(
                        initial=initial, TEST_POST_PROOF_FAIL=f'relay-after-{failure}')
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('完成：', result.stdout)
                    self.assertEqual(events[-4:], ['direct-drain', 'relay-probe',
                                                   'ingress relay-after 7867', 'relay-probe'])
                    self.assertEqual(events.count('restart'), 1)
                    self.assertEqual(events.count('nginx--s reload'), 2)
                    self.assertEqual(mapping, initial)

    def test_misrouted_ingress_before_restart_preserves_relay_process(self):
        for initial in (RELAY_MAP, RELAY_GROUP):
            for phase, port in (('relay-before', 7867), ('direct', 7866)):
                with self.subTest(initial=initial, phase=phase):
                    result, events, mapping = self.run_maintenance(initial=initial, TEST_MISROUTE=phase)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f'ingress {phase} {port}', events)
                    self.assertNotIn('restart', events)
                    if phase == 'relay-before':
                        self.assertNotIn('nginx--s reload', events)
                        self.assertEqual(mapping, initial)
                    else:
                        self.assertLess(events.index('workers-drain'), events.index('ingress direct 7866'))

    def test_misrouted_ingress_after_return_stops_without_second_restart(self):
        for initial in (RELAY_MAP, RELAY_GROUP):
            with self.subTest(initial=initial):
                result, events, mapping = self.run_maintenance(initial=initial, TEST_MISROUTE='relay-after')
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('完成：', result.stdout)
                self.assertEqual(events.count('restart'), 1)
                self.assertEqual(events.count('nginx--s reload'), 2)
                self.assertLess(events.index('direct-drain'), events.index('ingress relay-after 7867'))
                self.assertEqual(mapping, initial)

    def test_failed_return_to_relay_keeps_direct_and_stops_rollout(self):
        for failure in ('capture', 'config', 'reload'):
            with self.subTest(failure=failure):
                result, events, mapping = self.run_maintenance(TEST_RETURN_FAIL=failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events.count('restart'), 1)
                self.assertIn('direct-capture', events)
                self.assertNotIn('direct-drain', events)
                self.assertEqual(mapping, RELAY_MAP.replace(':7867', ':7866'))

    def test_return_barrier_or_recheck_failure_stops_rollout_without_another_switch(self):
        for failure, message in (('drain', '无法确认直连 nginx 代已排空'),
                                 ('drift', '直连排空时中继配置发生变化'),
                                 ('unready', '直连排空后中继未就绪'),
                                 ('transport', '直连排空后中继未就绪')):
            with self.subTest(failure=failure):
                result, events, mapping = self.run_maintenance(initial=RELAY_GROUP, TEST_RETURN_FAIL=failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn('完成：', result.stdout)
                self.assertEqual(events.count('restart'), 1)
                self.assertEqual(events.count('nginx--s reload'), 2)
                self.assertIn('direct-drain', events)
                self.assertEqual(mapping, RELAY_GROUP + ('# concurrent edit\n' if failure == 'drift' else ''))

    def test_direct_timeout_after_http_200_does_not_restart_relay(self):
        for initial in (RELAY_MAP, RELAY_GROUP):
            for phase in ('first', 'second'):
                with self.subTest(initial=initial, phase=phase):
                    result, events, mapping = self.run_maintenance(
                        initial=initial, TEST_DIRECT_TIMEOUT=phase)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('restart', events)
                    self.assertEqual(mapping, initial)
                    self.assertEqual(events.count('nginx--s reload'), 0 if phase == 'first' else 2)
                    self.assertEqual('workers-drain' in events, phase == 'second')

    def test_second_direct_timeout_cannot_restore_an_unready_relay(self):
        result, events, mapping = self.run_maintenance(
            TEST_DIRECT_TIMEOUT='second', TEST_RELAY_CODE='503')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('restart', events)
        self.assertEqual(events.count('nginx--s reload'), 1)
        self.assertEqual(mapping, RELAY_MAP.replace(':7867', ':7866'))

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
    ROOTS = ('/v1/chat/completions', '/v2/chat/completions', '/v1/responses', '/responses',
             '/v1/messages', '/v1/messages/count_tokens', '/v1/models')

    def test_nginx_and_relay_share_only_the_seven_exact_roots(self):
        from server.rollingrelay import INFERENCE_PATHS

        self.assertCountEqual(INFERENCE_PATHS, self.ROOTS)
        config = (ROOT / 'deploy/rolling-relay-nginx.conf').read_text(encoding='utf8')
        config = re.sub(r'#[^\n]*', '', config)
        blocks = re.findall(r'\blocation\s+([^{]+)\{([^{}]*)\}', config)
        self.assertEqual(config.count('{'), len(blocks), 'expected flat relay locations')
        self.assertCountEqual([name.split() for name, _ in blocks],
                              [['=', path] for path in self.ROOTS])
        for name, body in blocks:
            with self.subTest(location=name.strip()):
                self.assertEqual(re.findall(r'\bproxy_pass\s+([^;\s]+)\s*;', body),
                                 ['http://127.0.0.1:7867'])

    def test_public_and_loopback_fence_matrix(self):
        # Read the production rules without importing the Linux-only host tools.
        assignments = {node.targets[0].id: ast.literal_eval(node.value)
                       for node in ast.parse(SOURCE.read_text(encoding='utf8')).body
                       if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                       and node.targets[0].id in {'PUBLIC_RULE', 'LOCAL_RULE'}}
        rules = {}
        for key in ('PUBLIC_RULE', 'LOCAL_RULE'):
            match = re.fullmatch(r'if \(\$uri (!?~) (\S+)\) \{ return 503; \}',
                                 assignments[key].decode())
            self.assertIsNotNone(match, key)
            rules[key] = match[1], re.compile(match[2])

        def check(path, *, public, local):
            for key, allowed in (('PUBLIC_RULE', public), ('LOCAL_RULE', local)):
                with self.subTest(path=path, rule=key):
                    operator, pattern = rules[key]
                    # Nginx tests the URI with a regex search, including prefix rules.
                    matched = pattern.search(path) is not None
                    self.assertEqual(matched if operator == '!~' else not matched, allowed)

        for path in self.ROOTS:
            check(path, public=True, local=True)
            for suffix in ('/', '/extra'):
                check(path + suffix, public=True, local=False)
            if path.startswith('/v1/'):
                for prefix in ('/wb', '/workbuddy'):
                    check(prefix + path, public=False, local=False)
        for probe in ('/healthz', '/readyz', '/api/healthz', '/api/readyz'):
            for suffix in ('', '/'):
                check(probe + suffix, public=not probe.startswith('/api/'), local=True)
        for path in ('/api', '/api/login', '/api/keys', '/api/users', '/api/v1/models',
                     '/api/settings/gateway-body-limit', '/api/system/drain', '/api/readyz/detail',
                     '/api/portal/login', '/api/portal-admin/users', '/api/usage/token',
                     '/qoder/v1/models', '/trae/v1/models', '/zpush/poll', '/workbuddy/admin',
                     '/wb/admin', '/workbuddy/api/keys', '/wb/api/system/drain'):
            check(path, public=False, local=False)
        # The public site has direct locations outside the relay. Loopback is stricter.
        for path in ('/v1/key', '/v1/usage', '/v1/unknown', '/metrics'):
            check(path, public=True, local=False)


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
        self.rows = [f'0: 0100007F:9000 {remote} {state} 0 0 0 0 0 101',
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

    def test_return_barrier_waits_for_direct_stream_even_with_new_workers_serving(self):
        self.sockets(remote='0100007F:1EBA')  # 127.0.0.1:7866
        master = {'pid': 1, 'starttime': 1}
        journal = {'nginx_master': master, 'old_workers': [self.row]}
        direct = {**self.row, 'shutting_down': True}
        relay = {'pid': 43, 'starttime': 456, 'shutting_down': False}
        self.host.workers = mock.Mock(return_value=(master, [direct, relay]))
        with self.assertRaisesRegex(self.module.Failure, 'old_nginx_workers_alive_no_force_kill'):
            self.host.barrier(journal, timeout=0)

        def stream_finished(_delay):
            self.host.identity.return_value = None
            self.host.workers.return_value = (master, [relay])

        with mock.patch.object(self.module.time, 'sleep', side_effect=stream_finished) as wait:
            self.host.barrier(journal, timeout=10)
        wait.assert_called_once()

    def test_changed_nginx_master_invalidates_the_capture(self):
        journal = {'nginx_master': {'pid': 1, 'starttime': 1}, 'old_workers': [self.row]}
        self.host.workers = lambda: ({'pid': 1, 'starttime': 2}, [{**self.row, 'shutting_down': True}])
        with self.assertRaisesRegex(self.module.Failure, 'nginx_master_identity_changed'):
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
