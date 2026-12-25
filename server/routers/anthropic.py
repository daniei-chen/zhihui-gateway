"""Anthropic Messages API 兼容层（`/v1/messages`）。

为什么需要
----------
上游只提供 OpenAI 兼容接口，但 Claude Code / Cursor / Cline / Zed 等一大批
客户端**只认 Anthropic 的 Messages 协议**。它们无法直接接本网关——不是配置
问题，而是协议不同：

  请求     · `system` 是顶层字段（不在 messages 里）
           · `max_tokens` **必填**（OpenAI 可选）
           · `content` 可以是字符串，也可以是 block 数组
           · 工具是 `{name, input_schema}`，没有 `type: function` 那层包装
  响应     · `content` 是 block 数组（文本与工具调用同处一个列表）
           · `stop_reason` 是 `end_turn` 而非 `stop`
  流式     · 带 `event:` 行的事件流（message_start / content_block_delta / …），
             与 OpenAI 的裸 `data: {...}` 完全不同

本模块只做**协议双向翻译**，其余（密钥鉴权、IP 管控、配额、限流、日志与
用量记账）**一律复用 gateway 既有实现**——那些是这个网关真正的价值，
不能因为多一个协议就走一套新逻辑。

架构
----
    客户端 ──Anthropic 协议──▶ [本模块：翻译] ──OpenAI 协议──▶ gateway 既有逻辑 ──▶ 上游

翻译层是纯函数（除流式状态机外无副作用），便于单测。
"""
from __future__ import annotations

import json
import asyncio
import logging
import time
import uuid
from enum import Enum

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from ..outputlimits import bounded_events, OutputLimitExceeded, output_limit_failure
from ..inputcontent import UnsupportedContentError

from .. import config, db, iputil, keysvc, upstreamsvc
from .. import observability, protocolerrors
from .. import deadline as deadline_mod
# responses 只为复用推理凭据的编解码（`_encode_credential` / `_decode_credential`）：
# Anthropic 的 `signature` 与 Responses 的 `encrypted_content` 语义完全相同——
# 都是「客户端原样搬来搬去的不透明串」，两边编解码必须一致，否则同一轮对话在
# 两套协议间切换时凭据解不开。
from . import gateway, responses
from .trae_native import trae_native_messages

logger = logging.getLogger('workbuddy.anthropic')

router = APIRouter(tags=['anthropic'])

# OpenAI finish_reason → Anthropic stop_reason
_STOP_REASON = {
    'stop': 'end_turn',
    'length': 'max_tokens',
    'tool_calls': 'tool_use',
    'function_call': 'tool_use',
    'content_filter': 'end_turn',
}


def _err(message: str, status: int = 400, err_type: str = 'invalid_request_error',
         hint: str | None = None, *, code: object = None,
         upstream_request_id: str | None = None,
         retry_after: int | None = None) -> JSONResponse:
    """Anthropic 风格的错误体。

    与 OpenAI 的区别不只是字段名：Anthropic 把错误包在 `{"type":"error","error":{...}}`
    里，客户端会按这个结构解析。共用 `_oai_error` 会让 SDK 读不到错误信息。

    `hint` 透传上游的 `error.gateway_hint`（与 message 并列的可执行建议）。放在
    Anthropic 的错误对象里——与上游在 OpenAI 形状下把它置于 `error` 内一致；
    为空时不写该字段（不编造）。
    """
    err: dict = {'type': err_type, 'message': message}
    if hint:
        err['gateway_hint'] = hint
    if code is not None and isinstance(code, (str, int)):
        err['code'] = str(code)[:128]
    body = {'type': 'error', 'error': err}
    state = observability.current.get()
    return protocolerrors.response(body, status, protocol='anthropic',
        request_id=state.request_id if state else None,
        upstream_request_id=upstream_request_id,
        headers={'Retry-After': str(retry_after)} if retry_after is not None else None)


def _upstream_error(data: object, status: int, headers: dict) -> JSONResponse:
    """Keep upstream diagnostics while returning the Messages error contract.

    Pre-stream HTTP failures are JSON with the original status. Failures after
    HTTP 200 use SSE error events. https://platform.claude.com/docs/en/api/errors
    """
    details = data.get('error') if isinstance(data, dict) else None
    error = details if isinstance(details, dict) else {}
    message = error.get('message') or (details if isinstance(details, str) else None)
    if not message:
        message = data if isinstance(data, str) and data else f'上游 HTTP {status}'
    request_id = (data.get('request_id') if isinstance(data, dict) else None)
    request_id = request_id or headers.get('request-id') or headers.get('x-request-id')
    if not isinstance(request_id, str) or len(request_id) > 128 or not request_id.isascii() or not request_id.isprintable():
        request_id = None
    state = observability.current.get()
    if state:
        state.error_stage = 'upstream'
        state.terminal_state = 'upstream_error'
    return _err(str(message)[:4096], status,
                str(error.get('type') or protocolerrors.error_type(status, 'anthropic'))[:64],
                hint=gateway._error_hint(data), code=error.get('code'),
                upstream_request_id=request_id,
                retry_after=protocolerrors.retry_after_seconds(headers))


def _error_diagnostic(response: JSONResponse, status: int) -> str:
    diagnostic = json.loads(response.body)
    # Identifiers and business code survive the bounded request-log message.
    return json.dumps({'upstream_status': status,
                       'upstream_request_id': diagnostic.get('upstream_request_id'),
                       'code': diagnostic['error'].get('code'),
                       'message': diagnostic['error']['message']}, ensure_ascii=False)


def _as_int(value: object) -> int:
    """把上游给的数字字段安全地转成 int。

    上游是**外部进程**，`usage` 可能畸形（字符串、null、嵌套对象）。直接
    `int(...)` 会抛 ValueError，而它在**流式生成器内部**抛出会直接掐断流——
    客户端看到 terminated、连 `message_stop` 都收不到（gateway.py 里记录过
    这类事故）。转不动就按 0 计，不影响主流程。
    """
    return gateway.metering._int_or_none(value)[0] or 0


def _usage_fields(usage: dict) -> dict:
    """把上游 usage 映射成 **Anthropic 口径**的字段。

    ## 两个口径的方向是相反的（这里踩过，务必看清）

      · OpenAI / 上游：`prompt_tokens` **已包含**命中的缓存 token
        （另在 `prompt_cache_hit_tokens` 里给出命中数，供你展示摊销）；
      · Anthropic：`input_tokens` **不含**缓存——它把缓存拆成
        `cache_read_input_tokens`（本次命中读取）与
        `cache_creation_input_tokens`（本次写入缓存）两个独立字段，
        客户端统计总量时会把 `input + cache_read + cache_creation` 相加。

    所以**不能把 `prompt_tokens` 直接当 `input_tokens` 发出去**：那样客户端
    相加时缓存会被算两遍（实测 1024 命中会被计成 2048）。必须减去命中/写入量。

    这条口径差异是社区同学踩过之后反馈的（issue #39 的补充评论），
    本仓 `responses.py` 的 `_usage_object` 是从相反方向处理同一件事
    （OpenAI 语义要求 input **含**缓存，所以那边不减）——两处方向相反是**对的**，
    不要顺手「统一」。

    ## 字段名

    上游给的缓存字段名是 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` /
    `prompt_cache_write_tokens`；标准名 `cache_read_input_tokens` 在上游响应里
    恒为 0（实测量过），所以不能读那个。

    没给缓存字段时（多数国内版请求）退化为：input_tokens = prompt_tokens，
    两个缓存字段为 0 —— 与旧行为一致。
    """
    prompt = _as_int(usage.get('prompt_tokens'))
    completion = _as_int(usage.get('completion_tokens'))
    hit = _as_int(usage.get('prompt_cache_hit_tokens'))
    write = _as_int(usage.get('prompt_cache_write_tokens'))
    # 钳到非负：上游若给了畸形的命中数（> prompt），相减会得到负数，
    # 客户端拿到负的 input_tokens 会算出更离谱的上下文余量。
    return {
        'input_tokens': max(0, prompt - hit - write),
        'cache_read_input_tokens': hit,
        'cache_creation_input_tokens': write,
        'output_tokens': completion,
    }


def _token_candidates(request: Request) -> list[str]:
    """列出请求里**所有**可能的令牌值（去重、保持优先级）。

    为什么不是「取一个」：客户端可能同时带**多份凭据**——实测遇到过
    Claude Code 既发 `x-api-key`（值属于另一个服务、67 字符的 `sk-…`）
    又发 `Authorization: Bearer`（值才是本网关的 `wbk_…`）。
    只取第一个就会拿到不相干的那份，表现为「明明配对了却 401」，
    而且从客户端侧完全看不出问题。所以这里返回候选列表，由调用方逐个验。

    取值来源：
      · `x-api-key` / `x-anthropic-api-key` —— Anthropic 官方 SDK 等
      · `Authorization` —— Claude Code 配 ANTHROPIC_AUTH_TOKEN 时发；
        带 `Bearer ` 前缀的剥掉，**不带前缀的也照收**（部分转发工具直接放裸 token）

    （注意：管理端的登录态**不认**这些头，那是另一回事。）
    """
    out: list[str] = []
    for header in ('x-api-key', 'x-anthropic-api-key'):
        value = request.headers.get(header, '').strip()
        if value and value not in out:
            out.append(value)
    auth = request.headers.get('authorization', '').strip()
    if auth:
        value = auth[7:].strip() if auth.lower().startswith('bearer ') else auth
        if value and value not in out:
            out.append(value)
    return out


def _resolve_key(request: Request):
    """从候选令牌里找出**能解析出密钥**的那一个。

    返回 `(key, token)`；都不行时 key 为 None、token 为最长候选（仅供日志判断）。
    """
    candidates = _token_candidates(request)
    for token in candidates:
        key = keysvc.resolve(token)
        if key is not None:
            return key, token
    return None, (max(candidates, key=len) if candidates else '')


