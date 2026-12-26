"""Keep the reviewed writer host manifest in sync with the shipped Python files."""
import hashlib
import json
from pathlib import Path
import subprocess
import unittest


REPO = Path(__file__).resolve().parents[2]
HOST = REPO / 'ops' / 'writer-guard'


class WriterHostManifestTests(unittest.TestCase):
    def setUp(self):
        def unique(pairs):
            result = dict(pairs)
            self.assertEqual(len(result), len(pairs), 'duplicate key in host-files.json')
            return result

        manifest = json.loads((HOST / 'host-files.json').read_bytes(), object_pairs_hook=unique)
        self.assertEqual(set(manifest), {'schema', 'version', 'files'})
        self.assertEqual(manifest['schema'], 'zhihui.writer-host-files')
        self.assertIs(type(manifest['version']), int)
        self.assertEqual(manifest['version'], 1)
        self.files = manifest['files']
        self.assertIsInstance(self.files, dict)

    def test_host_files_match_manifest(self):
        sources = {path.relative_to(HOST).as_posix() for path in HOST.rglob('*.py')}
        self.assertEqual(set(self.files), sources)
        required = {'writer_entry.py', 'launch_guard.py', 'state_guard.py', 'startup.py'}
        self.assertLessEqual(required, sources)
        for name, item in sorted(self.files.items()):
            with self.subTest(name=name):
                self.assertRegex(name, r'^[a-z][a-z0-9_]*\.py\Z')
                self.assertIsInstance(item, dict)
                self.assertEqual(set(item), {'sha256', 'mode'})
                self.assertIs(type(item['mode']), int)
                self.assertIn(item['mode'], (0o644, 0o755))
                path = HOST / name
                self.assertFalse(path.is_symlink())
                self.assertTrue(path.is_file())
                source = path.read_bytes().replace(b'\r\n', b'\n')
                self.assertEqual(item['sha256'], hashlib.sha256(source).hexdigest())

    def test_host_modes_match_git_index(self):
        # Git preserves the executable bit on Windows. Source archives have no index.
        if not (REPO / '.git').exists():
            self.skipTest('source archive without Git metadata')
        output = subprocess.check_output(
            ['git', 'ls-files', '-s', '-z', '--', '*.py'], cwd=HOST, encoding='utf-8')
        modes = {}
        for record in output.split('\0')[:-1]:
            metadata, name = record.split('\t', 1)
            mode, _, stage = metadata.split()
            self.assertEqual(stage, '0', name)
            modes[name] = mode
        self.assertEqual(set(modes), set(self.files))
        for name, item in sorted(self.files.items()):
            with self.subTest(name=name):
                self.assertEqual(modes[name], f"100{item['mode']:03o}")
