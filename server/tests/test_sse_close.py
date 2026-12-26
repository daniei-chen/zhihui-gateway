"""SSE read ownership at send, disconnect and cleanup boundaries."""
import asyncio
import unittest
from unittest import mock

from starlette.requests import ClientDisconnect

from server import drain, observability, sseheartbeat


class _Source:
    def __init__(self, read, close=None):
        self.read = mock.AsyncMock(side_effect=read)
        self.aclose = mock.AsyncMock(side_effect=close)

    def __aiter__(self):
        return self

    def __anext__(self):
        return self.read()


class SSECloseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = observability.RequestAudit('sse-close', '/stream', 'POST', 'openai', 0.0)
        token = observability.current.set(self.state)
        self.addCleanup(observability.current.reset, token)

    async def test_heartbeat_send_fails_after_read_finishes(self):
        self.enterContext(mock.patch.object(sseheartbeat, 'interval_seconds', return_value=.001))
        for outcome in (StopAsyncIteration(), RuntimeError('upstream'), asyncio.CancelledError()):
            with self.subTest(outcome=type(outcome).__name__):
                self.state.portal_cleanup_unconfirmed = False
                release, finished = asyncio.Event(), asyncio.Event()
                send_error = BrokenPipeError('heartbeat send')

                async def read():
                    asyncio.current_task().add_done_callback(lambda _: finished.set())
                    await release.wait()
                    raise outcome

                async def send(message):
                    if message['type'] == 'http.response.start':
                        return
                    self.assertEqual(message['body'], b': keepalive\n\n')
                    # Let the owned read settle while comments() is suspended at yield.
                    # Waiting on its callback leaves the result for the owner to consume.
                    release.set()
                    await finished.wait()
                    raise send_error

                source = _Source(read)
                cleanup = mock.AsyncMock()
                response = observability.ManagedStreamingResponse(
                    source, media_type='text/event-stream', cleanup=cleanup)
                scope = {'type': 'http', 'asgi': {'spec_version': '2.4'}}
                async with asyncio.timeout(5):
                    with self.assertRaises(ClientDisconnect) as caught:
                        await response(scope, mock.AsyncMock(), send)
                self.assertIs(caught.exception.__context__, send_error)
                source.read.assert_awaited_once_with()
                source.aclose.assert_awaited_once_with()
                cleanup.assert_awaited_once_with()
                self.assertFalse(self.state.portal_cleanup_unconfirmed)

    async def test_asgi_23_disconnect_joins_read_and_shields_close(self):
        self.enterContext(mock.patch.object(sseheartbeat, 'interval_seconds', return_value=0))
        started = asyncio.Event()
        actions = []

        async def read():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                actions.append('read stopped')

        async def close():
            actions.append('closing')
            await asyncio.sleep(0)  # A checkpoint inside Starlette's cancelled task group.
            actions.append('closed')

        async def cleanup():
            actions.append('cleanup')

        async def receive():
            await started.wait()
            return {'type': 'http.disconnect'}

        source = _Source(read, close)
        response = observability.ManagedStreamingResponse(
            source, media_type='text/event-stream', cleanup=cleanup)
        scope = {'type': 'http', 'asgi': {'spec_version': '2.3'}}
        async with asyncio.timeout(5):
            await response(scope, receive, mock.AsyncMock())
        self.assertEqual(actions, ['read stopped', 'closing', 'closed', 'cleanup'])
        self.assertFalse(getattr(self.state, 'portal_cleanup_unconfirmed', False))

    async def test_read_error_survives_close_failure(self):
        primary = RuntimeError('read failed')
        source = _Source(primary, ValueError('close failed'))
        iterator = sseheartbeat.comments(source, interval=0)
        with self.assertRaises(RuntimeError) as caught:
            await anext(iterator)
        self.assertIs(caught.exception, primary)
        await iterator.aclose()
        source.aclose.assert_awaited_once_with()
        self.assertTrue(getattr(self.state, 'portal_cleanup_unconfirmed', False))

    async def test_clean_eof_propagates_close_failure(self):
        failure = ValueError('close failed')
        source = _Source(StopAsyncIteration(), failure)
        with self.assertRaises(ValueError) as caught:
            await anext(sseheartbeat.comments(source, interval=0))
        self.assertIs(caught.exception, failure)
        source.aclose.assert_awaited_once_with()
        self.assertTrue(getattr(self.state, 'portal_cleanup_unconfirmed', False))

    async def test_close_timeout_marks_audit_and_preserves_read_error(self):
        self.enterContext(mock.patch.object(sseheartbeat, '_CLEANUP_TIMEOUT', .01))
        primary = RuntimeError('read failed')
        release = asyncio.Event()
        source = _Source(primary, release.wait)
        try:
            async with asyncio.timeout(5):
                with self.assertRaises(RuntimeError) as caught:
                    await anext(sseheartbeat.comments(source, interval=0))
        finally:
            release.set()
        self.assertIs(caught.exception, primary)
        source.aclose.assert_awaited_once_with()
        self.assertTrue(getattr(self.state, 'portal_cleanup_unconfirmed', False))

    async def test_overdue_read_defers_close_until_it_stops(self):
        initial = drain.total_in_flight()
        self.enterContext(mock.patch.object(sseheartbeat, '_CLEANUP_TIMEOUT', .01))
        loop = asyncio.get_running_loop()
        errors = []
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda _, context: errors.append(context['message']))
        reading, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        actions = []

        async def read():
            reading.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                actions.append('read stopped')
                raise RuntimeError('late read failure')

        async def close():
            self.assertEqual(drain.total_in_flight(), initial + 1)
            actions.append('closed')
            closed.set()

        source = _Source(read, close)
        iterator = sseheartbeat.comments(source, interval=0)
        async with asyncio.timeout(5):
            task = asyncio.create_task(anext(iterator))
            await reading.wait()
            task.cancel()
            try:
                # Wait without forwarding the test's watchdog cancellation to the reader.
                await asyncio.wait({task})
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(getattr(self.state, 'portal_cleanup_unconfirmed', False))
                source.aclose.assert_not_called()
                self.assertEqual(drain.total_in_flight(), initial + 1)
            finally:
                release.set()
            await closed.wait()
            await iterator.aclose()
            while drain.total_in_flight() != initial:
                await asyncio.sleep(0)
        self.assertEqual(drain.total_in_flight(), initial)
        self.assertEqual(actions, ['read stopped', 'closed'])
        source.aclose.assert_awaited_once_with()
        self.assertEqual(errors, [])

    async def test_middleware_counts_one_stream_through_overdue_read_and_close(self):
        await self._check_stream_drain(cancel_cleanup=False)

    async def test_cancelling_background_cleanup_keeps_live_close_counted(self):
        await self._check_stream_drain(cancel_cleanup=True)

    async def _check_stream_drain(self, *, cancel_cleanup):
        self.enterContext(mock.patch.object(sseheartbeat, 'interval_seconds', return_value=0))
        self.enterContext(mock.patch.object(sseheartbeat, '_CLEANUP_TIMEOUT', .01))
        reading, release_read = asyncio.Event(), asyncio.Event()
        closing, release_close = asyncio.Event(), asyncio.Event()
        close_cancelled, closed = asyncio.Event(), asyncio.Event()
        counts = {}
        one_stream = {'inference_stream': 1}
        owner = None

        async def read():
            reading.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release_read.wait()
                raise

        async def close():
            counts['closing'] = drain.in_flight()
            closing.set()
            try:
                await release_close.wait()
            except asyncio.CancelledError:
                close_cancelled.set()
                await release_close.wait()
            counts['close finishing'] = drain.in_flight()
            closed.set()

        def start_close():
            # Capture the caller before it schedules the aclose awaitable.
            nonlocal owner
            owner = asyncio.current_task()
            return close()

        async def cleanup():
            counts['response cleanup'] = drain.in_flight()

        source = _Source(read)
        source.aclose = mock.Mock(side_effect=start_close)
        response = observability.ManagedStreamingResponse(
            source, media_type='text/event-stream', cleanup=cleanup)
        app = drain.DrainMiddleware(response)
        scope = {'type': 'http', 'method': 'POST', 'path': '/v1/chat/completions',
                 'asgi': {'spec_version': '2.4'}}
        async with asyncio.timeout(5):
            request = asyncio.create_task(app(scope, mock.AsyncMock(), mock.AsyncMock()))
            try:
                await reading.wait()
                request.cancel()
                await asyncio.wait({request})
                with self.assertRaises(asyncio.CancelledError):
                    await request
                source.aclose.assert_not_called()
                counts['overdue read'] = drain.in_flight()
                if cancel_cleanup:
                    # Only the explicit cancel should interrupt this close.
                    self.enterContext(mock.patch.object(sseheartbeat, '_CLEANUP_TIMEOUT', 60))
                release_read.set()
                await closing.wait()
                if cancel_cleanup:
                    self.assertTrue(owner.cancel())
                else:
                    await close_cancelled.wait()
                # Let the cleanup task's completion callbacks run while aclose is blocked.
                await asyncio.wait({owner})
                self.assertFalse(closed.is_set())
                self.assertEqual(drain.in_flight(), one_stream)
            finally:
                release_read.set()
                release_close.set()
            await closed.wait()
            await drain.wait_until_drained(1, interval=0)
        self.assertEqual(drain.total_in_flight(), 0)
        stages = ('response cleanup', 'overdue read', 'closing', 'close finishing')
        self.assertEqual(counts, dict.fromkeys(stages, one_stream))
        source.aclose.assert_called_once_with()

    async def test_second_cancel_during_close_preserves_first_and_closes_once(self):
        reading, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        closed = asyncio.Event()

        async def read():
            reading.set()
            await asyncio.Event().wait()

        async def close():
            closing.set()
            await release.wait()
            closed.set()

        source = _Source(read, close)
        iterator = sseheartbeat.comments(source, interval=0)
        async with asyncio.timeout(5):
            task = asyncio.create_task(anext(iterator))
            await reading.wait()
            task.cancel('first')
            await closing.wait()
            task.cancel('second')
            release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
            self.assertTrue(closed.is_set())
            await iterator.aclose()
            await iterator.aclose()
        self.assertEqual(caught.exception.args, ('first',))
        source.aclose.assert_awaited_once_with()
        self.assertFalse(getattr(self.state, 'portal_cleanup_unconfirmed', False))


