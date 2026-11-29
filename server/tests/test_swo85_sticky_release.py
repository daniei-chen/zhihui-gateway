"""SWO-85 / A2：粘性会话只注入、从不释放 —— 连败换键与口径排除。

## 缺陷

`conversation_id` 注入让同一会话固定落到同一上游账号（前缀缓存 + 会话粘性都靠
它）。但注入是单向的：一次坏回复之后，后续请求被**持续钉在同一个坏账号上**，
而没有任何释放路径（上游没有解绑接口）。另外 Responses 路由此前**完全没有注入**。

## 修法

* 三面注入：Chat（`gateway.py`）、Messages（`anthropic.py`）、Responses
  （`responses.py`，本 PR 补）。
* 记账：`gateway._record` 在终态算完之后按会话键记一次结果，落在
  `session_pin_state(session_key, failures, epoch, updated_at)`。
* 释放 = 换键：连败到 `SESSION_FAILURE_LIMIT`（3）时 epoch +1，写出的
  `conversation_id` 变成 `<base>#e<n>`；任意一次成功删行、回到原键。

## 顺序（这条模块里最容易被改反的地方）

记账键必须**先于注入**由客户端原值算出：先算键 → 用键读 epoch → 才把 epoch
写进 body。反过来的话记的是我们自己注入的值，换一次键计数就漂到新键上。
`test_accounting_key_is_the_client_value_not_the_injected_one` 与
`test_client_supplied_key_is_released_in_place` 守这一条。

## 口径（本模块的重点）

只有**可归因于账号**的失败计数：`upstream_error` / `transport_error` /
`protocol_incomplete`，外加「`completed` 但既无可见正文也无工具增量」。
**排除 `output_budget_exhausted`**（用户自己的 max_tokens/思考占满，算进来就是
按用户参数惩罚账号）、`rejected`（调用方参数错）、`client_cancelled`。
`EmptyTurnGridTests` 就是四格表的逐格断言。
"""
from __future__ import annotations

import ast
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from starlette.requests import Request

from server import config, db, keysvc, observability
from server.routers import gateway

SESSION = 'swo85-session'
ROOT = Path(__file__).resolve().parents[2]

_OK_CHAT = {
    'id': 'chatcmpl-swo85', 'object': 'chat.completion', 'created': 1, 'model': 'm',
    'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': '你好'},
                 'finish_reason': 'stop'}],
    'usage': {'prompt_tokens': 5, 'completion_tokens': 2, 'total_tokens': 7},
}
_BOOM = {'error': {'message': 'upstream exploded'}}
_LENGTH_ONLY = (b'data: {"choices":[{"delta":{"content":null},'
                b'"finish_reason":"length"}]}\n\ndata: [DONE]\n\n')
