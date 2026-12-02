"""Model discovery must preserve rejections and bound upstream work."""
import asyncio
import gzip
import json
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI

from server import config, deadline
from server.routers import gateway
from server.upstreambody import BoundedTransport


class ModelDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = {'id': 37, 'models': [], 'realm': '', 'platforms': ['workbuddy']}
        self.records = mock.AsyncMock()
        self.app = FastAPI()
        self.app.include_router(gateway.router)
        self.patches = [
            mock.patch.object(gateway, '_authorize', return_value=(self.key, '127.0.0.1', None)),
            mock.patch.object(gateway, '_upstream_for', return_value=({'base_url': 'http://synthetic.invalid', 'api_key': ''}, None)),
            mock.patch.object(gateway, '_upstream_headers_async', new=mock.AsyncMock(return_value={})),
            mock.patch.object(gateway, '_record_async', new=self.records),
            mock.patch.object(gateway, '_drop_models_outside_catalog', new=mock.AsyncMock(side_effect=lambda value, key: value)),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def request(self, respond):
        transport = httpx.MockTransport(respond)

        def factory(*args, **kwargs):
            outbound = (BoundedTransport(transport, config.GATEWAY_MAX_RESPONSE_MB * 1024**2)
                        if kwargs.get('bounded_response') else transport)
            return httpx.AsyncClient(transport=outbound, trust_env=False)

        with mock.patch.object(config, 'http_client', side_effect=factory):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test') as client:
                return await client.get('/v1/models')

    async def test_json_rejection_retains_status_code_delay_and_request_id(self):
        response = await self.request(lambda request: httpx.Response(429, json={
            'error': {'code': 'pool_throttled', 'message': 'synthetic rate limit'}},
            headers={'Retry-After': '17', 'x-request-id': 'synthetic-upstream-id'}))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers.get('retry-after'), '17')
        error = response.json()['error']
        self.assertEqual(error['code'], 'pool_throttled')
        self.assertEqual(error['retry_after_seconds'], 17)
        self.assertEqual(response.json()['upstream_request_id'], 'synthetic-upstream-id')
        self.records.assert_awaited_once()
        self.assertEqual(self.records.call_args.args[4], 429)
        self.assertTrue(self.records.call_args.args[9])

    async def test_non_json_rejection_is_not_rewritten_as_502_or_logged_twice(self):
        response = await self.request(lambda request: httpx.Response(503,
            text='<html>synthetic maintenance</html>', headers={'Retry-After': '9'}))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers.get('retry-after'), '9')
        self.assertIsInstance(response.json()['error']['message'], str)
        self.records.assert_awaited_once()
        self.assertEqual(self.records.call_args.args[4], 503)

    async def test_large_error_body_keeps_the_rejection_and_delay(self):
        response = await self.request(lambda request: httpx.Response(429,
            stream=httpx.ByteStream(b'x' * 131072), headers={'Retry-After': '23'}))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers.get('retry-after'), '23')
        self.assertEqual(response.json()['error']['code'], 'upstream_error_body_too_large')
        self.assertLess(len(response.content), 4096)
        self.records.assert_awaited_once()

    async def test_malformed_success_is_an_explicit_failure_with_one_record(self):
        for payload in ({'error': {'message': 'not a catalogue'}}, {'data': None}, [], None):
            with self.subTest(payload=payload):
                self.records.reset_mock()
                response = await self.request(lambda request: httpx.Response(200,
                    content=json.dumps(payload).encode()))
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.json()['error']['code'], 'upstream_invalid_body')
                self.records.assert_awaited_once()
                self.assertEqual(self.records.call_args.args[4], 502)

    async def test_invalid_json_is_only_recorded_as_a_failure(self):
        response = await self.request(lambda request: httpx.Response(200, content=b'<html>not JSON</html>'))
        self.assertEqual(response.status_code, 502)
        self.records.assert_awaited_once()
        self.assertEqual(self.records.call_args.args[4], 502)

    async def test_empty_catalogue_and_provider_metadata_remain_valid(self):
        for items in ([], [{'id': 'glm-5.2', 'custom_capability': 'kept'}]):
            with self.subTest(items=items):
                response = await self.request(lambda request: httpx.Response(200,
                    json={'object': 'list', 'data': items, 'source': 'synthetic'}))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['source'], 'synthetic')
                self.assertEqual([row['id'] for row in response.json()['data']], [row['id'] for row in items])

    async def test_compressed_catalogue_cannot_expand_past_response_budget(self):
        raw = json.dumps({'data': [{'id': 'glm-5.2', 'description': 'a' * (2 * 1024**2)}]}).encode()
        with mock.patch.object(config, 'GATEWAY_MAX_RESPONSE_MB', 1):
            response = await self.request(lambda request: httpx.Response(200,
                stream=httpx.ByteStream(gzip.compress(raw)), headers={'Content-Encoding': 'gzip'}))
        self.assertEqual(response.status_code, 502)
        self.records.assert_awaited_once()


class CatalogueDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_trickling_catalogue_has_a_total_deadline_and_closes_stream(self):
        closed = asyncio.Event()

        class TricklingBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    yield b' '
                    await asyncio.sleep(0.005)

            async def aclose(self):
                closed.set()

        def factory(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=TricklingBody())))

        with mock.patch.object(config, 'http_client', side_effect=factory), \
                mock.patch.object(gateway, '_upstream_headers_async', new=mock.AsyncMock(return_value={})):
            with self.assertRaises(deadline.BudgetExceeded):
                await gateway._fetch_model_catalogue({'base_url': 'http://synthetic.invalid'}, timeout=0.03)
        self.assertTrue(closed.is_set())

    async def test_trickling_rejection_keeps_status_and_closes_instead_of_hanging(self):
        closed = asyncio.Event()

        class TricklingError(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    yield b' '
                    await asyncio.sleep(0.005)

            async def aclose(self):
                closed.set()

        def factory(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
                httpx.Response(429, stream=TricklingError(), headers={'Retry-After': '11'})))

        with mock.patch.object(config, 'http_client', side_effect=factory), \
                mock.patch.object(gateway, '_upstream_headers_async', new=mock.AsyncMock(return_value={})):
            response = await gateway._fetch_model_catalogue({'base_url': 'http://synthetic.invalid'}, timeout=0.03)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers['retry-after'], '11')
        self.assertEqual(response.json()['error']['code'], 'upstream_error_body_timeout')
        self.assertTrue(closed.is_set())


if __name__ == '__main__':
    unittest.main()
