"""Publish saved runtime settings through the upstream's shared data directory."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path, PurePosixPath

from .. import config, db, deadline
from .asyncwork import joined_thread
from .filelock import file_lock
from .tencent import _atomic_write_json

logger = logging.getLogger(__name__)


def override_path() -> Path:
    raw = json.loads(config.UPSTREAM_CONFIG.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('上游配置必须是 JSON 对象')
    state_file = raw.get('state_file', './data/state.json')
    if not isinstance(state_file, str) or not state_file.strip():
        raise ValueError('上游未配置持久化数据目录，无法同步首字节等待设置')
    state_path = Path(state_file)
    # The upstream's standard Docker volume is /app/data, mounted on the host
    # as <upstream>/data. Manager sees the host tree at WB_UPSTREAM_DIR.
    if config.WB2API_MODE == 'docker' and PurePosixPath(state_file).is_relative_to('/app'):
        state_path = config.UPSTREAM_DIR.joinpath(*PurePosixPath(state_file).relative_to('/app').parts)
    elif not state_path.is_absolute():
        state_path = config.UPSTREAM_DIR / state_path
    return state_path.resolve().with_name('zhihui-runtime.json')


def sync() -> None:
    """The database remains authoritative after updates and database restores."""
    # Read the saved value under the same cross-process database transaction as
    # a settings write. A delayed reconciler must never republish an older value.
    with db.transaction():
        seconds = db.get_setting(deadline.FIRST_BYTE_TIMEOUT_SETTING)
        if seconds is not None and (type(seconds) is not int
                or not deadline.FIRST_BYTE_TIMEOUT_MIN_S <= seconds <= deadline.FIRST_BYTE_TIMEOUT_MAX_S):
            seconds = None
        if not config.UPSTREAM_CONFIG.is_file():
            if seconds is None:
                return
            raise FileNotFoundError('未找到共享的上游配置，无法同步首字节等待设置')
        path = override_path()
        payload = {'first_byte_timeout_seconds': seconds}
        if not path.exists() and seconds is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path, writing=True):
            try:
                current = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                current = None
            except (ValueError, UnicodeError):
                current = None
            if current == payload:
                return
            _atomic_write_json(path, payload)


async def reconcile() -> None:
    """Keep restored settings synchronized without work on inference requests."""
    last_error = None
    while True:
        try:
            await joined_thread(sync)
            last_error = None
        except (OSError, ValueError) as exc:
            # Log a type, never the configuration content or credentials.
            error = type(exc).__name__
            if error != last_error:
                logger.warning('首字节等待设置尚未同步到上游 error=%s', error)
            last_error = error
        await asyncio.sleep(5)
