import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import httpx

from deploy.cohort_rollout import atomic_json
from server import rollingrelay
from server.rollingrelay import StreamingRelay, RouteError


class BytesBody(httpx.AsyncByteStream):
    def __init__(self, content): self.content = content
    async def __aiter__(self): yield self.content


class RelayTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'route.json'
        atomic_json(self.path, {'epoch': 1, 'target': 'old'})
        self.calls = []
        async def provider(request):
            self.calls.append((request.url, request.headers, await request.aread()))
            return httpx.Response(200, stream=BytesBody(b'data: [DONE]\n\n'),
                headers={'content-type': 'text/event-stream'})
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        self.relay = StreamingRelay({'old': 'http://127.0.0.1:10001', 'new': 'http://127.0.0.1:10002'},
                                     self.path, client=self.client)
        self.addAsyncCleanup(self.relay.close)

    async def request(self, path='/v1/chat/completions', body=b'{}', headers=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.relay), base_url='http://ingress') as client:
            return await client.post(path, content=body, headers=headers)

    async def test_route_switch_changes_only_subsequent_requests(self):
        self.assertEqual((await self.request()).status_code, 200)
        atomic_json(self.path, {'epoch': 2, 'target': 'new'})
        self.assertEqual((await self.request()).status_code, 200)
        self.assertEqual([call[0].port for call in self.calls], [10001, 10002])
        self.assertEqual(self.relay.snapshot()['active'], {'old': 0, 'new': 0})

    async def test_route_accepts_root_owned_group_readable_contract(self):
        if __import__('os').name != 'posix':
            self.skipTest('POSIX ownership contract')
        self.path.chmod(0o640)
        self.assertEqual(self.relay.route(), 'old')

    async def test_payload_credentials_and_correlation_pass_through_exactly(self):
        body = b'{"port":11128,"content":"fixture\\n"}'
        response = await self.request(body=body, headers={'Authorization': 'Bearer synthetic',
                                                       'X-Request-ID': 'fixture-correlation'})
        self.assertEqual(response.content, b'data: [DONE]\n\n')
        self.assertEqual(self.calls[0][2], body)
        self.assertEqual(self.calls[0][1]['authorization'], 'Bearer synthetic')
        self.assertEqual(self.calls[0][1]['x-request-id'], 'fixture-correlation')

    async def test_disconnect_during_upload_returns_without_response_or_forwarding(self):
        receive = mock.AsyncMock(side_effect=[
            {'type': 'http.request', 'body': b'partial', 'more_body': True},
            {'type': 'http.disconnect'},
        ])
        send = mock.AsyncMock()
        await self.relay({'type': 'http', 'path': '/v1/chat/completions', 'method': 'POST'}, receive, send)
        send.assert_not_awaited()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.relay.accepted, 0)
        self.assertEqual(self.relay.buffered_body_bytes, 0)
        self.assertEqual(self.relay.snapshot()['active'], {'old': 0, 'new': 0})
        self.assertEqual((await self.request()).status_code, 200)

    async def test_partial_upload_counts_toward_capacity_and_cancellation_releases_it(self):
        waiting = asyncio.Event()

        async def partial_body():
            yield b'1234'
            waiting.set()
            await asyncio.Future()

        request = asyncio.create_task(self.request(body=partial_body()))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertEqual(self.relay.buffered_body_bytes, 4)
            with mock.patch.object(rollingrelay, 'MAX_TOTAL_BUFFERED_BODY', 6):
                result = await self.request(body=b'abc')
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.json()['error']['code'], 'relay_capacity_exceeded')
            self.relay.maximum = 1
            self.assertEqual((await self.request()).status_code, 503)
            self.assertEqual(self.calls, [])
        finally:
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertEqual(self.relay.buffered_body_bytes, 0)
        self.assertEqual(self.relay.snapshot()['active'], {'old': 0, 'new': 0})
        self.assertEqual((await self.request()).status_code, 200)

    async def test_configured_relay_limit_stays_within_the_shared_buffer_budget(self):
        with self.assertRaisesRegex(ValueError, 'invalid_relay_body_limit'):
            StreamingRelay({'old': 'http://127.0.0.1:10001'}, self.path,
                           max_body_bytes=rollingrelay.MAX_TOTAL_BUFFERED_BODY + 1)
        relay = StreamingRelay({'old': 'http://127.0.0.1:10001'}, self.path,
                               client=self.client, max_body_bytes=4)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay), base_url='http://ingress') as client:
            path = '/v1/chat/completions'
            self.assertEqual((await client.post(path, content=b'1234')).status_code, 200)
            self.assertEqual((await client.post(path, content=b'12345')).status_code, 413)
        self.assertEqual(relay.buffered_body_bytes, 0)
        self.assertEqual(len(self.calls), 1)

    async def test_supplier_refusal_is_never_rewritten_or_retried(self):
        async def rejection(request):
            self.calls.append(request.url)
            return httpx.Response(400, stream=BytesBody(b'{"code":11128}'), headers={'content-type': 'application/json'})
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(rejection))
        result = await self.request()
        self.assertEqual((result.status_code, result.content), (400, b'{"code":11128}'))
        self.assertEqual(len(self.calls), 1)

    async def test_uncertain_transport_is_one_send_and_one_502(self):
        async def fail(request):
            self.calls.append(request.url)
            raise httpx.ReadError('synthetic accepted disconnect')
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        result = await self.request()
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json()['error']['code'], 'relay_upstream_transport_uncertain')
        self.assertEqual(len(self.calls), 1)

    async def test_unknown_target_missing_or_stale_route_never_uses_fallback(self):
        for route in ({'epoch': 2, 'target': 'external'}, {'epoch': 0, 'target': 'old'},
                      {'epoch': True, 'target': 'old'}):
            atomic_json(self.path, route)
            self.assertEqual((await self.request()).status_code, 503)
        self.path.unlink()
        self.assertEqual((await self.request()).status_code, 503)
        self.assertEqual(self.calls, [])

    async def test_same_epoch_cannot_select_another_target(self):
        await self.request()
        atomic_json(self.path, {'epoch': 1, 'target': 'new'})
        self.assertEqual((await self.request()).status_code, 503)
        self.assertEqual(len(self.calls), 1)

    async def test_public_port_has_no_control_or_management_api(self):
        for path in ('/snapshot', '/api/users', '/api/system/update', '/__relay/route'):
            self.assertEqual((await self.request(path)).status_code, 404)
        self.assertEqual(self.calls, [])

    async def test_declared_backend_cannot_be_external_url_or_credentials(self):
        for address in ('https://127.0.0.1:1', 'http://example.com:80',
                        'http://secret@127.0.0.1:80', 'http://127.0.0.1:1/path'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                StreamingRelay({'bad': address}, self.path)

    async def test_long_stream_keeps_its_original_backend_through_switch(self):
        started, release = asyncio.Event(), asyncio.Event()
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: first\n\n'
                started.set()
                await release.wait()
                yield b'data: [DONE]\n\n'
        async def slow(request):
            self.calls.append(request.url)
            return httpx.Response(200, stream=Body())
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
        first = asyncio.create_task(self.request())
        await started.wait()
        self.assertEqual(self.relay.snapshot()['active']['old'], 1)
        atomic_json(self.path, {'epoch': 2, 'target': 'new'})
        self.assertEqual(self.relay.route(), 'new')
        self.assertEqual(self.calls[0].port, 10001)
        with self.assertRaisesRegex(RouteError, 'still_owns'):
            await self.relay.close()
        release.set()
        self.assertIn(b'[DONE]', (await first).content)
        self.assertEqual(self.relay.snapshot()['active']['old'], 0)

    async def test_retry_transfers_the_active_owner_to_the_backend_actually_serving(self):
        started, finish = asyncio.Event(), asyncio.Event()
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await finish.wait()
                yield b'data: [DONE]\n\n'
        async def provider(request):
            self.calls.append(request.url)
            if len(self.calls) == 1:
                atomic_json(self.path, {'epoch': 2, 'target': 'new'})
                raise httpx.ConnectError('synthetic predecessor stopped', request=request)
            return httpx.Response(200, stream=Body())
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        with mock.patch.object(rollingrelay, 'STARTUP_RETRY_DELAY', 0):
            operation = asyncio.create_task(self.request())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(self.relay.snapshot()['active'], {'old': 0, 'new': 1})
            finally:
                finish.set()
                result = await operation
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.relay.snapshot()['active'], {'old': 0, 'new': 0})

    async def test_switch_during_upload_transfers_owner_before_a_failed_send(self):
        observed = []

        async def body():
            yield b'first'
            observed.append((self.relay.active.copy(), self.relay.buffered_body_bytes))
            atomic_json(self.path, {'epoch': 2, 'target': 'new'})
            yield b'last'

        async def fail(request):
            observed.append((self.relay.active.copy(), self.relay.buffered_body_bytes))
            self.calls.append((request.url.port, await request.aread()))
            raise httpx.ReadError('response interrupted', request=request)

        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        response = await self.request(body=body())
        self.assertEqual(observed, [({'old': 1, 'new': 0}, 5), ({'old': 0, 'new': 1}, 9)])
        self.assertEqual(self.calls, [(10002, b'firstlast')])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.relay.transport_errors, 1)
        self.assertEqual(self.relay.active, {'old': 0, 'new': 0})
        self.assertEqual(self.relay.buffered_body_bytes, 0)

    async def test_incomplete_upload_times_out_and_releases_admission_and_memory(self):
        async def body():
            yield b'partial'
            await asyncio.Event().wait()
        with mock.patch('server.config.GATEWAY_BODY_IDLE_TIMEOUT_S', 0.03):
            response = await asyncio.wait_for(self.request(body=body()), 1)
        self.assertEqual(response.status_code, 408)
        self.assertEqual(response.json()['error']['code'], 'request_body_idle_timeout')
        self.assertEqual(self.relay.buffered_body_bytes, 0)
        self.assertEqual(sum(self.relay.active.values()), 0)
        self.assertEqual(self.calls, [])

    async def test_trickling_maintenance_response_has_one_deadline_and_is_closed(self):
        closed = asyncio.Event()
        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    yield b' '
                    await asyncio.sleep(0.01)
            async def aclose(self):
                closed.set()
        async def provider(request):
            self.calls.append(request.url)
            return httpx.Response(503, headers={'retry-after': '1'}, stream=Trickle())
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        with mock.patch.object(rollingrelay, 'ERROR_INSPECTION_TIMEOUT_S', 0.04):
            result = await asyncio.wait_for(self.request(), 1)
        self.assertEqual(result.status_code, 502)
        self.assertTrue(closed.is_set())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sum(self.relay.active.values()), 0)

    async def test_inspected_response_closes_the_original_transport_stream(self):
        closed = asyncio.Event()
        class Refusal(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"error":{"code":"gateway_capacity_exceeded"}}'
            async def aclose(self):
                closed.set()
        async def provider(request):
            return httpx.Response(503, headers={'retry-after': '1'}, stream=Refusal())
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        self.assertEqual((await self.request()).status_code, 503)
        self.assertTrue(closed.is_set())

    async def test_repeated_cancel_joins_socket_close_before_releasing_owner(self):
        began, closing, close_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        class SlowClose(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: first\n\n'
                began.set()
                await asyncio.Event().wait()
            async def aclose(self):
                closing.set()
                await close_done.wait()
        async def provider(request):
            self.calls.append(request.url)
            return httpx.Response(200, stream=SlowClose())
        await self.client.aclose()
        self.relay.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        events = asyncio.Queue()
        await events.put({'type': 'http.request', 'body': b'{}', 'more_body': False})
        async def receive(): return await events.get()
        async def send(message): pass
        operation = asyncio.create_task(self.relay({'type': 'http', 'path': '/v1/chat/completions',
            'method': 'POST', 'headers': []}, receive, send))
        await began.wait()
        await events.put({'type': 'http.disconnect'})
        await closing.wait()
        operation.cancel()
        await asyncio.sleep(0.02)
        self.assertEqual(self.relay.snapshot()['active']['old'], 1)
        self.assertFalse(operation.done())
        close_done.set()
        await asyncio.gather(operation, return_exceptions=True)
        self.assertEqual(self.relay.snapshot()['active']['old'], 0)
        self.assertEqual(len(self.calls), 1)


class RelayUnitContractTest(unittest.TestCase):
    def test_service_uses_fixed_uid_handoff_for_numeric_host_identity(self):
        unit = (Path(__file__).parents[2] / 'deploy' / 'rolling-relay.service').read_text()
        self.assertIn('User=root', unit)
        self.assertIn('Group=root', unit)
        self.assertIn('/usr/bin/setpriv --reuid=10001 --regid=10001 --clear-groups', unit)
        self.assertIn('--no-new-privs --inh-caps=-all --ambient-caps=-all', unit)
        self.assertIn('CapabilityBoundingSet=CAP_SETUID CAP_SETGID', unit)
        self.assertNotIn('User=10001', unit)
        self.assertNotIn('NoNewPrivileges=yes', unit)

    def test_nginx_relay_locations_inherit_gateway_admission_contract(self):
        deploy = Path(__file__).parents[2] / 'deploy'
        config = (deploy / 'rolling-relay-nginx.conf').read_text()
        snippet = (deploy / 'nginx' / 'zh-relay-inference.location.conf').read_text()
        self.assertEqual(rollingrelay.MAX_BUFFERED_BODY, 64 * 1024 * 1024)
        self.assertIn('client_max_body_size 64m;', snippet)
        paths = ('/v1/chat/completions', '/v2/chat/completions', '/v1/responses',
                 '/responses', '/v1/messages', '/v1/messages/count_tokens', '/v1/models')
        for path in paths:
            with self.subTest(path=path):
                start = config.index(f'location = {path} {{')
                end = config.find('\nlocation = ', start + 1)
                block = config[start:] if end < 0 else config[start:end]
                self.assertIn('client_max_body_size 64m;', block)
                self.assertIn('include /etc/nginx/snippets/zhihui-gateway-admission.location.conf;', block)
                self.assertNotIn('proxy_request_buffering off;', block)
