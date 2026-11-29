"""SWO-85 / A2：粘性会话只注入、从不释放 —— 连败换键与口径排除。

## 缺陷

`conversation_id` 注入让同一会话固定落到同一上游账号（前缀缓存 + 会话粘性都靠
它）。但注入是单向的：一次坏回复之后，后续请求被**持续钉在同一个坏账号上**，
而没有任何释放路径（上游没有解绑接口）。另外 Responses 路由此前**完全没有注入**。

## 修法

* 三面注入：Chat（`gateway.py`）、Messages（`anthropic.py:1332`）、Responses
  （`responses.py`，本 PR 补）。
* 记账：`gateway._record` 在终态算完之后按会话键记一次结果，落在
  `session_pin_state(session_key, failures, epoch, updated_at)`。
* 释放 = 换键：连败到 `SESSION_FAILURE_LIMIT`（3）时 epoch +1，写出的
  `conversation_id` 变成 `<base>#e<n>`；任意一次成功清零。

## 口径（本模块的重点）

只有**可归因于账号**的失败计数：`upstream_error` / `transport_error` /
`protocol_incomplete`，外加「`completed` 但既无可见正文也无工具增量」。
**排除 `output_budget_exhausted`**（用户自己的 max_tokens/思考占满，算进来就是
按用户参数惩罚账号）、`rejected`（调用方参数错）、`client_cancelled`。

反向用例 `test_three_budget_exhaustions_do_not_release` 就是守这条：连续三次
预算耗尽时 `conversation_id` 必须**一个字节都不变**。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import config, db, keysvc
from server.routers import gateway

SESSION = 'swo85-session'

_OK_CHAT = {
    'id': 'chatcmpl-swo85', 'object': 'chat.completion', 'created': 1, 'model': 'm',
    'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': '你好'},
                 'finish_reason': 'stop'}],
    'usage': {'prompt_tokens': 5, 'completion_tokens': 2, 'total_tokens': 7},
}
_BOOM = {'error': {'message': 'upstream exploded'}}
_LENGTH_ONLY = (b'data: {"choices":[{"delta":{"content":null},'
                b'"finish_reason":"length"}]}\n\ndata: [DONE]\n\n')


def _responder(*, fail_times: int = 0, ok_body=None, fail_status: int = 502,
               fail_body=None, stream_ok: bytes | None = None):
    """前 `fail_times` 次失败，之后成功（`stream_ok` 给定时成功那一段走 SSE）。"""
    ids: list[str | None] = []
    state = {'n': 0}

    def respond(_index: int):
        state['n'] += 1
        if state['n'] <= fail_times:
            return fail_status, dict(fail_body or _BOOM), False
        if stream_ok is not None:
            return 200, stream_ok, True
        return 200, dict(ok_body or _OK_CHAT), False

    return respond, ids


class _Resp:
    def __init__(self, status: int, body, stream: bool):
        self.status_code = status
        self.headers = {'content-type': 'text/event-stream' if stream else 'application/json'}
        raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        self._raw = bytes(raw)
        self.text = self._raw.decode('utf-8', 'replace')

    async def aiter_bytes(self):
        yield self._raw

    async def aread(self):
        return self._raw

    async def aclose(self):
        return None


def _http_client(respond, ids):
    """假 httpx 客户端：从 `content=` 里取出上游看到的 `conversation_id`。"""
    class _Client:
        def build_request(self, method, url, **kw):
            raw = kw.get('content')
            try:
                body = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
            except Exception:  # noqa: BLE001
                body = {}
            ids.append(body.get('conversation_id'))
            return object()

        async def send(self, request, **kw):
            return _Resp(*respond(len(ids)))

        async def post(self, url, **kw):
            raw = kw.get('content')
            try:
                body = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
            except Exception:  # noqa: BLE001
                body = {}
            ids.append(body.get('conversation_id'))
            return _Resp(*respond(len(ids)))

        async def aclose(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    return lambda *a, **k: _Client()


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        directory = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = directory / 'swo85.db'
        config.USERS_FILE = directory / 'users.json'
        config.STATIC_DIR = directory / 'no-static'
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': 'x'}],
            'api_keys': [],
        }), encoding='utf-8')
        db._conn = None
        db.connect()
        from server.main import app
        cls.c = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def setUp(self):
        db.execute('DELETE FROM session_pin_state')
        self.token = keysvc.create_key(name='swo85')['key']

    # ── 三条协议的请求构造 ──────────────────────────────────────
    def _chat(self, *, stream=False):
        return self.c.post('/v1/chat/completions',
                           headers={'Authorization': f'Bearer {self.token}',
                                    'x-session-id': SESSION},
                           json={'model': 'm', 'stream': stream,
                                 'messages': [{'role': 'user', 'content': 'hi'}]})

    def _messages(self, *, stream=False):
        return self.c.post('/v1/messages',
                           headers={'Authorization': f'Bearer {self.token}',
                                    'x-api-key': self.token,
                                    'x-session-id': SESSION},
                           json={'model': 'm', 'max_tokens': 32, 'stream': stream,
                                 'messages': [{'role': 'user', 'content': 'hi'}]})

    def _responses(self, *, stream=False):
        return self.c.post('/v1/responses',
                           headers={'Authorization': f'Bearer {self.token}',
                                    'x-session-id': SESSION},
                           json={'model': 'm', 'input': 'hi', 'stream': stream})

    def _pin(self) -> dict:
        row = db.query_one('SELECT failures, epoch FROM session_pin_state')
        return dict(row) if row else {'failures': 0, 'epoch': 0}


class StickyReleaseTests(_Fixture):
    """正向：连败到阈值就换键；成功之后回到原键。"""

    def _drive(self, send, *, fail_times: int, ok_body=None, stream_ok: bytes | None = None):
        respond, ids = _responder(fail_times=fail_times, ok_body=ok_body, stream_ok=stream_ok)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            results = [send() for _ in range(4)]
            recovery = send()
        return ids, results, recovery

    def test_chat_releases_after_three_account_failures(self):
        ids, results, recovery = self._drive(self._chat, fail_times=3)
        self.assertEqual([r.status_code for r in results[:3]], [502, 502, 502],
                         '前三次必须是上游错误（否则这条用例没打到目标路径）')
        self.assertEqual(results[3].status_code, 200, results[3].text)
        self.assertEqual(ids[0], SESSION)
        self.assertEqual(ids[:3], [SESSION, SESSION, SESSION], '阈值以下不许换键')
        self.assertEqual(ids[3], f'{SESSION}#e1', '第 4 次必须换到 e1')
        self.assertEqual(recovery.status_code, 200)
        self.assertEqual(ids[4], SESSION, '成功一次之后下一次回到原键（epoch 清零）')
        self.assertEqual(self._pin(), {'failures': 0, 'epoch': 0}, '成功一次就清零')

    def test_messages_releases_after_three_account_failures(self):
        ids, results, recovery = self._drive(self._messages, fail_times=3)
        self.assertEqual([r.status_code for r in results[:3]], [502, 502, 502], results[0].text)
        self.assertEqual(ids[3], f'{SESSION}#e1')
        self.assertEqual(ids[4], SESSION)

    def test_responses_injects_and_releases(self):
        """Responses 此前完全没有注入：这里同时证明「注入」与「释放」两件事。"""
        ids, results, recovery = self._drive(self._responses, fail_times=3)
        self.assertEqual(ids[0], SESSION, 'Responses 必须注入 conversation_id（本 PR 补的）')
        self.assertEqual(ids[3], f'{SESSION}#e1')
        self.assertEqual(ids[4], SESSION)


class StickyNotReleasedTests(_Fixture):
    """反向：不该算在账号头上的失败，一次都不许换键。"""

    def test_three_budget_exhaustions_do_not_release(self):
        """连续三次 `length` + 空正文（output_budget_exhausted）→ 键必须不变。"""
        respond, ids = _responder(stream_ok=_LENGTH_ONLY)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(4):
                self._chat(stream=True)
        self.assertEqual(ids[:4], [SESSION, SESSION, SESSION, SESSION],
                         '预算耗尽是用户参数问题，按它换键等于惩罚账号')
        self.assertEqual(self._pin()['epoch'], 0)

    def test_rejected_requests_do_not_release(self):
        """调用方参数错（4xx rejected）不进计数。"""
        respond, ids = _responder(fail_times=99, fail_status=400,
                                  fail_body={'error': {'message': 'bad request'}})
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(4):
                self._chat()
        self.assertEqual(ids[:4], [SESSION, SESSION, SESSION, SESSION])
        self.assertEqual(self._pin()['epoch'], 0)


class AccountingRuleTests(unittest.TestCase):
    """口径的直接断言：哪些终态算账号的账。"""

    class _State:
        error_code = None
        saw_visible_text = False
        saw_tool_delta = False

    def _state(self, *, code=None, text=False, tools=False):
        state = self._State()
        state.error_code, state.saw_visible_text, state.saw_tool_delta = code, text, tools
        return state

    def test_account_failure_terminals(self):
        for terminal in ('upstream_error', 'transport_error', 'protocol_incomplete'):
            self.assertTrue(gateway._session_account_failure(terminal, None, False), terminal)

    def test_budget_exhausted_is_excluded_even_when_terminal_looks_like_protocol(self):
        state = self._state(code='output_budget_exhausted')
        self.assertFalse(gateway._session_account_failure('protocol_incomplete', state, True))

    def test_caller_side_terminals_are_excluded(self):
        for terminal in ('rejected', 'client_cancelled'):
            self.assertFalse(gateway._session_account_failure(terminal, None, False), terminal)

    def test_completed_without_delivery_counts_only_for_streams(self):
        empty = self._state()
        self.assertTrue(gateway._session_account_failure('completed', empty, True))
        self.assertFalse(gateway._session_account_failure('completed', empty, False),
                         '非流式没有逐增量信号，不能在两层之外猜「空壳」')
        delivered = self._state(text=True)
        self.assertFalse(gateway._session_account_failure('completed', delivered, True))
        tools = self._state(tools=True)
        self.assertFalse(gateway._session_account_failure('completed', tools, True))

    def test_epoch_suffix_is_stripped_from_the_session_digest(self):
        base = gateway._session_key_digest({'conversation_id': 'abc'})
        for epoch in range(4):
            self.assertEqual(gateway._session_key_digest({'conversation_id': f'abc#e{epoch}'}), base,
                             '换键后必须仍落在同一行计数，否则成功清零永远清不到基键')


if __name__ == '__main__':
    unittest.main()
