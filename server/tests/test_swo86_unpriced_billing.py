"""SWO-86 / A1：无价模型**留痕**，不默认拒单。

四条要证的事（对应大队长的四条硬约束）：

1. **默认 `record`**：干净环境里 `configured_mode()` 就是 `record`，只有显式
   `WB_BILLING_UNPRICED=reject` 才变 —— 用子进程 + 干净环境断言，不靠测试里 patch。
2. **判定说「有价」而成交 0 → 留痕**：真实走 `_record`（不是复制实现），落
   `request_logs.billing_unpriced=1`，`credit` 仍是 NULL（不编造 0），且**不复用**
   `usage_source`。
3. **必须能被读到、且带模型名**：`/api/health/alerts` 的 `unpriced` 块里有计数与
   模型名；告警文本里有模型名。
4. **`reject` 只能显式 opt-in**：`record` 下永不 400；`reject` 下只拒**已知**无价的
   模型（价格随响应到达，第一笔无法在转发前判定，这个边界写在函数 docstring 里）。

每条判据都配了能杀死的变异（见 PR 正文「证伪」）。
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from server import billingunpriced, config, db, keysvc, migrations, observability  # noqa: E402


class _BillingCase(unittest.TestCase):
    """每个用例一个临时库 **加一个临时数据目录**：这些判据都被上一段的残留行污染过。

    数据目录必须一起隔离：`_record` 落库失败时会往 `ledger-spool` 写回执，重放失败
    就成了死信。第一版只隔离了 `DB_PATH`，于是变异跑挂时把 11 封死信写进了仓库的
    `data/ledger-spool/dead/`（`data/` 被 .gitignore 忽略，CI 看不见，但本机随后跑
    `test_budget_kill_closure` 会因为「存在 11 条未处置死信」整片红 —— 那不是代码
    回归，是测试自己往共享目录里扔垃圾）。共用 `_db_fixture.isolate_database`：
    它把 `DB_PATH` / `DATA_DIR` / `WB_LEDGER_SPOOL_DIR` 一起接管并还原。
    """

    def setUp(self) -> None:
        from server.tests import _db_fixture
        self.tmp = _db_fixture.isolate_database(self)
        self._saved_users = config.USERS_FILE
        config.USERS_FILE = self.tmp / 'users.json'
        self.addCleanup(self._restore_users_file)
        self.now = int(time.time())

    def _restore_users_file(self) -> None:
        config.USERS_FILE = self._saved_users

    # ── 夹具 ────────────────────────────────────────────────────────────
    def _key(self):
        created = keysvc.create_key(name='swo86', realm='cn')
        return keysvc.resolve(created['key'])

    def _unpriced_row(self, model='glm-5.3', *, billing_unpriced=1, credit=None,
                      platform='workbuddy', actual_platform=None, ts=None):
        db.add_request_log(
            ts=int(ts if ts is not None else self.now), key_id=None, ip='127.0.0.1',
            model=model, mapped_model=model, status=200, prompt_tokens=12,
            completion_tokens=4, latency_ms=90, credit=credit, platform=platform,
            actual_platform=actual_platform, request_id='req-%s-%d' % (model, time.time_ns()),
            usage_source='unknown', terminal_state='completed',
            billing_unpriced=billing_unpriced)

    def _record(self, key, *, credit, pt=12, ct=4, request_id='req-record'):
        from server.routers import gateway
        observability.current.set(observability.RequestAudit(
            request_id, '/v1/chat/completions', 'POST', 'openai', time.monotonic()))
        try:
            gateway._record(key, '127.0.0.1', 'glm-5.3', 'glm-5.3', 200, pt, ct, 90,
                            'test-ua', None, False, credit=credit)
        finally:
            observability.current.set(None)
        return dict(db.query_one(
            'SELECT * FROM request_logs WHERE request_id=?', (request_id,)))


    def _unknown_row(self, request_id='req-unknown', *, age_seconds=7200,
                     resolution=None):
        from server import budget
        budget.initialize()   # `budget_reservations` 是懒建的
        db.execute(
            'INSERT INTO budget_reservations(request_id,key_id,created_at,state,'
            'reserved_tokens,reserved_credit,charged_tokens,charged_credit,updated_at,'
            'resolution) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (request_id, 1, self.now - age_seconds, 'unknown', 100, 0, 0, 0,
             self.now - age_seconds, resolution))

class UnpricedRecordTests(_BillingCase):
    """① 判定说「有价」而成交 0 → 留痕（真实走 `_record`）。"""

    def test_billed_platform_row_without_credit_is_marked(self):
        row = self._record(self._key(), credit=None)

        self.assertEqual(row['billing_unpriced'], 1,
                         '平台声明按上游 credit 计费、却没拿到 credit，却没有留痕')
        self.assertIsNone(row['credit'], '「没数据」被写成了 0 —— 那是另一个事实')

    def test_billed_platform_row_with_explicit_zero_is_marked(self):
        row = self._record(self._key(), credit=0.0, request_id='req-zero')
        self.assertEqual(row['billing_unpriced'], 1, '判定说有价而成交 0，没留痕')

    def test_priced_row_is_not_marked(self):
        row = self._record(self._key(), credit=0.25, request_id='req-priced')
        self.assertEqual(row['billing_unpriced'], 0)

    def test_zero_token_request_is_not_marked(self):
        """拒单/失败这类 0 token 的请求没有金额可漏，不该进这个统计。"""
        row = self._record(self._key(), credit=None, pt=0, ct=0, request_id='req-notokens')
        self.assertEqual(row['billing_unpriced'], 0)

    def test_marker_lives_in_its_own_column(self):
        """`usage_source` 描述「上游给没给 usage」，不许被这条语义改写。"""
        row = self._record(self._key(), credit=None, request_id='req-column')
        self.assertEqual(row['billing_unpriced'], 1)
        self.assertIn(row['usage_source'], ('unknown', 'not_reported', 'upstream'),
                      'usage_source 被无价语义污染了')
        self.assertNotEqual(row['usage_source'], 'unpriced')

    def test_platform_that_does_not_bill_upstream_credit_is_never_unpriced(self):
        self.assertFalse(billingunpriced.is_unpriced(
            'trae', prompt_tokens=10, completion_tokens=5, credit=None),
            'trae 的平台声明是 billing=none，它本来就不按上游 credit 计费')
        self.assertTrue(billingunpriced.is_unpriced(
            'workbuddy', prompt_tokens=10, completion_tokens=5, credit=None))

    def test_non_billable_endpoint_is_excluded(self):
        self.assertFalse(billingunpriced.is_unpriced(
            'workbuddy', prompt_tokens=10, completion_tokens=5, credit=None, billable=False))


class DefaultModeTests(unittest.TestCase):
    """② 默认 `record`，`reject` 只能显式 opt-in（子进程 + 干净环境）。"""

    def _mode_in(self, extra_env):
        env = {name: value for name, value in os.environ.items()
               if not name.startswith('WB_')}
        env.update(extra_env)
        env['PYTHONPATH'] = str(_ROOT)
        done = subprocess.run(
            [sys.executable, '-c', 'from server import billingunpriced as b; print(b.configured_mode())'],
            cwd=str(_ROOT), env=env, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        return done.stdout.strip()

    def test_default_is_record_in_a_clean_environment(self):
        self.assertEqual(self._mode_in({}), 'record',
                         '干净环境默认不是 record —— 那是「新模型一律 400」的可用性事故')
        self.assertEqual(billingunpriced.DEFAULT_MODE, 'record')

    def test_reject_is_explicit_opt_in(self):
        self.assertEqual(self._mode_in({'WB_BILLING_UNPRICED': 'reject'}), 'reject')

    def test_invalid_value_is_refused_by_the_config_contract(self):
        """写错的值**不静默**：配置契约在启动时拒掉它（比偷偷回落更安全）。

        `configured_mode()` 里仍留着「非法值回落到 record」这一层，是给
        「契约被绕过（直接调用/测试）」的场合兜底；正常启动路径走不到那里 ——
        `configcontract.validate_environment` 先在 `invalid_choice` 上拦住。
        """
        env = {name: value for name, value in os.environ.items()
               if not name.startswith('WB_')}
        env['WB_BILLING_UNPRICED'] = 'block-everything'
        env['PYTHONPATH'] = str(_ROOT)
        done = subprocess.run(
            [sys.executable, '-c', 'import server.billingunpriced'],
            cwd=str(_ROOT), env=env, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=120)
        self.assertNotEqual(done.returncode, 0, '非法的枚举值居然能启动')
        self.assertIn('invalid_choice', done.stderr)

    def test_platform_spec_can_override_the_process_default(self):
        from server import platformpolicy
        with mock.patch.dict(platformpolicy.PLATFORM_SPEC, {
                'workbuddy': platformpolicy.PlatformSpec(
                    name='workbuddy', enabled=True, billing='upstream_credit',
                    billing_unpriced='reject')}):
            self.assertEqual(billingunpriced.mode('workbuddy'), 'reject')
            self.assertEqual(billingunpriced.mode('trae'), 'record',
                             '别的平台被牵连了：覆盖只该作用于本平台')


class VisibleAlertTests(_BillingCase):
    """③ 必须被读到，且告警文本带模型名。"""

    def test_health_endpoint_exposes_unpriced_models(self):
        from fastapi.testclient import TestClient
        from server.main import app

        self._unpriced_row('glm-5.3-unpriced')
        client = TestClient(app, client=('127.0.0.1', 12345))
        response = client.get('/api/health/alerts')

        self.assertEqual(response.status_code, 200, response.text)
        block = response.json().get('unpriced') or {}
        self.assertGreaterEqual(block.get('count', 0), 1, '健康端点看不到无价成交')
        names = [item['model'] for item in block.get('models', [])]
        self.assertIn('glm-5.3-unpriced', names, '健康端点里有计数但没有模型名')

    def test_alert_text_names_the_model(self):
        from server import operational

        self._unpriced_row('glm-5.3-alert')
        summary = billingunpriced.recent()
        active, detail = operational.billing_unpriced_alert(summary)

        self.assertTrue(active, '判定说有价而成交 0，却没有告警')
        self.assertIn('glm-5.3-alert', detail, '告警里没有模型名：运维不知道补哪一行价')

    def test_health_endpoint_exposes_the_oldest_unknown_age(self):
        """A1 第 4 件：最老 unknown 年龄接在**同一个端点**上，不只报条数。"""
        from fastapi.testclient import TestClient
        from server.main import app

        self._unknown_row(age_seconds=7200)
        response = TestClient(app, client=('127.0.0.1', 12345)).get('/api/health/alerts')

        self.assertEqual(response.status_code, 200, response.text)
        block = response.json().get('budget_unknown') or {}
        self.assertEqual(block.get('count'), 1, '人工队列里的 unknown 端点看不见')
        self.assertGreaterEqual(
            block.get('oldest_age_seconds', 0), 7000,
            '端点上没有「最老 unknown 有多老」—— 积压 2 小时和积压 2 天长得一样')
        self.assertIn('review_deadline_days', block)

    def test_archived_unknown_stops_aging_the_human_queue(self):
        """已归档待核对的行不再压低「最老 unknown」：否则补完证据也灭不掉。"""
        from server import budget

        self._unknown_row('req-archived', age_seconds=99999,
                          resolution=budget.ARCHIVE_RESOLUTION_PREFIX + '超过期限仍查不清')
        self._unknown_row('req-live', age_seconds=3600)
        block = db.oldest_unknown(budget.ARCHIVE_RESOLUTION_PREFIX)

        self.assertEqual(block['count'], 1, '已归档的行又被算回人工队列了')
        self.assertLessEqual(block['oldest_age_seconds'], 3600 + 5,
                             '最老的那条是已归档的：它不该继续压低年龄')

    def test_window_excludes_old_rows(self):
        """窗口外的不再报：补完价之后告警要能自己灭。"""
        self._unpriced_row('glm-5.3-old', ts=self.now - 3600)
        self.assertEqual(billingunpriced.recent(window_seconds=900)['count'], 0)
        self.assertEqual(billingunpriced.recent(window_seconds=7200)['count'], 1)


class RejectOptInTests(_BillingCase):
    """④ `reject` 才是 400，而且只拒「已知无价」的模型。"""

    def _request(self):
        from starlette.requests import Request
        return Request({'type': 'http', 'method': 'POST', 'path': '/v1/chat/completions',
                        'headers': [(b'user-agent', b'swo86-test')],
                        'query_string': b'', 'client': ('127.0.0.1', 12345)})

    def _reject(self, model):
        from server.routers import gateway
        self._unpriced_row(model)
        return gateway._unpriced_model_rejection(self._key(), {'model': model}, self._request())

    def test_record_mode_never_rejects(self):
        with mock.patch.dict(os.environ, {'WB_BILLING_UNPRICED': 'record'}):
            self.assertIsNone(self._reject('glm-5.3-record'),
                              'record 模式下拒单了 —— 默认模式必须只留痕')

    def test_reject_mode_refuses_a_known_unpriced_model(self):
        from server.routers import gateway
        self._unpriced_row('glm-5.3-known')
        with mock.patch.dict(os.environ, {'WB_BILLING_UNPRICED': 'reject'}):
            response = gateway._unpriced_model_rejection(
                self._key(), {'model': 'glm-5.3-known'}, self._request())
            self.assertIsNotNone(response, 'reject 模式下已知无价模型没被拒')
            self.assertEqual(response.status_code, 400)
            payload = json.loads(response.body)
            self.assertEqual(payload['error']['code'], billingunpriced.REJECT_CODE)
            self.assertIn('credit', payload['error']['message'])
            self.assertNotIn('glm-5.3-known', payload['error']['message'],
                             '客户端错误里回显了模型名以外的内部上下文')

    def test_reject_mode_lets_a_never_seen_model_through(self):
        """价格随响应到达：第一笔无法在转发前判定，必须放行并留痕。"""
        from server.routers import gateway
        with mock.patch.dict(os.environ, {'WB_BILLING_UNPRICED': 'reject'}):
            self.assertIsNone(gateway._unpriced_model_rejection(
                self._key(), {'model': 'brand-new-model'}, self._request()),
                '从未见过的模型被拒了 —— 那正是「新模型一律 400」的可用性事故')


    def test_gate_sits_before_the_forward_is_counted(self):
        """位置守卫：拒单闸必须在 `budget.forwarded()` **之前**。

        **这条证的是位置，不是行为**：`budget.forwarded()` 一跑，这次请求在预算账
        本里就变成「已转发」，把 400 的闸挪到它后面等于先记账再拒单。真跑这条顺
        序要把整条转发链路拉起来（需要活的上游），所以这里断言调用顺序；行为侧由
        `test_reject_mode_refuses_a_known_unpriced_model` 守。

        顺带守第二层位置：闸必须在 `budget.prepare` **之后**（准备阶段只做判定，
        事实在记账点落），`_prepare_forward` 里那次 `budget.prepare` 在
        `validate_dispatch` 被调用之前 —— 由 `test_gate_is_not_in_the_prepare_path`
        的调用链断言覆盖。
        """
        import ast
        import inspect
        from server.routers import gateway

        source = inspect.getsource(gateway._prepare_forward_async)
        tree = ast.parse(source)
        validate = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.FunctionDef)
                        and node.name == 'validate_dispatch')
        body = ast.get_source_segment(source, validate) or ''
        self.assertIn('_unpriced_model_rejection(', body,
                      '拒单闸不在 validate_dispatch 里了：位置契约被改，重新评审顺序')
        self.assertIn('budget.forwarded()', body)
        self.assertLess(body.index('_unpriced_model_rejection('),
                        body.index('budget.forwarded()'),
                        '拒单闸被挪到 budget.forwarded() 之后了 —— 先记账再拒单')

    def test_gate_is_not_in_the_prepare_path(self):
        """闸不许出现在 `_prepare_forward`（`budget.prepare` 所在的准备路径）里。"""
        import inspect
        from server.routers import gateway

        source = inspect.getsource(gateway._prepare_forward)
        self.assertIn('budget.prepare(', source)
        self.assertNotIn('_unpriced_model_rejection(', source,
                         '拒单闸被挪进准备路径了 —— 那会在 budget.prepare 之前判定')


class MigrationTests(_BillingCase):
    """⑤ 列由版本化迁移加上，老行不回填猜测。"""

    def test_column_exists_and_is_declared_in_baseline(self):
        from server import schemaver
        self.assertIn('billing_unpriced', schemaver.columns_of(db.connect(), 'request_logs'))
        # baseline 描述的是 v1 的形状，新列不该进那里（进了会让新库在第 1 步就红）。
        self.assertNotIn('billing_unpriced', migrations.BASELINE_COLUMNS['request_logs'])
        self.assertGreaterEqual(migrations.CODE_SCHEMA_VERSION, 10)
        self.assertIn('billing_unpriced',
                      [step.name for step in migrations.MANAGER_STEPS],
                      '迁移步骤没登记，新库/老库都不会有这个列')

    def test_historical_rows_are_not_backfilled(self):
        """不回填：升级前的老行是 0（「不是无价成交」），不是猜测出来的 1。"""
        db.execute("INSERT INTO request_logs(ts,model,status,prompt_tokens,completion_tokens,credit)"
                   " VALUES(?,?,?,?,?,?)", (self.now - 60, 'glm-5.3-legacy', 200, 9, 3, None))
        row = dict(db.query_one(
            "SELECT * FROM request_logs WHERE model='glm-5.3-legacy'"))
        self.assertEqual(row['billing_unpriced'], 0)

    def test_missing_marker_kwarg_writes_zero_instead_of_dropping_the_row(self):
        """回归：不传 `billing_unpriced` 时整行会被 `INSERT OR IGNORE` 静默丢掉。

        这一列是 `NOT NULL DEFAULT 0`，而 `add_request_log` 用的是 `OR IGNORE`：
        传 None 就是约束冲突，SQLite 把整行咽下去、不报错。Linux CI 上 61 条失败
        + 19 条报错全出自这一条（`test_access_log_reason` 等模块直接调
        `add_request_log`，不走 gateway 的 `facts`）。
        """
        db.add_request_log(ts=self.now, key_id=None, ip='1.1.1.1', model='m',
                           mapped_model='m', status=200, prompt_tokens=1,
                           completion_tokens=1, latency_ms=1, ua='UA',
                           request_id='req-no-marker')
        row = db.query_one('SELECT * FROM request_logs WHERE request_id=?',
                           ('req-no-marker',))
        self.assertIsNotNone(row, '不传 billing_unpriced 的行被整行丢掉了')
        self.assertEqual(row['billing_unpriced'], 0)


class FalsificationTests(_BillingCase):
    """大队长的三条证伪：(a)(b)(c) 在**同一条用例**里连着走一遍。"""

    def test_unpriced_model_is_visible_three_ways(self):
        """价目目录里没有、但请求成功的模型：成交 0/NULL、端点有模型名、告警有模型名。

        这条的行是**用例自己造的**（fixture）：它证明「三条判据都咬得住」，不证明
        「生产数据就是这么写入的」——后者要生产形态的写入路径，是另一条证据。
        """
        from fastapi.testclient import TestClient
        from server import operational
        from server.main import app

        row = self._record(self._key(), credit=None, request_id='req-falsify-3')

        # (a) 成交额是 NULL，而不是被编造成一个数字
        self.assertIsNone(row['credit'], '「没数据」被写成了数字')
        self.assertEqual(row['billing_unpriced'], 1, '无价成交没留痕')

        # (b) 健康端点里出现该模型名
        block = (TestClient(app, client=('127.0.0.1', 12345))
                 .get('/api/health/alerts').json().get('unpriced') or {})
        self.assertGreaterEqual(block.get('count', 0), 1, '端点里看不到这笔无价成交')
        self.assertIn(row['model'], [item['model'] for item in block.get('models', [])],
                      '端点里有计数但没有模型名')

        # (c) 告警文本含该模型名
        active, detail = operational.billing_unpriced_alert(billingunpriced.recent())
        self.assertTrue(active, '判定说有价而成交 0，却没有告警')
        self.assertIn(row['model'], detail, '告警里没有模型名：运维不知道补哪一行价')

    def test_migration_step_does_not_raise_the_reader_floor(self):
        """纯增量列不许抬高读者下限：抬高会让滚动发布期间的旧实例拒绝启动。

        第一版写成了 `required_reader=9`，`test_schema_reader_compatibility` 的
        v8 读者用例当场把它抓下来（`ReaderTooOld: 库需要至少 v9 的读代码`）。
        """
        step = next(s for s in migrations.MANAGER_STEPS if s.version == 10)
        self.assertEqual(step.name, 'billing_unpriced')
        self.assertEqual(step.required_reader, 7,
                         'v10 抬高了读者下限 —— 滚动发布期间旧实例会拒绝启动')

if __name__ == '__main__':  # pragma: no cover
    unittest.main()