def _authorize(request: Request, model: str | None, *,
               mapped: str | None = None) -> tuple[dict | None, str, JSONResponse | None]:
    """Keep Anthropic candidate selection; share the complete gateway policy."""
    ip = iputil.client_ip(request)
    key, token = _resolve_key(request)
    if not token:
        logger.warning('未取到令牌，收到的请求头: %s', _header_names(request))
        return None, ip, _err('缺少 API Key：请在 x-api-key 或 Authorization: Bearer 中提供',
                             401, 'authentication_error', code='missing_api_key')
    if key is None:
        # 「配了却 401」几乎只能靠这行定位：候选个数/长度说明客户端发了什么，
        # 前缀是密钥的**公开部分**（面板列表里就显示它），便于比对是哪一把；
        # 再往后不记，避免把凭据写进日志。
        # 只在本网关前缀（wbk_）上打前缀——客户端可能同时带了别的服务的凭据
        # （实测遇到过 sk- 开头的），那种串的前缀不该被抄进本项目的日志。
        # Generic sk- credentials may belong to another provider. A failed hash
        # lookup cannot establish ownership, so never log their prefix.
        hint = token[:12] if token.startswith(keysvc.LEGACY_TOKEN_PREFIX) else '(凭据已隐藏)'
        logger.warning(
            '令牌无法解析：候选=%d 个，最长 %d 位、前缀=%r；x-api-key 长度=%d，authorization 长度=%d；请求头: %s',
            len(_token_candidates(request)), len(token), hint,
            len(request.headers.get('x-api-key', '')),
            len(request.headers.get('authorization', '')),
            _header_names(request),
        )
        return None, ip, _err('API Key 无效', 401, 'authentication_error', code='invalid_api_key')

    key, ip, error = gateway._authorize_key(request, key, ip, model,
                                          is_model_list=(model is None), mapped=mapped)
    if error is not None:
        return key, ip, protocolerrors.adapt(error, protocol='anthropic')
    return key, ip, None


def _header_names(request: Request) -> list[str]:
    """收到的请求头**名字**（不含值）。

    鉴权失败时写进日志：客户端到底把令牌放在哪个头里，是这类「配了却 401」
    问题唯一可靠的线索——且只记名字，不会把凭据写进日志。
    """
    try:
        return sorted({k.lower() for k in request.headers.keys()})
    except Exception:  # noqa: BLE001
        return []


def _text_of(content: object, *, path='content') -> str:
    """把 Anthropic 的 content（字符串或 block 数组）压成纯文本。"""
    if isinstance(content, str):
        return content
    if content is None:
        return ''
    if not isinstance(content, list):
        raise UnsupportedContentError(path)
    out: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get('type') not in ('text','image'):
            raise UnsupportedContentError(path+'[]')
        if isinstance(block, dict) and block.get('type') == 'text':
            out.append(str(block.get('text') or ''))
    return '\n'.join(p for p in out if p)


def _tokens_of_content(content: object) -> int:
    """`count_tokens` 专用的容错计数：**任何块都不许抛异常**。

    与 `_text_of` 的区别是刻意的：`_text_of` 走在真实转译路径上，遇到不认识的
    block 必须报错（静默丢掉用户内容比报错更糟）；而 `count_tokens` 是个
    **估算**接口，客户端每次带历史工具结果都会调它 —— 2026-11-24 前
    `tool_use` / `tool_result` / `thinking` / `document` 一律让它 500，
    Claude Code 这类客户端拿着 `Internal Server Error` 完全无法继续。

    不认识的块按 JSON 串长度计入：偏大是安全方向（见 `count_tokens` 说明），
    而少算会让客户端以为还能塞更多，真实请求才被上游以「上下文过长」拒绝。
    """
    if content is None:
        return 0
    if isinstance(content, str):
        return _estimate_tokens(content)
    if not isinstance(content, list):
        return _estimate_tokens(json.dumps(content, ensure_ascii=False, default=str))
    total = 0
    for block in content:
        if not isinstance(block, dict):
            total += _estimate_tokens(str(block))
            continue
        kind = block.get('type')
        if kind == 'text':
            total += _estimate_tokens(str(block.get('text') or ''))
        elif kind == 'image':
            # 图片按体积而非内容计：与真实分词器的数量级一致，且不需要解码。
            source = block.get('source') or {}
            total += _estimate_tokens(str(source.get('data') or ''))
        else:
            total += _estimate_tokens(json.dumps(block, ensure_ascii=False, default=str))
    return total


def _estimate_tokens(text: str) -> int:
    """按字符类别粗略估算 token 数（供 `count_tokens`，估不到上游分词器）。

    分开算的理由见 `count_tokens` 的说明：统一「字符数 / 3」对中文是严重低估，
    而低估会让客户端以为还能塞更多、真实请求却在发出时被上游以「上下文过长」
    拒绝，且用户看不出是估算接口给了错数字。高估才是安全方向。

      · CJK（汉字 / 假名 / 韩文）：约 1 字符 1 token（保守取整字符数）；
      · 其余：约 4 字符 1 token。

    只做数量级估算，**不追求精确**——它唯一的作用是让客户端留够余量。
    """
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        cp = ord(ch)
        # 汉字（含扩展 A/B）、日文假名、韩文音节与字母、CJK 标点与全角符号。
        # 判据用码位区间而不是 `unicodedata.east_asian_width`：后者对全角标点
        # 与韩文 Hangul Jamo 的分类在不同 Python 版本下有差异，区间判定稳定。
        if (0x3000 <= cp <= 0x9FFF or 0xAC00 <= cp <= 0xD7AF
                or 0xF900 <= cp <= 0xFAFF or 0xFF00 <= cp <= 0xFFEF
                or 0x20000 <= cp <= 0x2FA1F):
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def _image_url(source: object) -> str | None:
    """Anthropic 图片块 → data URL。不认识的形态返回 None（由调用方跳过）。"""
    if not isinstance(source, dict):
        return None
    if source.get('type') == 'base64':
        media = str(source.get('media_type') or 'image/png')
        data = str(source.get('data') or '')
        return f'data:{media};base64,{data}' if data else None
    if source.get('type') == 'url':
        url = str(source.get('url') or '')
        return url or None
    return None


