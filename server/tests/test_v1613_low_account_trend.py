"""低余额告警不该对「余额在回升」的账号持续报警。

## 问题

2026-11-26 线上 `workbuddy_low_accounts` 连续 19.5 小时处于 active，指向两个号
（ì 801、慢点 928）。而这两个号近 24 小时的余额都在**增加**：每日签到各 +100，
实际日消耗约 24 分。文案早就写了「会自行回升」，但 active 一直是 True ——
`/api/health/alerts` 因此永远显示 `count=1`。

一条永远亮着的告警等于没有告警：它训练读的人忽略这一栏。

## 判据

| 近 24 小时的变化 | 是否告警 |
| --- | --- |
| 全部低余额账号都在回升 | 否（文案说明原因） |
| 只有部分在回升 | **是**（剩下的确实在掉） |
| 拿不到 24 小时前的快照 | **是**（不拿最近一条冒充历史） |
"""
from __future__ import annotations

import json
import sqlite3
import unittest
from unittest import mock

from server import credit_watch


def _row(accounts, low, captured_at=1795660479):
    return {
        'platform': 'workbuddy', 'account': 'pool', 'plan': '24 个可用账号',
        'total': 100000.0, 'used': 1000.0, 'remain': 99000.0,
        'captured_at': captured_at,
        'raw': json.dumps({'accounts': accounts, 'low_accounts': low}),
    }


