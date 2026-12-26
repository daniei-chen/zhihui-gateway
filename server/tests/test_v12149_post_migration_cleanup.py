"""The cleanup wrapper delegates once to the installed, read-only verifier."""
from __future__ import annotations

import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'deploy/post-migration-cleanup.sh'
ENTRY = ROOT / 'ops/writer-guard/migration_entry.py'
COMMAND = ('/usr/bin/python3 -I -S -B -X pycache_prefix=/opt/zhihui-release/python-cache '
           '/opt/zhihui-release/writer-guard/migration_entry.py')
SOURCE = SCRIPT.read_text(encoding='utf-8').replace('\\\n    ', '')
INVALID = ((), ('',), ('a', 'b'), ('../current',), ('/tmp/current',), ('..',),
           ('-option',), ('name\nother',), ('a' * 129,))
SUCCESS = '收尾完成且全部恢复项已复核'


class VerificationEntryTests(unittest.TestCase):
    def test_entry_requires_exactly_one_transaction(self):
        arguments = runpy.run_path(str(ENTRY))['arguments']
        argv = ['verify-complete', 'r129.0+build-1_test']
        self.assertEqual(arguments(argv), argv)
        for args in INVALID:
            with self.subTest(args=args), self.assertRaises(ValueError):
                arguments(['verify-complete', *args])

    def test_fixed_entry_dispatches_to_controller_verification(self):
        self.assertIn(COMMAND + ' verify-complete "$1"', SOURCE)
        self.assertRegex(ENTRY.read_text(encoding='utf-8'),
                         r"elif argv\[0\] == 'verify-complete':\s+result = controller\.verify_complete\(permit\)")


@unittest.skipUnless(shutil.which('bash'), 'requires Bash')
class CleanupWrapperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='cleanup-wrapper-')))
        self.assertEqual(SOURCE.count(COMMAND), 1)
        script = SOURCE.replace(COMMAND, 'test_entry')
        self.assertNotIn('/opt/', script)
        self.assertNotRegex(script, r'\b(systemctl|rm|rollback|unlink)\b')
        # Only shell builtins and this adapter are available in the temporary copy.
        adapter = r'''PATH=./empty-bin
function test_entry() {
    printf '%s\n' "$@" >> entry.log
    return "$VERIFY_STATUS"
}
'''
        (self.root / 'cleanup.sh').write_text(adapter + script, encoding='utf-8', newline='\n')
        self.calls = self.root / 'entry.log'

    def run_cleanup(self, *args, status=0):
        env = {key: os.environ[key] for key in ('SYSTEMROOT', 'TEMP', 'TMP') if key in os.environ}
        env.update(VERIFY_STATUS=str(status), LC_ALL='C')
        return subprocess.run([shutil.which('bash'), '--noprofile', '--norc', 'cleanup.sh', *args],
                              cwd=self.root, env=env, capture_output=True, encoding='utf-8', timeout=10)

    def test_invalid_arguments_never_reach_the_verifier(self):
        for args in INVALID:
            with self.subTest(args=args):
                result = self.run_cleanup(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn(SUCCESS, result.stdout)
                self.assertFalse(self.calls.exists())

    def test_success_requires_one_verification_of_the_exact_transaction(self):
        txn = 'r129.0+build-1_test'.ljust(128, 'x')
        result = self.run_cleanup(txn)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ['verify-complete', txn])
        self.assertIn(SUCCESS, result.stdout)

    def test_verifier_failure_is_reported_without_retry_or_recovery(self):
        result = self.run_cleanup('v12155d-complete', status=23)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ['verify-complete', 'v12155d-complete'])
        self.assertIn('收尾核验失败', result.stderr)
        self.assertNotIn(SUCCESS, result.stdout)


if __name__ == '__main__':
    unittest.main()