def to_openai_request(body: dict) -> dict:
    """Anthropic 请求体 → OpenAI 请求体。

    最绕的一处是**工具结果**：Anthropic 把它当作 user 消息里的一个 block，
    而 OpenAI 要求它是**独立的 `role: tool` 消息**。因此一条 Anthropic 消息
    可能被拆成多条 OpenAI 消息（工具结果在前，剩余文本在后）。
    """
    out: dict = {'model': body.get('model'), 'stream': bool(body.get('stream'))}

    messages: list[dict] = []

    # system 是顶层字段 → 转成首条 system 消息
    system = body.get('system')
    if system:
        text = _text_of(system,path='system') if not isinstance(system, str) else system
        if text:
            messages.append({'role': 'system', 'content': text})

    for raw in body.get('messages') or []:
        if not isinstance(raw, dict):
            continue
        role = raw.get('role')
        content = raw.get('content')

        if isinstance(content, str):
            messages.append({'role': role, 'content': content})
            continue
        if not isinstance(content, list):
            continue

        parts: list[dict] = []      # 文本 / 图片（当前消息的常规内容）
        tool_calls: list[dict] = []  # assistant 发起的工具调用
        tool_results: list[dict] = []  # user 回传的工具结果 → 要拆成独立消息
        tool_images: list[dict] = []  # 工具结果里的图片 → 提升到后续 user 消息
        # 本条的推理文本（thinking 块）→ 挂到本条的 assistant 消息上，交给上游。
        # None = 没见到 thinking 块；空串 = 见到了但拿不到明文（两者必须区分：
        # 上游的兜底逻辑按**字段存在与否**判断有无痕迹，空串也算存在）。
        #
        # 实际写哪些字段由 `responses.attach_reasoning` 决定 —— 请求侧校验读的是
        # `reasoning`（不是 `reasoning_content`，见那里的说明）。
        thinking_text: str | None = None

        for block in content:
            if not isinstance(block, dict):
                raise UnsupportedContentError('messages[].content[]')
            kind = block.get('type')
            if kind == 'text':
                parts.append({'type': 'text', 'text': str(block.get('text') or '')})
            elif kind == 'image':
                url = _image_url(block.get('source'))
                if not url:
                    raise UnsupportedContentError('messages[].content[]')
                if url:
                    parts.append({'type': 'image_url', 'image_url': {'url': url}})
            elif kind in ('thinking', 'redacted_thinking'):
                # Anthropic 的推理块与 Responses 的 reasoning item 是同一个东西，
                # **不能丢**：腾讯对 DeepSeek 要求多轮回传推理内容，丢了会被拒
                # （11155 reasoning_content_missing）→ 该账号记一次失败 → 连续失败
                # 触发降级冷却 → 池里无可用账号 → 客户端重试变成与模型无关的 503
                # 死循环。详见 responses.py 里同类处理的说明。
                #
                # 解析按可靠性排序：`signature` 是我们发出去、客户端原样带回的凭据，
                # **优先**解它——它是唯一能还原完整推理原文的载体（`thinking` 明文
                # 可能被客户端截断）。解不开再回落明文。
                decoded = responses._decode_credential(block.get('signature'))
                if not decoded:
                    # `redacted_thinking` 只有加密串（`data`），拿不到明文；但**字段
                    # 存在**就是上游补丁的触发条件，所以带上密文比丢掉安全（它是密文，
                    # 不含可识别的自然语言指纹）。
                    raw_think = block.get('thinking')
                    if not isinstance(raw_think, str) or not raw_think:
                        raw_think = block.get('data')
                    decoded = raw_think if isinstance(raw_think, str) else ''
                # **累积**而不是覆盖：一条 assistant 里可能有多个 thinking 块
                # （分段推理 / redacted + 明文并存），只留最后一个会把前文丢掉。
                # 与 responses.py 的处理保持一致——两套协议面对的是同一份推理内容，
                # 行为不该因客户端选了哪个协议而不同。
                thinking_text = decoded if thinking_text is None else thinking_text + decoded
            elif kind == 'tool_use':
                tool_calls.append({
                    'id': str(block.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
                    'type': 'function',
                    'function': {
                        'name': str(block.get('name') or ''),
                        # OpenAI 的 arguments 是**字符串**，Anthropic 的 input 是对象
                        'arguments': json.dumps(block.get('input') or {}, ensure_ascii=False),
                    },
                })
            elif kind == 'tool_result':
                # OpenAI 的 role:tool 消息 content 只能是字符串，图片物理上无处安放。
                # 旧写法在「只有图片、没有文字」时落到 str(content) 兜底，会把整段
                # base64 连同结构标记压成 Python repr 文本发给上游——实测 3.3MB 的
                # 图被上游按 234 万 token 计数（prompt too long: 2349045 > 1048576），
                # 上下文瞬间撑爆且会话无法恢复。
                # 正确做法：tool 消息只留文字，图片提升到紧随其后的 user 消息。
                raw_result = block.get('content')
                result_text = _text_of(raw_result,path='messages[].content[].content')
                result_images: list[dict] = []
                if isinstance(raw_result, list):
                    for sub in raw_result:
                        if isinstance(sub, dict) and sub.get('type') == 'image':
                            url = _image_url(sub.get('source'))
                            if not url:
                                raise UnsupportedContentError('messages[].content[].content[]')
                            if url:
                                result_images.append(
                                    {'type': 'image_url', 'image_url': {'url': url}})
                if not result_text and not result_images:
                    # 既无文字也无图片：保留原兜底，未知形态仍以文本透出
                    result_text = str(raw_result or '')
                elif not result_text:
                    result_text = '[图片]'  # 上游要求 tool content 非空
                tool_images.extend(result_images)
                tool_results.append({
                    'role': 'tool',
                    'tool_call_id': str(block.get('tool_use_id') or ''),
                    'content': result_text,
                })

            else:
                raise UnsupportedContentError('messages[].content[]')

        # 工具结果必须先于本条的其余内容（它们对应上一轮 assistant 的调用）
        messages.extend(tool_results)
        # 工具结果里的图片提升到这里：并入同一条 user 消息，与人类上传的图片
        # 同等对待，上游（workbuddy2api → CodeBuddy）实测能识别为视觉输入。
        parts = tool_images + parts

        # 客户端发了 thinking 块、但里面没有可用内容（畸形输入）时记一条 WARN，
        # 值**保留**空串 —— 交给 attach_reasoning 补占位（口径见那里）。
        if thinking_text == '':
            # 空值**保留**（不置回 None）：`attach_reasoning` 见到空值会补一个
            # 空格交出去 —— 上游校验 len(reasoning)>0 且不 trim，空格过闸、
            # 空串不过（口径与上游 2026-09-19 commit 5657229 一致）。
            # 置 None 则整条推理字段都不挂，等于把「有痕迹」退回「没痕迹」。
            #
            # 记 WARN：畸形输入（客户端发来空的 thinking 块）此前完全静默，
            # 真遇到 11155 时看不出是哪个客户端这么发的。
            logger.warning(
                '客户端发来的 thinking 块无可提取内容 —— 将按上游口径补占位，'
                '若上游报 11155 请把此日志一并提供',
            )

        if tool_calls:
            msg: dict = {'role': 'assistant', 'tool_calls': tool_calls}
            text = '\n'.join(p['text'] for p in parts if p.get('type') == 'text')
            # 有工具调用时 content 通常是空的，但保留文本更稳（部分上游要求非 null）
            msg['content'] = text or None
            if thinking_text is not None:
                responses.attach_reasoning(msg, thinking_text)
            messages.append(msg)
        elif parts or thinking_text is not None:
            # 只有一个纯文本块时压平为字符串——多数上游对字符串更宽容
            if len(parts) == 1 and parts[0].get('type') == 'text':
                msg = {'role': role, 'content': parts[0]['text']}
            elif parts:
                msg = {'role': role, 'content': parts}
            else:
                # 本条只有 thinking 块、没有正文：仍要落一条 assistant 消息把痕迹
                # 带上，否则这段推理无处安放、等于又丢掉了。
                msg = {'role': role, 'content': None}
            # 只在 assistant 消息上挂 —— 腾讯的校验针对 assistant 回合；
            # 挂在别处会造成上游不认的组合，那比不挂更糟。
            if thinking_text is not None and role == 'assistant':
                responses.attach_reasoning(msg, thinking_text)
            messages.append(msg)

    out['messages'] = messages

    if body.get('max_tokens') is not None:
        out['max_tokens'] = body['max_tokens']
    for src, dst in (('temperature', 'temperature'), ('top_p', 'top_p')):
        if body.get(src) is not None:
            out[dst] = body[src]
    # 推理档位（issue #39）：Anthropic 的 output_config.effort / thinking.budget_tokens
    # → 上游的 reasoning_effort。不映射的话用户选了档位却拿到默认档，且无从自查。
    effort = _reasoning_effort(body)
    if effort:
        out['reasoning_effort'] = effort
    # 结构化输出（`output_config.format`）。显式给了约束就必须落实或明确报错，
    # 静默丢掉会让客户端以为拿到了受约束的结果，实际是自由生成。
    _apply_output_format(body, out)
    if body.get('stop_sequences'):
        out['stop'] = body['stop_sequences']
    if isinstance(body.get('metadata'), dict) and body['metadata'].get('user_id'):
        out['user'] = str(body['metadata']['user_id'])

    # Keep conversation-scoped routing separate from the user-scoped identity.
    for name in ('conversation_id', 'conversationId', 'prompt_cache_key'):
        value = body.get(name)
        if isinstance(value, str) and value.strip():
            out[name] = value
    meta = body.get('metadata')
    if isinstance(meta, dict):
        session_meta = {name: meta[name] for name in ('conversation_id', 'conversationId')
                        if isinstance(meta.get(name), str) and meta[name].strip()}
        if session_meta:
            out['metadata'] = session_meta

    tools = body.get('tools')
    if isinstance(tools, list) and tools:
        out['tools'] = [
            {
                'type': 'function',
                'function': {
                    'name': str(t.get('name') or ''),
                    'description': str(t.get('description') or ''),
                    'parameters': t.get('input_schema') or {'type': 'object', 'properties': {}},
                },
            }
            for t in tools
            if isinstance(t, dict) and t.get('name')
        ]

    choice = body.get('tool_choice')
    if isinstance(choice, dict):
        kind = choice.get('type')
        if kind == 'auto':
            out['tool_choice'] = 'auto'
        elif kind == 'any':
            out['tool_choice'] = 'required'
        elif kind == 'tool' and choice.get('name'):
            out['tool_choice'] = {
                'type': 'function',
                'function': {'name': str(choice['name'])},
            }
        elif kind == 'none':
            out['tool_choice'] = 'none'

        # `disable_parallel_tool_use` 是 Anthropic 的「这一轮只准调一个工具」开关，
        # 藏在 tool_choice 里而不是顶层。漏掉它，客户端以为并发被禁了、实际没禁：
        # 上游可能一次回多个 tool_use，客户端的串行编排会拿到意料之外的结果。
        # 只在显式要求禁用时映射——Anthropic 的默认（未给该字段）就是允许并发，
        # 而 OpenAI 侧默认同样是允许，因此不写字段即语义一致。
        if choice.get('disable_parallel_tool_use') is True:
            out['parallel_tool_calls'] = False
    return out


def _thinking_enabled(body: dict) -> bool:
    """请求是否启用了扩展思考。

    Anthropic 的形状是 `thinking: {'type': 'enabled', 'budget_tokens': N}`；
    关闭时客户端会写 `{'type': 'disabled'}` 或干脆不带这个字段。两种都算没启用。

    **`adaptive` 同样算启用**：新版 Claude Code 对「模型自适应决定思考量」的模型
    发 `{'type': 'adaptive', 'display': ...}`（无 `budget_tokens`）。而它判断一个
    模型是否支持 adaptive 的依据是**模型名是否在它的官方能力表里**——本地网关
    后面挂的 `cn:deepseek-v4-flash` 这类第三方模型名一律查不到，于是**全部**回落
    到 `adaptive`。只认 `enabled` 会让这些请求的推理在网关这一跳被整段丢弃：
    上游照常思考（`output_config.effort` 也照常传），但客户端一个 `thinking_delta`
    都收不到，表现为「思考过程不可见、`thinking_tokens` 恒为 0」。
    两种 type 对网关的语义相同——客户端能接受 thinking 块——因此都回。

    宽容处理**畸形值**：不是 dict、或缺 type，都按「没启用」—— 宁可少回一个
    thinking 块（客户端拿不到凭据时只是多花点 token 重新思考），也不要对着
    一个不认这种块的客户端硬塞。
    """
    think = body.get('thinking')
    if not isinstance(think, dict):
        return False
    return str(think.get('type') or '').lower() in ('enabled', 'adaptive')


# Anthropic 的 `output_config.effort` → 上游 `reasoning_effort` 的档位映射。
#
# 上游的档位命名取自腾讯 CodeBuddy 官方客户端，其**从低到高**是
# `off < minimal < low < medium < high < xhigh < max`（见 workbuddy2api 的
# `payload.go: effortRank`，`effort_catalog.go` 里各模型声明的也正是这套）。
# 也就是说 **`xhigh` 与 `max` 是两个不同的档**，`max` 更强。
#
# Anthropic 侧只用到 low/medium/high/max。名字重合的直接同名透传；`xhigh` 也接受
# （它本就是上游的合法档，客户端可能直接给出）。
#
# **不要把 `max` 降成 `xhigh`**：那会让「选最高档」实际拿到次高档，正是这个映射
# 要消除的「设了没用」。真正的「该模型支持哪些档」由上游自己的降级管线处理
# （`normalizeReasoningEffort` 会按 `effortRank` 降到 ≤ 请求档的最高支持档），
# 我们不重复实现那张表——重复就是两份事实来源。
_EFFORT_MAP = {
    'low': 'low',
    'medium': 'medium',
    'high': 'high',
    'xhigh': 'xhigh',
    'max': 'max',
}


def _reasoning_effort(body: dict) -> str | None:
    """把 Anthropic 侧的推理档位映射成上游的 `reasoning_effort`（无则 None）。

    两个来源，**优先级**：`output_config.effort`（显式档位）> `thinking.budget_tokens`
    （按预算分档）。

    为什么必须读它们（issue #39）：客户端（如 Claude Code）用它来控制思考深度，
    而此前 `to_openai_request` 把 `thinking` 整个吃掉、只用于「要不要回 thinking
    块」，`output_config` 更是**完全没读**。于是用户选了 high、实际发出去的是
    上游默认档——用户看到的现象是「调了档位但模型思考深度没变」，没法自查。

    `budget_tokens` → 档位的分界按官方文档的量级取：1024 是最小可用预算，
    4k 以下算 low、16k 以下算 medium、64k 以下算 high，再往上 max。
    精度不重要——它是「用户愿意花多少」的粗略表达，而上游还会按模型能力降级。

    **`thinking.type == 'disabled'` 时不发任何档位**（D-22）：上游只要收到
    `reasoning_effort` 就会思考，而客户端明确说了不要思考。此前这条判断不存在，
    `disabled` 请求仍按残留的 `budget_tokens` 档位发出去——用户拿到的是没请求过
    的思考（还按 token 计费）。`disabled` 是调用方对思考的显式表态，优先于
    两个档位来源；两者同时出现本身就是矛盾输入，取「不要思考」这一侧。
    """
    think = body.get('thinking')
    if isinstance(think, dict) and str(think.get('type') or '').strip().lower() == 'disabled':
        return None
    effort = None
    cfg = body.get('output_config')
    if isinstance(cfg, dict):
        raw = cfg.get('effort')
        if isinstance(raw, str) and raw.strip():
            effort = _EFFORT_MAP.get(raw.strip().lower())

    if effort is None:
        budget = think.get('budget_tokens') if isinstance(think, dict) else None
        if isinstance(budget, bool):
            budget = None
        if isinstance(budget, (int, float)) and budget > 0:
            if budget < 4096:
                effort = 'low'
            elif budget < 16384:
                effort = 'medium'
            elif budget < 65536:
                effort = 'high'
            else:
                # 最高一档是 `max`（不是 `xhigh`）：预算 ≥64k 表达的是「不限思考」，
                # 对应上游最强档。给 `xhigh` 会让这种请求拿不到应有的深度。
                effort = 'max'
    return effort


class OutputFormatError(ValueError):
    """`output_config.format` 显式给出但无法落实。"""

    def __init__(self, message: str, code: str = 'unsupported_output_format'):
        super().__init__(message)
        self.code = code


def _apply_output_format(body: dict, out: dict) -> None:
    """Anthropic 的 `output_config.format` → 上游 `response_format`。

    形状（客户端显式开启结构化输出时才会带）：

        {"output_config": {"format": {"type": "json_schema",
                                      "schema": {...}, "name": "..."}}}

    ## 为什么必须落实或报错

    此前这个字段完全没读：客户端以为拿到了符合 schema 的结果，实际是自由生成，
    而且**没有任何迹象**表明约束被丢掉了 —— 下游按 schema 解析时才炸，且已经
    付过费。所以「不认识」不能静默略过，只能明确拒绝。

    ## 为什么只在 `json_schema` 上放行

    上游只承诺按 JSON Schema 约束输出。`type` 是别的值（例如某些客户端的
    `text`、或未来的新类型）没有对应的上游语义，映射过去等于编一个行为出来。

    `name` 缺省补 `response`、`strict` 缺省补 `true`：这是已验证样本的形状，
    缺少 `name` 的上游会直接拒。客户端显式给出的同名键一律保留。
    """
    cfg = body.get('output_config')
    if not isinstance(cfg, dict):
        return
    fmt = cfg.get('format')
    if fmt is None:
        return
    if not isinstance(fmt, dict):
        raise OutputFormatError('output_config.format 必须是对象')
    kind = fmt.get('type')
    if not isinstance(kind, str) or kind.strip().lower() != 'json_schema':
        raise OutputFormatError('output_config.format.type 目前只支持 json_schema')
    schema = fmt.get('schema')
    if not isinstance(schema, dict) or not schema:
        # 空 schema 与缺 schema 都会让上游退化成「随便什么 JSON」，那和没约束
        # 一样却让客户端以为有约束 —— 必须拒。
        raise OutputFormatError('output_config.format.schema 必须是非空对象',
                                'invalid_output_format')
    name = fmt.get('name')
    if not isinstance(name, str) or not name.strip():
        name = 'response'
    strict = fmt.get('strict')
    if not isinstance(strict, bool):
        strict = True
    out['response_format'] = {
        'type': 'json_schema',
        'json_schema': {'name': name.strip(), 'strict': strict, 'schema': schema},
    }


def _thinking_block(text: str) -> dict:
    """Anthropic 的 thinking 块：`thinking` 给人看，`signature` 供客户端回传。

    两个字段缺一不可（见 responses.py 里 `_encode_credential` 的完整说明）：
      · 只有 `thinking` → 客户端没有可回传的签名，**整个块被丢弃**，下一轮不带
        推理痕迹，DeepSeek 报 11155（issue #36 报的正是这个）；
      · 只有 `signature` → 界面上看不到思考过程。

    `signature` 用与 Responses `encrypted_content` 相同的编解码——同一轮对话在
    两套协议间切换时凭据仍能解开。
    """
    return {
        'type': 'thinking',
        'thinking': text,
        'signature': responses._encode_credential(text),
    }


#: 预算耗尽时的对外文案。流式（错误事件）与非流式（400 响应体）共用同一句，
#: 免得同一件事在两条路径上给出两种说法。真正的定义在 `observability`，
#: 三个协议入口共用一份。
BUDGET_EXHAUSTED_MESSAGE = observability.BUDGET_EXHAUSTED_MESSAGE


class OutputBudgetExhausted(ValueError):
    """上游把输出预算全花在思考上，正文与工具都没有产出。

    这不是「成功但答案很短」：`finish_reason` 是 `length`，客户端拿到的是一个
    空回答。按成功交付会被原样无限重试，所以必须报成失败（错误码统一为
    `output_budget_exhausted`），同时**不惩罚账号** —— 账号是健康的，只是这一次
    预算不够。
    """


def _budget_exhausted(translator) -> bool:
    """这次流是否属于「预算耗尽、什么都没交付」。

    三条同时成立（与非流式 `to_anthropic_response` 的口径一致）：
      · `finish_reason` 是 `length`；
      · 没有交付任何**非空白**正文；
      · 上游没有发过任何工具调用分片。

    思考增量不算交付：它对客户端是不可见输入，不能当成答案。判为真时按失败
    收尾（发 `error` 事件、不发 `message_stop`），否则客户端会把空回答当成功
    并原样重试。
    """
    if str(getattr(translator, '_deferred_finish', '') or '') != 'length':
        return False
    if getattr(translator, 'saw_visible', False):
        return False
    return not getattr(translator, 'tools', None)


def _content_text(value) -> str:
    """上游 `content` 的正文提取：字符串，或 content-parts 数组。

    OpenAI 兼容上游的 `content` 有两种合法形态：普通字符串，以及
    `[{'type': 'text', 'text': '...'}, ...]`（多段正文 / 富内容模型）。原来这里
    只认 `isinstance(text, str)`，数组形态被**静默丢弃**，客户端拿到 `content: []`
    + `end_turn` —— 既看不到答案，也不会重试（D-20）。

    数组里没有可交付的正文（例如只有图片块）时**报错而不是回空**：Anthropic
    的 text 块表达不了它，回空等于又一次静默丢答案。
    """
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        texts = [part['text'] for part in value
                 if isinstance(part, dict) and isinstance(part.get('text'), str)]
        if texts or not value:
            return ''.join(texts)
        raise ValueError('上游 content 数组里没有可交付的正文')
    raise ValueError(f'上游 content 类型无法交付：{type(value).__name__}')


def to_anthropic_response(data: dict, model: str, *, thinking: bool = False) -> dict:
    """OpenAI 非流式响应 → Anthropic 响应体。

    thinking=True 时在最前面加一个带 `signature` 的 thinking 块（推理原文 +
    可回传凭据）。见 `_thinking_block` 的说明。
    """
    choice = (data.get('choices') or [{}])[0] if isinstance(data.get('choices'), list) else {}
    message = choice.get('message') or {}
    usage = data.get('usage') or {}

    content: list[dict] = []
    reasoning = message.get('reasoning_content')
    if thinking and isinstance(reasoning, str) and reasoning:
        content.append(_thinking_block(reasoning))
    text = _content_text(message.get('content'))
    if text:
        content.append({'type': 'text', 'text': text})

    from ..outputlimits import tool_object, maximum_bytes
    calls=message.get('tool_calls') or []
    if not isinstance(calls,list) or len(calls)>MAX_STREAM_TOOLS:
        raise ToolBodyError('Invalid upstream tool call list')
    if calls and choice.get('finish_reason') not in ('tool_calls','stop'):
        raise ToolBodyError('Upstream tool turn did not complete')
    identities=set()
    for call in calls:
        if not isinstance(call, dict):
            raise ToolBodyError('Invalid upstream tool call')
        fn = call.get('function') or {}
        if not isinstance(fn,dict):raise ToolBodyError('Invalid upstream tool function')
        identity,name=call.get('id'),fn.get('name')
        if (not isinstance(identity,str) or not identity or identity in identities or
                not isinstance(name,str) or not name or
                max(len(identity.encode()),len(name.encode()))>MAX_TOOL_METADATA_BYTES):
            raise ToolBodyError('Invalid upstream tool identity')
        identities.add(identity)
        raw_args = fn.get('arguments')
        try:parsed=tool_object(raw_args)
        except ValueError as exc:raise ToolBodyError(str(exc)) from exc
        if len(raw_args.encode())>maximum_bytes():raise ToolBodyError('Upstream tool arguments exceed the configured limit')
        content.append({
            'type': 'tool_use',
            'id': identity,
            'name': name,
            'input': parsed,
        })

    finish = str(choice.get('finish_reason') or '')
    # 预算耗尽且什么都没交出去：不是成功，是失败。判据与流式那条路径完全一致
    # （`length` + 没有正文 + 没有任何工具调用），思考块不算「交付」。
    if finish == 'length' and not calls and not text.strip():
        raise OutputBudgetExhausted(BUDGET_EXHAUSTED_MESSAGE)
    if len(content)>MAX_STREAM_TOOLS:
        from ..outputlimits import OutputLimitExceeded
        raise OutputLimitExceeded('Too many translated content blocks')
    result = {
        'id': 'msg_' + uuid.uuid4().hex[:20],
        'type': 'message',
        'role': 'assistant',
        'model': model,
        'content': content,
        'stop_reason': 'tool_use' if calls else _STOP_REASON.get(str(choice.get('finish_reason')), 'end_turn'),
        'stop_sequence': None,
        # 口径转换见 _usage_fields：Anthropic 的 input 不含缓存，
        # 直接发 prompt_tokens 会让客户端把缓存算两遍。
        'usage': _usage_fields(usage),
    }
    from ..outputlimits import OutputBudget
    OutputBudget().add(result)
    return result


def _event(name: str, payload: dict) -> bytes:
    """Anthropic SSE 事件：带 `event:` 行，且**两道换行**结尾。"""
    return f'event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()


MAX_STREAM_TOOLS = 128
MAX_TOOL_ARGUMENT_BYTES = 4 << 20
MAX_TOOL_METADATA_BYTES = 4096


class _ToolFailure(Enum):
    """Bounded internal labels. Never derive a label from a provider string."""

    INVALID_CALLS = 'invalid_calls'
    INVALID_INDEX = 'invalid_index'
    CALL_LIMIT = 'call_limit'
    INVALID_METADATA = 'invalid_metadata'
    CHANGED_IDENTITY = 'changed_identity'
    METADATA_LIMIT = 'metadata_limit'
    ARGUMENT_TYPE = 'argument_type'
    ARGUMENT_LIMIT = 'argument_limit'
    INVALID_UNICODE = 'invalid_unicode'
    LENGTH_FINISH = 'length_finish'
    UNEXPECTED_FINISH = 'unexpected_finish'
    MISSING_ID = 'missing_id'
    MISSING_NAME = 'missing_name'
    DUPLICATE_ID = 'duplicate_id'
    EMPTY_ARGUMENTS = 'empty_arguments'
    INVALID_ARGUMENTS = 'invalid_arguments'


class ToolStreamError(ValueError):
    """Malformed upstream tool stream, without call metadata or arguments."""

    def __init__(self, reason: _ToolFailure):
        super().__init__(reason.value)
        self.reason = reason


class ToolBodyError(ValueError):
    """Malformed non-streaming tool output; never executable as a raw wrapper."""


class _StreamTranslator:
    """OpenAI SSE → Anthropic 事件流的转换状态机。

    为什么需要状态机而不是逐块替换：Anthropic 的流是**有结构**的——每个内容块
    必须先 `content_block_start`、增量若干次 `content_block_delta`、再
    `content_block_stop`，且块有递增的 `index`；整条消息还要用
    `message_start` / `message_delta` / `message_stop` 包起来。
    而 OpenAI 只给一串无结构的 delta，**没有任何"边界"信息**，所以边界只能由
    我们在遇到内容类型切换或流结束时自己推断。

    文本与工具调用的增量语义也不同：
      · 文本        → `text_delta`
      · 工具调用参数 → `input_json_delta`，且参数是**分片**下发的
        （`{"loc` + `ation": ...}`），必须原样透传片段、由客户端拼接。
    """

    def __init__(self, model: str, *, thinking: bool = False) -> None:
        self.model = model
        # 请求里是否启用了思考（`thinking.type == 'enabled'`）。只有启用时才回
        # thinking 块：没启用的客户端不会处理这种块，多出来反而可能被当成异常
        # （issue #36 的建议，也是 Anthropic 官方行为——不开思考就没有该块）。
        self.thinking = thinking
        self.msg_id = 'msg_' + uuid.uuid4().hex[:20]
        self.started = False
        self.finished = False
        self.text_index: int | None = None       # 当前打开的文本块
        # OpenAI call indices and Anthropic block indices are different domains.
        # Collect by upstream index, then emit sequential blocks. Some SDK
        # contentBlock/inputJson callbacks still refer to the last opened block.
        self.tools: dict[int, dict] = {}
        self.tool_argument_bytes = 0
        self.tool_failure: _ToolFailure | None = None
        self.think_index: int | None = None      # 当前打开的思考块
        self.think_buf = []                      # 思考全文（用于算签名）
        from ..outputlimits import OutputBudget
        self.output_budget = OutputBudget()
        self.next_index = 0
        self.tool_seen = False
        # 是否见过正文增量：首字延迟据此判定（用「第一个含正文的 delta」，而不是
        # 「第一个 chunk」——后者会把建连时间也算进去，数字偏小且失真）
        self.saw_content = False
        # 是否见过**非空白**正文。`saw_content` 只是「有 delta」，纯空白也算；
        # 而「预算耗尽算不算成功」要看有没有真正交付出去的字（口径见
        # `_budget_exhausted`），所以两者必须分开。
        self.saw_visible = False
        self.input_tokens = 0
        self.output_tokens = 0
        # 缓存两段（Anthropic 把它们与 input 并列，见 _usage_fields）
        self.cache_read = 0
        self.cache_write = 0

    def _start_message(self) -> list[bytes]:
        self.started = True
        return [_event('message_start', {
            'type': 'message_start',
            'message': {
                'id': self.msg_id,
                'type': 'message',
                'role': 'assistant',
                'model': self.model,
                'content': [],
                'stop_reason': None,
                'stop_sequence': None,
                'usage': {'input_tokens': self.input_tokens, 'output_tokens': 0},
            },
        })]

    def _close(self, index: int | None) -> list[bytes]:
        if index is None:
            return []
        return [_event('content_block_stop', {'type': 'content_block_stop', 'index': index})]

    def _close_think(self) -> list[bytes]:
        """关掉思考块。**先把签名发完，再 stop**。

        顺序不能反：`content_block_stop` 之后到达的 delta 会被客户端丢弃
        （块已经关闭），签名就白发了 —— 而签名正是客户端回传推理的唯一凭据，
        丢了它等于整个修复失效（issue #36）。
        """
        if self.think_index is None:
            return []
        index, self.think_index = self.think_index, None
        out = [_event('content_block_delta', {
            'type': 'content_block_delta',
            'index': index,
            'delta': {
                'type': 'signature_delta',
                'signature': responses._encode_credential(''.join(self.think_buf)),
            },
        })]
        out += self._close(index)
        return out

    def _open_think(self) -> list[bytes]:
        self._check_item_budget()
        self.think_buf = []  # each signature covers exactly this thinking block
        self.think_index = self.next_index
        self.next_index += 1
        return [_event('content_block_start', {
            'type': 'content_block_start',
            'index': self.think_index,
            'content_block': {'type': 'thinking', 'thinking': ''},
        })]

    def _tool_delta(self, call: dict) -> list[bytes]:
        index = call.get('index')
        if type(index) is not int or not 0 <= index < MAX_STREAM_TOOLS:
            raise ToolStreamError(_ToolFailure.INVALID_INDEX)
        fn = call.get('function')
        if fn is None:
            fn = {}
        if not isinstance(fn, dict):
            raise ToolStreamError(_ToolFailure.INVALID_CALLS)
        if index not in self.tools:
            if len(self.tools) >= MAX_STREAM_TOOLS:
                raise ToolStreamError(_ToolFailure.CALL_LIMIT)
            self.tools[index] = {'id': '', 'name': '', 'block': None, 'arguments': bytearray(),
                                 'deferred': False, 'emitted': 0, 'sealed': False}
        tool = self.tools[index]
        for name, value in (('id', call.get('id')), ('name', fn.get('name'))):
            if value is None or value == '':
                continue
            if not isinstance(value, str):
                raise ToolStreamError(_ToolFailure.INVALID_METADATA)
            if tool['sealed']:
                if value != tool[name]:
                    raise ToolStreamError(_ToolFailure.CHANGED_IDENTITY)
                continue  # repeated complete metadata does not create another tool
            current = tool[name]
            # 单字符重复仍按分片拼接（既有契约：a + a = aa）；
            # 多字符完整重复才按上游重复元数据去重（call_1/Bash）。
            if value == current and len(value) >= 2:
                continue  # 上游重复完整 id/name，不拼成 call_1call_1 / BashBash
            if current and value.startswith(current) and len(value) > len(current):
                merged = value  # 先分片、后补全：用补全值替换
            elif current.endswith(value) and len(value) >= 2:
                merged = current  # 重复尾部片段
            else:
                merged = current + value
            if len(merged.encode('utf-8')) > MAX_TOOL_METADATA_BYTES:
                raise ToolStreamError(_ToolFailure.METADATA_LIMIT)
            tool[name] = merged
        args = fn.get('arguments')
        if args is not None and not isinstance(args, str):
            raise ToolStreamError(_ToolFailure.ARGUMENT_TYPE)
        if args:
            encoded = args.encode('utf-8')
            size = len(encoded)
            if self.tool_argument_bytes + size > MAX_TOOL_ARGUMENT_BYTES:
                raise ToolStreamError(_ToolFailure.ARGUMENT_LIMIT)
            self.tool_argument_bytes += size
            tool['arguments'].extend(encoded)
            if not tool['id'] or not tool['name']:
                tool['deferred'] = True
            elif not tool['deferred']:
                tool['sealed'] = True
        # Tool argument streaming is deferred until validated completion. This
        # keeps both index-based and last-block SDK callbacks on the same owner.
        return []

    def _emit_tool(self, tool: dict) -> list[bytes]:
        out = []
        if tool['block'] is None:
            self._check_item_budget()
            tool['block'] = self.next_index
            self.next_index += 1
            self.tool_seen = True
            out.append(_event('content_block_start', {
                'type': 'content_block_start', 'index': tool['block'],
                'content_block': {'type': 'tool_use', 'id': tool['id'],
                                  'name': tool['name'], 'input': {}},
            }))
        if len(tool['arguments']) > tool['emitted']:
            args = tool['arguments'][tool['emitted']:].decode('utf-8')
            out.append(_event('content_block_delta', {
                'type': 'content_block_delta', 'index': tool['block'],
                'delta': {'type': 'input_json_delta', 'partial_json': args},
            }))
        tool['emitted'] = len(tool['arguments'])
        return out

    def abort(self) -> list[bytes]:
        """An error/cancellation ends transport; it is not a successful message_stop."""
        self.finished = self.failed = True
        self.tools.clear()
        self.think_buf = []
        return []

    def _check_item_budget(self):
        if self.next_index>=responses.MAX_OUTPUT_ITEMS:
            from ..outputlimits import OutputLimitExceeded
            raise OutputLimitExceeded('Upstream response exceeds the output item limit')

    @bounded_events
    def feed(self, obj: dict) -> list[bytes]:
        """喂一个 OpenAI SSE 的 data 对象，返回要下发的事件。"""
        out: list[bytes] = []
        # 已经收尾过就不再吐事件：上游若在带 finish_reason 的帧之后**继续发内容帧**
        # （它自己有 bug，或被打穿），客户端会收到 message_stop 之后的事件，
        # 而那些块永远等不到 content_block_stop —— 协议被污染。
        if self.finished:
            return out
        try:
            self.output_budget.add(obj)
        except UnicodeError:
            # A JSON escape can decode to an unpaired surrogate. The byte
            # budget may see it before _tool_delta attempts UTF-8 encoding.
            choices = obj.get('choices')
            choice = choices[0] if isinstance(choices, list) and choices else None
            if isinstance(choice, dict):
                delta = choice.get('delta') or choice.get('message')
                if isinstance(delta, dict) and delta.get('tool_calls'):
                    self.abort()
                    raise ToolStreamError(_ToolFailure.INVALID_UNICODE) from None
            raise
        if not self.started:
            out += self._start_message()

        # 非流式写法的 usage 也可能出现在末尾帧
        usage = obj.get('usage')
        if isinstance(usage, dict):
            # 只累积**原始**数值，口径转换留到发送时（_usage_fields）——
            # 因为 Anthropic 的 input 要减掉缓存，而这里是「上游原始值」。
            self.input_tokens = _as_int(usage.get('prompt_tokens')) or self.input_tokens
            self.output_tokens = _as_int(usage.get('completion_tokens')) or self.output_tokens
            self.cache_read = _as_int(usage.get('prompt_cache_hit_tokens')) or self.cache_read
            self.cache_write = _as_int(usage.get('prompt_cache_write_tokens')) or self.cache_write

        if getattr(self,'_deferred_finish',None):
            return out

        choices = obj.get('choices')
        if not isinstance(choices, list) or not choices:
            return out
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get('delta') or choice.get('message') or {}
        if not isinstance(delta, dict):
            delta = {}

        # 推理增量（上游的 `reasoning_content`）→ thinking 块。
        # 只有请求里启用了思考才回：没启用的客户端不处理这种块。
        # 位置在文本之前——与上游给增量的顺序一致（先思考后正文）。
        reasoning = delta.get('reasoning_content')
        if self.thinking and isinstance(reasoning, str) and reasoning:
            if self.think_index is None:
                out += self._close(self.text_index)
                self.text_index = None
                out += self._open_think()
            self.think_buf.append(reasoning)
            out.append(_event('content_block_delta', {
                'type': 'content_block_delta',
                'index': self.think_index,
                'delta': {'type': 'thinking_delta', 'thinking': reasoning},
            }))

        text = delta.get('content')
        if isinstance(text, str) and text:
            self.saw_content = True
            if text.strip():
                self.saw_visible = True
            # 切到正文前先把思考块关掉（含发签名）——思考与正文是两个块，
            # 顺序保证签名在对应的正文之前送达。
            out += self._close_think()
            if self.text_index is None:
                self._check_item_budget()
                self.text_index = self.next_index
                self.next_index += 1
                out.append(_event('content_block_start', {
                    'type': 'content_block_start',
                    'index': self.text_index,
                    'content_block': {'type': 'text', 'text': ''},
                }))
            out.append(_event('content_block_delta', {
                'type': 'content_block_delta',
                'index': self.text_index,
                'delta': {'type': 'text_delta', 'text': text},
            }))

        calls = delta.get('tool_calls') or []
        if not isinstance(calls, list):
            self.abort()
            raise ToolStreamError(_ToolFailure.INVALID_CALLS)
        for call in calls:
            if not isinstance(call, dict):
                self.abort()
                raise ToolStreamError(_ToolFailure.INVALID_CALLS)
            try:
                out += self._tool_delta(call)
            except ToolStreamError:
                self.abort()
                raise
            except UnicodeError:
                self.abort()
                raise ToolStreamError(_ToolFailure.INVALID_UNICODE) from None

        finish = choice.get('finish_reason')
        if finish:
            if getattr(self,'defer_finish',False):
                self._deferred_finish=str(finish)
            else:
                out += self.finish(str(finish))
        return out

    @bounded_events
    def finish(self, finish_reason: str | None = None, *, force: bool = False) -> list[bytes]:
        """收尾：关掉打开的块，发 message_delta + message_stop（幂等）。"""
        if self.finished:
            return []
        out: list[bytes] = []
        # Validate per-call JSON before claiming completion. The bytes sent to
        # clients remain unchanged; malformed/truncated arguments never run as {}.
        try:
            if self.tools and finish_reason not in (None,'tool_calls','stop'):
                raise ToolStreamError(_ToolFailure.LENGTH_FINISH if finish_reason == 'length'
                                      else _ToolFailure.UNEXPECTED_FINISH)
            identities = set()
            for tool in self.tools.values():
                if not tool['id']:
                    raise ToolStreamError(_ToolFailure.MISSING_ID)
                if not tool['name']:
                    raise ToolStreamError(_ToolFailure.MISSING_NAME)
                if tool['id'] in identities:
                    raise ToolStreamError(_ToolFailure.DUPLICATE_ID)
                identities.add(tool['id'])
                from ..outputlimits import tool_object
                raw=tool['arguments']
                if not raw:
                    raise ToolStreamError(_ToolFailure.EMPTY_ARGUMENTS)
                tool_object(raw.decode('utf-8') if isinstance(raw,(bytes,bytearray)) else raw)
        except (ValueError, RecursionError) as exc:
            self.tool_failure = (exc.reason if isinstance(exc, ToolStreamError)
                                 else _ToolFailure.INVALID_ARGUMENTS)
            self.abort()
            return [_event('error', {'type': 'error', 'error': {
                'type': 'api_error', 'code': 'invalid_upstream_tool_stream',
                'message': 'Upstream tool arguments are incomplete or invalid',
            }})]
        self.finished = True
        if not self.started:
            out += self._start_message()
        # 思考块先关（含发签名）：顺序与开块顺序一致，也让签名一定落在 stop 之前
        out += self._close_think()
        out += self._close(self.text_index)
        for index in sorted(self.tools):
            tool = self.tools[index]
            out += self._emit_tool(tool)
            out += self._close(tool['block'])
        self.text_index = None
        self.tools.clear()

        reason = finish_reason
        # 出现过工具调用但上游没给 finish_reason 时，按 tool_use 收尾更贴近实际
        if reason is None and force and self.tool_seen:
            reason = 'tool_calls'
        # message_delta 发的是**累计 usage**，必须把 input_tokens 一并带上。
        #
        # 此前只发了 output_tokens —— 而 Anthropic 规范里 input_tokens 应当出现在
        # 这里（message_start 那一刻上游还没给 usage，所以那里必然是 0，真实值
        # 只能在末尾补）。少了它，客户端**整条流里再也看不到真实的输入量**，
        # 只能回退成按字符估算（中文会被低估约 1.5 倍），上下文余量也跟着算错。
        # 社区实测：网关侧统计 7447 万，客户端只显示 3648 万，差了整整一倍
        # （issue #39）。
        out.append(_event('message_delta', {
            'type': 'message_delta',
            'delta': {'stop_reason': _STOP_REASON.get(str(reason), 'end_turn'), 'stop_sequence': None},
            'usage': _usage_fields({
                'prompt_tokens': self.input_tokens,
                'completion_tokens': self.output_tokens,
                'prompt_cache_hit_tokens': self.cache_read,
                'prompt_cache_write_tokens': self.cache_write,
            }),
        }))
        out.append(_event('message_stop', {'type': 'message_stop'}))
        return out


# SSE 解析缓冲的上限。正常 SSE 是「一行一条 data:」，缓冲里始终只留半行；
# 如果上游持续吐出不含换行的数据（实现有 bug、或上游被换成了别的东西），
# 缓冲会一直长下去直至吃光内存——所以到上限就中止转发并落一条日志。
# 1 MiB 远大于任何正常的单行 SSE（含大段 tool_use 参数也只几十 KB）。
MAX_SSE_BUFFER = 1 << 20


@router.post('/v1/messages')
async def messages(request: Request):
    """Anthropic Messages API。"""
    body, err = await gateway._read_json_body(request)
    if err:
        # Preserve 408/413/415/503 and retry advice from the shared body guard.
        return protocolerrors.adapt(err, protocol='anthropic')

    model = body.get('model')
    if not isinstance(model, str) or not model.strip():
        return _err('model 必须是字符串')
    # max_tokens 在 Anthropic 协议里是**必填项**，缺失即 400（与 OpenAI 不同）
    if body.get('max_tokens') is None:
        return _err('缺少必填字段 max_tokens')
    from .. import outputlimits
    try:
        outputlimits.inspect(body, 'anthropic')
    except outputlimits.Invalid as exc:
        observability.mark_error(exc.code)
        return _err(str(exc), code=exc.code)
    # 越界的 max_tokens 会被上游包装成 503（见 gateway.clamp_max_tokens 的说明）。
    # 在必填性校验之后压回上限，转换层就能拿到已收敛的值。
    gateway.clamp_max_tokens(body)

    # 鉴权：与 gateway._authorize 同一套检查、同一顺序（见该函数说明）
    # 映射先算：版本归属判的是**映射后**的实际模型名（issue #47）
    mapped = gateway._map_model(model)
    key, ip, auth_err = _authorize(request, model, mapped=mapped)
    if auth_err:
        return auth_err

    ua = request.headers.get('user-agent')
    stream = bool(body.get('stream'))
    # 客户端是否启用了扩展思考（Anthropic 的 `thinking: {type:'enabled'}`）。
    # 只有启用时才在响应里回 thinking 块——没启用的客户端不处理这种块，
    # 多出来可能被当成协议异常（issue #36 的建议，也与官方行为一致）。
    want_thinking = _thinking_enabled(body)

    try:
        payload = to_openai_request(body)
    except Exception as exc:  # noqa: BLE001
        await gateway._record_async(key, ip, model, mapped or '', 400, 0, 0, 0, ua, str(exc), False)
        return _err(f'请求转换失败：{exc}',code=getattr(exc,'code',None))

    if mapped:
        payload['model'] = mapped
    # 先算键、后注入：返回值就是注入前的客户端原值摘要（A2 / SWO-85）。
    session_key = gateway._inject_session_key(payload, request)

    if stream:
        payload.setdefault('stream_options', {})
        if isinstance(payload['stream_options'], dict):
            payload['stream_options'].setdefault('include_usage', True)

    # 上游按密钥解析（多上游 / 分组隔离）；绑定缺失或停用时明确报错，不回落。
    upstream, upstream_error = gateway._upstream_for(
        key, ip=ip, model=model, mapped=mapped or '', ua=ua)
    if upstream_error is not None:
        return protocolerrors.adapt(upstream_error, protocol='anthropic')
    gateway._stamp_route(upstream, model, mapped or model)
    url = f'{upstream["base_url"]}/v1/chat/completions'
    wire = await gateway._prepare_forward_async(key,payload, request=request)
    if isinstance(wire, JSONResponse):
        return protocolerrors.adapt(wire, protocol='anthropic')
    # Any native adapter must observe preparation's budget/authorization refusal
    # before it is allowed to contact an upstream.
    if getattr(request.state, 'requested_platform', '') == 'trae':
        return await trae_native_messages(request, body, key, ip, model,
                                          mapped or '', ua, upstream, stream, session_key)
    started = time.time()

    # U13（2026-10-28）：与 gateway `_chat` **共用同一套预算对象**（连接 / 首包 /
    # 流中空闲 / 总时长 / 取消）。改动前这里只有
    # `http_client(UPSTREAM_TIMEOUT, connect=5)`：连接有 5s 预算，其余全压在
    # httpx 的 read timeout（每次 read 的间隔）上 —— 首包没有单独口径，
    # **总时长完全没有上界**，上游只要持续吐字节，流就能一直续命。
    budgets = deadline_mod.request_budgets(config.UPSTREAM_TIMEOUT)
    request_deadline = deadline_mod.Deadline(budgets)
    _timeouts = deadline_mod.transport_timeouts(budgets)

    if not stream:
        try:
            async with observability.AuditedClientContext(config.http_client(_timeouts['timeout'], connect=_timeouts['connect'], identity=gateway._forwarding_identity(key,upstream), bounded_response=True)) as client:
                resp = await deadline_mod.buffered_post(client,url,content=wire,
                    headers=await gateway._upstream_headers_async(upstream),deadline=request_deadline)
            state=observability.current.get()
            if state:
                state.account=(getattr(resp,'headers',{}) or {}).get('x-wb-account-uid')
            latency = int((time.time() - started) * 1000)
            usage: dict = {}
            try:
                data = await gateway._response_json_async(resp, cancelled_receipt=lambda value:
                    gateway._record_cancelled_response(key, ip, model, mapped or '',
                        value, started, ua, session_key=session_key))
                usage = gateway._response_usage(data)
            except OutputLimitExceeded:
                raise
            except Exception:  # noqa: BLE001
                data = None
            if resp.status_code < 400:
                try:
                    if not gateway._valid_chat_response(data):
                        raise ValueError('invalid upstream chat response')
                    converted = JSONResponse(to_anthropic_response(data, model, thinking=want_thinking))
                except OutputBudgetExhausted as exc:
                    # 400 而不是 502：上游与账号都正常，是这一次的输出预算不够。
                    # 不记 `_mark_invalid_response` / `_mark_output_limit_failure` ——
                    # 那两个是「上游坏了」的口径，会把健康账号推进冷却。
                    await gateway._record_async(key, ip, model, mapped or '', 400,
                                    _as_int(usage.get('prompt_tokens')),
                                    _as_int(usage.get('completion_tokens')), latency,
                                    ua, str(exc), False, usage=usage, session_key=session_key)
                    return _err(str(exc), 400, 'invalid_request_error',
                                code='output_budget_exhausted')
                except Exception as exc:
                    if isinstance(exc,OutputLimitExceeded):gateway._mark_output_limit_failure()
                    else:gateway._mark_invalid_response()
                    await gateway._record_async(key, ip, model, mapped or '', 502,
                                    _as_int(usage.get('prompt_tokens')),
                                    _as_int(usage.get('completion_tokens')), latency,
                                    ua, str(exc), False, usage=usage, session_key=session_key)
                    return _err('上游返回了无法解析的响应', 502, 'api_error', code=(
                        'upstream_output_limit' if isinstance(exc,OutputLimitExceeded)
                        else 'invalid_upstream_tool_body' if isinstance(exc,ToolBodyError) else 'upstream_invalid_body'))
            # 整份 usage 交过去（而不是只取 credit）：扣费与提示词缓存三段
            # 都在这一份里，分开取就会出现「某条协议缓存永远是空的」（issue #69）。
            error_response = (_upstream_error(data if data is not None else resp.text,
                              resp.status_code, resp.headers) if resp.status_code >= 400 else None)
            await gateway._record_async(
                key, ip, model, mapped or '', resp.status_code,
                _as_int(usage.get('prompt_tokens')), _as_int(usage.get('completion_tokens')),
                latency, ua, _error_diagnostic(error_response, resp.status_code)
                if error_response is not None else None, False,
                usage=usage, session_key=session_key,
            )
            if error_response is not None:
                return error_response
            return converted
        except deadline_mod.RetainedMemoryExceeded:
            await gateway._record_async(key, ip, model, mapped or '', 503, 0, 0,
                            int((time.time() - started) * 1000), ua,
                            'response memory capacity full', False, session_key=session_key)
            return protocolerrors.adapt(gateway._response_capacity_error(), protocol='anthropic')
        except OutputLimitExceeded:
            gateway._mark_output_limit_failure()
            message='Upstream output exceeds the configured byte limit'
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0,
                            int((time.time() - started) * 1000), ua, message, False,
                            session_key=session_key)
            return _err(message, 502, 'api_error', code='upstream_output_limit')
        except deadline_mod.BudgetExceeded as exc:
            # U13：时间预算用尽 → 与「上游不可用」同一个状态码（502 api_error），
            # 不新增 504，保持 Messages 侧错误码语义不变；文案指明是哪一类预算。
            failure = deadline_mod.classify_budget_exceeded(exc)
            gateway._mark_pre_stream_failure(exc)
            latency = int((time.time() - started) * 1000)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua,
                            failure.message, False, session_key=session_key)
            return _err(failure.message, 502, 'api_error', code='upstream_timeout')
        except Exception as exc:  # noqa: BLE001
            latency = int((time.time() - started) * 1000)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua, str(exc), False,
                            session_key=session_key)
            return protocolerrors.adapt(
                gateway._oai_error_with_blip(gateway._public_upstream_error(upstream), 502, exc),
                protocol='anthropic')

    # ── 流式 ────────────────────────────────────────────────
    client = config.http_client(_timeouts['timeout'], connect=_timeouts['connect'], identity=gateway._forwarding_identity(key,upstream), bounded_response=True)
    resp = None
    try:
        req = client.build_request('POST', url, content=wire,
                                   headers=await gateway._upstream_headers_async(upstream))
        # 首包预算从「请求发出」算到「响应头到达」——与 gateway `_chat` 同口径。
        resp = await deadline_mod.await_headers(client.send(req, stream=True),
                                                request_deadline)
    except (asyncio.CancelledError, GeneratorExit) as exc:
        gateway._mark_pre_stream_failure(exc)
        await gateway._close_pending_response(resp, client, budgets)
        await gateway._record_async(key, ip, model, mapped or '', 499, 0, 0,
                        int((time.time() - started) * 1000), ua, 'client cancelled before stream', True,
                        session_key=session_key)
        raise
    except deadline_mod.BudgetExceeded as exc:
        await gateway._close_pending_response(resp, client, budgets)
        failure = deadline_mod.classify_budget_exceeded(exc)
        gateway._mark_pre_stream_failure(exc)
        latency = int((time.time() - started) * 1000)
        await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua,
                        failure.message, True, session_key=session_key)
        return _err(failure.message, 502, 'api_error', code='upstream_timeout')
    except Exception as exc:  # noqa: BLE001
        await gateway._close_pending_response(resp, client, budgets)
        latency = int((time.time() - started) * 1000)
        await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua, str(exc), True,
                        session_key=session_key)
        return protocolerrors.adapt(
            gateway._oai_error_with_blip(gateway._public_upstream_error(upstream), 502, exc),
            protocol='anthropic')

    status_code = resp.status_code
    # U13：流中错误帧要带上游请求 ID。开流之后状态码已定，ID 是客户端唯一还能
    # 拿去对上游工单的线索；取不到就是 None，不编造。
    upstream_request_id = gateway._upstream_request_id(resp)

    # A-001 修复（2026-10-27 审计 S1）：上游拒绝时不能把它塞进 200 的 SSE 流。
    # 此前 status_code 算出来却从未使用，返回的是硬编码 200 + 流式 —— 外部
    # Claude Code 等客户端会把 429/5xx 当成功（不重试、不报错、只显示空回答），
    # 且网关侧的失败率在 HTTP 层完全不可见。这里先读干净错误体、关连接，
    # 用真实状态码回错，流式分支只处理 <400 的正常响应。
    if status_code >= 400:
        text = ''
        try:
            captured = await deadline_mod.read_error_body(resp, request_deadline, preserve_status=True)
            text = captured.decode('utf-8', 'replace')
        except (asyncio.CancelledError, GeneratorExit) as exc:
            gateway._mark_pre_stream_failure(exc)
            await gateway._record_async(key, ip, model, mapped or '', 499, 0, 0,
                            int((time.time() - started) * 1000), ua, 'client cancelled before stream', True,
                            session_key=session_key)
            raise
        except (deadline_mod.BudgetExceeded, deadline_mod.ErrorBodyTooLarge) as exc:
            gateway._mark_pre_stream_failure(exc)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0,
                            int((time.time() - started) * 1000), ua, str(exc), True,
                            session_key=session_key)
            code = 'upstream_timeout' if isinstance(exc, deadline_mod.BudgetExceeded) else 'upstream_invalid_body'
            return _err(str(exc), 502, 'api_error', code=code)
        except Exception:  # noqa: BLE001  读不到错误体不影响回错
            text = f'上游 HTTP {status_code}'
        finally:
            await gateway._close_pending_response(resp, client, budgets)
        latency = int((time.time() - started) * 1000)
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = text
        error_response = _upstream_error(data, status_code, resp.headers)
        usage = gateway._response_usage(data)
        await gateway._record_async(key, ip, model, mapped or '', status_code,
                        _as_int(usage.get('prompt_tokens')), _as_int(usage.get('completion_tokens')),
                        latency, ua, _error_diagnostic(error_response, status_code), True, usage=usage,
                        session_key=session_key)
        return error_response

    async def gen():
        translator=_StreamTranslator(model, thinking=want_thinking)
        translator.defer_finish=True
        audit=observability.StreamAudit(MAX_SSE_BUFFER)
        error_text=None
        first_token_ms=None
        cancelled=False
        captured=bytearray()
        state=observability.current.get()
        if state:
            state.account=(getattr(resp,'headers',{}) or {}).get('x-wb-account-uid')

        def _mark_first_byte() -> None:
            if state and state.first_byte_ms is None:
                state.first_byte_ms=int((time.time()-started)*1000)

        try:
            # U13：首包 / 流中空闲 / 总时长三类预算在这里逐块施加（与 gateway 的
            # 转发热路径同一实现）。客户端取消（CancelledError）原样上抛，由外层
            # close_stream 在 client_cancel_s 内有界关闭上游 —— 不在这里吞掉取消。
            async for chunk in deadline_mod.iterate_with_budgets(
                    deadline_mod.decoded_bytes(resp), request_deadline,
                    on_first_chunk=_mark_first_byte):
                if resp.status_code >= 400:
                    captured.extend(chunk[:max(0,min(2000,MAX_SSE_BUFFER)-len(captured))])
                    error_text=bytes(captured).decode('utf-8','replace')[:500] or f'上游 HTTP {resp.status_code}'
                    audit.error_stage='upstream'
                    continue
                for obj in audit.feed(chunk):
                    if isinstance(obj.get('error'),dict):
                        error_text=audit.error
                        break
                    for event in translator.feed(obj):
                        yield event
                    if audit.saw_useful and first_token_ms is None:
                        first_token_ms=int((time.time()-started)*1000)
                        gateway.requestperf.mark('first_useful')
                if audit.error:
                    error_text=audit.error
                if error_text:
                    break
            for obj in audit.finish():
                if isinstance(obj.get('error'),dict):
                    error_text=audit.error
                    break
                for event in translator.feed(obj):
                    yield event
                if audit.saw_useful and first_token_ms is None:
                    first_token_ms=int((time.time()-started)*1000)
                    gateway.requestperf.mark('first_useful')
            if not error_text:
                error_text=audit.error or (None if audit.completed else '上游流提前结束：未收到可信终止事件')
        except (asyncio.CancelledError,GeneratorExit):
            cancelled=True
            raise
        except deadline_mod.BudgetExceeded as exc:
            # U13：预算用尽与传输异常走**同一个**终止分支（不重放已开始的生成）。
            failure = deadline_mod.classify_budget_exceeded(exc)
            error_text = failure.message
            audit.error_stage = failure.error_stage
            audit.error_code = 'upstream_timeout'
            logger.warning('stream budget exceeded request_id=%s kind=%s',
                           state.request_id if state else None, failure.kind)
        except deadline_mod.RetainedMemoryExceeded:
            error_text='网关响应处理容量已满，本次回答已中止'
            audit.error_stage='admission'
            audit.error_code='gateway_capacity_exceeded'
        except OutputLimitExceeded:
            error_text='Upstream output exceeds the configured byte limit'
            audit.error_stage='protocol'
            audit.error_code='upstream_output_limit'
        except ToolStreamError as exc:
            translator.tool_failure = exc.reason
            error_text='Upstream tool stream is invalid or exceeds its limit'
            audit.error_stage='protocol'
            audit.error_code='invalid_upstream_tool_stream'
        except Exception as exc:
            error_text=f'上游流传输或协议异常：{type(exc).__name__}'
            audit.error_stage='stream_read'
            logger.warning('stream failed request_id=%s error=%s',state.request_id if state else None,type(exc).__name__)
        finally:
            try:
                if not cancelled:
                    if not error_text and _budget_exhausted(translator):
                        # 预算耗尽、什么都没交付：改走错误收尾（下面那个分支），
                        # 不发 message_stop —— 空回答 + 成功终止 = 客户端静默重试。
                        error_text = BUDGET_EXHAUSTED_MESSAGE
                        audit.error = error_text
                        audit.error_stage = 'upstream'
                        audit.error_code = 'output_budget_exhausted'
                    if error_text:
                        # U13：流中错误事件与流前 JSON 错误**同一套契约** ——
                        # 保留上游业务 code、gateway_hint 与上下游两个 ID。
                        # 既有字段（type/message）不变；code 与 ID 只在能确定时出现。
                        _error = {'type': 'api_error', 'message': error_text}
                        if audit.error_hint:
                            _error['gateway_hint'] = audit.error_hint
                        if audit.error_code:
                            _error['code'] = audit.error_code
                        _payload = {'type': 'error', 'error': _error}
                        if state:
                            _payload['request_id'] = state.request_id
                        if upstream_request_id:
                            _payload['upstream_request_id'] = upstream_request_id
                        if audit.error_code=='upstream_output_limit':
                            _payload=output_limit_failure('messages',request_id=state.request_id if state else None,
                                upstream_request_id=upstream_request_id)
                        yield _event('error', _payload)
                        for event in translator.abort():
                            yield event
                    else:
                        for event in translator.finish(getattr(translator,'_deferred_finish',None),force=True):
                            yield event
                        if getattr(translator,'failed',False):
                            error_text='上游工具参数不完整'
                            audit.error=error_text
                            audit.error_stage='protocol'
                            audit.error_code='invalid_upstream_tool_stream'
            except (asyncio.CancelledError,GeneratorExit):
                cancelled=True
                raise
            except OutputLimitExceeded:
                error_text='Upstream output exceeds the configured byte limit'
                audit.error_stage='protocol'
                audit.error_code='upstream_output_limit'
                translator.failed=True
                yield _event('error',output_limit_failure('messages',request_id=state.request_id if state else None))
            finally:
                # Keep the SSE error and the stable outcome code unchanged. Only
                # our own validation failures carry a reason in the request log.
                if (not cancelled and audit.error_code == 'invalid_upstream_tool_stream'
                        and translator.tool_failure is not None):
                    error_text = f'上游工具流异常 [tool_stream:{translator.tool_failure.value}]'
                    audit.error = error_text
                observability.set_stream_state(audit,error_text,cancelled)
                try:
                    # U13：取消关闭窗口 = budgets.client_cancel_s（三条协议同一口径）。
                    await observability.close_stream(
                        resp,client,timeout=deadline_mod.close_timeout(budgets))
                finally:
                    usage=audit.usage
                    await gateway._record_async(key,ip,model,mapped or '',resp.status_code,
                        _as_int(usage.get('prompt_tokens')),_as_int(usage.get('completion_tokens')),
                        int((time.time()-started)*1000),ua,error_text,True,
                        usage=usage,first_token=first_token_ms,session_key=session_key)

    return observability.ManagedStreamingResponse(gen(),cleanup=lambda:observability.close_stream(resp,client,timeout=deadline_mod.close_timeout(budgets)), status_code=200, media_type='text/event-stream')


