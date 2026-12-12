"""Account recovery must clear alerts and avoid replaying completed sign-ins."""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from server import config, credit_watch, db, operational
from server.services import credentialrefresh, tencent, wb2api


UID = '1234abcd-0000-0000-0000-000000000001'
OTHER_UID = '8765dcba-0000-0000-0000-000000000002'


class WorkBuddyRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.previous = config.DB_PATH, config.AUTH_DIR, db._conn
        config.DB_PATH = self.root / 'manager.db'
        config.AUTH_DIR = self.root / 'auths'
        config.AUTH_DIR.mkdir()
        db._conn = None
        db.connect()
        credit_watch.ensure_schema()
        self.addCleanup(self.cleanup)
        for name, value in (('alerts', {}), ('_alerts_loaded', False)):
            patch = mock.patch.object(operational, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch('server.notify.dispatch')
        self.notifications = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(credit_watch, '_wb_container', return_value='fixture')
        patch.start()
        self.addCleanup(patch.stop)

    def cleanup(self):
        if db._conn is not None:
            db._conn.close()
        config.DB_PATH, config.AUTH_DIR, db._conn = self.previous
        self.temp.cleanup()

    def snapshot(self, raw, *, age=0, remain=5000):
        db.execute(
            'INSERT INTO platform_credit_snapshots'
            '(platform,account,plan,total,used,remain,captured_at,raw)'
            ' VALUES(?,?,?,?,?,?,?,?)',
            ('workbuddy', 'pool', 'fixture', 10000, 5000, remain,
             int(time.time()) - age, json.dumps(raw)))

    def evaluate(self):
        with mock.patch.object(credit_watch, 'usage_credit_rate', return_value=None):
            return {name: (active, detail)
                    for name, active, detail in credit_watch.workbuddy_alerts()}

    def record(self, uid, success, *, message='ok', code=0):
        db.add_checkin_log(uid, 'fixture', 'test', success, code, message)

    def account(self, uid=UID, *, expired=False):
        filename = 'workbuddy-' + uid + '.json'
        raw = {'account': {'uid': uid}, 'auth': {
            'accessToken': 'synthetic-access', 'refreshToken': 'synthetic-refresh',
            'expiresAt': int(time.time()) + (-60 if expired else 86400)},
            'proxy': 'synthetic-route', 'device_token': 'synthetic-device'}
        (config.AUTH_DIR / filename).write_text(json.dumps(raw), encoding='utf-8')
        return filename, raw

    def retry(self):
        with mock.patch.object(credit_watch.time, 'sleep'), \
             mock.patch.object(tencent, 'checkin', new_callable=mock.AsyncMock,
                               return_value=(0, '签到成功')) as checkin, \
             mock.patch.object(credit_watch.subprocess, 'run',
                               side_effect=AssertionError('must use original credentials')):
            result = credit_watch.checkin_retry_failed()
        return result, checkin

    def sync(self, text, accounts=None):
        proc = subprocess.CompletedProcess([], 0, text.encode(), b'')
        with mock.patch.object(credit_watch.subprocess, 'run', return_value=proc), \
             mock.patch.object(wb2api, 'list_auth_accounts',
                               return_value=accounts or [{'uid': UID}]):
            return credit_watch.sync_checkin_from_logs(container='fixture')

    def test_fresh_complete_snapshot_clears_persisted_unreadable_alert(self):
        self.snapshot({'accounts': [], 'accounts_ok': 0,
                       'accounts_failed': [{'uid': UID, 'nickname': 'fixture'}]}, remain=None)
        for name, (active, detail) in self.evaluate().items():
            operational.transition(name, active, detail)
        self.assertIn('workbuddy_credit_unreadable', operational.alerts)
        self.snapshot({'accounts': [{'uid': OTHER_UID, 'remain': 5000}],
                       'accounts_ok': 1, 'accounts_failed': [], 'low_accounts': []})
        for name, (active, detail) in self.evaluate().items():
            operational.transition(name, active, detail)
        self.assertNotIn('workbuddy_credit_unreadable', operational.alerts)
        operational.alerts.clear()
        operational._alerts_loaded = False
        operational._load_alerts()
        self.assertNotIn('workbuddy_credit_unreadable', operational.alerts)
        self.assertIsNone(db.query_one(
            'SELECT name FROM operational_alerts WHERE name=?', ('workbuddy_credit_unreadable',)))

    def test_incomplete_or_stale_snapshot_cannot_clear_account_alerts(self):
        healthy = {'accounts': [{'uid': UID, 'remain': 5000}],
                   'accounts_ok': 1, 'accounts_failed': [], 'low_accounts': []}
        for raw, age in ((healthy, 3 * credit_watch.TICK_SECONDS),
                         ({}, 0), ([], 0), ({**healthy, 'accounts_failed': 'invalid'}, 0),
                         ({**healthy, 'accounts': [], 'accounts_ok': 0}, 0)):
            with self.subTest(raw=raw, age=age):
                db.execute('DELETE FROM platform_credit_snapshots')
                self.snapshot(raw, age=age)
                alerts = self.evaluate()
                self.assertNotIn('workbuddy_credit_unreadable', alerts)
                self.assertNotIn('workbuddy_low_accounts', alerts)

    def test_failed_collection_preserves_failures_without_fabricating_zero_balance(self):
        payload = {'accounts': [{'uid': UID, 'ok': False, 'error': 'HTTP 401'}]}
        proc = subprocess.CompletedProcess([], 0, json.dumps(payload).encode(), b'')
        with mock.patch.object(credit_watch, '_wb_container', return_value='fixture'), \
             mock.patch.object(credit_watch.subprocess, 'run', return_value=proc):
            row = credit_watch._wb_pool_snapshot()
        self.assertIsNotNone(row)
        self.assertEqual(row['accounts_ok'], 0)
        self.assertIsNone(row['remain'])
        self.assertEqual(row['accounts_failed'][0]['uid'], UID)

    def test_invalid_numeric_balance_is_reported_as_unreadable(self):
        payload = {'accounts': [{'uid': UID, 'ok': True, 'remain': float('nan')},
                                {'uid': OTHER_UID, 'ok': True, 'remain': 5000}]}
        proc = subprocess.CompletedProcess([], 0, json.dumps(payload).encode(), b'')
        with mock.patch.object(credit_watch, '_wb_container', return_value='fixture'), \
             mock.patch.object(credit_watch.subprocess, 'run', return_value=proc):
            row = credit_watch._wb_pool_snapshot()
        self.assertEqual(row['remain'], 5000)
        self.assertEqual(row['accounts_ok'], 1)
        self.assertEqual(row['accounts_failed'][0]['uid'], UID)

    def test_partial_pool_read_cannot_clear_an_existing_pool_credit_alert(self):
        self.snapshot({'accounts': [{'uid': UID, 'remain': 5000}],
                       'accounts_ok': 1, 'accounts_total': 2,
                       'accounts_failed': [{'uid': OTHER_UID}], 'low_accounts': []})
        alerts = self.evaluate()
        self.assertNotIn('account_credits_workbuddy', alerts)
        self.assertNotIn('workbuddy_low_accounts', alerts)
        self.assertTrue(alerts['workbuddy_credit_unreadable'][0])

    def test_summary_counts_recovered_account_once_and_excludes_skips(self):
        self.record(UID[:8], False, message='temporary error', code=-1)
        self.record(UID, True)
        self.record(UID, True, message='今日已签到', code=10001)
        self.record(OTHER_UID, False, message='国际版无签到体系，已跳过', code=-2)
        summary = credit_watch.checkin_today_summary()
        self.assertEqual((summary['total'], summary['success'], summary['already'],
                          summary['failed']), (1, 0, 1, 0))

    def test_legacy_success_without_a_message_is_counted_and_does_not_retry(self):
        self.account()
        self.record(UID, True, message=None, code=None)
        summary = credit_watch.checkin_today_summary()
        self.assertEqual((summary['total'], summary['success'], summary['failed']), (1, 1, 0))
        self.assertEqual(credit_watch._checkin_recovery_targets(
            credit_watch._local_day_start(), failed_only=False), [])

    def test_retry_ignores_recovered_removed_and_disabled_accounts(self):
        self.account()
        self.account(OTHER_UID)
        self.record(OTHER_UID, True)
        self.record(UID[:8], False, code=-1)
        self.record(UID, True)
        self.record('deadbeef-0000-0000-0000-000000000003', False, code=-1)
        disabled = 'deadbeef-0000-0000-0000-000000000004'
        filename, _ = self.account(disabled)
        (config.AUTH_DIR / filename).rename(config.AUTH_DIR / (filename + '.disabled'))
        self.record(disabled, False, code=-1)
        result, checkin = self.retry()
        self.assertIsNone(result)
        checkin.assert_not_awaited()

    def test_retry_reads_original_file_preserves_route_and_records_full_uid(self):
        self.account()
        self.account(OTHER_UID)
        self.record(OTHER_UID, True)
        self.record(UID[:8], False, code=-1)
        result, checkin = self.retry()
        self.assertEqual((result['retried'], result['recovered']), (1, 1))
        payload = checkin.await_args.args[0]
        self.assertEqual(payload['uid'], UID)
        self.assertEqual(payload['proxy'], 'synthetic-route')
        self.assertEqual(payload['device_token'], 'synthetic-device')
        self.assertEqual(db.query_one(
            "SELECT uid FROM checkin_logs WHERE source='retry'")['uid'], UID)
        second, checkin = self.retry()
        self.assertIsNone(second)
        checkin.assert_not_awaited()

    def test_retry_refreshes_expired_credentials_through_existing_lease(self):
        filename, raw = self.account(expired=True)
        self.account(OTHER_UID)
        self.record(OTHER_UID, True)
        self.record(UID, False, code=-1)

        async def refresh(name, payload, directory):
            self.assertEqual((name, directory), (filename, config.AUTH_DIR))
            raw['auth'].update(accessToken='rotated-access', expiresAt=int(time.time()) + 86400)
            (directory / name).write_text(json.dumps(raw), encoding='utf-8')
            return True, 'ok', {'access_token': 'rotated-access'}

        with mock.patch.object(credentialrefresh, 'refresh', side_effect=refresh) as renewal:
            result, checkin = self.retry()
        renewal.assert_awaited_once()
        self.assertEqual(result['recovered'], 1)
        self.assertEqual(checkin.await_args.args[0]['access_token'], 'rotated-access')

    def test_sync_preserves_failure_then_success_and_deduplicates_replays(self):
        stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        text = (f'{stamp} checkin fixture({UID[:8]}): upstream soft_rate (http 429)\n'
                f'{stamp} checkin fixture({UID[:8]}): ok\n')
        self.assertEqual(self.sync(text), 2)
        self.assertEqual(self.sync(text), 0)
        summary = credit_watch.checkin_today_summary()
        self.assertEqual((summary['success'], summary['failed']), (1, 0))

    def test_dated_table_ignores_yesterday_and_accepts_today_after_failure(self):
        now = int(time.time())
        stamp = datetime.fromtimestamp(now, timezone.utc).isoformat().replace('+00:00', 'Z')
        old = datetime.fromtimestamp(now - 86400, timezone.utc).isoformat().replace('+00:00', 'Z')
        text = (f'{old} {UID} | fixture | OK | 100\n'
                f'{stamp} {UID} | fixture | AUTH_INVALID | -\n'
                f'{stamp} {UID} | fixture | ALREADY | 200\n')
        self.assertEqual(self.sync(text), 2)
        self.assertEqual(self.sync(text), 0)
        self.assertEqual(credit_watch.checkin_today_summary()['already'], 1)
        self.assertEqual(db.query_one(
            'SELECT COUNT(*) n FROM checkin_logs WHERE ts<?',
            (credit_watch._local_day_start(),))['n'], 0)

    def test_ambiguous_prefix_does_not_sign_in_either_account(self):
        collision = UID[:-1] + '9'
        stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        accounts = [{'uid': UID}, {'uid': collision}]
        self.assertEqual(self.sync(f'{stamp} checkin fixture({UID[:8]}): ok\n', accounts), 0)
        self.assertEqual(self.sync(f'{stamp} {UID} | fixture | OK | 100\n', accounts), 1)
        self.assertEqual(db.checkin_done_since(credit_watch._local_day_start()).keys(), {UID})

    def test_removed_full_uid_cannot_mark_a_different_account_with_the_same_prefix(self):
        removed = UID[:-1] + '9'
        stamp = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        self.assertEqual(self.sync(f'{stamp} checkin {removed}: ok\n'), 0)
        self.assertEqual(db.checkin_done_since(credit_watch._local_day_start()), {})

    def test_ambiguous_historical_short_success_does_not_exclude_current_account(self):
        self.account()
        removed = UID[:-1] + '9'
        self.record(UID[:8], True)
        self.record(removed, False, code=-1)
        targets = credit_watch._checkin_recovery_targets(
            credit_watch._local_day_start(), failed_only=False)
        self.assertEqual([account['uid'] for account in targets], [UID])
        self.assertEqual(credit_watch._checkin_recovery_targets(
            credit_watch._local_day_start(), failed_only=True), [])

    def test_retry_rechecks_after_grace_period(self):
        self.account()
        self.record(OTHER_UID, True)
        self.record(UID, False, code=-1)
        with mock.patch.object(credit_watch.time, 'sleep',
                               side_effect=lambda _: self.record(UID, True)), \
             mock.patch.object(tencent, 'checkin', new_callable=mock.AsyncMock) as checkin:
            self.assertIsNone(credit_watch.checkin_retry_failed())
        checkin.assert_not_awaited()

    def test_no_record_fallback_uses_original_credentials_in_approved_window(self):
        self.account()
        with mock.patch.object(db, 'hour_of', return_value=6), \
             mock.patch.object(tencent, 'checkin', new_callable=mock.AsyncMock,
                               return_value=(0, '签到成功')) as checkin:
            result = credit_watch.checkin_fallback()
            self.assertTrue(result['ran'])
            self.assertEqual(result['ok'], 1)
            self.assertIsNone(credit_watch.checkin_fallback())
        checkin.assert_awaited_once()

    def test_signin_recovery_does_not_run_without_the_existing_deployment(self):
        self.account()
        with mock.patch.object(credit_watch, '_wb_container', return_value=''), \
             mock.patch.object(db, 'hour_of', return_value=6), \
             mock.patch.object(tencent, 'checkin', new_callable=mock.AsyncMock) as checkin:
            self.assertIsNone(credit_watch.checkin_fallback())
            self.assertIsNone(credit_watch.checkin_retry_failed())
        checkin.assert_not_awaited()

    def test_revoked_session_does_not_dispatch_signin(self):
        self.account(expired=True)
        self.record(OTHER_UID, True)
        self.record(UID, False, code=-1)
        with mock.patch.object(credentialrefresh, 'refresh', new_callable=mock.AsyncMock,
                               return_value=(False, 'session revoked', {'session_revoked': True})):
            result, checkin = self.retry()
        self.assertEqual((result['retried'], result['still_failed']), (1, 1))
        checkin.assert_not_awaited()

    def test_api_calls_stay_serial_and_paced_after_one_account_fails(self):
        self.account()
        self.account(OTHER_UID)
        targets = credit_watch._checkin_recovery_targets(
            credit_watch._local_day_start(), failed_only=False)
        with mock.patch.object(tencent, 'checkin', new_callable=mock.AsyncMock,
                               side_effect=[RuntimeError('synthetic error'), (0, 'ok')]) as checkin, \
             mock.patch.object(asyncio, 'sleep', new_callable=mock.AsyncMock) as sleep:
            result = asyncio.run(credit_watch._run_checkin_recovery(targets, 'retry'))
        self.assertEqual((result['retried'], result['recovered'], result['still_failed']), (2, 1, 1))
        self.assertEqual(checkin.await_count, 2)
        sleep.assert_awaited_once()
        self.assertGreaterEqual(sleep.await_args.args[0], 1.0)


class AccountHttpIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def test_same_account_reuses_transport_and_different_accounts_do_not(self):
        auth = {'uid': UID, 'realm': 'cn', 'access_token': 'synthetic-a'}
        with mock.patch.object(config, 'account_proxy', return_value=None), \
             mock.patch.object(config, 'effective_http_proxy', return_value=''):
            first = tencent._account_http_client(auth)
            rotated = tencent._account_http_client({**auth, 'access_token': 'synthetic-new'})
            other = tencent._account_http_client({**auth, 'uid': OTHER_UID})
            global_account = tencent._account_http_client({**auth, 'realm': 'global'})
            try:
                self.assertEqual(first._transport.key, rotated._transport.key)
                self.assertNotEqual(first._transport.key, other._transport.key)
                self.assertNotEqual(first._transport.key, global_account._transport.key)
                self.assertNotIn(UID, repr(first._transport.key))
            finally:
                await asyncio.gather(*(client.aclose() for client in
                                       (first, rotated, other, global_account)))
                await config.close_clients()
