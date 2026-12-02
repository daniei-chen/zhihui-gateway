"""skip 下限判据：整模块一条都没跑必须红；豁免要写清谁要的、为什么、到什么时候。

为什么这个文件存在：`unittest.TestResult.wasSuccessful()` 对 skip 返回 True，
所以「一个模块的用例全被 skip 掉」在门禁看来和「全跑通」一模一样。2026-11-28
之前两条赛道（unittest / pytest）还是两套标准——pytest 要 `passed > 0`，
unittest 只看 `wasSuccessful()`。这里把判据的四种形态各钉一条用例：

* 整模块全 skip → 红
* 一条用例都没加载出来（import 失败 / 清单名字写错）→ 红，且报错要说清是哪种
* 单条 skip → 绿（那是用例自己的事，不该连坐整个模块）
* 登记了合规豁免（`module` / `reason` / `pr` / `expires_on`）→ 放行，并打印一行可读的
  豁免说明；缺字段、已过期、超 90 天、`reason` 不是字符串或只有空白 → 红

另外两条守「计数来自真实执行」：`_CountingResult` 必须真的看到用例进过
`startTest` / `addSkip`，否则「tests 数对了」可能来自一个根本没跑的路径。
"""
from __future__ import annotations

import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools import ci_regression as gate  # noqa: E402


class ModuleAttributionTests(unittest.TestCase):
    MODULES = ('server.tests.test_alpha', 'server.tests.test_alpha_extra')

    def test_dotted_id_maps_to_registered_module(self):
        self.assertEqual(
            gate._module_of('server.tests.test_alpha.Class.test_x', self.MODULES),
            'server.tests.test_alpha')

    def test_longer_module_name_wins(self):
        self.assertEqual(
            gate._module_of('server.tests.test_alpha_extra.Class.test_x', self.MODULES),
            'server.tests.test_alpha_extra')

    def test_unknown_id_falls_back_to_its_own_module(self):
        self.assertEqual(
            gate._module_of('server.tests.test_something_else.test_x', self.MODULES),
            'server.tests.test_something_else')


class SkipFloorTests(unittest.TestCase):
    MODULES = ('server.tests.test_alpha',)

    def _floor(self, per_module, exemptions):
        """按 `{"schema": 1, "exemptions": [...]}` 写一份清单再跑判据。"""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'skip_allowlist.json'
            path.write_text(json.dumps({'schema': 1, 'exemptions': exemptions}),
                            encoding='utf-8')
            with mock.patch.object(gate, 'SKIP_ALLOWLIST', path):
                return gate._skip_floor(per_module, self.MODULES, track='unittest')

    def _exemption(self, **overrides):
        entry = {
            'module': 'server.tests.test_alpha',
            'reason': '断言的是 POSIX 权限位；Windows 上 chmod 只切只读位',
            'pr': '#82',
            'expires_on': (datetime.date.today() + datetime.timedelta(days=30)).isoformat(),
        }
        entry.update(overrides)
        return entry

    def test_fully_skipped_module_is_red(self):
        violations = self._floor({'server.tests.test_alpha': {'tests': 3, 'skipped': 3}}, [])
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['module'], 'server.tests.test_alpha')

    def test_zero_loaded_cases_is_red(self):
        violations = self._floor({}, [])
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['tests'], 0)

    def test_single_skip_does_not_condemn_the_module(self):
        self.assertEqual(self._floor({'server.tests.test_alpha': {'tests': 5, 'skipped': 1}}, []),
                         [])

    def test_exempted_module_is_waived_with_a_readable_line(self):
        stdout = io.StringIO()
        with mock.patch('sys.stdout', stdout):
            violations = self._floor({'server.tests.test_alpha': {'tests': 2, 'skipped': 2}},
                                     [self._exemption()])
        self.assertEqual(violations, [])
        line = stdout.getvalue()
        self.assertIn('已登记豁免', line)
        self.assertIn('PR #82', line)
        self.assertIn('到期', line)
        self.assertIn('POSIX 权限位', line)

    def test_allowlist_must_be_valid_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'skip_allowlist.json'
            path.write_text('{', encoding='utf-8')
            with mock.patch.object(gate, 'SKIP_ALLOWLIST', path):
                with self.assertRaises(SystemExit):
                    gate._skip_allowlist()