class LowAccountTrendTests(unittest.TestCase):
    def _alerts(self, accounts, low, before_accounts):
        row = _row(accounts, low)
        snapshot = json.loads(row['raw'])
        snapshot.update(accounts_ok=len(accounts), accounts_reported=len(accounts), accounts_failed=[])
        row['raw'] = json.dumps(snapshot)
        before = (None if before_accounts is None
                  else {'raw': json.dumps({'accounts': before_accounts}),
                        'captured_at': row['captured_at'] - 86400})
        with mock.patch.object(credit_watch, 'latest', return_value=row), \
                mock.patch.object(credit_watch.db, 'query_one',
                                  return_value=before), \
                mock.patch.object(credit_watch, 'usage_credit_rate',
                                  return_value=None), \
                mock.patch.object(credit_watch, 'today_gain',
                                  return_value=None), \
                mock.patch.object(credit_watch, 'low_ratio_threshold',
                                  return_value=0.2):
            return {name: (active, detail)
                    for name, active, detail in credit_watch.workbuddy_alerts()}

    def test_rising_accounts_do_not_hold_an_alert(self):
        """余额低于阈值、但每天都在回升时不该一直占着告警位。"""
        now = [{'uid': 'a', 'nickname': 'ì', 'remain': 880},
               {'uid': 'b', 'nickname': '慢点', 'remain': 1000}]
        low = [{'uid': 'a', 'nickname': 'ì', 'remain': 880}]
        old = [{'uid': 'a', 'nickname': 'ì', 'remain': 780},
               {'uid': 'b', 'nickname': '慢点', 'remain': 900}]
        alerts = self._alerts(now, low, old)
        active, detail = alerts['workbuddy_low_accounts']
        self.assertFalse(active, '余额在回升的账号不该一直占着告警位')
        self.assertIn('都在回升', detail)

    def test_reports_the_direction_every_time(self):
        """2026-11-26 线上形态：两个号都在掉，文案必须说出掉多少。"""
        now = [{'uid': 'a', 'nickname': 'ì', 'remain': 801},
               {'uid': 'b', 'nickname': '慢点', 'remain': 905}]
        old = [{'uid': 'a', 'nickname': 'ì', 'remain': 831},
               {'uid': 'b', 'nickname': '慢点', 'remain': 993}]
        active, detail = self._alerts(now, list(now), old)['workbuddy_low_accounts']
        self.assertTrue(active, '在掉的号必须继续报')
        self.assertIn('近 24 小时', detail)
        self.assertIn('-30', detail)
        self.assertIn('-88', detail)
        # 掉得最快的那个（慢点 905，-88/天）约 10 天用完 —— 这个数字才让人知道急不急。
        self.assertIn('掉得最快', detail)
        self.assertIn('10 天用完', detail)

    def test_mixed_still_alerts(self):
        now = [{'uid': 'a', 'nickname': '涨的', 'remain': 800},
               {'uid': 'b', 'nickname': '掉的', 'remain': 700}]
        low = list(now)
        old = [{'uid': 'a', 'nickname': '涨的', 'remain': 700},
               {'uid': 'b', 'nickname': '掉的', 'remain': 750}]
        active, detail = self._alerts(now, low, old)['workbuddy_low_accounts']
        self.assertTrue(active, '还有一个在掉，就该继续报')
        self.assertIn('+100', detail)
        self.assertIn('-50', detail)

    def test_falling_accounts_keep_the_original_wording(self):
        now = [{'uid': 'a', 'nickname': '掉的', 'remain': 600}]
        low = list(now)
        old = [{'uid': 'a', 'nickname': '掉的', 'remain': 900}]
        active, detail = self._alerts(now, low, old)['workbuddy_low_accounts']
        self.assertTrue(active)
        self.assertIn('近 24 小时', detail)

    def test_no_history_means_no_verdict(self):
        """没有 24 小时前的快照时不判断 —— 不能拿最近一条冒充历史。"""
        now = [{'uid': 'a', 'nickname': 'ì', 'remain': 800}]
        active, _ = self._alerts(now, list(now), None)['workbuddy_low_accounts']
        self.assertTrue(active, '判不出来时宁可报，不可静默')

    def test_partial_rebound_is_not_all_rising(self):
        now = [{'uid': 'a', 'remain': 800}, {'uid': 'b', 'remain': 900}]
        for other in ([], [{'uid': 'b', 'remain': None}], [{'uid': 'b', 'remain': 900}]):
            with self.subTest(other=other):
                old = [{'uid': 'a', 'remain': 700}, *other]
                active, detail = self._alerts(now, now, old)['workbuddy_low_accounts']
                self.assertTrue(active)
                self.assertNotIn('都在回升', detail)

    def _snapshot_alerts(self, raw):
        row = _row([], [])
        row.update(raw=raw)
        with mock.patch.object(credit_watch, 'latest', return_value=row), \
                mock.patch.object(credit_watch, 'usage_credit_rate', return_value=None), \
                mock.patch.object(credit_watch, 'today_gain', return_value=None), \
                mock.patch.object(credit_watch, 'low_ratio_threshold', return_value=0.2):
            return {name: (active, detail)
                    for name, active, detail in credit_watch.workbuddy_alerts()}

    def test_unreadable_alert_recovers_only_with_complete_snapshot(self):
        body = {'accounts': [{'uid': 'a', 'remain': credit_watch.WB_LOW_ACCOUNT}],
                'accounts_ok': 1, 'accounts_reported': 1, 'accounts_failed': [], 'low_accounts': []}
        alerts = self._snapshot_alerts(json.dumps(body))
        self.assertFalse(alerts['workbuddy_credit_unreadable'][0])
        self.assertFalse(alerts['workbuddy_low_accounts'][0])
        for raw in ('{', 'null', '[]', '{}', '{"accounts_failed": []}',
                    json.dumps(dict(body, accounts_reported=2)),
                    json.dumps(dict(body, accounts_failed=None)),
                    json.dumps(dict(body, accounts=[{'remain': float('nan')}])),
                    json.dumps(dict(body, accounts=[{'remain': True}])),
                    json.dumps(dict(body, accounts=[{'remain': None}]))):
            with self.subTest(raw=raw):
                alerts = self._snapshot_alerts(raw)
                self.assertNotIn('workbuddy_credit_unreadable', alerts)
                self.assertNotIn('workbuddy_low_accounts', alerts)

    def test_partial_pool_cannot_clear_incident_when_all_visible_balances_rise(self):
        readable = [{'uid': 'a', 'remain': 500}]
        raw = {'accounts': readable, 'accounts_ok': 1, 'accounts_reported': 2,
               'accounts_failed': [{'error': 'HTTP 401'}], 'low_accounts': readable}
        with mock.patch.object(credit_watch, '_account_trend', return_value={'a': 100}):
            alerts = self._snapshot_alerts(json.dumps(raw))
        self.assertTrue(alerts['workbuddy_low_accounts'][0])
        self.assertTrue(alerts['workbuddy_credit_unreadable'][0])

    def test_duplicate_or_missing_identity_cannot_confirm_recovery(self):
        one = {'uid': 'a', 'remain': 650}
        for other in (one, {'remain': 650}, {'uid': '  ', 'remain': 650},
                      {'uid': ['invalid'], 'remain': 650}):
            with self.subTest(other=other):
                raw = {'accounts': [one, other], 'accounts_ok': 2, 'accounts_reported': 2,
                       'accounts_failed': [], 'low_accounts': [one]}
                with mock.patch.object(credit_watch, '_account_trend', return_value={'a': 10}):
                    alerts = self._snapshot_alerts(json.dumps(raw))
                self.assertTrue(alerts['workbuddy_low_accounts'][0])
                self.assertNotIn('workbuddy_credit_unreadable', alerts)

    def test_low_summary_must_match_balances_regardless_of_order(self):
        one, two = {'uid': 'a', 'remain': 650}, {'uid': 'b', 'remain': 700}
        before = [{'uid': 'b', 'remain': 500}, {'uid': 'a', 'remain': 600}]
        for lows in ([], None, [one], [one, one], [one, dict(two, remain=690)]):
            with self.subTest(lows=lows):
                self.assertTrue(self._alerts([one, two], lows, before)['workbuddy_low_accounts'][0])
        self.assertFalse(self._alerts([one, two], [two, one], before)['workbuddy_low_accounts'][0])

    def test_ambiguous_history_cannot_confirm_recovery(self):
        now = [{'uid': 'a', 'remain': 650}]
        old = [{'uid': 'a', 'remain': 700}, {'uid': 'a', 'remain': 600}]
        self.assertTrue(self._alerts(now, now, old)['workbuddy_low_accounts'][0])

    def test_legacy_snapshot_does_not_clear_partial_rebound(self):
        visible = [{'uid': 'a', 'remain': 500}]
        raw = {'accounts': visible, 'accounts_ok': 1, 'accounts_failed': [], 'low_accounts': visible}
        with mock.patch.object(credit_watch, '_account_trend', return_value={'a': 100}):
            alerts = self._snapshot_alerts(json.dumps(raw))
        self.assertTrue(alerts['workbuddy_low_accounts'][0])
        self.assertNotIn('workbuddy_credit_unreadable', alerts)

    def test_incident_survives_reload_until_complete_and_recovers_once(self):
        from server import notify, operational

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE operational_alerts(name TEXT PRIMARY KEY, since INTEGER, detail TEXT)')
        name = 'workbuddy_credit_unreadable'
        ok = {'accounts': [{'uid': 'a', 'remain': 1500}], 'accounts_ok': 1,
              'accounts_reported': 1, 'accounts_failed': [], 'low_accounts': []}

        def poll(snapshot):
            for key, (active, detail) in self._snapshot_alerts(json.dumps(snapshot)).items():
                operational.transition(key, active, detail)

        with mock.patch.object(operational, 'alerts', {}), \
                mock.patch.object(operational, '_alerts_loaded', False), \
                mock.patch.object(operational.db, 'transaction', return_value=conn), \
                mock.patch.object(operational.db, 'query', side_effect=conn.execute), \
                mock.patch.object(notify, 'dispatch') as dispatch:
            poll(dict(ok, accounts_reported=2, accounts_failed=[{'error': 'HTTP 401'}]))
            self.assertIn(name, operational.alerts)
            operational.alerts.clear()
            operational._alerts_loaded = False
            poll(dict(ok, accounts_reported=2))
            self.assertIn(name, operational.alerts)
            poll(ok)
            poll(ok)
            self.assertNotIn(name, operational.alerts)
            self.assertEqual(conn.execute('SELECT count(*) FROM operational_alerts').fetchone()[0], 0)
            self.assertEqual([call.args[:2] for call in dispatch.call_args_list],
                             [(name, True), (name, False)])

    def test_unreadable_hint_is_aggregate_and_omits_raw_errors(self):
        raw = {'accounts_failed': [{'error': 'HTTP 401: private-marker'},
                                   {'error': 'HTTP 4010: unrelated'},
                                   {'error': 'timeout'}], 'low_accounts': []}
        alerts = self._snapshot_alerts(json.dumps(raw))
        self.assertNotIn('workbuddy_low_accounts', alerts)
        active, detail = alerts['workbuddy_credit_unreadable']
        self.assertTrue(active)
        self.assertIn('其中 1 个收到 HTTP 401', detail)
        for fragment in ('private-marker', '4010', 'timeout'):
            self.assertNotIn(fragment, detail)

    def test_collector_retains_reported_count_when_rows_are_missing(self):
        rows = [{'ok': True, 'uid': 'a', 'size': 2000, 'remain': 1500},
                {'ok': True, 'uid': 'b', 'remain': None}]
        result = mock.Mock(returncode=0, stdout=json.dumps({'accounts': rows}).encode())
        with mock.patch.object(credit_watch, '_wb_container', return_value='synthetic'), \
                mock.patch.object(credit_watch.subprocess, 'run', return_value=result):
            snapshot = credit_watch._wb_pool_snapshot()
        self.assertEqual(snapshot['accounts_reported'], 2)
        self.assertEqual(snapshot['accounts_ok'], 1)
        alerts = self._snapshot_alerts(json.dumps(snapshot))
        self.assertNotIn('workbuddy_credit_unreadable', alerts)

    def test_trend_helper_reports_increases(self):
        row = _row([{'uid': 'a', 'remain': 800}, {'uid': 'b', 'remain': 900}],
                   [{'uid': 'a', 'remain': 800}])
        before = {'raw': json.dumps({'accounts': [{'uid': 'a', 'remain': 700},
                                                  {'uid': 'b', 'remain': 950}]})}
        with mock.patch.object(credit_watch, 'latest', return_value=row), \
                mock.patch.object(credit_watch.db, 'query_one',
                                  return_value=before):
            trend = credit_watch._account_trend('workbuddy')
        self.assertEqual(trend['a'], 100)
        self.assertEqual(trend['b'], -50)

    def test_trend_helper_is_silent_without_an_older_snapshot(self):
        row = _row([{'uid': 'a', 'remain': 800}], [{'uid': 'a', 'remain': 800}])
        with mock.patch.object(credit_watch, 'latest', return_value=row), \
                mock.patch.object(credit_watch.db, 'query_one',
                                  return_value=None):
            self.assertEqual(credit_watch._account_trend('workbuddy'), {})


if __name__ == '__main__':
    unittest.main()