#: 四格表用到的四种 SSE 尾巴：都是「200 + 正常终止」，差别只在交付了什么。
_EMPTY_STOP = (b'data: {"choices":[{"delta":{"content":null},'
               b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
_TEXT_STOP = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
              b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
_TOOL_CALL = (b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
              b'"function":{"name":"f","arguments":"{}"}}]}}]}\n\n'
              b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
_REASONING_ONLY = (b'data: {"choices":[{"delta":{"reasoning_content":"\xe6\x83\xb3"}}]}\n\n'
                   b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                   b'data: [DONE]\n\n')


def _request(headers=None):
    """最小 Starlette Request：注入只读 headers，不需要真的过 HTTP。"""
    raw = [(str(k).lower().encode(), str(v).encode()) for k, v in (headers or {}).items()]
    return Request({'type': 'http', 'method': 'POST', 'path': '/v1/chat/completions',
                    'headers': raw, 'query_string': b''})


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


def _http_client(respond, ids, bodies=None):
    """假 httpx 客户端：从 `content=` 里取出上游看到的 `conversation_id`。"""
    class _Client:
        def _seen(self, raw):
            try:
                body = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
            except Exception:  # noqa: BLE001
                body = {}
            ids.append(body.get('conversation_id'))
            if bodies is not None:
                bodies.append(body)

        def build_request(self, method, url, **kw):
            self._seen(kw.get('content'))
            return object()

        async def send(self, request, **kw):
            return _Resp(*respond(len(ids)))

        async def post(self, url, **kw):
            self._seen(kw.get('content'))
            return _Resp(*respond(len(ids)))

        async def aclose(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    return lambda *a, **k: _Client()


def _scripted(steps):
    """按脚本返回上游结果；脚本用完了就一律成功。

    需要精确定义「第几次成功」的场景（(h) 成功清零）不能用 `fail_times`：那只能
    表达「前 N 次失败、之后一直成功」。
    """
    ids: list[str | None] = []
    queue = list(steps)

    def respond(_index: int):
        return queue.pop(0) if queue else (200, dict(_OK_CHAT), False)

    return respond, ids


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.directory = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = cls.directory / 'swo85.db'
        config.USERS_FILE = cls.directory / 'users.json'
        config.STATIC_DIR = cls.directory / 'no-static'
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
    def _headers(self, session=SESSION):
        return {'x-session-id': session}

    def _chat(self, *, stream=False, session=SESSION, fields=None):
        body = {'model': 'm', 'stream': stream,
                'messages': [{'role': 'user', 'content': 'hi'}]}
        body.update(fields or {})
        return self.c.post('/v1/chat/completions',
                           headers={'Authorization': f'Bearer {self.token}',
                                    **self._headers(session)},
                           json=body)

    def _messages(self, *, stream=False, session=SESSION):
        return self.c.post('/v1/messages',
                           headers={'Authorization': f'Bearer {self.token}',
                                    'x-api-key': self.token,
                                    **self._headers(session)},
                           json={'model': 'm', 'max_tokens': 32, 'stream': stream,
                                 'messages': [{'role': 'user', 'content': 'hi'}]})

    def _responses(self, *, stream=False, session=SESSION):
        return self.c.post('/v1/responses',
                           headers={'Authorization': f'Bearer {self.token}',
                                    **self._headers(session)},
                           json={'model': 'm', 'input': 'hi', 'stream': stream})

    def _pin_row(self):
        return db.query_one('SELECT session_key, failures, epoch FROM session_pin_state')

    def _pin(self) -> dict:
        row = self._pin_row()
        return {'failures': int(row['failures']), 'epoch': int(row['epoch'])} if row \
            else {'failures': 0, 'epoch': 0}

    def _drive(self, send, *, fail_times: int, ok_body=None, stream_ok: bytes | None = None,
               times: int = 4, **kw):
        """按顺序发 `times` 次请求，再补一次恢复请求，返回上游看到的键序列。"""
        respond, ids = _responder(fail_times=fail_times, ok_body=ok_body, stream_ok=stream_ok)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            results = [send(**kw) for _ in range(times)]
            recovery = send(**kw)
        return ids, results, recovery


class StickyReleaseTests(_Fixture):
    """(a) 正向：阈值以下不换键、第 4 次起换键；成功之后回到原键。"""

    def test_chat_releases_after_three_account_failures(self):
        ids, results, recovery = self._drive(self._chat, fail_times=3)
        self.assertEqual([r.status_code for r in results[:3]], [502, 502, 502],
                         '前三次必须是上游错误（否则这条用例没打到目标路径）')
        self.assertEqual(results[3].status_code, 200, results[3].text)
        self.assertEqual(ids[:3], [SESSION, SESSION, SESSION], '阈值以下不许换键')
        self.assertEqual(ids[3], f'{SESSION}#e1', '第 4 次必须换到 e1')
        self.assertEqual(recovery.status_code, 200)
        self.assertEqual(ids[4], SESSION, '成功一次之后下一次回到原键（epoch 清零）')
        self.assertIsNone(self._pin_row(), '成功即删行：不留 failures=0/epoch=0 的死状态')

    def test_off_by_one_counter_is_two_after_two_failures(self):
        """(a) 阈值是 3：两次失败后计数必须是 2，不是 1 也不是 3。"""
        respond, ids = _responder(fail_times=2)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(2):
                self.assertEqual(self._chat().status_code, 502)
        self.assertEqual(self._pin(), {'failures': 2, 'epoch': 0})
        self.assertEqual(ids, [SESSION, SESSION])

    def test_messages_releases_after_three_account_failures(self):
        ids, results, recovery = self._drive(self._messages, fail_times=3)
        self.assertEqual([r.status_code for r in results[:3]], [502, 502, 502], results[0].text)
        self.assertEqual(ids[:3], [SESSION, SESSION, SESSION])
        self.assertEqual(ids[3], f'{SESSION}#e1')
        self.assertEqual(ids[4], SESSION)

    def test_responses_injects_and_releases(self):
        """Responses 此前完全没有注入：这里同时证明「注入」与「释放」两件事。"""
        ids, results, recovery = self._drive(self._responses, fail_times=3)
        self.assertEqual(ids[0], SESSION, 'Responses 必须注入 conversation_id（本 PR 补的）')
        self.assertEqual(ids[:3], [SESSION, SESSION, SESSION])
        self.assertEqual(ids[3], f'{SESSION}#e1')
        self.assertEqual(ids[4], SESSION)

    def test_nine_failures_walk_e1_then_e2(self):
        """(g) 9 次连败：第 4-6 次 `#e1`，第 7-9 次 `#e2` —— 不卡住、也不跳级。"""
        respond, ids = _responder(fail_times=9)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(9):
                self.assertEqual(self._chat().status_code, 502)
        self.assertEqual(ids, [SESSION] * 3 + [f'{SESSION}#e1'] * 3 + [f'{SESSION}#e2'] * 3)
        self.assertEqual(self._pin(), {'failures': 0, 'epoch': 3},
                         '第 9 次失败刚好完成第三次释放')

    def test_success_resets_the_streak(self):
        """(h) 3 失败 → 1 成功 → 再 3 失败才重新换键。

        序列（`_scripted` 精确指定）：失败×3 → 成功 → 失败×3 → 再发一次。
        第 4 次请求是**释放之后**的那一次，所以带 `#e1`；它成功即删行，第 5-7 次
        回到原值重新攒；第 7 次失败攒满 3 次再释放，第 8 次才是新的 `#e1`。
        """
        respond, ids = _scripted([(502, dict(_BOOM), False)] * 3
                                 + [(200, dict(_OK_CHAT), False)]
                                 + [(502, dict(_BOOM), False)] * 3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(8):
                self._chat()
        self.assertEqual(ids, [SESSION, SESSION, SESSION, f'{SESSION}#e1',
                               SESSION, SESSION, SESSION, f'{SESSION}#e1'],
                         '清零之后要重新攒满 3 次才换键，成功那一次不许把计数带过去')

    def test_two_sessions_are_isolated(self):
        """(i) 坏会话换键、好会话不动：两个 key 各自计数。"""
        respond, ids = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(3):
                self._chat(session='swo85-bad')
            self.assertEqual(self._chat(session='swo85-good').status_code, 200)
            self.assertEqual(self._chat(session='swo85-bad').status_code, 200)
            self.assertEqual(self._chat(session='swo85-good').status_code, 200)
        self.assertEqual(ids, ['swo85-bad'] * 3 + ['swo85-good', 'swo85-bad#e1', 'swo85-good'],
                         '好的会话一次都不许换键')

    def test_accounting_key_is_the_client_value_not_the_injected_one(self):
        """顺序守卫：换键之后计数仍落在**客户端原值**的那一行上。"""
        base_digest = gateway._session_key_digest({'conversation_id': SESSION})
        respond, ids = _responder(fail_times=6)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(6):
                self._chat()
        self.assertEqual(ids[3], f'{SESSION}#e1')
        row = self._pin_row()
        self.assertEqual(row['session_key'], base_digest,
                         '记的必须是客户端原值的摘要；记到注入值上就等于每次换键都从 0 开始')
        self.assertEqual((int(row['failures']), int(row['epoch'])), (0, 2))

    def test_client_supplied_key_is_released_in_place(self):
        """客户端自带 `conversation_id` 时同样能释放，而且是**原地**改写。"""
        respond, ids = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(4):
                self._chat(fields={'conversation_id': 'client-key'})
        self.assertEqual(ids, ['client-key'] * 3 + ['client-key#e1'])

    def test_client_metadata_key_is_released_where_the_engine_reads_it(self):
        """`metadata.conversation_id` 优先于顶层：后缀必须写在 metadata 上。"""
        bodies: list[dict] = []
        respond, ids = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids, bodies)):
            for _ in range(4):
                self._chat(fields={'metadata': {'conversation_id': 'meta-key'}})
        self.assertEqual([b['metadata']['conversation_id'] for b in bodies],
                         ['meta-key'] * 3 + ['meta-key#e1'])
        self.assertNotIn('conversation_id', bodies[3],
                         '只写顶层 conversation_id 的话引擎仍读 metadata 的旧值')


    def test_release_and_apply_both_log_warnings(self):
        """两条 warn 都必须真的打出来：删掉任一行，这条必须红。

        「注释里写了要打 warn」不等于有测试守它 —— 这仓库今晚已经吃过一次
        「写了但没人守」的教训。断言的是**日志本身**，不是「函数返回了什么」。
        """
        respond, ids = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(2):
                self._chat()
            with self.assertLogs(gateway.logger, level='WARNING') as release_logs:
                self.assertEqual(self._chat().status_code, 502)
            released = [line for line in release_logs.output if 'session pin released' in line]
            self.assertEqual(len(released), 1, release_logs.output)
            self.assertIn('failures=3', released[0])
            self.assertIn('epoch=1', released[0])
            with self.assertLogs(gateway.logger, level='WARNING') as apply_logs:
                self.assertEqual(self._chat().status_code, 200)
        applied = [line for line in apply_logs.output if 'session pin applied' in line]
        self.assertEqual(len(applied), 1, apply_logs.output)
        self.assertIn('epoch=1', applied[0])
        # 第二条分支（客户端自带会话键）也必须留痕：只守一条等于「有一半的换键
        # 在库里默默发生」，而这条分支才是最容易被漏掉的那一半。
        respond2, ids2 = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond2, ids2)):
            for _ in range(3):
                self._chat(fields={'conversation_id': 'client-log-key'})
            with self.assertLogs(gateway.logger, level='WARNING') as slot_logs:
                self._chat(fields={'conversation_id': 'client-log-key'})
        slot_applied = [line for line in slot_logs.output if 'session pin applied' in line]
        self.assertEqual(len(slot_applied), 1, slot_logs.output)
        self.assertIn('epoch=1', slot_applied[0])

    def test_responses_passes_the_key_explicitly_to_record(self):
        """Responses 与另两条协议同形态：记账调用显式带上注入返回的键。

        它此前只靠 `state.session_key` + `_record` 的兜底取键 —— 功能是活的，
        但三条协议里只有这一条这样：哪天有人删掉那个兜底，本协议会**静默**
        不计数。这里把「调用点传了键」写成断言，删掉那个必须红。
        """
        captured: list[object] = []

        async def _capture(*args, **kwargs):
            captured.append(kwargs.get('session_key'))

        respond, ids = _responder(stream_ok=_TEXT_STOP)
        with mock.patch.object(gateway, '_record_async', _capture), \
                mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            resp = self._responses(stream=True)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(captured,
                         [gateway._session_key_digest({'conversation_id': SESSION})],
                         'Responses 的记账调用必须显式带上注入返回的键')


