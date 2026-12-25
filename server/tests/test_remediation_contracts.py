import json
import sqlite3
import unittest
from pathlib import Path
import tempfile
import subprocess
import sys
import time
from unittest import mock

import httpx

from server import config, db, providerevents
from server.routers import gateway
from server.tests.test_rejection_retry_integration import RejectionRetryIntegrationTest


class ProviderCoverageTests(unittest.TestCase):
    """One in-memory evidence ledger per test, including alert persistence."""

    def setUp(self):
        from server import notify, operational
        from server.services import accountlog

        self.now = 1700000000
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(providerevents.SCHEMA + '''
            CREATE TABLE request_logs(id INTEGER PRIMARY KEY, ts INTEGER, request_id TEXT UNIQUE,
                status INTEGER, terminal_state TEXT, actual_platform TEXT, protocol TEXT);
            CREATE INDEX idx_logs_ts ON request_logs(ts);
            CREATE TABLE operational_alerts(name TEXT PRIMARY KEY, since INTEGER, detail TEXT);
        ''')
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(config, 'UPSTREAM_DIR', self.root))
        self.enterContext(mock.patch.dict(providerevents._last_collection,
                                          {'at': None, 'error': None}, clear=True))
        self.clock = self.enterContext(mock.patch.object(providerevents, 'time', wraps=time))
        self.clock.time.return_value = self.now
        self.enterContext(mock.patch.object(db, 'query_one',
                          side_effect=lambda sql, args=(): self.conn.execute(sql, args).fetchone()))
        self.enterContext(mock.patch.object(db, 'transaction', return_value=self.conn))
        self.enterContext(mock.patch.object(db, 'query', side_effect=self.conn.execute))
        self.enterContext(mock.patch.object(operational, 'alerts', {}))
        self.enterContext(mock.patch.object(operational, '_alerts_loaded', False))
        self.enterContext(mock.patch.object(accountlog.wb2api, 'read_container_logs',
                                            return_value=([], None)))
        self.dispatch = self.enterContext(mock.patch.object(notify, 'dispatch'))
        self.poll = accountlog._collect_once

    def request(self, i, *, age=120, platform='workbuddy', protocol='anthropic',
                status=200, terminal='completed', dispatched=True):
        self.conn.execute('INSERT INTO request_logs VALUES(NULL,?,?,?,?,?,?)',
                          (self.now - age, f'gap-{i}', status, terminal, platform, protocol))
        if dispatched:
            self.conn.execute('INSERT INTO provider_dispatches_v2 VALUES(?,?,?)',
                              (f'dispatch-{i}', f'gap-{i}', self.now - age - 1))

    def event(self, i, **changes):
        value = dict(event='workbuddy_provider_attempt_v2', request_id=f'gap-{i}',
                     dispatch_id=f'dispatch-{i}', rotation=1, provider_attempt=1,
                     phase='headers', ts=self.now-120, account_uid='private-account',
                     model='synthetic', realm='cn', path='/v2/chat/completions', status=200)
        value.update(changes)
        return value

    def test_fresh_poll_without_events_must_not_mask_dispatch_gap(self):
        for i in range(5):
            self.request(i)
        self.assertEqual(providerevents.collect(), 0)
        health = providerevents.health()
        self.assertTrue(health['fresh'])
        self.assertTrue(health['collector_ok'])
        self.assertEqual(health['conflicts'], 0)
        self.assertFalse(health['ok'])
        self.assertEqual(health['coverage']['sampled'], 5)
        self.assertEqual(health['coverage']['matched'], 0)
        self.assertEqual(health['coverage']['state'], 'missing')

    def test_idle_grace_and_ineligible_requests(self):
        for i, options in enumerate((dict(age=89), dict(age=901), dict(platform='trae'),
                                     dict(protocol='http'), dict(status=503),
                                     dict(terminal='client_cancelled'), dict(dispatched=False))):
            self.request(i, **options)
        self.poll()
        self.assertEqual(providerevents.health()['coverage']['state'], 'idle')
        self.request(10, age=90, protocol='responses')
        self.request(11, age=900, protocol='openai')
        self.poll()
        health = providerevents.health()
        self.assertTrue(health['ok'])
        self.assertEqual(health['coverage']['state'], 'insufficient')
        self.assertEqual(health['coverage']['sampled'], 2)
        self.dispatch.assert_not_called()

    def test_retries_rotations_and_mismatched_ids(self):
        from server import operational
        for i in range(5):
            self.request(i)
        self.conn.execute('INSERT INTO provider_dispatches_v2 VALUES(?,?,?)',
                          ('retry', 'gap-0', self.now-110))
        for event in (self.event(0), self.event(0, dispatch_id='retry'),
                      self.event(0, provider_attempt=2), self.event(0, rotation=2),
                      self.event(1, dispatch_id='dispatch-2'), self.event(3, request_id='foreign')):
            self.assertTrue(providerevents.record(event))
        self.poll()
        coverage = providerevents.health()['coverage']
        self.assertEqual((coverage['sampled'], coverage['matched'], coverage['state']),
                         (5, 1, 'partial'))
        self.assertNotIn('private-account', json.dumps(coverage))
        self.assertFalse(providerevents.health()['ok'])
        self.assertIn('1/5', operational.alerts['provider_evidence_missing']['detail'])
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[:2], ('provider_evidence_missing', True))

    def test_only_success_headers_for_the_same_dispatch_can_recover_coverage(self):
        from server import operational
        name = 'provider_evidence_missing'
        for i in range(5):
            self.request(i)
        self.poll()
        for i in range(5):
            for phase, status, attempt in [('sending', 0, 1), ('transport_unknown', 0, 1),
                                           ('headers', 503, 2), ('headers', 302, 3),
                                           ('headers', 199, 4)]:
                self.assertTrue(providerevents.record(self.event(
                    i, phase=phase, status=status, provider_attempt=attempt)))
            self.assertTrue(providerevents.record(self.event(i, dispatch_id=f'other-{i}')))
        self.poll()
        self.assertIn(name, operational.alerts)
        self.assertEqual(providerevents.health()['coverage']['matched'], 0)
        for i in range(5):
            event = self.event(i, rotation=2, status=299 if i == 4 else 200)
            self.assertTrue(providerevents.record(event))
            self.assertTrue(providerevents.record(event))
            self.poll()
            self.assertEqual(providerevents.health()['coverage']['matched'], i + 1)
            self.assertEqual(name in operational.alerts, i < 4)
        self.assertEqual([call.args[:2] for call in self.dispatch.call_args_list],
                         [(name, True), (name, False)])

    def test_limit_applies_to_latest_dispatched_requests_only(self):
        for i in range(129):
            self.request(i)
        # The oldest id at this timestamp has evidence, the next 128 do not.
        self.assertTrue(providerevents.record(self.event(0)))
        for i in range(129, 260):
            self.request(i, age=100, dispatched=False)
        self.poll()
        coverage = providerevents.health()['coverage']
        self.assertEqual((coverage['sampled'], coverage['matched'], coverage['state']),
                         (128, 0, 'missing'))
        self.assertTrue(providerevents.record(self.event(128)))
        self.assertEqual(providerevents.health()['coverage']['matched'], 1)

    def test_query_error_never_recovers_a_missing_event_incident(self):
        from server import operational
        for i in range(5):
            self.request(i)
        self.poll()
        with mock.patch.object(providerevents, '_request_coverage',
                               side_effect=sqlite3.OperationalError('private-query-text')):
            self.poll()
            health = providerevents.health()
        self.assertFalse(health['ok'])
        self.assertIsNone(health['coverage'])
        self.assertTrue(health['fresh'])
        self.assertTrue(health['collector_ok'])
        self.assertIn('覆盖率暂时无法查询', operational.alerts['provider_evidence']['detail'])
        self.assertNotIn('Nones', str(self.dispatch.call_args_list))
        self.assertIn('provider_evidence_missing', operational.alerts)
        self.assertNotIn('private-query-text', json.dumps(health))
        self.assertNotIn('private-query-text', str(self.dispatch.call_args_list))
        self.assertNotIn(('provider_evidence_missing', False),
                         [call.args[:2] for call in self.dispatch.call_args_list])

    def test_gap_survives_idle_and_partial_then_late_files_recover_once(self):
        from server import operational
        for i in range(5):
            self.request(i)
        self.poll()
        self.poll()
        name = 'provider_evidence_missing'
        self.assertIn(name, operational.alerts)
        operational.alerts.clear()
        operational._alerts_loaded = False
        self.clock.time.return_value = self.now + 901
        self.poll()
        self.assertIn(name, operational.alerts)
        events = self.root / 'data/provider-events-v2'
        events.mkdir(parents=True, mode=0o700)
        for i in range(5, 10):
            self.request(i, age=120-901)
            (events / f'dispatch-{i}-01-01-headers.json').write_text(
                json.dumps(self.event(i, ts=self.now+781)), encoding='utf8')
            if i == 5:
                for j in range(10, 14):
                    self.request(j, age=120-901)
                self.assertEqual(self.poll(), 1)
                self.assertIn(name, operational.alerts)
        for i in range(10, 14):
            (events / f'dispatch-{i}-01-01-headers.json').write_text(
                json.dumps(self.event(i, ts=self.now+781)), encoding='utf8')
        self.assertEqual(self.poll(), 8)
        self.poll()
        self.assertNotIn(name, operational.alerts)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM operational_alerts').fetchone()[0], 0)
        self.assertEqual([call.args[:2] for call in self.dispatch.call_args_list],
                         [(name, True), (name, False)])
        self.assertNotIn('private-account', str(self.dispatch.call_args_list))


