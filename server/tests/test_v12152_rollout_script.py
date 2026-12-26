"""v1.2.152：把「prepare → run → 收尾」三步收成一条命令。

## 为什么

这三步以前分开做，而**第三步经常被忘掉**。

现在由 run 恢复门禁和定时器，收尾负责核验。漏检残留门禁的后果是静默的，
对应单元下次**连启动都不会尝试**
（`ConditionPathExists=!` 不满足时 systemd 直接 skip，日志只有一句 skipped）。

**一个必须靠人记住的步骤，等于没有这个步骤。**

## 设计上刻意保留的不对称

三步的失败处理**不一样**，所以不能用 `set -e`：

| 步骤 | 失败后 |
| --- | --- |
| prepare | 中止，事务保留供排查（内部已重试过乐观锁拒绝） |
| run | 中止，**不杀进程**（可能有补偿步骤要跑完） |
| 收尾 | **非零退出，但不自动回滚**（新版本已在跑，失败必须人工核对） |

统一 `set -e` 会把这三种情况压成同一个「退出 1」，
而它们需要的处理完全不同。

## 等待退出并确认事务

run 写入 complete 后，退出前仍可能持有收尾核验需要的锁，也可能报错。
只有本次 run 退出成功且 journal 仍为 complete 才能进入收尾。

## 本测试守什么

| 不变量 | 破坏后的表现 |
| --- | --- |
| 变更前确认已安装入口支持 verify-complete | 到切换后才发现无法核验 |
| 三步都被调用 | 漏检残留门禁，下次该单元静默不启动 |
| 不用 `set -e` | 三种失败被压成同一种，缺少分别处理 |
| 收尾失败中止，不自动回退 | 错把未核验的发布当成成功 |
| 等本次 run 退出并复核 journal | 误用旧事务结果，或收尾与 run 争锁 |
| 事务失败时提前返回 | 白等满超时，掩盖真失败 |
| 参数缺失时报错 | 空参数会把 `$ROOT` 拼成 releases 目录本身 |
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / 'deploy' / 'rollout.sh'
SOURCE = SCRIPT.read_text(encoding='utf-8')


class ItRunsAllThreeStepsTests(unittest.TestCase):
    def test_prepare_is_called(self):
        self.assertIn('prepare-retry.sh', SOURCE)

    def test_run_is_called(self):
        self.assertIn('migration_entry.py" run', SOURCE)

    def test_cleanup_is_called(self):
        self.assertIn('post-migration-cleanup.sh', SOURCE,
                      '漏掉收尾会错过残留门禁')


class PrepareNeedsTwoLayersOfRetryTests(unittest.TestCase):
    """**一层重试不够。**

    `prepare-retry.sh` 内部重试 4 次，但实测一整轮 4 次全被拒是常态：
    拒绝原因是「多了一个写入者」，而那是看门狗的一轮巡视 ——
    它不会因为你在 4 次内重试就消失。

    **过去的做法是人工再跑一次，第二次通常就过了。** 这个脚本第一版只调一次，
    自举验证时正是这样失败的。
    """

    def test_it_has_an_outer_retry_function(self):
        self.assertIn('prepare_with_outer_retry', SOURCE,
                      '没有外层重试 —— 一整轮 4 连拒就会直接中止')

    def test_it_loops_over_attempts(self):
        idx = SOURCE.find('prepare_with_outer_retry()')
        self.assertGreater(idx, 0)
        body = SOURCE[idx:idx + 900]
        self.assertIn('while', body, '外层重试没有循环')
        self.assertIn('sleep', body, '重试之间没有间隔，等不到写入者退出')

    def test_it_returns_failure_after_exhausting(self):
        idx = SOURCE.find('prepare_with_outer_retry()')
        body = SOURCE[idx:idx + 900]
        self.assertIn('return 1', body, '用尽重试后没有返回失败')

    def test_it_does_not_reference_the_local_max_outside(self):
        """`$max` 是 local，函数外引用它会是空字符串。

        第一版就在 die 的消息里写了 `$max`，实际输出会是「已重试  轮」。
        """
        idx = SOURCE.find('prepare_with_outer_retry; then')
        self.assertGreater(idx, 0)
        window = SOURCE[idx:idx + 400]
        # 只看会真的执行的行 —— 注释里提到 `$max` 是在解释「为什么不引用它」，
        # 第一版测试连注释一起判，被自己的说明绊倒。
        for line in window.splitlines():
            if line.strip().startswith('#'):
                continue
            self.assertNotIn('$max', line,
                             '在函数外引用了 local 变量 $max：' + line.strip())


class ItKeepsTheThreeFailuresDistinctTests(unittest.TestCase):
    def test_no_set_e(self):
        """`set -e` 会把三种失败压成同一个退出码。"""
        self.assertIn('set -uo pipefail', SOURCE)
        self.assertNotIn('set -euo', SOURCE)
        self.assertNotIn('set -eu', SOURCE)

    def test_cleanup_failure_returns_nonzero_without_blind_rollback(self):
        idx = SOURCE.find('cleanup_rc=$?')
        self.assertGreater(idx, 0)
        window = SOURCE[idx:idx + 500]
        self.assertIn('die', window)
        self.assertIn('暂停发布', window)
        self.assertNotIn('rollback', window.lower())

    def test_prepare_failure_stops(self):
        idx = SOURCE.find('prepare_with_outer_retry; then')
        self.assertGreater(idx, 0, '没找到 prepare 的失败分支')
        self.assertIn('die', SOURCE[idx:idx + 400],
                      'prepare 失败后没有中止')

    def test_run_failure_stops(self):
        idx = SOURCE.find('wait_phase complete')
        self.assertGreater(idx, 0)
        self.assertIn('die', SOURCE[idx:idx + 400],
                      'run 没完成却继续往下走')


class ItWaitsOnTheJournalTests(unittest.TestCase):
    def test_it_has_a_bounded_timeout(self):
        limit = re.search(r'wait_phase\s+complete\s+(\d+)', SOURCE)
        self.assertIsNotNone(limit, '调用处没有显式上限')
        self.assertGreater(int(limit[1]), 360, '两次排空、恢复对账和核验可能超过旧观察窗口')
        self.assertLessEqual(int(limit[1]), 900, '观察上限不能超过 15 分钟')

    def test_run_is_detached_and_not_killed_on_timeout(self):
        self.assertIn('start_new_session=True', SOURCE)
        self.assertNotRegex(SOURCE, r'\b(kill|terminate)\b')


@unittest.skipUnless(shutil.which('bash'), 'requires Bash')
class SyntheticRolloutTests(unittest.TestCase):
    """只在临时目录执行前三步。用真实子进程模拟写出 complete 后仍持锁。"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='rollout-')))
        self.journal = self.root / 'writer-state/transactions/test-txn/active.json'
        self.journal.parent.mkdir(parents=True)
        deploy = self.root / 'releases/v-test/deploy'
        deploy.mkdir(parents=True)
        guard = self.root / 'writer-guard'
        guard.mkdir()
        self.calls = self.root / 'calls'
        (guard / 'migration_entry.py').write_text(r'''
import json, os, sys, time
from pathlib import Path

with Path('calls').open('a') as calls:
    print(*sys.argv[1:], file=calls)
if sys.argv[1:] == ['supports', 'verify-complete']:
    assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    assert Path(sys.pycache_prefix).resolve() == Path('python-cache').resolve()
    sys.stdout.buffer.write(bytes.fromhex(os.environ.get('SUPPORT_REPLY', '')))
    sys.exit(int(os.environ['SUPPORT_RC']))

assert sys.argv[1:] == ['run', 'test-txn']
Path('locked').touch()
mode = os.environ['MODE']
journal = Path('writer-state/transactions/test-txn/active.json')
record = json.loads(journal.read_bytes())
record['phase'] = 'resuming' if mode == 'incomplete' else 'complete'
if mode == 'failed':
    record['failure'] = 'effect-or-persistence-unconfirmed'
if mode == 'other':
    record['transaction'] = 'other-txn'
if mode == 'other-version':
    record['candidate'] = 'v-other'
Path('next').write_text(json.dumps(record))
Path('next').replace(journal)
if mode in ('timeout', 'failed'):
    deadline = time.monotonic() + 6
    while not Path('parent-returned').exists() and time.monotonic() < deadline:
        time.sleep(.02)
else:
    time.sleep(.15)
if mode == 'changed':
    record['phase'] = 'resuming'
    Path('next').write_text(json.dumps(record))
    Path('next').replace(journal)
Path('locked').unlink()
Path('finished').touch()
sys.exit(23 if mode == 'nonzero' else 0)
''', encoding='utf-8')
        adapters = {
            'install-resource-budget.sh': 'echo install >> calls',
            'prepare-retry.sh': '''
                echo prepare >> calls
                printf "%s" "$PREPARED" > "writer-state/transactions/$2/active.json"
            ''',
            'post-migration-cleanup.sh': '''
                echo cleanup >> calls
                echo "$1" >> verified
                [[ -e finished && ! -e locked && $MODE != verify-failed ]]
            ''',
        }
        for name, body in adapters.items():
            path = deploy / name
            path.write_text('#!/bin/bash\n' + body + '\n', encoding='utf-8', newline='\n')
            path.chmod(0o700)
        self.record = dict(transaction='test-txn', candidate='v-test', phase='prepared',
                           failure=None, compensation_confirmed=False)
        self.verified = self.root / 'verified'

    def rollout(self, mode='ok', *, support_reply=b'verify-complete\n', support_rc=0):
        script = SOURCE.split('say "步骤 4/4 核对运行时"')[0]
        script = (script.replace('/opt/workbuddy-manager/', './').replace('/opt/zhihui-release/', './')
                  .replace('/tmp/rollout-run-', './rollout-run-').replace('/usr/bin/python3', '"$TEST_PYTHON"')
                  .replace('min(3, remaining)', 'min(.03, remaining)'))
        self.assertNotRegex(script, r'/opt/|/tmp/|\bcurl\b|\bsystemctl\b')
        if mode == 'timeout':
            script = re.sub(r'wait_phase complete \d+', 'wait_phase complete 1', script)
        (self.root / 'rollout.sh').write_text('PATH=./empty-bin\n' + script, encoding='utf-8', newline='\n')
        env = {k: os.environ[k] for k in ('SYSTEMROOT', 'TEMP', 'TMP') if k in os.environ}
        env.update(TEST_PYTHON=Path(sys.executable).as_posix(), PREPARED=json.dumps(self.record),
                   SUPPORT_REPLY=support_reply.hex(), SUPPORT_RC=str(support_rc),
                   MODE=mode, WB_DATA_DIR=str(self.root / 'data'))
        return subprocess.run([shutil.which('bash'), '--noprofile', '--norc', 'rollout.sh', 'v-test', 'test-txn'],
                              cwd=self.root, env=env, capture_output=True, timeout=10)

    def test_verifies_once_only_after_run_releases_locks(self):
        result = self.rollout()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(),
                         ['supports verify-complete', 'install', 'prepare', 'run test-txn', 'cleanup'])
        self.assertEqual(self.verified.read_text().splitlines(), ['test-txn'])

    def test_support_reply_without_line_ending_is_valid(self):
        result = self.rollout(support_reply=b'verify-complete')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_installed_entry_never_falls_back_to_candidate(self):
        candidate = self.root / 'releases/v-test/ops/writer-guard/migration_entry.py'
        candidate.parent.mkdir(parents=True)
        (self.root / 'writer-guard/migration_entry.py').rename(candidate)
        result = self.rollout()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'verify-complete', result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.journal.exists())

    def test_failed_or_unexpected_support_reply_stops_before_any_change(self):
        for rc, reply in ((2, b''), (1, b'verify-complete\n'), (0, b''), (0, b'unsupported\n'),
                          (0, b'verify-complete \n'), (0, b'verify-complete\nextra\n'),
                          (0, b'verify-complete\n\n'), (0, b'verify-complete\x00\n')):
            with self.subTest(rc=rc, reply=reply):
                result = self.rollout(support_reply=reply, support_rc=rc)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'verify-complete', result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), ['supports verify-complete'])
                self.assertFalse(self.journal.exists())
                self.assertFalse((self.root / 'rollout-run-test-txn.log').exists())
                self.assertFalse(self.verified.exists())
                self.calls.unlink()

    def test_stale_complete_before_or_after_prepare_cannot_start_run(self):
        self.record['phase'] = 'complete'
        self.journal.write_text(json.dumps(self.record))
        for stage in ('existing', 'prepared'):
            with self.subTest(stage=stage):
                self.assertNotEqual(self.rollout().returncode, 0)
                self.assertFalse((self.root / 'finished').exists())
                self.assertFalse(self.verified.exists())
                self.journal.unlink()

    def test_complete_cannot_override_run_exit_failure(self):
        result = self.rollout('nonzero')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'rc=23', result.stderr)
        self.assertFalse(self.verified.exists())

    def wait_for_run_to_finish(self):
        # 提前返回时，独立子进程还会占用日志，Windows 要等句柄关闭后才能清理目录。
        finished = self.root / 'finished'
        log = self.root / 'rollout-run-test-txn.log'
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if finished.exists():
                try:
                    log.unlink()
                except PermissionError:
                    pass
                else:
                    finished.unlink()
                    return
            time.sleep(.02)
        self.fail('模拟 run 未能独立完成')

    def test_zero_exit_requires_complete_for_the_same_transaction(self):
        for mode in ('incomplete', 'changed', 'other', 'other-version'):
            with self.subTest(mode=mode):
                self.assertNotEqual(self.rollout(mode).returncode, 0)
                self.wait_for_run_to_finish()
                self.assertFalse(self.verified.exists())
                self.journal.unlink()

    def test_timeout_and_journal_failure_leave_child_running_without_verification(self):
        for mode, status in [('timeout', b'rc=2'), ('failed', b'rc=1')]:
            with self.subTest(mode=mode):
                result = self.rollout(mode)
                locked = (self.root / 'locked').exists()
                parent = self.root / 'parent-returned'
                parent.touch()
                self.wait_for_run_to_finish()
                self.assertTrue(locked, result.stderr)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(status, result.stdout)
                self.assertFalse(self.verified.exists())
                parent.unlink()
                self.journal.unlink()

    def test_verify_failure_stops_without_retry(self):
        self.assertNotEqual(self.rollout('verify-failed').returncode, 0)
        self.assertEqual(self.verified.read_text().splitlines(), ['test-txn'])


