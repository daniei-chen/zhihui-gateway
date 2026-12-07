"""Run the loopback desktop service with a parent-owned shutdown pipe."""
from __future__ import annotations

import sys
import threading

import uvicorn

from . import config


def shutdown_on_parent_exit(server, stream) -> None:
    """A close request or loss of Electron must drain the local service."""
    for line in stream:
        if line.strip() == 'shutdown':
            break
    server.should_exit = True


def main() -> None:
    server = uvicorn.Server(uvicorn.Config(
        'server.main:app', host='127.0.0.1', port=config.PORT,
        timeout_graceful_shutdown=config.DRAIN_TIMEOUT_SEC,
    ))
    threading.Thread(target=shutdown_on_parent_exit, args=(server, sys.stdin),
                     name='desktop-parent', daemon=True).start()
    server.run()


if __name__ == '__main__':
    main()