class SSERunnerExitTest(unittest.TestCase):
    def test_runner_shutdown_joins_close_after_overdue_read(self):
        reading = asyncio.Event()
        actions, errors = [], []

        async def read():
            reading.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                actions.append('cancel requested')
                try:
                    # Only Runner.close() delivers the second cancellation.
                    async with asyncio.timeout(5):
                        await asyncio.Future()
                finally:
                    actions.append('read stopped')

        async def close():
            actions.append('closing')
            await asyncio.sleep(.05)
            actions.append('closed')

        source = _Source(read, close)

        async def cancel_stream():
            async with asyncio.timeout(5):
                iterator = sseheartbeat.comments(source, interval=0)
                task = asyncio.create_task(anext(iterator))
                await reading.wait()
                task.cancel()
                await asyncio.wait({task})
                with self.assertRaises(asyncio.CancelledError):
                    await task

        with asyncio.Runner() as runner:
            loop = runner.get_loop()
            loop.set_exception_handler(lambda _, context: errors.append(context['message']))
            # Shorten only the read cancellation budget. Let aclose run normally.
            with mock.patch.object(sseheartbeat, '_CLEANUP_TIMEOUT', .01):
                runner.run(cancel_stream())
            self.assertEqual(actions, ['cancel requested'])
            source.aclose.assert_not_called()
            self.assertEqual(drain.in_flight(), {'inference_stream': 1})

        self.assertEqual(actions, ['cancel requested', 'read stopped', 'closing', 'closed'])
        source.aclose.assert_called_once_with()
        source.aclose.assert_awaited_once_with()
        self.assertFalse(sseheartbeat._late_tasks)
        self.assertEqual(drain.in_flight(), {})
        self.assertFalse(asyncio.all_tasks(loop))
        self.assertEqual(errors, [])