class SkipExemptionSchemaTests(unittest.TestCase):
    """豁免必须写清「谁要的、为什么、到什么时候」，缺一样就不许放行。

    其中两条在旧实现里是**放行**的：判据只查 `entry.get('reason')` 的真值，一个空格
    和一个非空 dict 都能过（实测见 PR 里的复现输出）。这里把它们钉成红。
    """

    def _raw(self, document):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'skip_allowlist.json'
            if isinstance(document, str):
                path.write_text(document, encoding='utf-8')
            else:
                path.write_text(json.dumps(document), encoding='utf-8')
            with mock.patch.object(gate, 'SKIP_ALLOWLIST', path):
                return gate._skip_allowlist()

    def _entry(self, **overrides):
        entry = {
            'module': 'server.tests.test_alpha',
            'reason': '断言的是 POSIX 权限位；Windows 上 chmod 只切只读位',
            'pr': '#82',
            'expires_on': (datetime.date.today() + datetime.timedelta(days=30)).isoformat(),
        }
        entry.update(overrides)
        return entry

    def _load(self, **overrides):
        return self._raw({'schema': 1, 'exemptions': [self._entry(**overrides)]})

    def _assert_rejected(self, needle, **overrides):
        with self.assertRaises(SystemExit) as caught:
            self._load(**overrides)
        self.assertIn(needle, str(caught.exception))

    def test_missing_expires_on_is_red(self):
        entry = self._entry()
        del entry['expires_on']
        with self.assertRaises(SystemExit) as caught:
            self._raw({'schema': 1, 'exemptions': [entry]})
        self.assertIn('expires_on', str(caught.exception))

    def test_missing_pr_is_red(self):
        entry = self._entry()
        del entry['pr']
        with self.assertRaises(SystemExit) as caught:
            self._raw({'schema': 1, 'exemptions': [entry]})
        self.assertIn('pr', str(caught.exception))

    def test_expired_exemption_is_red(self):
        self._assert_rejected(
            '过期',
            expires_on=(datetime.date.today() - datetime.timedelta(days=1)).isoformat())

    def test_reason_that_is_only_whitespace_is_red(self):
        self._assert_rejected('reason', reason=' ')

    def test_reason_that_is_a_dict_is_red(self):
        self._assert_rejected('字符串', reason={'note': 'x'})

    def test_short_reason_is_red(self):
        self._assert_rejected('reason', reason='Linux')

    def test_expires_beyond_ninety_days_is_red(self):
        self._assert_rejected(
            '90',
            expires_on=(datetime.date.today() + datetime.timedelta(days=91)).isoformat())

    def test_pr_without_a_number_is_red(self):
        self._assert_rejected('pr', pr='later')

    def test_expires_on_that_is_not_a_date_is_red(self):
        self._assert_rejected('ISO', expires_on='2026/12/31')

    def test_unknown_field_is_red(self):
        self._assert_rejected('未知字段', platform='gateway')

    def test_duplicate_module_is_red(self):
        with self.assertRaises(SystemExit) as caught:
            self._raw({'schema': 1, 'exemptions': [self._entry(), self._entry()]})
        self.assertIn('重复', str(caught.exception))

    def test_wrong_schema_version_is_red(self):
        with self.assertRaises(SystemExit):
            self._raw({'schema': 2, 'exemptions': []})

    def test_compliant_exemption_is_allowed(self):
        allowlist = self._load()
        self.assertEqual(list(allowlist), ['server.tests.test_alpha'])
        self.assertEqual(allowlist['server.tests.test_alpha']['pr'], '#82')


class CountingComesFromRealExecutionTests(unittest.TestCase):
    """计数必须来自真实执行，不能来自一个「全都跳过但数字漂亮」的路径。"""

    def _run(self, case):
        result = unittest.TextTestRunner(
            stream=io.StringIO(), verbosity=0,
            resultclass=lambda *a, **k: gate._CountingResult(
                *a, modules=('server.tests.test_ci_skip_floor',), **k))
        return result.run(unittest.TestSuite([case]))

    def test_counts_come_from_executed_cases(self):
        class Fixture(unittest.TestCase):
            def test_runs(self):
                self.assertTrue(True)

            @unittest.skip('夹具：故意 skip')
            def test_skipped(self):
                self.fail('被 skip 的用例不该执行到断言')

        result = self._run(unittest.defaultTestLoader.loadTestsFromTestCase(Fixture))
        row = result.per_module['server.tests.test_ci_skip_floor']
        self.assertEqual(row, {'tests': 2, 'skipped': 1})
        self.assertTrue(result.wasSuccessful())

    def test_was_successful_is_not_enough_by_itself(self):
        class Fixture(unittest.TestCase):
            @unittest.skip('夹具：整模块全 skip')
            def test_only(self):
                self.fail('整模块全 skip，这条不该跑')

        result = self._run(unittest.defaultTestLoader.loadTestsFromTestCase(Fixture))
        self.assertTrue(result.wasSuccessful(), 'wasSuccessful() 对全 skip 返回 True')
        row = result.per_module['server.tests.test_ci_skip_floor']
        self.assertEqual(row, {'tests': 1, 'skipped': 1})
        self.assertLessEqual(row['tests'] - row['skipped'], 0)