class StickyNotReleasedTests(_Fixture):
    """反向：不该算在账号头上的失败，一次都不许换键、也不许涨计数。"""

    def test_three_budget_exhaustions_do_not_release(self):
        """连续三次 `length` + 空正文（output_budget_exhausted）→ 键不变、计数不涨。"""
        respond, ids = _responder(stream_ok=_LENGTH_ONLY)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(4):
                self._chat(stream=True)
            self.assertEqual(ids, [SESSION] * 4,
                             '预算耗尽是用户参数问题，按它换键等于惩罚账号')
            self.assertIsNone(self._pin_row(), '排除项连计数行都不许留下')
            # 正向对照：同一套装置下换成一个上游 502，计数必须立刻出现 ——
            # 否则上面那句「没有行」可能只是记账根本没跑（CREW 49）。
            respond2, ids2 = _responder(fail_times=1)
            with mock.patch.object(config, 'http_client', _http_client(respond2, ids2)):
                self._chat(stream=True)
        self.assertEqual(self._pin(), {'failures': 1, 'epoch': 0},
                         '对照组必须记上 1 —— 证明这条链是活的')

    def test_rejected_requests_do_not_release(self):
        """调用方参数错（4xx rejected）不进计数。"""
        respond, ids = _responder(fail_times=99, fail_status=400,
                                  fail_body={'error': {'message': 'bad request'}})
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(4):
                self._chat()
        self.assertEqual(ids, [SESSION] * 4)
        self.assertIsNone(self._pin_row())


