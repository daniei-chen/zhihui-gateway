"""A string such as stream='false' must not trigger paid SSE generation."""
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI, Request

from server import config
from server.routers import anthropic, gateway, responses


class StreamFlagTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_protocols_reject_non_boolean_stream_before_dispatch(self):
        app = FastAPI()
        for router in (gateway.router, anthropic.router, responses.router):
            app.include_router(router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url='http://test') as client:
            for path in ('/v1/chat/completions', '/v2/chat/completions', '/v1/messages', '/v1/responses', '/responses'):
                for value in ('false', 'true', 0, 1, [], {}, [False]):
                    with self.subTest(path=path, value=value), \
                            mock.patch.object(config, 'http_client') as outbound, \
                            mock.patch.object(gateway, '_authorize', side_effect=AssertionError('must reject before authorization')):
                        response = await client.post(path, json={'model': 'glm-5.2', 'stream': value,
                            'messages': [{'role': 'user', 'content': 'synthetic'}],
                            'input': 'synthetic', 'max_tokens': 16})
                        self.assertEqual(response.status_code, 400, response.text)
                        self.assertEqual(response.json()['error']['code'], 'invalid_stream')
                        if path.endswith('/messages'):
                            self.assertEqual(response.json()['type'], 'error')
                        outbound.assert_not_called()

    async def test_boolean_null_and_omitted_stream_preserve_existing_semantics(self):
        app = FastAPI()

        @app.post('/inspect')
        async def inspect(request: Request):
            body, error = await gateway._read_json_body(request)
            return error if error is not None else {'stream': body.get('stream')}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            for body in ({}, {'stream': None}, {'stream': False}, {'stream': True}):
                with self.subTest(body=body):
                    response = await client.post('/inspect', json=body)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['stream'], body.get('stream'))


if __name__ == '__main__':
    unittest.main()