class ItValidatesArgumentsTests(unittest.TestCase):
    def test_it_requires_both_arguments(self):
        self.assertIn('[ -n "$VERSION" ] || die', SOURCE)
        self.assertIn('[ -n "$TXN" ] || die', SOURCE)

    def test_it_checks_the_release_directory(self):
        self.assertIn('[ -d "$ROOT" ] || die', SOURCE,
                      '没校验版本目录，空参数会指向 releases 目录本身')

    def test_it_checks_both_scripts_exist(self):
        self.assertIn('prepare-retry.sh" ]', SOURCE)
        self.assertIn('post-migration-cleanup.sh" ]', SOURCE)


class ItChecksTheRuntimeAfterwardsTests(unittest.TestCase):
    """事务 complete 不等于进程加载了新代码。

    2026-11-15 手工验证过一次两者一致，但手工查过的东西不写下来，
    下次还得靠人想起。这一步把它变成每次自动核对。

    判据是进程 cwd，不是 `current` 符号链接 ——
    链接指对了、进程还在旧目录里跑，是可能的。
    """

    def test_it_reads_the_current_target(self):
        self.assertIn('readlink -f "$RELEASES/current"', SOURCE)

    def test_it_reads_the_process_cwd(self):
        self.assertIn('/proc/$main_pid/cwd', SOURCE,
                      '没查进程 cwd —— 只信符号链接会漏掉「进程还在旧目录」')

    def test_it_compares_them(self):
        self.assertIn('[ "$proc_cwd" = "$target" ]', SOURCE)

    def test_mismatch_returns_nonzero(self):
        idx = SOURCE.find('[ "$proc_cwd" = "$target" ]')
        self.assertGreater(idx, 0)
        window = SOURCE[idx:idx + 180]
        self.assertIn('die', window, 'cwd 不一致时仍返回成功')

    def test_missing_pid_returns_nonzero(self):
        self.assertIn('主服务没有运行中的 MainPID', SOURCE)

    def test_runtime_release_identity_and_inference_are_checked(self):
        self.assertIn('/api/release', SOURCE)
        self.assertIn('/api/readyz', SOURCE)
        self.assertIn('/v1/models', SOURCE)


class TheReasonIsWrittenDownTests(unittest.TestCase):
    def test_it_says_why_cleanup_matters(self):
        self.assertIn('等于没有这个步骤', SOURCE,
                      '没写出「靠人记着就等于没有」这个理由')
        self.assertIn('ConditionPathExists', SOURCE,
                      '没解释门禁残留为什么会静默')


if __name__ == '__main__':
    unittest.main()