class EmptyTurnGridTests(_Fixture):
    """(e) 四格表：只有「空正文 + 无工具」这一格算账号的账。"""

    def _stream_once(self, payload: bytes, **kw):
        respond, ids = _responder(stream_ok=payload)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            resp = self._chat(stream=True, **kw)
        self.assertEqual(resp.status_code, 200, resp.text)
        return ids

    def test_empty_body_without_tools_counts(self):
        self._stream_once(_EMPTY_STOP)
        self.assertEqual(self._pin(), {'failures': 1, 'epoch': 0})

    def test_tool_call_does_not_count(self):
        self._stream_once(_TOOL_CALL)
        self.assertIsNone(self._pin_row(), '有 tool_calls 不算空回合')

    def test_visible_text_does_not_count(self):
        self._stream_once(_TEXT_STOP)
        self.assertIsNone(self._pin_row())

    def test_reasoning_only_does_not_count_but_is_logged(self):
        with self.assertLogs(gateway.logger, level='WARNING') as logs:
            self._stream_once(_REASONING_ONLY)
        self.assertIsNone(self._pin_row(), '思考占满是用户参数问题，不许算账号的账')
        self.assertTrue(any('reasoning only' in line for line in logs.output),
                        '第 4 格必须留痕：否则「这个会话为什么是空的」没人能回答\n'
                        + '\n'.join(logs.output))


