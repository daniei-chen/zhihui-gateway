"""Exercise helper retirement with a live SSE response on private loopback ports."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from deploy import verify_rolling_streams as proof
from server import drain
from server.rollingrelay import StreamingRelay

OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
with mock.patch.object(sys, 'path', [str(OPS), *sys.path]):
    import host_adapter


class HelperStreamHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_helper_finishes_live_stream_while_main_accepts_new_requests(self):
        drain.reset_for_tests()
        self.addCleanup(drain.reset_for_tests)
        route = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'route.json'
        proof.atomic_json(route, {'epoch': 1, 'target': 'new'})
        self.enterContext(mock.patch.object(host_adapter, '_read_route',
            side_effect=lambda: json.loads(route.read_bytes())))

        calls = []
        release, started, busy = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finished = threading.Event()
        main = proof._Provider('old', release, calls, hold_seconds=0)
        helper = proof._Provider('new', release, calls, hold_seconds=0.05)

        async def helper_app(scope, receive, send):
            if scope['path'] == '/api/system/drain':
                # Use the same process-local counters as the streaming request.
                if scope['method'] == 'POST':
                    self.assertEqual(await Request(scope, receive).json(), {'action': 'begin'})
                    drain.begin(persist=False)
                await JSONResponse(drain.snapshot())(scope, receive, send)
                return
            await helper(scope, receive, send)
            finished.set()  # The provider's final ASGI send has returned.

        main_url = await self.enterAsyncContext(proof._http_server(main))
        helper_url = await self.enterAsyncContext(proof._http_server(drain.DrainMiddleware(helper_app)))
        relay = StreamingRelay({'old': main_url, 'new': helper_url}, route)
        self.addAsyncCleanup(relay.close)
        ingress = await self.enterAsyncContext(proof._http_server(relay))
        client = await self.enterAsyncContext(httpx.AsyncClient(trust_env=False, timeout=5))
        control = self.enterContext(httpx.Client(base_url=helper_url, trust_env=False, timeout=3))
        loop = asyncio.get_running_loop()

        def probe(action=None, *, port):
            # Map the host's logical helper port to this test's ephemeral listener.
            self.assertEqual(port, 7865)
            path = '/api/system/drain'
            response = (control.get(path) if action is None else
                        control.post(path, json={'action': action}))
            state = response.raise_for_status().json()
            if action is None and state['draining'] and state['total_in_flight']:
                loop.call_soon_threadsafe(busy.set)
            return state

        host = host_adapter.Host.__new__(host_adapter.Host)
        host._bound = mock.Mock()
        host.owned = mock.Mock()
        host.ingress = mock.Mock()
        host.permit = object()
        host._resume_ready = mock.Mock(return_value={'pid': 41})
        host._retry_ready = mock.Mock()
        host.identity = mock.Mock()
        host.identity.verify.return_value = {'pid': 42, 'start': 7}
        host.http = mock.Mock(drain=probe)
        host.systemd = mock.Mock()
        running = {'MainPID': '42', 'ActiveState': 'active', 'SubState': 'running',
                   'ControlGroup': '/system.slice/' + host_adapter.HELPER}
        stopped = {'MainPID': '0', 'ActiveState': 'inactive'}
        host.systemd.show.side_effect = lambda _: stopped if host.systemd.command.called else running

        def stop(command):
            self.assertTrue(finished.is_set())
            self.assertEqual(drain.total_in_flight(), 0)

        host.systemd.command.side_effect = stop
        stream = asyncio.create_task(proof._observe(client, ingress, 'long', 'new', True, started))
        retiring = None
        try:
            await asyncio.wait_for(started.wait(), 5)
            proof.atomic_json(route, {'epoch': 2, 'target': 'old'})
            retiring = asyncio.create_task(asyncio.to_thread(host.stop_helper, 'record', 'candidate'))
            await asyncio.wait_for(busy.wait(), 5)
            short = await proof._observe(client, ingress, 'short', 'old', False)
            self.assertTrue(short['terminal'])
            self.assertEqual(drain.in_flight(), {'inference_stream': 1})
            self.assertEqual(relay.snapshot()['active']['new'], 1)
            self.assertFalse(stream.done())
            self.assertFalse(retiring.done())
            host.systemd.command.assert_not_called()
        finally:
            release.set()
            tasks = [stream] if retiring is None else [stream, retiring]
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 8)

        retiring.result()
        result = stream.result()  # _observe verifies sequence, complete payload and [DONE].
        self.assertEqual(result['frames'], proof.FRAMES)
        self.assertTrue(result['terminal'])
        self.assertEqual([(c['id'], c['generation']) for c in calls],
                         [('long', 'new'), ('short', 'old')])
        self.assertEqual(relay.transport_errors, 0)
        host.systemd.command.assert_called_once_with(['stop', host_adapter.HELPER])