class MainWiringTests(unittest.TestCase):
    """接线：判据算出违反之后，`main()` 的退出码必须真的非 0。

    上面两组用例证的都只是 `_skip_floor` 这个原语。判据算对了却没人把它接进
    `main()` 的返回值时，门禁照样全绿——把 `main()` 里 `and not skip_floor`
    那一行删掉，这个文件照样 14 条全通过。所以这里让 `main()` 真的跑一遍：
    `MODULES` 只剩一个临时写出来的探针模块，pytest/前端/静态三套外部套件 stub
    掉，**判据与接线保持为真**。
    """

    ALL_SKIP = 'zz_swo89_all_skip_probe'
    MIXED = 'zz_swo89_mixed_probe'

    def setUp(self):
        self._cwd = os.getcwd()
        self._env = {key: os.environ.get(key) for key in ('WB_DATA_DIR', 'ZH_CI_NET_ISOLATED')}
        self._temporary = tempfile.TemporaryDirectory()
        self._dir = Path(self._temporary.name)
        (self._dir / f'{self.ALL_SKIP}.py').write_text(
            'import unittest\n'
            '\n'
            '\n'
            'class OnlyOne(unittest.TestCase):\n'
            '    @unittest.skip("接线探针：整个模块一条都不跑")\n'
            '    def test_never_runs(self):\n'
            '        self.fail("这条不该执行到断言")\n', encoding='utf-8')
        (self._dir / f'{self.MIXED}.py').write_text(
            'import unittest\n'
            '\n'
            '\n'
            'class Mixed(unittest.TestCase):\n'
            '    def test_runs(self):\n'
            '        self.assertTrue(True)\n'
            '\n'
            '    @unittest.skip("接线探针：单条 skip 不连坐")\n'
            '    def test_skipped(self):\n'
            '        self.fail("被 skip 的用例不该执行到断言")\n', encoding='utf-8')
        sys.path.insert(0, str(self._dir))

    def tearDown(self):
        sys.path.remove(str(self._dir))
        sys.modules.pop(self.ALL_SKIP, None)
        sys.modules.pop(self.MIXED, None)
        self._temporary.cleanup()
        os.chdir(self._cwd)
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _main(self, modules):
        """真的跑一遍 `main()`；只 stub 外部三套件与它自己的环境副作用。"""
        summary = self._dir / 'ci-validation-summary.json'
        passed = {'ok': True, 'returncode': 0, 'passed': 1, 'skipped_tests': [],
                  'empty_modules': [], 'fully_skipped_modules': [], 'modules': []}
        clean = {'ok': True, 'returncode': 0}
        real_path = gate.Path

        def _summary_beside_the_test(*args, **kwargs):
            """`main()` 把摘要写在仓库根上；这里改成写在临时目录，免得弄脏工作区。"""
            if args and args[0] == 'ci-validation-summary.json':
                return summary
            return real_path(*args, **kwargs)

        # 嵌套的 main() 不该去动网卡或关掉外层套件正在用的数据库连接：
        # 这两件都是环境副作用，与「判据是否接进退出码」无关。
        os.environ.pop('ZH_CI_NET_ISOLATED', None)
        with mock.patch.object(gate, 'MODULES', modules), \
             mock.patch.object(gate, 'pytest_suite', lambda: dict(passed)), \
             mock.patch.object(gate, 'frontend_suite', lambda: dict(clean)), \
             mock.patch.object(gate, 'static_suite', lambda: dict(clean)), \
             mock.patch.object(gate, 'Path', _summary_beside_the_test), \
             mock.patch('server.budgetowner.close'), \
             mock.patch('server.db._close_connection_locked'):
            return gate.main([])

    def test_all_skipped_module_fails_the_gate(self):
        self.assertEqual(self._main((self.ALL_SKIP,)), 1,
                         '整模块全 skip 时 main() 必须退出 1')

    def test_single_skip_still_passes_the_gate(self):
        self.assertEqual(self._main((self.MIXED,)), 0,
                         '单条 skip 不该把整个门禁判红')


if __name__ == '__main__':
    unittest.main()