class RecordDerivationTests(_Fixture):
    """`_record` 自己的推导口径：没有 terminal 的 502 也要记账。"""

    def _state(self):
        return observability.RequestAudit('fixture', '/v1/chat/completions', 'POST',
                                          'chat', 0, key_id=1)

    def test_502_without_terminal_still_counts(self):
        state = self._state()
        digest = gateway._session_key_digest({'conversation_id': 'no-terminal'})
        token = observability.current.set(state)
        try:
            gateway._record(None, '127.0.0.1', 'm', 'm', 502, 0, 0, 0, None, 'boom', False,
                            session_key=digest)
        finally:
            observability.current.reset(token)
        self.assertEqual(state.terminal_state, 'upstream_error',
                         '502 且没有终态 → 按 `_record` 的推导口径归到 upstream_error')
        self.assertEqual(self._pin(), {'failures': 1, 'epoch': 0})

    def test_400_without_terminal_is_not_counted(self):
        """同一条推导的对照：400 → rejected，调用方的错不记账号的账。"""
        state = self._state()
        digest = gateway._session_key_digest({'conversation_id': 'no-terminal-400'})
        token = observability.current.set(state)
        try:
            gateway._record(None, '127.0.0.1', 'm', 'm', 400, 0, 0, 0, None, 'bad', False,
                            session_key=digest)
        finally:
            observability.current.reset(token)
        self.assertEqual(state.terminal_state, 'rejected')
        self.assertIsNone(self._pin_row())


