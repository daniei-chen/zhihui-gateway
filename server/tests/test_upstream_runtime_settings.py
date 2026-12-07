from __future__ import annotations

import json
from unittest import mock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import config, db, deadline, security
from server.routers import settings
from server.services import upstreamruntime
from server.tests.authorization_test_support import IsolatedDataTestCase


class UpstreamRuntimeSettingsTest(IsolatedDataTestCase):
    def setUp(self):
        super().setUp()
        self.root = config.DATA_DIR / 'upstream'
        self.root.mkdir()
        self.config_file = self.root / 'config.json'
        self.config_file.write_text(json.dumps({
            'state_file': './data/state.json',
            'upstream': {'header_timeout_seconds': 80, 'attempt_timeout_seconds': 60},
        }), encoding='utf-8')
        self.original_config = self.config_file.read_bytes()
        self.enterContext(mock.patch.object(config, 'UPSTREAM_DIR', self.root))
        self.enterContext(mock.patch.object(config, 'UPSTREAM_CONFIG', self.config_file))
        self.enterContext(mock.patch.object(config, 'WB2API_MODE', 'native'))
        self.enterContext(mock.patch.object(security, 'audit'))
        self.enterContext(mock.patch.dict('os.environ', {'WB_UPSTREAM_TIMEOUT': '300',
            'WB_FIRST_BYTE_TIMEOUT_S': '240', 'WB_TOTAL_TIMEOUT_S': '300'}))
        deadline.invalidate_first_byte_timeout_cache()
        self.addCleanup(deadline.invalidate_first_byte_timeout_cache)
        app = FastAPI()
        app.include_router(settings.router)
        app.dependency_overrides[security.require_session_admin] = lambda: {'username': 'fixture', 'role': 'admin'}
        self.client = self.enterContext(TestClient(app))

    def test_save_refresh_clear_and_restore_publish_the_saved_value(self):
        route = '/api/settings/gateway-first-byte-timeout'
        response = self.client.put(route, json={'seconds': 180})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['effective_seconds'], 180)
        path = self.root / 'data' / 'zhihui-runtime.json'
        self.assertEqual(json.loads(path.read_text())['first_byte_timeout_seconds'], 180)
        deadline.invalidate_first_byte_timeout_cache()
        self.assertEqual(self.client.get(route).json()['configured_seconds'], 180)
        stamp = path.stat().st_mtime_ns
        upstreamruntime.sync()
        self.assertEqual(path.stat().st_mtime_ns, stamp, 'unchanged settings must not churn disk')
        response = self.client.put(route, json={'seconds': None})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['effective_seconds'], 240)
        self.assertIsNone(json.loads(path.read_text())['first_byte_timeout_seconds'])
        db.set_setting(deadline.FIRST_BYTE_TIMEOUT_SETTING, 90)
        upstreamruntime.sync()
        self.assertEqual(json.loads(path.read_text())['first_byte_timeout_seconds'], 90)
        self.assertEqual(self.config_file.read_bytes(), self.original_config)

    def test_write_failure_keeps_previous_saved_choice(self):
        self.client.put('/api/settings/gateway-first-byte-timeout', json={'seconds': 180})
        with mock.patch.object(upstreamruntime, '_atomic_write_json', side_effect=PermissionError):
            response = self.client.put('/api/settings/gateway-first-byte-timeout', json={'seconds': 90})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(db.get_setting(deadline.FIRST_BYTE_TIMEOUT_SETTING), 180)
        self.assertEqual(deadline.request_budgets().first_byte_s, 180)

    def test_strict_input_and_total_budget(self):
        for value in (True, '120', 29, 601, 1.5):
            response = self.client.put('/api/settings/gateway-first-byte-timeout', json={'seconds': value})
            self.assertEqual(response.status_code, 422, response.text)
        response = self.client.put('/api/settings/gateway-first-byte-timeout', json={'seconds': 600})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['effective_seconds'], 300)
        self.assertEqual(deadline.request_budgets(60).first_byte_s, 60)

    def test_docker_volume_and_native_absolute_path_mapping(self):
        self.config_file.write_text('{"state_file":"/app/data/state.json"}')
        with mock.patch.object(config, 'WB2API_MODE', 'docker'):
            self.assertEqual(upstreamruntime.override_path(), (self.root / 'data' / 'zhihui-runtime.json').resolve())
        external = config.DATA_DIR / 'native-data' / 'state.json'
        self.config_file.write_text(json.dumps({'state_file': str(external)}))
        self.assertEqual(upstreamruntime.override_path(), external.resolve().with_name('zhihui-runtime.json'))

    def test_readers_and_api_tokens_cannot_write(self):
        app = FastAPI()
        app.include_router(settings.router)
        for identity, token_id in (({'username': 'viewer', 'role': 'viewer'}, None),
                                   ({'username': 'api', 'role': 'admin'}, 42)):
            def current_user(request: Request):
                request.state.token_id = token_id
                return identity
            app.dependency_overrides[security.current_user] = current_user
            with TestClient(app) as client:
                response = client.put('/api/settings/gateway-first-byte-timeout', json={'seconds': 90})
            self.assertEqual(response.status_code, 403, response.text)