@router.post('/v1/messages/count_tokens')
async def count_tokens(request: Request):
    """粗略估算输入 token 数。

    Claude Code 等客户端会先调这个接口来决定上下文还能塞多少。我们拿不到
    上游的分词器，**只能给粗略估算**。

    ## 估算口径：按字符类别分开算（不是统一「字符数 / 3」）

    早先这里是 `(字符数 + 2) // 3`，而注释同时写着「宁可高估」——**两者是矛盾的**：
    除 3 对 ASCII 大致合理（英文约 4 字符/token），但对中日韩文是**严重低估**
    （汉字通常 1–1.5 字符/token，除 3 会把一段中文算成实际的 1/3）。用户报的
    症状正是「估算偏低」（issue #39）：中文调用方按这个数留余量，真实请求却超限。

    高估是安全方向（客户端少塞一点，请求仍能过），低估会让请求在真正发出时被
    上游以「上下文过长」拒绝，且用户完全看不出是估算接口给了错数字。

    所以按脚本分开加权：
      · CJK（汉字 / 假名 / 韩文）按 ~1 字符 1 token；
      · 其余（拉丁、代码、JSON）按 ~4 字符 1 token；
      · 每个 block 再加一点结构开销（role、分隔符等），因为真实分词时
        消息边界会引入额外 token，纯按字符数算必然偏低。
    """
    # 体积上限：这个端点同样对外开放，不能成为绕过网关请求体上限的后门
    # （gateway._read_json_body 逐块累加、不信任 Content-Length，正是为此）。
    body, err = await gateway._read_json_body(request)
    if err:
        return protocolerrors.adapt(err, protocol='anthropic')

    # 完整鉴权：早先这里只挑了个「能解析的密钥」就放行，把停用 / 过期 / 配额 /
    # IP 白名单 / 限流**全漏了**——被吊销的密钥照样能调这个端点。现在与
    # /v1/messages 走同一条路径（`_authorize`）。
    # count_tokens 允许不带 model（那是常态），故 model 为 None 时按「模型发现
    # 类请求」处理：跳过版本与模型白名单，其余约束照常生效。
    model = body.get('model') if isinstance(body.get('model'), str) else None
    # 同样是「映射先于鉴权」：客户端在发消息前先数 token，用的还是别名——
    # 若这里按请求名判版本，配了别名映射的密钥会在这一步就被打回（issue #47）
    _mapped = gateway._map_model(model)
    _key, _ip, auth_err = _authorize(request, model, mapped=_mapped)
    if auth_err:
        return auth_err

    # 兜底：这是估算接口，任何意外都只能降级成一个偏大的数字，绝不能 500。
    # 客户端（Claude Code 等）在每次发消息前都会先调它，一次 500 就整轮中断。
    try:
        total = 0
        blocks = 0
        system = body.get('system')
        if system:
            blocks += 1
            total += _tokens_of_content(system)
        for msg in body.get('messages') or []:
            if isinstance(msg, dict):
                blocks += 1
                total += _tokens_of_content(msg.get('content'))
        for tool in body.get('tools') or []:
            if isinstance(tool, dict):
                blocks += 1
                total += _estimate_tokens(
                    json.dumps(tool, ensure_ascii=False, default=str))
    except Exception as exc:  # noqa: BLE001 - 估算失败不许升级成 500
        logging.getLogger('workbuddy.anthropic').warning(
            'count_tokens estimation failed, falling back to body size: %s', exc)
        # 退化成「请求体 JSON 字节数 / 4」：比任何精确估算都保守，也绝不会偏小到
        # 让客户端把超长上下文发出去。
        try:
            raw = len(json.dumps(body, ensure_ascii=False, default=str))
        except Exception:  # noqa: BLE001
            raw = 4096
        return JSONResponse({'input_tokens': max(1, raw // 4)})
    # 每块 4 token 的结构开销：消息/工具边界在真实分词里都要额外占位。
    # 这部分是「宁可高估」的落点之一。
    return JSONResponse({'input_tokens': max(1, total + blocks * 4)})

from .. import observability