class PersistenceTests(_Fixture):
    """(f)(j)(清理) 记账在库里、并发不丢、旧行会被清掉。"""

    def test_survives_a_new_connection_and_a_new_process(self):
        """(f) 进程内 dict 在这里会退回原值：换连接、换进程之后仍是 `#e1`。"""
        respond, ids = _responder(fail_times=3)
        with mock.patch.object(config, 'http_client', _http_client(respond, ids)):
            for _ in range(3):
                self._chat()
        row = self._pin_row()
        self.assertEqual((int(row['failures']), int(row['epoch'])), (0, 1),
                         '三次失败正好完成一次释放：计数归零、轮次 +1')

        db._conn.close()
        db._conn = None
        db.connect()
        probe = (
            'import json, sqlite3, sys\n'
            'conn = sqlite3.connect(sys.argv[1])\n'
            'print(json.dumps([list(r) for r in conn.execute('
            "'SELECT session_key, failures, epoch FROM session_pin_state')]))\n"
        )
        out = subprocess.run([sys.executable, '-c', probe, str(config.DB_PATH)],
                             capture_output=True, text=True, encoding='utf-8',
                             timeout=120, check=True)
        self.assertEqual(json.loads(out.stdout),
                         [[row['session_key'], 0, 1]],
                         '另起一个进程读同一份库，必须还能看到这次释放 —— 进程内 dict 看不到')

        recovered = _responder(stream_ok=None)
        with mock.patch.object(config, 'http_client', _http_client(*recovered)):
            resp = self._chat()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(recovered[1], [f'{SESSION}#e1'],
                         '新连接/新进程之后仍要读到 epoch=1 —— 进程内 dict 在这一步会退回原值')

    def test_concurrent_failures_do_not_lose_updates(self):
        """(j) 同 key 并发 10 次记失败 → `failures` 必须是 10（原子自增）。"""
        digest = gateway._session_key_digest({'conversation_id': 'concurrent'})
        threads = [threading.Thread(target=gateway._note_session_outcome,
                                    args=(digest,), kwargs={'failed': True})
                   for _ in range(10)]
        with mock.patch.object(gateway, 'SESSION_FAILURE_LIMIT', 10 ** 6):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(self._pin(), {'failures': 10, 'epoch': 0})

    def test_rows_older_than_the_retention_window_are_purged(self):
        now = int(time.time())
        db.execute('INSERT INTO session_pin_state(session_key,failures,epoch,updated_at) '
                   'VALUES(?,?,?,?)', ('stale', 2, 0, now - 8 * 24 * 3600))
        db.execute('INSERT INTO session_pin_state(session_key,failures,epoch,updated_at) '
                   'VALUES(?,?,?,?)', ('fresh', 1, 0, now - 3600))
        self.assertEqual(gateway._purge_session_pin_state(now), 1)
        self.assertEqual([r['session_key'] for r in
                          db.query('SELECT session_key FROM session_pin_state')], ['fresh'],
                         '只清 7 天没动过的行，正在失败中的会话不许被清掉')

    def test_accounting_path_actually_calls_the_purge(self):
        """清理必须由记账路径触发。

        只测 `_purge_session_pin_state` 本身的话，把调用从 `_note_session_outcome`
        里删掉测试照样绿 —— 那条用例证的是「函数会删」，不是「有人调它」。
        """
        digest = gateway._session_key_digest({'conversation_id': 'purge-wired'})
        now = int(time.time())
        db.execute('INSERT INTO session_pin_state(session_key,failures,epoch,updated_at) '
                   'VALUES(?,?,?,?)', ('stale', 2, 0, now - 8 * 24 * 3600))
        with mock.patch.object(gateway, '_session_pin_purge_at', 0):
            gateway._note_session_outcome(digest, failed=True)
        self.assertIsNone(
            db.query_one("SELECT 1 FROM session_pin_state WHERE session_key='stale'"),
            '记账路径上必须真的调用清理，否则旧行只增不减')
        self.assertEqual(self._pin(), {'failures': 1, 'epoch': 0})


