"""Exercise account filtering and latency summaries against real isolated logs."""
from __future__ import annotations

import time
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, security
from server.routers import accounts, logs
from server.tests.authorization_test_support import IsolatedDataTestCase


class WorkBuddyAccountDiagnosticsTest(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(accounts.router)
        app.include_router(logs.router)
        app.dependency_overrides[security.current_user] = lambda: {'username': 'fixture', 'role': 'admin'}
        self.client = self.enterContext(TestClient(app))
        self.enterContext(mock.patch.object(accounts, '_group', return_value={'id': None}))
        self.enterContext(mock.patch.object(accounts, '_group_dir', return_value=config.DATA_DIR))
        self.enterContext(mock.patch.object(accounts.wb2api, 'list_auth_accounts', return_value=[
            {'uid': 'abcd1234-full-uid', 'nickname': 'Current name', 'realm': 'cn'},
            {'uid': 'efab5678-full-uid', 'nickname': 'Global name', 'realm': 'global'},
            {'uid': 'feed9876-full-uid', 'nickname': 'Few samples', 'realm': 'cn'},
        ]))

    def record(self, label, latency, **overrides):
        fields = {'ts': int(time.time()), 'account': label, 'first_token_ms': latency,
                  'actual_platform': 'workbuddy', 'realm': 'cn', 'status': 200}
        fields.update(overrides)
        db.add_request_log(**fields)

    def test_account_filter_treats_wildcards_literally_and_preserves_pagination(self):
        self.record('Name_%(abcd1234)', 100)
        self.record('name-anything(abcd1234)', 200)
        response = self.client.get('/api/logs', params={'account': 'NAME_%', 'size': 1}).json()
        self.assertEqual(response['total'], 1)
        self.assertEqual(response['items'][0]['account'], 'Name_%(abcd1234)')
        self.assertEqual(self.client.get('/api/logs', params={'account': "' OR 1=1 --"}).json()['total'], 0)
        response = self.client.get('/api/logs', params={'account': 'abcd1234', 'size': 1, 'page': 2}).json()
        self.assertEqual(response['total'], 2)
        self.assertEqual(response['items'][0]['first_token_ms'], 100)

    def test_slow_summary_uses_current_names_and_excludes_other_realms_and_platforms(self):
        labels = ['Old name(abcd1234)', 'abcd1234-full-uid', 'abcd1234', 'uid=abcd1234']
        for i in range(100):
            self.record(labels[i % len(labels)], (i + 1) * 100)
        for i in range(19):
            self.record('Few samples(feed9876)', 99999)
        for extras in ({'actual_platform': 'qoder'}, {'actual_platform': None},
                       {'realm': 'global'}, {'ts': int(time.time()) - 25 * 3600}):
            for _ in range(25):
                self.record('Old name(abcd1234)', 999999, **extras)
        response = self.client.get('/api/accounts/slow', params={'realm': 'cn'})
        self.assertEqual(response.status_code, 200, response.text)
        summary = response.json()
        self.assertEqual(summary['eligible_accounts'], 2)
        self.assertEqual(summary['items'], [{
            'uid8': 'abcd1234', 'nickname': 'Current name', 'samples': 100,
            'p50_ms': 5100, 'p95_ms': 9600, 'p99_ms': 10000, 'max_ms': 10000,
        }])
        self.assertEqual(self.client.get('/api/accounts/slow', params={'realm': 'global'}).json()['items'], [])

    def test_missing_and_invalid_latency_never_invents_a_sample(self):
        for latency in [None, -1, 'invalid'] * 10:
            self.record('Old name(abcd1234)', latency)
        response = self.client.get('/api/accounts/slow').json()
        self.assertEqual(response['items'], [])
        self.assertEqual(self.client.get('/api/accounts/slow', params={'realm': 'other'}).status_code, 400)
        self.assertEqual(self.client.get('/api/accounts/slow', params={'hours': 169}).status_code, 422)
