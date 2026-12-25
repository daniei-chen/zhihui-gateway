"""Bounded canonical JSON bytes shared by all inference protocol adapters."""
from __future__ import annotations

import json

_CHUNK = 65536


class TooLarge(ValueError):
    pass


class Invalid(ValueError):
    pass


def encode(payload: dict, limit: int, *, reserve=None) -> bytes:
    if type(limit) is not int or limit <= 0:
        raise ValueError('positive wire-body limit required')
    output = bytearray()
    pending = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))

    def flush():
        if pending:
            if reserve is not None:
                reserve(len(output) + len(pending))
            output.extend(pending)
            pending.clear()

    def append(raw):
        if len(output) + len(pending) + len(raw) > limit:
            raise TooLarge('serialized inference body exceeds its limit')
        # Most iterencode fragments are keys, separators or small scalar values.
        # A full block must still be reserved immediately, before the next fragment.
        if len(raw) < _CHUNK - len(pending):
            pending.extend(raw)
            return
        offset = 0
        while offset < len(raw):
            take = min(_CHUNK - len(pending), len(raw) - offset)
            pending.extend(raw[offset:offset + take])
            offset += take
            if len(pending) == _CHUNK:
                flush()

    try:
        for part in encoder.iterencode(payload):
            if len(part) > limit - len(output) - len(pending):
                raise TooLarge('serialized inference body exceeds its limit')
            if len(part) <= _CHUNK:
                append(part.encode('utf-8'))
            else:
                for start in range(0, len(part), _CHUNK):
                    append(part[start:start + _CHUNK].encode('utf-8'))
        flush()
    except TooLarge:
        raise
    except (TypeError, ValueError, RecursionError, UnicodeError):
        # Never include a payload fragment or an encoder's exception text.
        raise Invalid('inference body cannot be serialized as JSON') from None
    return bytes(output)
