"""Exercise the direct-config generator without invoking bash, nginx or systemd."""

import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / 'deploy/relay-restart-safe.sh'
MAIN = '/etc/nginx/nginx.conf'
SNIPPET = '/etc/nginx/snippets/zh-relay-inference.location.conf'
OTHER = '/etc/nginx/conf.d/other.conf'
MAP = (b'# example http://127.0.0.1:7867\r\n'
       b'map $host $zhihui_relay_upstream {\r\n'
       b'\tdefault http://127.0.0.1:7867;  # active\r\n}\r\n')
GROUP = (b'upstream zhihui_relay {\n'
         b'    server 127.0.0.1:7867 max_fails=0;\n'
         b'    keepalive 64;\n    keepalive_timeout 60s;\n'
         b'    keepalive_requests 100000;\n}\n')
MAP_PASS = b'proxy_pass $zhihui_relay_upstream;\n'
GROUP_PASS = b'proxy_pass http://zhihui_relay;\n'


def section(path, body):
    return f'# configuration file {path}:\n'.encode() + body + b'\n'


class RelayConfigProofTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = SCRIPT.read_text(encoding='utf-8')
        blocks = re.findall(r"<<'PY'\n(.*?)^PY$", script, re.MULTILINE | re.DOTALL)
        source, = [block for block in blocks if "(root / 'direct').write_bytes" in block]
        cls.generator = compile(source, str(SCRIPT), 'exec')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.mapping = self.root / 'zhihui-relay-upstream.conf'

    def check_config(self, config, dump, *, expected=None):
        original = self.root / 'original'
        direct = self.root / 'direct'
        for path in (self.mapping, original, direct):
            path.write_bytes(config)
        (self.root / 'nginx.dump').write_bytes(dump)

        def generate():
            # Only execute the checked-in Python block. The dump is read as bytes.
            exec(self.generator, {'__name__': '__main__'})  # noqa: S102

        with mock.patch.object(sys, 'argv', ['-', str(self.root), str(self.mapping)]):
            if expected is None:
                with self.assertRaises(SystemExit) as failure:
                    generate()
                self.assertNotIn(failure.exception.code, (0, None))
                expected = config
            else:
                generate()
        self.assertEqual(self.mapping.read_bytes(), config)
        self.assertEqual(original.read_bytes(), config)
        self.assertEqual(direct.read_bytes(), expected)

    def test_map_preserves_comments_tabs_and_crlf(self):
        dump = section(self.mapping, MAP) + section(SNIPPET, MAP_PASS)
        self.check_config(MAP, dump, expected=MAP.replace(b':7867;', b':7866;'))

    def test_named_upstream_preserves_keepalive(self):
        dump = (section(self.mapping, GROUP) + section(OTHER, b'# old port 127.0.0.1:7867\n')
                + section(SNIPPET, GROUP_PASS))
        self.check_config(GROUP, dump, expected=GROUP.replace(b':7867 ', b':7866 '))

    def test_allows_absent_commented_or_zero_worker_shutdown_timeout(self):
        relay = section(self.mapping, MAP) + section(SNIPPET, MAP_PASS)
        for main in (
            b'worker_processes auto;',
            b'# worker_shutdown_timeout 15s;\nworker_processes auto; # worker_shutdown_timeout 1s;',
            b'worker_shutdown_timeout 0;',
            b'worker_processes auto; worker_shutdown_timeout 0s; # worker_shutdown_timeout 1m;',
            b'worker_shutdown_timeout # disabled\r\n\t0ms\r\n;',
        ):
            with self.subTest(main=main):
                self.check_config(MAP, section(MAIN, main) + relay,
                                  expected=MAP.replace(b':7867;', b':7866;'))

    def test_rejects_nonzero_or_invalid_worker_shutdown_timeout(self):
        relay = section(self.mapping, MAP) + section(SNIPPET, MAP_PASS)
        for main in (
            b'worker_shutdown_timeout 30s;',
            b'worker_processes auto; worker_shutdown_timeout 1ms; events {}',
            b'events {} worker_shutdown_timeout 1;',
            b'worker_shutdown_timeout "10s";',
            b'worker_shutdown_timeout 0;worker_shutdown_timeout 1s;',
            b'worker_shutdown_timeout # drain\r\n\t1m 30s\r\n;',
            b'worker_shutdown_timeout off;',
            b'worker_shutdown_timeout 0s extra;',
            b'worker_shutdown_timeout;',
            b'worker_shutdown_timeout 0',
        ):
            with self.subTest(main=main):
                self.check_config(MAP, section(MAIN, main) + relay)

    def test_rejects_worker_shutdown_timeout_in_separate_include(self):
        dump = (section(MAIN, b'include /etc/nginx/worker.conf;')
                + section(self.mapping, GROUP) + section(SNIPPET, GROUP_PASS)
                + section('/etc/nginx/worker.conf', b'worker_shutdown_timeout 5s;'))
        self.check_config(GROUP, dump)

    def test_rejects_inactive_server(self):
        for flag in (b'down', b'backup'):
            with self.subTest(flag=flag):
                config = GROUP.replace(b'max_fails=0;', b'max_fails=0 ' + flag + b';')
                dump = section(self.mapping, config) + section(SNIPPET, GROUP_PASS)
                self.check_config(config, dump)

    def test_identical_content_in_another_include_cannot_prove_mapping(self):
        dump = (section(self.mapping, b'# inactive\n') + section(OTHER, MAP)
                + section(SNIPPET, MAP_PASS))
        self.check_config(MAP, dump)

    def test_rejects_lookalike_section_paths(self):
        paths = ((str(self.mapping) + '.old', SNIPPET), (self.mapping, SNIPPET + '.old'))
        for mapping, snippet in paths:
            with self.subTest(mapping=mapping, snippet=snippet):
                self.check_config(MAP, section(mapping, MAP) + section(snippet, MAP_PASS))

    def test_matching_proxy_pass_must_belong_to_inference_snippet(self):
        for config, proxy, wrong in ((MAP, MAP_PASS, GROUP_PASS), (GROUP, GROUP_PASS, MAP_PASS)):
            with self.subTest(proxy=proxy):
                dump = (section(self.mapping, config) + section(SNIPPET, b'# ' + proxy + wrong)
                        + section(OTHER, proxy))
                self.check_config(config, dump)

    def test_rejects_duplicate_sections_even_with_one_active_port(self):
        valid = section(self.mapping, MAP) + section(SNIPPET, MAP_PASS)
        for path in (self.mapping, SNIPPET):
            with self.subTest(path=path):
                duplicate = section(path, b'# duplicate\n')
                self.check_config(MAP, duplicate + valid)
                self.check_config(MAP, valid + duplicate)

    def test_rejects_extra_relay_port_in_unrelated_include(self):
        dump = (section(self.mapping, GROUP) + section(SNIPPET, GROUP_PASS)
                + section(OTHER, b'proxy_pass http://127.0.0.1:7867;\n'))
        self.check_config(GROUP, dump)


if __name__ == '__main__':
    unittest.main()