class RemediationContracts(RejectionRetryIntegrationTest):
    def test_all_protocols_share_system_compatibility_and_preserve_user_text(self):
        pattern = 'You are a coding agent running in the Codex CLI'
        replacement = 'You are a coding agent, running in the Codex CLI'
        db.set_setting('prompt_defuse_rules', [[pattern, replacement]])
        routes = (
            ('chat/completions', {'messages': [{'role': 'system', 'content': pattern}, {'role': 'user', 'content': pattern}], 'max_tokens': 16}),
            ('responses', {'instructions': pattern, 'input': pattern, 'max_output_tokens': 16}),
            ('messages', {'system': pattern, 'messages': [{'role': 'user', 'content': pattern}], 'max_tokens': 16}),
        )
        for route, request in routes:
            with self.subTest(route=route):
                captured = []

                def provider(sent):
                    captured.append(json.loads(sent.content))
                    return httpx.Response(200, json={'id': 'test', 'model': 'm', 'choices': [
                        {'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
                        'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'credit': 0.01}})

                with mock.patch.object(gateway.config, 'http_client', lambda *args, **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider))):
                    result = self.c.post('/v1/' + route, headers={'Authorization': 'Bearer ' + self.key}, json=dict(request, model='m'))
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual([message['content'] for message in captured[0]['messages'] if message['role'] == 'system'], [replacement])
                self.assertEqual([message['content'] for message in captured[0]['messages'] if message['role'] == 'user'], [pattern])

    def test_unsupported_responses_semantics_fail_before_provider(self):
        cases = ({'previous_response_id': 'resp_previous'}, {'background': True}, {'parallel_tool_calls': False},
                 {'tools': [{'type': 'function', 'name': 'read', 'parameters': {'type': 'object'}, 'strict': True}]})
        for extra in cases:
            with self.subTest(extra=extra), mock.patch.object(gateway.config, 'http_client', side_effect=AssertionError('no spend')):
                result = self.c.post('/v1/responses', headers={'Authorization': 'Bearer ' + self.key},
                                     json=dict(model='m', input='question', **extra))
                self.assertEqual(result.status_code, 400, result.text)
                self.assertTrue(result.json()['error']['code'].startswith('unsupported_'))

    def test_durable_provider_identity_never_collides_across_dispatches(self):
        value = {'event': 'workbuddy_provider_attempt_v2', 'request_id': 'execution-1', 'dispatch_id': 'dispatch-1',
                 'rotation': 1, 'provider_attempt': 1, 'phase': 'sending', 'ts': int(time.time()),
                 'account_uid': 'synthetic-account', 'model': 'm', 'realm': 'cn', 'path': '/v2/chat/completions', 'status': 0}
        self.assertTrue(providerevents.record(value))
        self.assertTrue(providerevents.record(value))
        second = dict(value, dispatch_id='dispatch-2')
        self.assertTrue(providerevents.record(second))
        report = providerevents.report('execution-1')
        self.assertEqual(report['attempt_count'], 2)
        self.assertEqual(report['attempt_source'], 'provider_attempt_events_v2')
        self.assertIn('legacy_attempt_events', report)
        conflict = dict(value, account_uid='different-account')
        self.assertFalse(providerevents.record(conflict))
        self.assertEqual(db.query_one('SELECT COUNT(*) count FROM provider_evidence_conflicts_v2')['count'], 1)

    def test_collector_imports_only_complete_atomic_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = root / 'data/provider-events-v2'
            events.mkdir(parents=True)
            value = {'event': 'workbuddy_provider_attempt_v2', 'request_id': 'atomic-execution', 'dispatch_id': 'atomic-dispatch',
                     'rotation': 1, 'provider_attempt': 1, 'phase': 'sending', 'ts': int(time.time()),
                     'account_uid': 'synthetic', 'model': 'm', 'realm': 'cn', 'path': '/v2/chat/completions', 'status': 0}
            (events / '.provider-incomplete.tmp').write_bytes(b'{')
            path = events / 'atomic-dispatch-01-01-sending.json'
            path.write_text(json.dumps(value))
            with mock.patch.object(gateway.config, 'UPSTREAM_DIR', root):
                self.assertEqual(providerevents.collect(), 1)
                self.assertEqual(providerevents.collect(), 0)
                self.assertEqual(providerevents.report('atomic-execution')['attempt_count'], 1)

    def test_collector_quarantines_invalid_event_and_continues(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = root / 'data/provider-events-v2'
            events.mkdir(parents=True)
            invalid = {'event': 'workbuddy_provider_attempt_v2', 'request_id': 'quarantine-execution',
                       'dispatch_id': 'bad-dispatch', 'rotation': 1, 'provider_attempt': 1,
                       'phase': 'headers', 'ts': int(time.time()), 'account_uid': 'synthetic',
                       'model': 'bad\nmodel', 'realm': 'cn', 'path': '/v2/chat/completions', 'status': 200}
            valid = dict(invalid, dispatch_id='good-dispatch', model='m')
            (events / 'bad-dispatch-01-01-headers.json').write_text(json.dumps(invalid))
            (events / 'good-dispatch-01-01-headers.json').write_text(json.dumps(valid))
            with mock.patch.object(config, 'UPSTREAM_DIR', root):
                self.assertEqual(providerevents.collect(), 1)
                self.assertEqual(providerevents.report('quarantine-execution')['attempt_count'], 1)
            self.assertEqual(len(list((events / 'rejected').rglob('bad-dispatch-01-01-headers.json'))), 1)

    def test_collector_retains_bounded_event_with_unknown_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = root / 'data/provider-events-v2'
            events.mkdir(parents=True)
            value = {'event': 'workbuddy_provider_attempt_v2', 'request_id': 'unknown-model-execution',
                     'dispatch_id': 'unknown-model-dispatch', 'rotation': 1, 'provider_attempt': 1,
                     'phase': 'sending', 'ts': int(time.time()), 'account_uid': 'synthetic',
                     'model': '', 'realm': 'cn', 'path': '/v2/chat/completions', 'status': 0}
            (events / 'unknown-model-dispatch-01-01-sending.json').write_text(json.dumps(value))
            with mock.patch.object(config, 'UPSTREAM_DIR', root):
                self.assertEqual(providerevents.collect(), 1)
                self.assertEqual(providerevents.report('unknown-model-execution')['attempt_count'], 1)

    def test_upstream_audit_scalar_redacts_credentials(self):
        from server.routers.settings import _audit_scalar_value
        self.assertEqual(_audit_scalar_value('api_key', 'synthetic-secret'), '<configured>')
        self.assertEqual(_audit_scalar_value('device_token', 'synthetic-secret'), '<configured>')
        self.assertNotIn('synthetic-password', _audit_scalar_value(
            'upstream_url', 'https://user:synthetic-password@example.invalid/v1'))

    def test_provider_evidence_health_is_unknown_until_a_collection_sample(self):
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(config, 'UPSTREAM_DIR', Path(temporary)), \
                mock.patch.dict(providerevents._last_collection,
                                {'at': None, 'error': None}, clear=True):
            before = providerevents.health()
            self.assertFalse(before['ok'])
            self.assertFalse(before['fresh'])
            self.assertIsNone(before['collection_age_seconds'])
            providerevents.collect()
            after = providerevents.health()
            self.assertTrue(after['fresh'])
            self.assertEqual(after['collection']['error'], None)
            providerevents._last_collection['at'] = int(time.time()) - providerevents.COLLECTION_STALE_SECONDS - 1
            stale = providerevents.health()
            self.assertFalse(stale['fresh'])
            self.assertFalse(stale['ok'])


    def test_recent_human_session_required_without_sliding_extension(self):
        from fastapi import HTTPException
        from server import security
        for stamp in (None, int(time.time()) - 901, int(time.time()) + 10):
            with self.subTest(stamp=stamp), self.assertRaises(HTTPException):
                security.require_recent_session_admin(None, {'_session_auth_at': stamp})
        user = {'_session_auth_at': int(time.time())}
        self.assertIs(security.require_recent_session_admin(None, user), user)

    def test_main_financial_connection_is_full_synchronous(self):
        self.assertEqual(db.query_one('PRAGMA synchronous')[0], 2)

    def test_full_wal_commits_survive_process_crash_without_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / 'synthetic.db'
            program = """import os,sqlite3,sys
connection=sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('PRAGMA synchronous=FULL')
connection.execute('PRAGMA wal_autocheckpoint=0')
connection.execute('CREATE TABLE receipts(id INTEGER PRIMARY KEY,amount INTEGER)')
connection.executemany('INSERT INTO receipts VALUES(?,?)',[(number,number*7)for number in range(100)])
connection.commit()
os._exit(23)
"""
            result = subprocess.run([sys.executable, '-B', '-c', program, str(database)], timeout=15)
            self.assertEqual(result.returncode, 23)
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute('SELECT COUNT(*),SUM(amount) FROM receipts').fetchone(), (100, 34650))
                self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_budget_resolution_rejects_admin_token(self):
        from server import tokensvc
        token = tokensvc.create_token('financial-token-refusal', 'admin', None, 'admin')['token']
        response = self.c.post('/api/budgets/synthetic-request/resolve', headers={'Authorization': 'Bearer ' + token},
                               json={'tokens': 0, 'credit': 0, 'reason': 'synthetic valid reason', 'evidence': 'synthetic valid evidence'})
        self.assertEqual(response.status_code, 403, response.text)
