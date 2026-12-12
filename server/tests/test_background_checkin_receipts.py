"""Sign-in income and receipts remain visible without an account-page refresh."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from server import config, credit_watch, db
from server.routers import stats
from server.services import wb2api


class BackgroundCheckinReceiptsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous_path = config.DB_PATH
        config.DB_PATH = Path(self.temp.name) / 'checkin.db'
        db._conn = None
        db.connect()
        credit_watch.ensure_schema()

    def tearDown(self):
        db._conn.close()
        db._conn = None
        config.DB_PATH = self.previous_path
        self.temp.cleanup()

    def capture(self, balance):
        row = {'platform': 'workbuddy', 'account': 'pool', 'plan': '7 accounts',
               'total': 14000, 'used': 7000, 'remain': 7 * balance,
               'accounts': [{'uid': f'{i:08x}-account', 'nickname': '', 'remain': balance}
                            for i in range(7)]}
        with mock.patch.object(credit_watch, '_snapshot_rows', return_value=[]), \
             mock.patch.object(credit_watch, '_wb_pool_snapshot', return_value=row), \
             mock.patch.object(credit_watch, 'sync_checkin_from_logs', return_value=0):
            credit_watch.capture_once()

    def test_seven_rewards_reach_income_without_manual_queries(self):
        self.capture(1000)
        self.capture(1100)
        self.capture(1000)  # Later inference cannot erase the morning's gains.
        self.capture(1000)  # Repeated samples cannot add them twice.
        flow = stats.credits_flow(days=1, realm=None, user={'role': 'admin'})
        self.assertEqual(flow['today']['income'], 700)
        self.assertEqual(db.task_log_stats()['total_credits'], 700)

    def test_receipts_keep_date_full_identity_and_idempotency(self):
        uid = '1234abcd-0000-0000-0000-000000000001'
        epoch = int(time.time())
        from datetime import datetime, timezone
        now = datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace('+00:00', 'Z')
        old = datetime.fromtimestamp(epoch - 86400, timezone.utc).isoformat().replace('+00:00', 'Z')
        text = f'{old} checkin account(1234abcd): ok\n{now} checkin account(1234abcd): ok\n'
        proc = subprocess.CompletedProcess([], 0, stdout=b'', stderr=text.encode())
        with mock.patch.object(credit_watch.subprocess, 'run', return_value=proc), \
             mock.patch.object(wb2api, 'list_auth_accounts', return_value=[{'uid': uid}]):
            self.assertEqual(credit_watch.sync_checkin_from_logs(container='fixture'), 1)
            self.assertEqual(credit_watch.sync_checkin_from_logs(container='fixture'), 0)
        rows = db.list_checkin_logs()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['uid'], uid)
        self.assertEqual(rows[0]['ts'], epoch)
        self.assertEqual(db.checkin_done_since(credit_watch._local_day_start()), {uid: epoch})

    def test_skipped_accounts_are_not_signed_in(self):
        uid = '1234abcd-0000-0000-0000-000000000001'
        text = f'checkin global(1234abcd): skip global account\n{uid} | global | SKIP | 100\n'
        proc = subprocess.CompletedProcess([], 0, stdout=text.encode(), stderr=b'')
        with mock.patch.object(credit_watch.subprocess, 'run', return_value=proc), \
             mock.patch.object(wb2api, 'list_auth_accounts', return_value=[{'uid': uid}]):
            self.assertEqual(credit_watch.sync_checkin_from_logs(container='fixture'), 0)
        self.assertEqual(db.list_checkin_logs(), [])
