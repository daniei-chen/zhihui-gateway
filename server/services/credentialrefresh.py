from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import time

from . import credentiallease


_flights = {}


def _write_state(path: Path, value, credential: Path) -> None:
    from .tencent import _atomic_write_json
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('unsafe refresh state file')
    _atomic_write_json(path, value)
    os.chmod(path, 0o600)
    if os.name != 'nt' and os.geteuid() == 0:
        owner = credential.stat()
        os.chown(path, owner.st_uid, owner.st_gid)


async def _dispatch(path):
    from .. import accountguard
    dispatch = path.parent / '.refresh-dispatch'
    async with credentiallease.acquire(dispatch):
        if dispatch.is_symlink():
            raise ValueError('unsafe refresh dispatch state')
        try:
            last = json.loads(dispatch.read_text(encoding='utf-8'))
        except FileNotFoundError:
            last = 0
        if type(last) not in (int, float) or not math.isfinite(last):
            raise ValueError('invalid refresh dispatch state')
        interval = max(accountguard.DEFAULT_MIN_INTERVAL,
                       60 / max(1, accountguard.DEFAULT_PER_MINUTE))
        # Clamp a clock correction to one dispatch interval.
        await asyncio.sleep(min(interval, max(0, last + interval - time.time())))
        _write_state(dispatch, time.time(), path)


def _status(path, expected):
    state_path = path.with_name(path.name + '.refresh-state')
    if state_path.is_symlink():
        raise ValueError('unsafe refresh state file')
    try:
        value = json.loads(state_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('invalid refresh state')
    if value.get('generation') != expected:
        return {}
    failures, retry_at = value.get('failures', 0), value.get('retry_at', 0)
    if (type(failures) is not int or not 0 <= failures <= 7
            or type(retry_at) not in (int, float) or not math.isfinite(retry_at)
            or type(value.get('session_revoked', False)) is not bool):
        raise ValueError('invalid refresh state')
    return value


def _record_status(path, expected, *, revoked=False, failures=0):
    _write_state(path.with_name(path.name + '.refresh-state'), {
        'generation': expected, 'session_revoked': revoked,
        'failures': failures,
        'retry_at': time.time() + min(1800, 30 * 2 ** min(failures - 1, 6)) if failures else 0,
    }, path)


def generation(credentials):
    return hashlib.sha256(json.dumps([credentials.get('accessToken', ''),
                                     credentials.get('refreshToken', '')],
                                    separators=(',', ':')).encode()).hexdigest()


def session_marker(path: Path, refresh_token: str) -> Path:
    digest = hashlib.sha256(refresh_token.encode('utf-8')).hexdigest()
    return path.parent / ('.refresh-used-' + digest)


def _duplicate_session(path: Path, payload: dict) -> bool:
    from .. import config, upstreamsvc
    from . import wb2api
    directories = {path.parent.resolve(), config.AUTH_DIR.resolve()}
    for upstream in upstreamsvc.list_upstreams(include_default=False):
        directory = str(upstream.get('auth_dir') or '').strip()
        if directory:
            directories.add(Path(directory).resolve())
    for directory in directories:
        for candidate in directory.glob('workbuddy*.json'):
            if candidate.resolve() == path.resolve():
                continue
            try:
                raw = wb2api.read_account_file(candidate.name, directory)
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            identity, auth = raw.get('account', raw), raw.get('auth', raw)
            if (isinstance(identity, dict) and isinstance(auth, dict)
                    and str(identity.get('uid') or '') == str(payload.get('uid') or '')
                    and auth.get('refreshToken') == payload.get('refresh_token')):
                return True
    return False


async def refresh(filename: str, payload: dict, base_dir: Path | None = None):
    from . import tencent
    path = tencent._safe_auth_path(filename, base_dir)
    key = (asyncio.get_running_loop(), str(path.absolute()), str(payload.get('uid') or ''),
           payload.get('access_token'), payload.get('refresh_token'))
    task = _flights.get(key)
    if task is None:
        task = asyncio.create_task(_refresh(path, filename, payload, base_dir))
        _flights[key] = task

        def finished(completed):
            if _flights.get(key) is completed:
                _flights.pop(key, None)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
    return await asyncio.shield(task)


async def _refresh(path, filename, payload, base_dir):
    from . import tencent
    try:
        async with credentiallease.acquire(path):
            raw = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict):
                return False, 'stored credential is invalid; reload or log in again', {}
            credentials = raw.get('auth', raw)
            identity = raw.get('account', raw)
            if (not isinstance(credentials, dict) or not isinstance(identity, dict)
                    or str(identity.get('uid') or '') != str(payload.get('uid') or '')):
                return False, 'credential identity changed; retry after reload', {}
            current = {key: credentials.get(source) for key, source in (
                ('access_token', 'accessToken'), ('refresh_token', 'refreshToken'),
                ('expires_at', 'expiresAt'), ('domain', 'domain')) if source in credentials}
            if not isinstance(current.get('access_token'), str) or not current['access_token'].strip():
                return False, 'stored credential is invalid; reload or log in again', {}
            if (current.get('access_token') != payload.get('access_token')
                    or current.get('refresh_token') != payload.get('refresh_token')):
                return True, 'credential already updated by another writer', current
            if _duplicate_session(path, payload):
                return False, '同一登录会话存在多个启用的凭证文件，请保留一个刷新来源后重试', {}
            expected = generation(credentials)
            state = _status(path, expected)
            if state.get('session_revoked'):
                return False, '上游已撤销登录会话，需重新扫码或登录', {'session_revoked': True}
            if state.get('retry_at', 0) > time.time():
                return False, '刷新暂时失败，正在冷却，请稍后重试', {}
            marker = session_marker(path, str(payload.get('refresh_token') or ''))
            async with credentiallease.acquire(marker):
                if marker.exists():
                    return False, '此刷新令牌已轮换，旧副本不能再次续期，请重新加载最新凭证或登录', {}
                await _dispatch(path)
                success, message, fields = await tencent.refresh_token(payload)
                if not success:
                    _record_status(path, expected, revoked=fields.get('session_revoked', False),
                                   failures=min(7, int(state.get('failures', 0)) + 1))
                    return success, message, fields
                # Record rotation before the credential write so a stale copy
                # cannot reuse a consumed token after an interrupted save.
                if (fields.get('refresh_token')
                        and fields['refresh_token'] != payload.get('refresh_token')):
                    _write_state(marker, True, path)
                fields = {**fields, '_refresh_expected': expected,
                          '_refresh_expected_uid': str(payload.get('uid') or '')}
                tencent.update_auth_tokens(filename, fields, base_dir)
            refreshed = {'accessToken': fields.get('access_token', credentials.get('accessToken')),
                         'refreshToken': fields.get('refresh_token', credentials.get('refreshToken'))}
            _record_status(path, generation(refreshed))
            return True, message, {key: value for key, value in fields.items()
                                   if key not in ('_refresh_expected', '_refresh_expected_uid')}
    except (OSError, ValueError, TimeoutError) as exc:
        return False, '刷新或写入账号文件失败：' + type(exc).__name__ + '；请稍后重试或重新加载账号', {}
