"""A single writer emits SSE comments while an owned upstream iterator is idle."""
from __future__ import annotations

import asyncio
import os

import anyio

from . import drain, observability
from .services.asyncwork import joined_task


# Leave room inside ManagedStreamingResponse's six-second iterator budget.
_CLEANUP_TIMEOUT = 5.0
_late_tasks = set()


def _reap(task):
    _late_tasks.discard(task)
    if not task.cancelled():
        task.exception()


def _track(task, release):
    # Keep one request lease across the read and close, including handoff.
    _late_tasks.add(task)

    def finished(done):
        try:
            _reap(done)
        finally:
            release()

    task.add_done_callback(finished)


async def _late_read(source, pending):
    # Start the owner now, so Runner.close() includes it in its shutdown
    # snapshot even when the read only unwinds on a second cancellation.
    while not pending.done():
        try:
            await asyncio.wait({pending})
        except asyncio.CancelledError:
            pending.cancel()
    _reap(pending)
    await _cleanup(source, None)


async def _cleanup(source, pending):
    closing = None
    try:
        with anyio.move_on_after(_CLEANUP_TIMEOUT, shield=True) as scope:
            if pending is not None:
                pending.cancel()
                # A read may already have ended (including EOF or an error)
                # while the writer was sending a heartbeat. Just consume it.
                await asyncio.wait({pending})
                _reap(pending)
                pending = None
            close = getattr(source, 'aclose', None)
            if close is not None:
                closing = asyncio.ensure_future(close())
                await asyncio.shield(closing)
    except BaseException:
        observability.mark_cleanup_unconfirmed()
        raise
    finally:
        if scope.cancel_called:
            observability.mark_cleanup_unconfirmed()
        if pending is not None:
            _track(asyncio.create_task(_late_read(source, pending)), drain.retain_stream())
        elif closing is not None and not closing.done():
            closing.cancel()
            _track(closing, drain.retain_stream())
        elif closing is not None:
            _reap(closing)


# A final LF ends an empty line only after LF, or as part of CRLF after
# LF or CR. A trailing CR may still pair with the next chunk's first LF.
_EMPTY_LINE_ENDINGS = (b'\n\n', b'\n\r\n', b'\r\r\n')


def _stream_tail(previous: bytes, chunk: bytes | memoryview | str) -> bytes:
    # Slice before converting so even a large event needs only a tiny suffix.
    end = chunk[-3:]
    return (previous + (end.encode() if isinstance(end, str) else bytes(end)))[-3:]


def interval_seconds():
    try:
        value = int(os.environ.get('WB_SSE_HEARTBEAT_SECONDS', '15'))
    except ValueError:
        return 15.0
    return float(value) if value == 0 or 1 <= value <= 60 else 15.0


async def comments(iterator, *, interval=None):
    interval = interval_seconds() if interval is None else interval
    source = iterator.__aiter__()
    pending = None
    eof = False
    tail = b'\n\n'  # The stream starts at an event boundary.
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(anext(source))
            if interval > 0 and tail.endswith(_EMPTY_LINE_ENDINGS):
                done, _ = await asyncio.wait({pending}, timeout=interval)
                if not done:
                    yield b': keepalive\n\n'
                    continue
            else:
                await asyncio.wait({pending})
            try:
                chunk = pending.result()
            except StopAsyncIteration:
                eof = True
                return
            finally:
                pending = None
            if interval > 0:
                tail = _stream_tail(tail, chunk)
            yield chunk
    finally:
        try:
            # Repeated Task.cancel() must not interrupt either cleanup step.
            await joined_task(asyncio.create_task(_cleanup(source, pending)))
        except (Exception, asyncio.CancelledError):
            # Keep the original read error, cancellation or GeneratorExit.
            if eof:
                raise