class SessionKeyContractTests(_Fixture):
    """契约：注入函数的返回值是**注入前**客户端原值的摘要。

    这条不靠 `_strip_epoch` 兜底 —— 它先断言注入真的发生了（body 被改写），再断言
    返回值仍等于「注入前原样副本」的摘要。谁把返回的键换成「注入后那个值」的摘要
    （也就是让记账键含我们自己写进去的 `#e<n>`），这条立刻红：那个键是另一个键，
    记账会从新键的 0 开始，连败永远凑不到阈值。
    """

    def test_returned_key_is_the_pre_injection_client_value(self):
        body = {'model': 'm', 'conversation_id': 'contract-key',
                'messages': [{'role': 'user', 'content': 'hi'}]}
        pristine = copy.deepcopy(body)                       # 注入前的原样副本
        expected = gateway._session_key_digest(pristine)
        db.execute('INSERT INTO session_pin_state(session_key,failures,epoch,updated_at) '
                   'VALUES(?,?,?,?)', (expected, 0, 1, int(time.time())))
        key = gateway._inject_session_key(body, _request({}))
        self.assertEqual(body['conversation_id'], 'contract-key#e1',
                         '注入必须真的发生，否则这条用例没打到目标路径')
        self.assertNotEqual(body, pristine)
        self.assertEqual(key, expected,
                         '记账键必须是注入前客户端原值的摘要；含注入值时它就是另一个键')
        self.assertEqual(gateway._session_key_digest(body), expected,
                         '第二道保险：剥掉后缀之后同一会话仍落在同一行')

    def test_header_derived_key_is_also_the_pre_injection_value(self):
        """没有客户端会话键时，键同样取自注入前的输入（这里是请求头）。"""
        body = {'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}
        pristine = copy.deepcopy(body)
        key = gateway._inject_session_key(body, _request({'x-session-id': 'contract-header'}))
        self.assertEqual(body['conversation_id'], 'contract-header')
        self.assertNotEqual(body, pristine)
        self.assertEqual(key,
                         gateway._session_key_digest({'conversation_id': 'contract-header'}),
                         '兜底注入也必须先算键：header -> 会话键 -> 注入')


class AccountingRuleTests(unittest.TestCase):
    """口径的直接断言：哪些终态算账号的账。"""

    class _State:
        error_code = None
        saw_visible_text = False
        saw_tool_delta = False
        saw_reasoning = False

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

    def test_strip_epoch_only_removes_our_own_suffix(self):
        """三态：我们加的剥掉、没有后缀的原样、**不是我们格式的不许动**。

        第三格防的是「strip 削太狠」：把客户端自己带的 `X#e` 也吃掉，等于改写
        客户端给的会话键 —— 那会让两个不同的客户端会话撞到同一行计数上。
        """
        self.assertEqual(gateway._strip_epoch('X#e3'), 'X')
        self.assertEqual(gateway._strip_epoch('X'), 'X')
        self.assertEqual(gateway._strip_epoch('X#e'), 'X#e')

    def test_epoch_suffix_is_stripped_from_the_session_digest(self):
        base = gateway._session_key_digest({'conversation_id': 'abc'})
        for epoch in range(4):
            self.assertEqual(gateway._session_key_digest({'conversation_id': f'abc#e{epoch}'}), base,
                             '换键后必须仍落在同一行计数，否则成功清零永远清不到基键')


class SchemaMigrationTests(unittest.TestCase):
    """建表走产品迁移路径，不是测试脚手架。

    本模块不自己建表；下面用**全新 `WB_DATA_DIR` 的子进程**只 import 产品代码，
    表与四列必须自己出现 —— 这条证据替不掉真跑，所以它跑的是 `db.connect()`。
    """

    def test_fresh_data_dir_gets_the_table_from_the_product_schema(self):
        source = Path(__file__).read_text(encoding='utf-8')
        ddl = [node.value for node in ast.walk(ast.parse(source))
               if isinstance(node, ast.Constant) and isinstance(node.value, str)
               and 'SESSION_PIN_STATE' in node.value.upper()]
        self.assertEqual([stmt for stmt in ddl if 'CREATE TABLE' in stmt.upper()], [],
                         '测试文件自己建表就等于绕过了迁移路径，这条证据就作废')
        probe = (
            'import json\n'
            'from server import config, db\n'
            'conn = db.connect()\n'
            'sql = conn.execute("SELECT sql FROM sqlite_master WHERE type=\'table\' "\n'
            '                   "AND name=\'session_pin_state\'").fetchone()\n'
            'cols = [r[1] for r in conn.execute("PRAGMA table_info(session_pin_state)")]\n'
            'print(json.dumps({"db": str(config.DB_PATH), "sql": sql[0] if sql else None,\n'
            '                  "columns": cols}))\n'
        )
        with tempfile.TemporaryDirectory() as fresh:
            env = {k: v for k, v in os.environ.items() if k != 'WB_DB'}
            env.update({'WB_DATA_DIR': fresh, 'PYTHONPATH': str(ROOT),
                        'PYTHONIOENCODING': 'utf-8'})
            out = subprocess.run([sys.executable, '-c', probe], cwd=str(ROOT), env=env,
                                 capture_output=True, text=True, encoding='utf-8',
                                 timeout=300)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertTrue(payload['db'].startswith(fresh), payload)
        self.assertEqual(payload['columns'], ['session_key', 'failures', 'epoch', 'updated_at'])
        self.assertIn('session_key TEXT    PRIMARY KEY', payload['sql'])


if __name__ == '__main__':
    unittest.main()
