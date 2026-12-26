"""A single writer emits SSE comments while an owned upstream iterator is idle."""
from __future__ import annotations

import asyncio
import contextlib
import os

from .services.asyncwork import joined_task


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
                return
            finally:
                pending = None
            if interval > 0:
                tail = _stream_tail(tail, chunk)
            yield chunk
    finally:
        if pending is not None:
            pending.cancel()
            # Retain ownership until the source has run its cancellation cleanup.
            with contextlib.suppress(asyncio.CancelledError):
                await joined_task(pending)
        close = getattr(source, 'aclose', None)
        if close is not None:
            await close()
