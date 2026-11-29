"""OpenAI Responses API 兼容层（`/v1/responses`）。

为什么需要
----------
上游只有 OpenAI **Chat Completions** 接口。一批客户端（Codex、DeepSeek
Harness 的 `openai-responses` 协议、部分 OpenAI 官方 SDK 用法）只发
**Responses** 协议——请求体是 `input` 而不是 `messages`、`instructions` 是顶层
字段、工具是扁平形状；响应体是 `output` 数组、流式是一串
`response.output_text.delta` 事件。两者不是"参数改名"级别的差别，所以只能在
本层做双向翻译。

本模块只做**协议翻译**，其余（密钥鉴权、版本隔离、IP 管控、配额、限流、
日志与用量记账）**一律复用 gateway 既有实现**——多一个协议不该走一套新逻辑。
响应体里的模型名回填**用户请求的名字**（不是映射后的上游名），否则客户端会
认为「我请求的模型被换掉了」。

关于流式事件的形状
------------------
事件名与字段**不是猜的**，是对着客户端的解析实现逐条对齐的
（`@earendil-works/pi-ai` 的 `api/openai-responses*.js`，DeepSeek Harness 走它）。
其中两条硬性要求：

  · 流**必须以 `response.completed` 之类的事件收尾**——该实现若没见到终止事件
    会直接抛 `stream ended before a terminal response event`，客户端看到的是
    「失败」而不是「空回答」；所以收尾事件不能省。
  · 文本增量与 `output_item.added` 的 `output_index` **必须一致**——解析器按
    `output_index` 建立并检索"槽位"，对不上时增量被**静默丢弃**（表现为
    「有回复但内容为空」，比报错更难查）。

上游报错时**不**中途插入 SSE 错误帧，而是直接回非流式错误体（见 `_failed`）：
状态码得以保留，客户端按正常 HTTP 错误处理——这与本网关
「错误状态码要能穿过客户端折叠层」的修正是同一件事（issue #18）。
"""
from __future__ import annotations

import base64
import json
import asyncio
import re
import logging
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from ..outputlimits import bounded_events, OutputLimitExceeded, output_limit_failure

from .. import config, keysvc, upstreamsvc
from .. import deadline as deadline_mod
from . import gateway

logger = logging.getLogger('workbuddy.responses')

router = APIRouter(tags=['responses'])

# 单个请求最多翻译多少个 output item（文本/推理/工具各算一个）。设上限是因为
# 事件里的 index 由我们分配、与上游数组同长；上游给的畸形数据不该让我们无限
# 追加对象（正常一次回答只有几个 item）。
MAX_OUTPUT_ITEMS = 256


class ToolSearchArgumentsError(ValueError):
    """A client tool search must contain complete JSON object arguments."""


class ToolArgumentsError(ToolSearchArgumentsError):
    """A regular function must retain a valid, complete upstream identity/input."""


class CustomToolArgumentsError(ValueError):
    """Custom/freeform tool output cannot be executed through a function wrapper."""


def _tool_inner(tool: dict) -> dict:
    inner = tool.get('function') if isinstance(tool.get('function'), dict) else tool
    return inner if isinstance(inner, dict) else {}


def _tool_name(tool: dict) -> str:
    name = _tool_inner(tool).get('name')
    return name if isinstance(name, str) else ''


def _sanitize_tool_name(name: str) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '_', name).strip('_')
    return (cleaned[:64] or 'tool')


class _ToolBridge:
    """展开 namespace 子工具供 Chat 使用，并在回程还原 Responses 元数据。"""

    def __init__(self, tools: object, inputs: object = None):
        self.chat_tools: list[dict] = []
        self.parallel_tool_calls = True
        self.custom_names: set[str] = set()
        self._forward: dict[str, str] = {}
        self._reverse: dict[str, tuple[str, str, str | None]] = {}
        self._taken: set[str] = set()
        self._next_suffix: dict[str, int] = {}
        self.search_names: set[str] = set()
        self.search_name = ''
        self._seen: set[tuple[str, ...]] = set()
        history = inputs if isinstance(inputs, list) else []
        declarations = [t for t in tools if isinstance(t, dict)
                        and t.get('type') == 'tool_search'] if isinstance(tools, list) else []
        if any(t.get('execution', 'server') != 'client' for t in declarations):
            raise ToolSearchArgumentsError('This gateway supports client-executed tool search only.')
        search_history = [i for i in history if isinstance(i, dict)
                          and i.get('type') in ('tool_search_call', 'tool_search_output')]
        if any(i.get('execution', 'client') != 'client' for i in search_history):
            raise ToolSearchArgumentsError('Hosted tool search history is not supported.')
        history_search = bool(search_history)
        self.discovery = bool(declarations or history_search)
        if isinstance(tools, list):
            self._walk(tools, ())
        for item in history:
            if isinstance(item, dict) and item.get('type') in ('tool_search_output', 'additional_tools'):
                loaded = item.get('tools')
                if isinstance(loaded, list):
                    self._walk(loaded, (), loaded=True)
        if self.discovery:
            self.search_name = self._unique('tool_search', 'codex_tool_search')
            self.search_names.add(self.search_name)
            spec = declarations[0] if declarations else {}
            self.chat_tools.append({'type': 'function', 'function': {
                'name': self.search_name,
                'description': spec.get('description') or 'Search for additional tools to load for the next model call. The client executes this search.',
                'parameters': spec.get('parameters') or {'type': 'object', 'properties': {
                    'query': {'type': 'string'}, 'limit': {'type': 'number'}}, 'required': ['query']},
            }})

    def _unique(self, preferred: str, fallback: str) -> str:
        base = _sanitize_tool_name(preferred) if preferred else _sanitize_tool_name(fallback)
        name, n = base, self._next_suffix.get(base, 2)
        while name in self._taken:
            suffix = '_' + str(n)
            name = (base[:64 - len(suffix)] + suffix) if len(base) + len(suffix) > 64 else base + suffix
            n += 1
        self._taken.add(name)
        self._next_suffix[base] = n
        return name

    def _walk(self, tools: list, path: tuple[str, ...], *, loaded: bool = False) -> None:
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            kind = tool.get('type')
            if kind == 'tool_search':
                continue
            if self.discovery and tool.get('defer_loading') and not loaded:
                continue
            name = _tool_name(tool)
            namespace = kind == 'namespace' or (kind in (None, '') and any(
                isinstance(tool.get(field), list) for field in ('tools', 'children', 'functions')))
            if namespace:
                if len(path) >= 4:
                    raise ToolSearchArgumentsError('Tool namespaces support at most four levels.')
                children = next((tool[field] for field in ('tools', 'children', 'functions')
                                 if isinstance(tool.get(field), list) and tool[field]), [])
                if isinstance(children, list) and name:
                    self._walk(children, path + (name,), loaded=loaded)
                continue
            if not name:
                continue
            strict = _tool_inner(tool).get('strict')
            if strict is not None and strict is not False:
                raise StructuredOutputError('该上游未提供严格工具参数保证，不能接受 strict=true', 'unsupported_strict_tools')
            identity = path + (name,)
            if identity in self._seen:
                continue
            self._seen.add(identity)
            preferred = name if name not in self._taken else '__'.join(path + (name,))
            chat_name = self._unique(preferred, '__'.join(path + (name,)))
            self._forward.setdefault(name, chat_name)
            self._forward[chat_name] = chat_name
            if path:
                self._forward['.'.join(path + (name,))] = chat_name
                self._forward['__'.join(path + (name,))] = chat_name
            restored_kind = 'custom' if kind == 'custom' else 'function'
            namespace = '.'.join(path) if path else None
            self._reverse[chat_name] = (name, restored_kind, namespace)
            spec = {
                'type': 'function',
                'function': {
                    'name': chat_name,
                    'description': str(_tool_inner(tool).get('description') or ''),
                    'parameters': _tool_inner(tool).get('parameters')
                    or {'type': 'object', 'properties': {}},
                },
            }
            if restored_kind == 'custom':
                self.custom_names.add(chat_name)
                spec['function']['description'] += (
                    '\nPass the complete raw text for this custom tool in the input string. '
                    'Do not encode it as function arguments inside that string. '
                    'Any custom grammar is not enforced by this Chat Completions bridge.'
                )
                spec['function']['parameters'] = {
                    'type': 'object',
                    'properties': {
                        'input': {
                            'type': 'string',
                            'description': 'Complete raw custom tool input.',
                        },
                    },
                    'required': ['input'],
                    'additionalProperties': False,
                }
                fmt = tool.get('format')
                if (
                    isinstance(fmt, dict)
                    and fmt.get('type') == 'grammar'
                    and isinstance(fmt.get('definition'), str)
                ):
                    spec['function']['description'] += (
                        '\nRequested grammar (guidance only):\n' + fmt['definition']
                    )
            self.chat_tools.append(spec)

    def outbound_name(self, name: object, namespace: object = None) -> str:
        value = name if isinstance(name, str) else ''
        if isinstance(namespace, str) and namespace:
            qualified = f'{namespace}.{value}'
            if qualified in self._forward:
                return self._forward[qualified]
        return self._forward.get(value, value)

    def restore(self, name: object) -> tuple[str, str, str | None]:
        value = name if isinstance(name, str) else ''
        return self._reverse.get(
            value,
            (value, 'custom' if value in self.custom_names else 'function', None),
        )

    def validate_output_name(self, name: str) -> None:
        # Include dynamically loaded discovery declarations, but do not apply
        # this output-only check to old conversation history.
        if self.chat_tools and name not in self._reverse and name not in self.search_names:
            raise ToolArgumentsError('Upstream tool name does not match a declared tool')

    def authorize_search(self, choice: object) -> None:
        allowed = choice not in ('none',)
        if isinstance(choice, dict):
            allowed = choice.get('type') == 'tool_search' or (
                choice.get('type') == 'allowed_tools' and any(
                    isinstance(t, dict) and t.get('type') == 'tool_search'
                    for t in choice.get('tools', [])
                )
            )
        self.search_names = {self.search_name} if allowed and self.search_name else set()


def _custom_tool_names(body: dict) -> set[str]:
    return _ToolBridge(body.get('tools')).custom_names


def _custom_input(raw: object) -> str:
    """Decode the temporary Chat wrapper used for a Responses custom tool.

    The wrapper is deliberately strict: a malformed or ambiguous custom call
    must fail instead of being emitted as an executable ordinary function call.
    """
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique_object) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        raise CustomToolArgumentsError(
            'Custom tool arguments must be a JSON object containing only string input.') from None
    if not isinstance(value, dict) or set(value) != {'input'} or not isinstance(value['input'], str):
        raise CustomToolArgumentsError(
            'Custom tool arguments must be a JSON object containing only string input.')
    return value['input']


def _as_int(value: object) -> int:
    return gateway.metering._int_or_none(value)[0] or 0


def _event(name: str, payload: dict) -> bytes:
    """Responses 的 SSE 帧：`event:` 行 + 单行 data + 空行结尾。

    与 Chat Completions 的裸 `data:` 不同，这里**必须**带 `event:` 行——解析器
    按 `event:` 分派；只给 data 会让它拿不到类型而直接跳过。
    """
    return f'event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()


def _upstream_error_code(data: object) -> str | None:
    """取上游错误体里的业务 code（U13：错误契约要求保留它）。

    客户端靠 code 分支（该重试 / 该改配置 / 该换模型），只给文案就只能靠猜。
    上游没给就是 None —— `_oai_error` 会写 `code: null`（与改动前一致）。
    """
    if not isinstance(data, dict):
        return None
    err = data.get('error')
    if isinstance(err, dict):
        code = err.get('code')
        if isinstance(code, (str, int)) and not isinstance(code, bool):
            return str(code)[:128]
        return None
    return None


def _failed(message: str, status: int, err_type: str = 'api_error',
            code: str | None = None, hint: str | None = None,
            upstream_request_id: str | None = None, *,
            retry_after: int | None = None) -> JSONResponse:
    """错误回非流式 JSON（带状态码），而不是 SSE 错误帧。

    流一旦以 200 开始，状态码就固定了——错误只能裹在事件里，客户端会把它当作
    「流正常结束」。所以错误一律在**开流之前**用真实状态码回掉。

    `hint` 透传上游的 `error.gateway_hint`（并列的可执行建议；为空时不写字段）。
    U13：同时带上**上下游两个 ID**（`request_id` 取当前 request state，
    `upstream_request_id` 由调用方从上游响应头取）——没有就不写，不编造。
    """
    state = observability.current.get()
    return gateway._oai_error(
        message, status, err_type, code, hint,
        request_id=state.request_id if state is not None else None,
        upstream_request_id=upstream_request_id, retry_after=retry_after)


def _upstream_error_text(data: object, resp: object = None,
                         *, fallback: str = '') -> str:
    """从上游错误体里取出人可读的原因（拿不到就退回原文/默认文案）。

    顺序是「越具体越优先」：OpenAI 形状的 error.message → 顶层 message →
    整段 JSON 摘要 → 未解析的响应原文 → 兜底文案。
    """
    if isinstance(data, dict) and data:
        err = data.get('error')
        if isinstance(err, dict):
            msg = err.get('message')
            if isinstance(msg, str) and msg.strip():
                return msg
        elif isinstance(err, str) and err.strip():
            return err
        msg = data.get('message')
        if isinstance(msg, str) and msg.strip():
            return msg
        return str(data)[:300]
    if isinstance(fallback, str) and fallback.strip():
        return fallback
    text = getattr(resp, 'text', '') if resp is not None else ''
    if isinstance(text, str) and text.strip():
        return text[:300]
    return '上游返回错误'


# ── 请求：Responses → Chat Completions ───────────────────────

def _text_of_parts(content: object) -> tuple[str, list[dict]]:
    """拆出 input 里的文本与图片，返回 (文本, OpenAI 内容块列表)。

    两种内容的走向不同：文本可以压平成字符串（上游对字符串最宽容），但只要
    出现图片就必须保留块数组结构，否则图片会丢。
    """
    if isinstance(content, str):
        return content, []
    if content is None:
        return '', []
    if not isinstance(content, list):
        raise StructuredOutputError('Unsupported input content at input[].content','unsupported_content_type')
    texts: list[str] = []
    blocks: list[dict] = []
    for part in content:
        if not isinstance(part, dict):
            raise StructuredOutputError('Unsupported input content at input[].content[]','unsupported_content_type')
        kind = str(part.get('type') or '')
        if kind in ('input_text', 'output_text', 'text', 'summary_text'):
            text = part.get('text')
            if isinstance(text, str) and text:
                texts.append(text)
                blocks.append({'type': 'text', 'text': text})
        elif kind == 'encrypted_content':
            text = part.get('encrypted_content')
            if text is not None and not isinstance(text,str):
                raise StructuredOutputError('Unsupported reasoning value at input[].content[]','unsupported_content_type')
            if isinstance(text, str) and text:
                if text.startswith('gAAAAA'):
                    raise StructuredOutputError('Unsupported opaque reasoning at input[].content[]','unsupported_content_type')
                # 部分客户端把明文任务放进这个字段，按普通文本保留，不能静默丢弃。
                texts.append(text)
                blocks.append({'type': 'text', 'text': text})
        elif kind in ('input_image', 'image_url'):
            url = part.get('image_url') or part.get('url')
            # Responses 允许 image_url 是字符串或 {url: ...}
            if isinstance(url, dict):
                url = url.get('url')
            if isinstance(url, str) and url:
                blocks.append({'type': 'image_url', 'image_url': {'url': url}})
            else:
                raise StructuredOutputError('Unsupported image source at input[].content[]','unsupported_content_type')
        else:
            raise StructuredOutputError('Unsupported input content block at input[].content[]', 'unsupported_content_type')
    return '\n'.join(texts), blocks


# ── 推理内容的「凭据」编码 ────────────────────────────────
#
# 为什么要它：DeepSeek 在思考模式下要求客户端把上一轮的推理内容原样带回
# （不带就报 11155 `reasoning_content_missing`）。两套协议里，客户端回传的推理
# 块按规范应当带凭据：
#
#   · Responses：`store:false` 时带 `encrypted_content` 的 reasoning 项
#     （OpenAI 官方用它做无状态加密推理）；
#   · Anthropic：带 `signature` 的 `thinking` 块。
#
# 没有凭据时**不同客户端行为不同**（这点被 issue #37 的抓包纠正过，别想当然）：
# 实测 Codex 在 `encrypted_content` 为 null 时**并不会丢弃**整项，它靠 `summary`
# 里的明文照样把推理带了回来。所以凭据不是「唯一的回传载体」，而是「规范要求的
# 载体」——给上它更稳（客户端换版本、或多轮里 summary 被截断时仍能还原完整原文）。
#
# 这段历史值得记住：v1.0.51 只修了输入侧，v1.0.53 补了凭据，两次都以为修好了
# 却不生效——因为断言写的都是我们自己输出的东西。教训是**断言要盯着需要的行为**，
# 而不是自己的输出形状。
#
# 面板不需要真加密：这两个字段在协议里的语义就是「客户端原样搬来搬去的不透明
# 串」，我们做**可逆编码**即可（base64 包装明文）。用可逆而不是真加密还有个
# 好处：客户端把它们回传回来时，我们能直接还原出推理原文去满足腾讯的校验。
_CRED_PREFIX = 'wbm1:'


def _encode_credential(text: str) -> str:
    """把推理原文编码成可回传的凭据串。"""
    return _CRED_PREFIX + base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii')


def _decode_credential(raw: object) -> str | None:
    """解回推理原文；不是本面板编出来的（前缀不符 / 解码失败）返回 None。

    不能对任意串盲解：客户端可能回传**真·OpenAI** 的加密串（我们从没生成过），
    那种解不开也不该报错，交给调用方回落其它来源。
    """
    if not isinstance(raw, str) or not raw.startswith(_CRED_PREFIX):
        return None
    try:
        return base64.urlsafe_b64decode(raw[len(_CRED_PREFIX):].encode('ascii')).decode('utf-8')
    except Exception:  # noqa: BLE001
        return None


def attach_reasoning(msg: dict, text: str) -> None:
    """把推理文本挂到 assistant 消息上，**两个字段名都写**（`reasoning` + `reasoning_content`）。

    来历（社区报告，issue #37）：报告称腾讯**请求侧**校验读的是 `reasoning`
    而不是 `reasoning_content`，并给出 8 组对照实验——同一份出站 body 原样
    503（`11155`），仅补 `reasoning` 就 200。

    **我自己没能复现那份矩阵**（2026-09-18，真实账号直连腾讯、7 种构造全部
    200，含报告里说必然 503 的基线；带 tools、带 thinking=enabled+high、
    带会话连续性头、9 消息 3 assistant 回合的形态都试过）。所以「腾讯校验
    `reasoning`」这一点**尚无本仓的实测支持**，保留两个字段是**对冲**而非确证：

      · 多写一个上游不认的字段无害（未知字段被忽略）——代价为零；
      · 万一报告描述的形态在别的模型/部署上成立，我们已经被覆盖。

    已知为真、可依赖的两点（读上游源码得到，与本仓实验一致）：
      · `reasoning_content` 确实是**响应侧**的字段名（腾讯 SSE 回放推理用它）；
      · 上游的兜底 `backfillReasoningContent` **读 `reasoning`** 并把它复制到
        `reasoning_content`，且见到 `reasoning_content` 已存在就跳过。

    最后一点值得留意：正因为上游见到 `reasoning_content` 就跳过，**我们挂了
    这个字段反而会让上游那道兜底不生效**。这也是「两个都写」更稳的另一个理由
    ——万一字段名真有讲究，我们不依赖上游兜底也能过。

    ## 空文本要补一个空格（不是挂空串）

    校验是 `len(reasoning) > 0` 且**不做 trim**：空白串过闸、空串不过。
    所以没有真实推理文本时补一个空格 `" "`，而不是空串或干脆不挂。

    这条判据来自上游（2026-09-19 commit 5657229，采纳社区 issue #37 的判定表
    并复验）：它对每条 assistant 都保证 `reasoning` 非空，无内容时同样补空格，
    理由是「该字段是透传校验位、不是内容消费位」，且官方客户端有同类占位先例
    （Moonshot 的 `"-"`）。官方的理由是它是**校验位**而非内容位，所以占位不会
    污染模型上下文。

    **注意区分两种「空」**：
      · 客户端**回了真实推理**（哪怕只有几个字节）→ 用原文，别动；
      · 客户端回的推理项里确实取不到任何内容 → 补空格占位。
    第二种是畸形输入（正常客户端不会把空的 reasoning item 发回来），
    补占位是为了不让整轮请求因为这个字段被拒。
    """
    # 空 → 单个空格：上游校验 len>0 且不 trim，空串过不了、空白串能过。
    value = text if text else ' '
    msg['reasoning'] = value
    msg['reasoning_content'] = value


def _reasoning_text(item: dict) -> str:
    """从 reasoning item 里取出推理文本，用于回填 assistant 消息的推理字段。

    来源按可靠性排序：
      · `encrypted_content` —— 我们发出去、客户端原样带回的凭据，**优先**用它：
        它是唯一能还原出**完整**推理原文的载体（`summary` 可能被客户端截断）；
      · `summary` —— Responses 规范形态，`[{type:'summary_text', text:…}]`；
      · `content` —— 部分客户端把正文放这里，同样是 parts 数组；
      · `reasoning_content` / `reasoning` —— 已经是扁平字符串的形态。

    取不到文本时返回空串（而不是 None）：调用方据此仍会挂上字段（见
    `attach_reasoning` 对空串的说明），返回 None 会让调用方跳过回填。
    """
    decoded = _decode_credential(item.get('encrypted_content'))
    if decoded:
        return decoded
    for key in ('summary', 'content'):
        text, _ = _text_of_parts(item.get(key))
        if text:
            return text
    for key in ('reasoning_content', 'reasoning'):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            return raw
    return ''


def _convert_tools(tools: object, bridge: _ToolBridge | None = None) -> list[dict] | None:
    """Responses 的扁平工具定义 → Chat Completions 的嵌套形状。"""
    mapped = (bridge or _ToolBridge(tools)).chat_tools
    return mapped or None


def _convert_tool_choice(choice: object, bridge: _ToolBridge | None = None) -> object:
    if isinstance(choice, str):
        return choice
    if isinstance(choice, dict):
        if choice.get('type') == 'tool_search' and bridge and bridge.search_name:
            return {'type': 'function', 'function': {'name': bridge.search_name}}
        if choice.get('type') == 'allowed_tools' and isinstance(choice.get('tools'), list):
            return choice.get('mode') if choice.get('mode') in ('auto', 'required', 'none') else 'auto'
        name = choice.get('name')
        if not name and isinstance(choice.get('function'), dict):
            name = choice['function'].get('name')
        if not name and isinstance(choice.get('custom'), dict):
            name = choice['custom'].get('name')
        if name:
            mapped = bridge.outbound_name(name, choice.get('namespace')) if bridge else str(name)
            return {'type': 'function', 'function': {'name': mapped}}
    return None


# ── U13（2026-10-28）：structured output 映射矩阵 ──────────────────────────
#
# 改动前 `text.format` 被**静默丢弃**：客户端要 JSON，拿到的却是自由文本，
# 而且没有任何信号说明原因（连 400 都没有）。现在的矩阵：
#
# | `text.format` | 转发给上游的形态 | 行为 |
# |---|---|---|
# | 缺失 / `{type:'text'}` | 不加 `response_format` | 纯文本（与改动前一致） |
# | `{type:'json_object'}` | `response_format:{type:'json_object'}` | 透传 |
# | `{type:'json_schema',name,schema,strict?,description?}` | `response_format:{type:'json_schema',json_schema:{...}}` | 透传 |
# | 其它 type（如 `grammar`）/ 结构非法 | —— | **转发前 400** + 稳定 code |
#
# 上游是 OpenAI **Chat Completions** 兼容实现，`response_format` 正是它那一侧
# 表达 structured output 的标准字段。即便某个上游不消费它，也不会变成硬失败
# （上游对 body 是 `json.Unmarshal` 到 map、非严格模式，未知键忽略）——
# 与「静默丢弃」的区别在于：我们如实表达了客户端的意图，而不是假装没看见。
#
# 稳定 code（客户端可据此分支，不依赖文案）：
#   · `unsupported_text_format` —— type 不在支持集合内
#   · `invalid_text_format`     —— text/format 结构非法，或 json_schema 缺字段
class StructuredOutputError(ValueError):
    """`text.format` 无法映射到上游形态（转发前拒绝，不静默降级为纯文本）。"""

    def __init__(self, message: str, code: str = 'invalid_text_format'):
        super().__init__(message)
        self.code = code


_TEXT_FORMAT_TYPES = ('text', 'json_object', 'json_schema')


def text_format_to_response_format(body: dict) -> dict | None:
    """把 Responses 的 `text.format` 映射成 Chat 的 `response_format`。

    返回 None = 「客户端没要求结构化输出」，此时**不加**任何字段（不加
    `{'type':'text'}`：上游对多余字段更敏感，没必要多此一举）。
    无法映射时抛 `StructuredOutputError`，由 `_handle` 转成 400 —— 绝不静默丢弃。
    """
    if not isinstance(body, dict):
        return None
    text = body.get('text')
    if text is None:
        return None
    if not isinstance(text, dict):
        raise StructuredOutputError('text 必须是对象')
    fmt = text.get('format')
    if fmt is None:
        return None
    if not isinstance(fmt, dict):
        raise StructuredOutputError('text.format 必须是对象')
    kind = fmt.get('type')
    if kind is None or kind == 'text':
        return None
    if not isinstance(kind, str):
        raise StructuredOutputError('text.format.type 必须是字符串')
    if kind == 'json_object':
        return {'type': 'json_object'}
    if kind == 'json_schema':
        name = fmt.get('name')
        schema = fmt.get('schema')
        if not isinstance(name, str) or not name.strip():
            raise StructuredOutputError('json_schema 缺少 name（上游要求具名 schema）')
        if not isinstance(schema, dict) or not schema:
            raise StructuredOutputError('json_schema 缺少非空 schema 对象')
        inner: dict = {'name': name.strip()[:64], 'schema': schema}
        description = fmt.get('description')
        if isinstance(description, str) and description.strip():
            inner['description'] = description.strip()[:1024]
        strict = fmt.get('strict')
        if isinstance(strict, bool):
            inner['strict'] = strict
        return {'type': 'json_schema', 'json_schema': inner}
    raise StructuredOutputError(
        '不支持的 text.format.type：' + str(kind)[:32] + '（仅支持 '
        + ' / '.join(_TEXT_FORMAT_TYPES) + '）', 'unsupported_text_format')


#: `text.verbosity` 允许的取值。与官方 Responses 文档列出的三档一致；
#: **不要**在这里加 `off` / `xhigh` 之类的上游档位名 —— verbosity 是「详略」，
#: 不是思考档位，两者混用会让客户端误以为改 verbosity 能控制思考深度。
_VERBOSITY_VALUES = ('low', 'medium', 'high')


def text_verbosity(body: dict) -> str | None:
    """把 Responses 的 `text.verbosity` 取出来（无则 None）。

    只有 `text` 是对象、`verbosity` 是字符串且属于允许集合时才返回；其余情况
    （缺省、类型不对、值不认识）一律返回 None —— 由调用方决定「不带这个字段」。
    """
    if not isinstance(body, dict):
        return None
    text = body.get('text')
    if not isinstance(text, dict):
        return None
    value = text.get('verbosity')
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if value in _VERBOSITY_VALUES else None


def to_chat_request(body: dict, custom_tool_names: set[str] | None = None,
                    bridge: _ToolBridge | None = None) -> dict:
    """Responses 请求体 → Chat Completions 请求体。"""
    bridge = bridge or _ToolBridge(body.get('tools'), body.get('input'))
    for field in ('previous_response_id', 'conversation'):
        if body.get(field) is not None:
            raise StructuredOutputError('当前网关仅支持显式完整历史，不支持 ' + field, 'unsupported_' + field)
    if body.get('background') is not None and body.get('background') is not False:
        raise StructuredOutputError('当前网关不支持后台 Responses 任务', 'unsupported_background')
    if body.get('parallel_tool_calls') is not None and body.get('parallel_tool_calls') is not True:
        raise StructuredOutputError('当前上游不能保证串行工具调用', 'unsupported_parallel_tool_calls')
    bridge.authorize_search(body.get('tool_choice'))
    custom_tool_names = custom_tool_names if custom_tool_names is not None else bridge.custom_names
    # `stream` 必须**转告上游**：上游靠这个字段决定是回 SSE 还是回一次性 JSON。
    # 漏掉它会得到一个"看起来很成功"的结果——网关按流式解析，上游却回了 JSON，
    # 于是一个 data 帧都解析不出来，客户端只收到 response.created + completed 的
    # 空回答（不报错、不重试）。本项含在 E2E 里专门守着。
    out: dict = {'model': body.get('model'), 'stream': bool(body.get('stream'))}

    messages: list[dict] = []

    # instructions 是 Responses 里承载 system 的字段（不在 input 里）
    instructions = body.get('instructions')
    if isinstance(instructions, str) and instructions.strip():
        messages.append({'role': 'system', 'content': instructions})
    elif isinstance(instructions, list):
        text, _ = _text_of_parts(instructions)
        if text:
            messages.append({'role': 'system', 'content': text})

    raw_input = body.get('input')
    if isinstance(raw_input, str):
        if raw_input.strip():
            messages.append({'role': 'user', 'content': raw_input})
    elif isinstance(raw_input, list):
        # 连续的 function_call 要合并进**同一条** assistant 消息：OpenAI 要求
        # 一次 assistant 回合里的多个工具调用同属一条消息，拆成多条会让上游
        # 在「上一个工具结果还没回」的校验上直接 400。
        pending_calls: list[dict] = []
        # 当前一组连续工具结果里提升出来的图片，攒到组结束再合并成一条 user
        # 消息（见 flush_tool_group）：多条 tool 结果之间插 user 消息会
        # 破坏上游的成组配对校验（400 / 11148）；组内夹带的 system/developer
        # 通知同理，也要延后到整组 tool 结果之后。
        pending_tool_images: list[dict] = []
        # 组内夹带的 system/developer 通知（例如客户端插入的
        # `<image_resize_notice>`）：同样必须等本组 tool 结果全部排完再落。
        # 否则它会插在两条 tool 结果之间，上游照样报 11148
        # （线上实证：tool → user(图) → system(通知) → tool → user 全被拒）。
        pending_tool_notices: list[dict] = []
        # 是否处于「已发 assistant.tool_calls、tool 结果还没排完」的窗口。
        tool_group_open = False
        # 待挂到下一条 assistant 消息上的推理文本（见下面 `kind == 'reasoning'`）。
        # 用 None 表示「没见到 reasoning item」，空串表示「见到了但没文本」——
        # 两者必须区分：上游的触发条件是**字段存在**，空串一样能触发它的回填。
        #
        # **累积**而不是覆盖：客户端可能把一段推理拆成多个 reasoning item 下发，
        # 只留最后一个会把前文丢掉（自审发现的边界）。
        pending_reasoning: str | None = None

        def take_reasoning() -> str | None:
            """取走累积的推理文本并把状态清空。"""
            nonlocal pending_reasoning
            if pending_reasoning is None:
                return None
            value, pending_reasoning = pending_reasoning, None
            return value

        def flush_calls() -> None:
            nonlocal tool_group_open
            if pending_calls:
                # Responses represents one assistant turn as separate reasoning,
                # message and call items. Chat must preserve that single turn:
                # splitting its text and calls creates a synthetic assistant
                # message and leaves the real reasoning off the tool-call turn.
                reuse_previous = bool(
                    messages
                    and messages[-1].get('role') == 'assistant'
                    and not messages[-1].get('tool_calls')
                )
                if reuse_previous:
                    msg = messages[-1]
                    msg['tool_calls'] = list(pending_calls)
                else:
                    msg = {
                        'role': 'assistant',
                        'content': None,
                        'tool_calls': list(pending_calls),
                    }
                # 工具调用回合也可能带推理（模型先思考再调工具），一并保留，
                # 否则这类多轮同样会因缺痕迹被腾讯拒。
                pending = take_reasoning()
                if pending is not None:
                    existing = msg.get('reasoning') or msg.get('reasoning_content')
                    if isinstance(existing, str) and existing.strip():
                        if not pending.strip():
                            pending = existing
                        elif existing != pending:
                            pending = existing + '\n' + pending
                    attach_reasoning(msg, pending)
                if not reuse_previous:
                    messages.append(msg)
                tool_group_open = True
                pending_calls.clear()

        def flush_tool_group() -> None:
            """一组工具结果收尾：图片合并成一条 user，夹带通知排在其后。

            为什么不是每个 tool 后面紧跟自己的图片：上游对历史做
            「assistant.tool_calls 后必须**成组连续**跟着 tool 结果」的配对
            校验。user 消息插在两条 tool 结果中间（tool→user→tool→user）
            会直接 400 `11148 tool calls and tool results do not match`，
            该会话从此不可继续（线上实际失败：同一轮两个工具结果各带一
            张图，客户端重试同一段历史仍全部被拒）。所以等整组 tool 结果
            都排完后，才补这一条携带本组全部图片的 user 消息。

            组内夹带的 system/developer 通知同理：它们（如客户端插入的
            `<image_resize_notice>`）可能落在两条 tool 结果之间，直接透传
            会把 tool 结果再次隔断，所以一并延后、排在图片之后
            （通知原文说的是「preceding tool output」，放图片后语义仍对）。
            """
            nonlocal pending_tool_images, pending_tool_notices, tool_group_open
            if pending_tool_images:
                messages.extend(_images_as_user_messages(pending_tool_images))
                pending_tool_images = []
            if pending_tool_notices:
                messages.extend(pending_tool_notices)
                pending_tool_notices = []
            tool_group_open = False

        for item in raw_input:
            if not isinstance(item, dict):
                continue
            kind = str(item.get('type') or '')
            if kind in ('input_file','document'):
                raise StructuredOutputError('Unsupported input attachment at input[]', 'unsupported_content_type')
            if kind == 'additional_tools':
                continue
            if kind == 'tool_search_call':
                item = {**item, 'type': 'function_call', 'name': bridge.search_name,
                        'arguments': _normalize_tool_arguments(item.get('arguments'))}
                kind = 'function_call'
            elif kind == 'tool_search_output':
                item = {**item, 'type': 'function_call_output',
                        'output': json.dumps({'tools': _loaded_tool_overview(item.get('tools', [])),
                                              'status': item.get('status', 'completed')}, ensure_ascii=False)}
                kind = 'function_call_output'
            if kind in ('function_call', 'custom_tool_call'):
                # 防御性收尾：工具结果后若直接跟新调用（非正常历史），先把
                # 本组图片落成 user，保持「tool 组 → user 图片」先于新的
                # assistant（与旧行为一致）。
                flush_tool_group()
                if kind == 'custom_tool_call' and not isinstance(item.get('input'), str):
                    raise CustomToolArgumentsError(
                        'Custom tool history input must be a string.')
                name = bridge.outbound_name(item.get('name'), item.get('namespace'))
                raw_arguments = (
                    json.dumps({'input': item.get('input')}, ensure_ascii=False)
                    if kind == 'custom_tool_call'
                    else item.get('arguments')
                )
                pending_calls.append({
                    'id': str(item.get('call_id') or item.get('id') or ''),
                    'type': 'function',
                    'function': {
                        'name': name,
                        # Responses 的 arguments 已经是字符串；对象则序列化
                        'arguments': raw_arguments
                        if isinstance(raw_arguments, str)
                        else json.dumps(raw_arguments or {}, ensure_ascii=False),
                    },
                })
                continue

            defer_notice = (
                # 「调用已排队但 assistant 还没落」或「assistant 落了、结果还没排完」
                # 都算在工具窗口内：通知落进来都会隔断 tool 结果配对。
                (tool_group_open or bool(pending_calls))
                and kind not in ('function_call_output', 'custom_tool_call_output')
                and kind != 'reasoning'
                and str(item.get('role') or '') in ('developer', 'system')
            )
            if kind not in ('function_call_output', 'custom_tool_call_output') \
                    and kind != 'reasoning' and not defer_notice:
                # 一组连续工具结果到此结束：先把本组图片按原顺序补成一条
                # user，再让 flush_calls 落 assistant 消息。
                # reasoning 不落消息、不打断分组（它与 tool 结果同批出现时
                # 也不该把 user 插进 tool 之间）。
                # 组内夹带的 system/developer 通知（defer_notice）同样不打断
                # 分组：延后到本组 tool 结果排完再落，见 flush_tool_group。
                flush_tool_group()

            flush_calls()

            if kind in ('function_call_output', 'custom_tool_call_output'):
                # 与 Anthropic 层同一个坑（那个 PR #25 报了）：tool 消息的 content
                # 在 OpenAI 协议里只能是字符串，**放不下结构化图片**。
                # 只取文字会让工具输出的图片**静默丢失**（模型看不到图）；
                # 而把整段内容 repr 成字符串更糟 —— 图片 base64 会被当文本分词，
                # 一张几 MB 的图就能算出上百万 token，直接撑爆上下文。
                # 所以：文字留在 tool 消息里；图片提取出来先攒着，等这一组
                # tool 结果全部排完后，统一合并进一条 user 消息（见
                # flush_tool_group；顺序即语义，图片属于这批工具调用）。
                output = item.get('output')
                out_text, out_images = _split_tool_output(output)
                messages.append({
                    'role': 'tool',
                    'tool_call_id': str(item.get('call_id') or ''),
                    'content': out_text,
                })
                # 图片**不立即落**：插在两条 tool 结果之间会破坏上游的
                # 成组配对校验（11148），等组结束由 flush_tool_group 补。
                pending_tool_images.extend(out_images)
                continue
            if kind == 'reasoning':
                # reasoning item **不能丢**：它是 DeepSeek 多轮对话的一致性凭据。
                #
                # 背景（社区反馈的 11155 死循环）：腾讯要求「上一轮的推理内容必须在
                # 后续请求里回传」，缺了就是 400 `11155 reasoning_content_missing`
                # → 该账号被记为失败 → 连续失败触发降级冷却 → 池里没有可用账号 →
                # 客户端反复重试，最终变成与模型无关的 503 死循环。
                #
                # 所以这里把 reasoning item 的文本挂到 assistant 消息上，
                # **两个字段名都写**（`reasoning` + `reasoning_content`）——
                # 原因见 `attach_reasoning`：请求侧校验读的是 `reasoning`，
                # 只写 `reasoning_content` 等于没写（issue #37 的 8 组对照实验）。
                #
                # 为什么不是原样透传整个 item：`{type:'reasoning', summary:[…]}` 是
                # OpenAI 专有形状，Chat Completions 不认；只有扁平的字符串是
                # 两侧都认的形态。
                #
                # 挂载规则（**宽容**，不假设顺序）：累积起来，落到**下一条**
                # assistant 消息上；连续多段则**拼接**。
                #
                # 早先的写法是「只认紧随其后的 assistant，否则丢弃」，依据是「顺序上
                # reasoning 总在它对应的回复之前」。这个假设没有任何东西保证，而且
                # 一旦不成立，后果是这个文件专门在修的 11155 —— 客户端明明带回了
                # 凭据，我们却把内容丢在半路。宁可挂到一条不相关的 assistant 上
                # （腾讯只要求「assistant 消息上有这个字段」，多余内容无害），
                # 也不要丢掉。
                text = _reasoning_text(item)
                if text:
                    pending_reasoning = (
                        text if pending_reasoning is None else pending_reasoning + text
                    )
                elif pending_reasoning is None:
                    # 客户端发了 reasoning 项、但里面**没有可用文本**（空 summary /
                    # 空 content / 只有空的 encrypted_content）——畸形输入，
                    # 正常客户端不会这么发。
                    #
                    # 记一个**空串占位**：`attach_reasoning` 见到空值会补一个空格
                    # 交出去（上游校验 len>0 且不 trim，空格过闸、空串不过）。
                    # 这里用空串而不是直接补空格，是为了让「有 item 但无内容」与
                    # 「有内容」在语义上仍可区分 —— 同时下面的 WARN 能把这种
                    # 畸形输入暴露出来（此前完全静默，真遇到 11155 时无从排查）。
                    pending_reasoning = ''
                    logger.warning(
                        '客户端发来的 reasoning 项无可提取文本（type=%s keys=%s）——'
                        '将按上游口径补占位，若上游报 11155 请把此日志一并提供',
                        item.get('type'), sorted(item.keys()),
                    )
                continue

            # message（或没写 type 的 {role, content} —— 宽容处理）
            role = str(item.get('role') or 'user')
            if role == 'developer':
                role = 'system'
            text, blocks = _text_of_parts(item.get('content'))
            if blocks and any(b.get('type') == 'image_url' for b in blocks):
                msg: dict | None = {'role': role, 'content': blocks}
            elif text:
                msg = {'role': role, 'content': text}
            else:
                msg = None
            if msg is not None:
                if defer_notice:
                    # 这条通知落在 tool 结果之间：延后到整组排完（排在图片后），
                    # 否则会把 tool 结果隔断触发上游 11148。
                    pending_tool_notices.append(msg)
                    continue
                # 只在 assistant 消息上挂推理 —— 腾讯的校验针对 assistant 回合。
                # 客户端把 reasoning 放在别处（少见）时不硬塞，免得造出上游不认的组合。
                #
                # 不是 assistant 时**保留**待挂状态，留给后面那条 assistant：
                # 中间隔着 user 的异常顺序（客户端消息穿插）也要能送到，
                # 丢掉就又是一次 11155。
                if role == 'assistant':
                    pending = take_reasoning()
                    if pending is not None:
                        attach_reasoning(msg, pending)
                messages.append(msg)
        # 历史以工具结果收尾时，本组图片还没补 user 消息。
        flush_calls()
        # 先落未收尾的 assistant（含 tool_calls），再补图片与延后的通知，
        # 保证「assistant → tool 组 → user 图片 → 通知」的顺序。
        flush_tool_group()

        # 收尾：推理项排在**最后一条 assistant 之后**时，循环里没有「下一条
        # assistant」可以挂，它仍是待挂状态。回填到已发出的最后一条 assistant 上
        # ——它本来就是这一轮的推理（顺序异常不影响归属）。
        # 这也是自审发现的边界：原实现直接丢弃，客户端带回了凭据却仍触发 11155。
        if pending_reasoning is not None:
            for prev in reversed(messages):
                if prev.get('role') == 'assistant':
                    attach_reasoning(prev, take_reasoning())
                    break

    out['messages'] = messages

    if body.get('max_output_tokens') is not None:
        out['max_tokens'] = body['max_output_tokens']
    for key in ('temperature', 'top_p'):
        if body.get(key) is not None:
            out[key] = body[key]

    tools = _convert_tools(body.get('tools'), bridge)
    raw_choice = body.get('tool_choice')
    if isinstance(raw_choice, dict) and raw_choice.get('type') == 'allowed_tools':
        allowed = {
            converted['function']['name']
            for t in raw_choice.get('tools', [])
            if isinstance((converted := _convert_tool_choice(t, bridge)), dict)
            and isinstance(converted.get('function'), dict)
        }
        tools = [t for t in tools or [] if t['function']['name'] in allowed]
    if tools:
        out['tools'] = tools
    choice = _convert_tool_choice(body.get('tool_choice'), bridge)
    if choice is not None:
        out['tool_choice'] = choice

    reasoning = body.get('reasoning')
    if isinstance(reasoning, dict) and isinstance(reasoning.get('effort'), str):
        out['reasoning_effort'] = reasoning['effort']

    # `prompt_cache_key` 要**透传**（上游 2026-09-18 起明确支持并依赖它）：
    # 上游 `cache_key.go` 实测同一段 8k token 前缀，不带该键时
    # `prompt_cache_hit_tokens=0`、扣费≈0.34，带键时命中 7808、扣费≈0.02
    # ——**费用差约 17 倍**。其 `InjectPromptCacheKey` 的优先级 1 就是
    # 「客户端已带则原值保留」，并有测试钉住。
    if isinstance(body.get('prompt_cache_key'), str) and body['prompt_cache_key']:
        out['prompt_cache_key'] = body['prompt_cache_key']

    # U13：structured output（`text.format` → `response_format`）。映射不了时抛
    # `StructuredOutputError`，由 `_handle` 在**转发前**回 400 + 稳定 code。
    response_format = text_format_to_response_format(body)
    if response_format is not None:
        out['response_format'] = response_format

    # `text.verbosity` → 上游的 `verbosity`。和 `text.format` 是同一个对象里的
    # 两个独立字段，此前只映射了 format —— 客户端显式调了详略程度，网关却丢掉，
    # 表现为「设了没用」，且没有任何迹象说明它被丢了。
    #
    # 只透传上游明确支持的 `low` / `medium` / `high` 三个值（与官方选项一致）；
    # 其他值一律**不带这个字段**，也不报错：它是「表达偏好」而不是「约束输出」，
    # 为一个拼错的值把整个请求打回，比忽略它对用户更糟。
    verbosity = text_verbosity(body)
    if verbosity is not None:
        out['verbosity'] = verbosity

    # 只透传**上游认识**的字段。`store` / `include` 这些 OpenAI 专有、上游不消费；
    # `reasoning` 也不整个透传——上游不认识这个对象，它的档位已按上面转成
    # `reasoning_effort`。
    # （`stream` 不在其列——它必须转告上游，见函数开头。）
    return out


def _tool_output_text(output: object) -> str:
    """function_call_output 的 output 可以是字符串，也可以是内容块数组。"""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        text, _ = _text_of_parts(output)
        return text
    if output is None:
        return ''
    return str(output)


def _split_tool_output(output: object) -> tuple[str, list[dict]]:
    """拆出工具输出的 (文字, 图片块)。

    与 Anthropic 层同口径（见 `to_chat_request` 里 tool_result 那段）：
    tool 消息的 content 只能是字符串，图片要提升为后续 user 消息的图像块，
    否则就会「静默丢图」（只取文字）或「撑爆上下文」（repr 整段含 base64）。
    """
    if isinstance(output, list):
        text, blocks = _text_of_parts(output)
        images = [b for b in blocks if b.get('type') == 'image_url']
        if not text and images:
            text = '[图片]'   # 上游要求 tool content 非空
        return text, images
    return _tool_output_text(output), []


def _images_as_user_messages(images: list[dict]) -> list[dict]:
    """把提升出来的图片（一组）合并成一条 user 消息（content 块数组）。

    调用点只有 `to_chat_request` 里的 `flush_tool_group`：必须等**整组**
    tool 结果都排完再补这条消息，而不是紧跟每个 tool —— 见该函数注释
    （上游成组配对校验，tool→user→tool 会 400 / 11148）。
    """
    if not images:
        return []
    return [{'role': 'user', 'content': images}]


# ── 响应：Chat Completions → Responses ───────────────────────

def _apply_budget_exhausted(audit, error_text, state=None) -> str:
    """输出预算耗尽 → 转成客户端可见的错误文案。

    抽成函数是为了**能被直接测到**：这条判定藏在 300 行的流式 `finally` 里时，
    只能靠 grep 源码断言，而那种测试改了缩进就失效、却依然全绿。

    语义：预算耗尽不是「模型没说话」，必须让客户端看见；否则它既不重试也不
    提示，而账单已经扣过费。chat（`gateway._chat`）与 messages（`anthropic`）
    都有这条判定，responses 一直缺。
    """
    if error_text or not getattr(audit, 'budget_exhausted', False):
        return error_text
    audit.error_stage = 'upstream'
    audit.error_code = 'output_budget_exhausted'
    logger.warning('output budget exhausted request_id=%s',
                   getattr(state, 'request_id', None))
    return observability.BUDGET_EXHAUSTED_MESSAGE


def _usage_object(usage: dict) -> dict:
    """usage 字段按 Responses 口径映射。

    `input_tokens` 在 OpenAI 语义里**已包含**命中缓存的 token，缓存数单独放在
    `input_tokens_details.cached_tokens`——客户端会把它从 input 里减掉再显示，
    所以不能在这里先减。
    """
    prompt = _as_int(usage.get('prompt_tokens'))
    completion = _as_int(usage.get('completion_tokens'))
    details = usage.get('prompt_tokens_details')
    cached = _as_int(details.get('cached_tokens')) if isinstance(details, dict) else 0
    if not cached:
        # 上游用的是 DeepSeek/国内一族的字段名 `prompt_cache_hit_tokens`，而不是
        # OpenAI 的 `prompt_tokens_details.cached_tokens`（同一个上游在
        # `anthropic.py` / `gateway.py` 里读的也是这个名字）。只认 OpenAI 那一个
        # 的后果是**缓存命中永远显示 0**，客户端据此以为每次都是全量计价。
        cached = _as_int(usage.get('prompt_cache_hit_tokens'))
    out_details = usage.get('completion_tokens_details')
    reasoning = _as_int(out_details.get('reasoning_tokens')) if isinstance(out_details, dict) else 0
    return {
        'input_tokens': prompt,
        'input_tokens_details': {'cached_tokens': cached},
        'output_tokens': completion,
        'output_tokens_details': {'reasoning_tokens': reasoning},
        'total_tokens': prompt + completion,
    }


def _message_phase(finish: str | None, has_tools: bool) -> str:
    # Chat has no native assistant phase. Tool preambles belong to the working
    # timeline; only a complete, tool-free answer closes the assistant turn.
    return 'final_answer' if finish == 'stop' and not has_tools else 'commentary'


def _message_item(text: str, item_id: str, phase: str = 'final_answer') -> dict:
    return {
        'type': 'message',
        'id': item_id,
        'status': 'completed',
        'role': 'assistant',
        'phase': phase,
        'content': [{'type': 'output_text', 'text': text, 'annotations': []}],
    }


def _function_call_item(
    call_id: str,
    item_id: str,
    name: str,
    arguments: str,
    namespace: str | None = None,
) -> dict:
    item = {
        'type': 'function_call',
        'id': item_id,
        'call_id': call_id,
        'name': name,
        'arguments': arguments,
        'status': 'completed',
    }
    if namespace:
        item['namespace'] = namespace
    return item


def _custom_call_item(call_id: str, item_id: str, name: str, raw_input: str, namespace: str | None = None) -> dict:
    item = {
        'type': 'custom_tool_call',
        'id': item_id,
        'call_id': call_id,
        'name': name,
        'input': raw_input,
    }
    if namespace:item['namespace']=namespace
    return item


def _reasoning_item(text: str, item_id: str) -> dict:
    """推理输出项：`summary` 给人看，`encrypted_content` 供客户端回传。

    两个字段都要有，少任何一个都会出问题（见 `_encode_credential` 的说明）：
      · 只有 `summary` → 客户端在 `store:false` 下没有可回传的凭据，丢掉整项；
      · 只有 `encrypted_content` → 界面上看不到思考过程。
    """
    return {
        'type': 'reasoning',
        'id': item_id,
        'summary': [{'type': 'summary_text', 'text': text}],
        'encrypted_content': _encode_credential(text),
    }


def _normalize_tool_arguments(raw: object) -> str:
    """工具参数统一成字符串（Responses 里就是字符串）。

    非法 JSON **原样保留**：这是上游给的内容，改成 `{}` 会让客户端以为
    「模型决定不传参」，反而把问题藏起来。
    """
    if isinstance(raw, str):
        return raw
    if raw is None:
        return '{}'
    return json.dumps(raw, ensure_ascii=False)


MAX_SEARCH_ARGUMENT_BYTES = 64 * 1024


def _loaded_tool_overview(tools: object, namespace: str = '') -> list[dict]:
    """Schemas are in the active catalog; history only needs loaded identities."""
    out = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        if tool.get('type') == 'namespace':
            name = str(tool.get('name') or '')
            qualified = '.'.join(part for part in (namespace, name) if part)
            out.extend(_loaded_tool_overview(tool.get('tools'), qualified))
        elif name := _tool_name(tool):
            out.append({'name': name, **({'namespace': namespace} if namespace else {})})
    return out


def _search_arguments(raw: object) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f'Invalid JSON constant: {value}')

    if isinstance(raw, str):
        if len(raw.encode()) > MAX_SEARCH_ARGUMENT_BYTES:
            raise ToolSearchArgumentsError('Tool search arguments exceed the supported limit.')
        try:
            raw = json.loads(raw, object_pairs_hook=unique_object,
                             parse_constant=reject_constant)
        except (ValueError, TypeError) as exc:
            raise ToolSearchArgumentsError('Tool search arguments are not complete JSON.') from exc
    # Client search defines its own argument schema (e.g. query or goal).
    # Validate the transport shape without inventing required schema fields.
    if not isinstance(raw, dict):
        raise ToolSearchArgumentsError('Tool search arguments must be a JSON object.')
    return raw


def _search_call_item(call_id: str, item_id: str, arguments: object) -> dict:
    return {'type': 'tool_search_call', 'id': 'tsc_' + item_id.removeprefix('fc_'),
            'call_id': call_id, 'execution': 'client', 'status': 'completed',
            'arguments': _search_arguments(arguments)}


def to_responses_object(
    data: dict,
    model: str,
    resp_id: str,
    custom_tool_names: set[str] | None = None,
    bridge: _ToolBridge | None = None,
) -> dict:
    """Chat Completions 非流式响应 → Responses 响应体。"""
    bridge = bridge or _ToolBridge([])
    custom_tool_names = custom_tool_names if custom_tool_names is not None else bridge.custom_names
    choice = (data.get('choices') or [{}])[0] if isinstance(data.get('choices'), list) else {}
    message = choice.get('message') or {}
    finish = str(choice.get('finish_reason') or 'stop')

    output: list[dict] = []
    # 推理项放在最前（与流式的顺序一致：思考在正文之前）。它**必须带上凭据**
    # `encrypted_content`，否则客户端在 `store:false` 下会把它整个丢掉，
    # 下一轮请求就不带推理痕迹 → DeepSeek 报 11155（issue #36）。
    reasoning = message.get('reasoning_content')
    if isinstance(reasoning, str) and reasoning:
        output.append(_reasoning_item(reasoning, 'rs_' + uuid.uuid4().hex[:20]))
    calls = message.get('tool_calls') or []
    if not isinstance(calls,list) or len(calls)>MAX_OUTPUT_ITEMS:
        raise ToolArgumentsError('Invalid upstream tool call list')
    identities=set()
    from ..outputlimits import tool_object
    for call in calls:
        if not isinstance(call,dict) or not isinstance(call.get('function'),dict):
            raise ToolArgumentsError('Invalid upstream tool call')
        identity,name=call.get('id'),call['function'].get('name')
        if (not isinstance(identity,str) or not identity or identity in identities or
                not isinstance(name,str) or not name or max(len(identity.encode()),len(name.encode()))>4096):
            raise ToolArgumentsError('Missing or duplicate upstream tool identity')
        identities.add(identity)
        if name not in custom_tool_names and name not in bridge.search_names:
            try:tool_object(call['function'].get('arguments'))
            except ValueError as exc:raise ToolArgumentsError(str(exc)) from exc
    text = message.get('content')
    if isinstance(text, str) and text:
        output.append(_message_item(text, 'msg_' + uuid.uuid4().hex[:20],
                                    _message_phase(finish, bool(calls))))
    if len(output) + len(calls) > MAX_OUTPUT_ITEMS:
        raise OutputLimitExceeded('Upstream response exceeds the output item limit.')
    custom_calls = [
        call for call in calls
        if isinstance(call.get('function'), dict)
        and call['function'].get('name') in custom_tool_names
    ]
    if custom_calls and finish not in ('stop', 'tool_calls', 'length'):
        raise CustomToolArgumentsError(
            'Custom tool response ended without a complete tool turn.')
    # A length-truncated custom call must never be exposed as executable output.
    search_calls = [c for c in calls if isinstance(c.get('function'), dict) and c['function'].get('name') in bridge.search_names]
    if search_calls and finish not in ('stop', 'tool_calls', 'length'):
        raise ToolSearchArgumentsError('Tool search response ended without a complete tool turn.')
    for call in search_calls:
        if finish != 'length':
            _search_arguments(call['function'].get('arguments'))
    suppress_tools = bool(calls) and finish == 'length'
    for call in custom_calls:
        _custom_input((call.get('function') or {}).get('arguments'))
    for call in ([] if suppress_tools else calls):
        if not isinstance(call, dict):
            continue
        fn = call.get('function') or {}
        raw_name = str(fn.get('name') or '')
        if raw_name in bridge.search_names:
            output.append(_search_call_item(str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
                                            'fc_' + uuid.uuid4().hex[:20], fn.get('arguments')))
            continue
        bridge.validate_output_name(raw_name)
        name, restored_kind, namespace = bridge.restore(raw_name)
        is_custom = restored_kind == 'custom' or raw_name in custom_tool_names
        output.append(_custom_call_item(
            str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
            'ctc_' + uuid.uuid4().hex[:20],
            name,
            _custom_input(fn.get('arguments')),
            namespace,
        ) if is_custom else _function_call_item(
            str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
            'fc_' + uuid.uuid4().hex[:20],
            name,
            _normalize_tool_arguments(fn.get('arguments')),
            namespace,
        ))
    status, incomplete = ('completed', None) if finish != 'length' else (
        'incomplete', {'reason': 'max_output_tokens'})
    if len(output)>MAX_OUTPUT_ITEMS:
        raise OutputLimitExceeded('Too many translated output items')
    result = {
        'id': resp_id,
        'object': 'response',
        'created_at': int(time.time()),
        'status': status,
        'model': model,
        'output': output,
        'output_text': text if isinstance(text, str) else '',
        'parallel_tool_calls': bridge.parallel_tool_calls,
        'error': None,
        'incomplete_details': incomplete,
        'usage': _usage_object(data.get('usage') or {}),
    }
    from ..outputlimits import OutputBudget
    OutputBudget().add(result)
    return result


# ── 流式：Chat Completions SSE → Responses 事件流 ──────────────

class _StreamTranslator:
    """把无结构的 Chat Completions delta 重建成 Responses 的有结构事件流。

    需要状态机的原因：Responses 的流是**有边界**的——每个输出项要先
    `output_item.added`、增量若干次、再 `output_item.done`，且带递增的
    `output_index`；而上游只给一串无结构的 delta，边界只能由我们在内容类型
    切换或流结束时自己推断（这点与 Anthropic 翻译层同理）。

    推理内容（`reasoning_content`）单独成一个 reasoning 输出项：它与正文是
    两个 item，混在一起会让客户端的思考区与正文区错位。
    """

    def __init__(
        self,
        model: str,
        resp_id: str,
        custom_tool_names: set[str] | None = None,
        bridge: _ToolBridge | None = None,
        defer_finish: bool = False,
    ) -> None:
        self.model = model
        self.resp_id = resp_id
        self.created_at = int(time.time())
        self.started = False
        self.finished = False
        self.next_index = 0
        self.items: list[dict] = []
        self.item_indices: dict[str, int] = {}

        self.reason_index: int | None = None
        self.reason_id = ''
        self.reason_buf = []

        self.text_index: int | None = None
        self.text_id = ''
        self.text_buf = []

        # 上游工具序号 → 输出项（上游可能并发给多个工具，各自编号）
        self.tools: dict[int, dict] = {}
        self.tool_order: list[int] = []

        self.saw_content = False
        self.finish_reason: str | None = None
        self.defer_finish = defer_finish
        self.pending_finish: str | None = None
        self.usage: dict = {}
        self.bridge = bridge or _ToolBridge([])
        self.custom_tool_names = custom_tool_names if custom_tool_names is not None else self.bridge.custom_names
        self.failed = False
        self.buffer_tool_events = True  # final identity must agree in added/done/terminal
        from ..outputlimits import OutputBudget
        self.output_budget = OutputBudget()
        self.tool_error: ToolSearchArgumentsError | None = None

    # ── 事件构造 ──
    def _record_item(self, index: int, item: dict) -> None:
        self.item_indices[item['id']] = index
        self.items.append(item)
        # Buffered tool calls may complete after later text. The terminal
        # output array must preserve their original output_index order.
        self.items.sort(key=lambda value: self.item_indices[value['id']])

    def _created(self) -> list[bytes]:
        self.started = True
        return [_event('response.created', {
            'type': 'response.created',
            'response': {
                'id': self.resp_id,
                'object': 'response',
                'created_at': self.created_at,
                'status': 'in_progress',
                'model': self.model,
                'output': [],
            },
        })]

    def _open_reason(self) -> list[bytes]:
        self._check_item_budget()
        self.reason_buf = []
        self.reason_index = self.next_index
        self.next_index += 1
        self.reason_id = 'rs_' + uuid.uuid4().hex[:20]
        return [_event('response.output_item.added', {
            'type': 'response.output_item.added',
            'output_index': self.reason_index,
            'item': {
                'type': 'reasoning',
                'id': self.reason_id,
                'summary': [],
            },
        })]

    def _close_reason(self) -> list[bytes]:
        if self.reason_index is None:
            return []
        index, self.reason_index = self.reason_index, None
        # 收尾时的 item 与 `output_item.added` 的那个**不是同一个形状**：
        # 凭据 `encrypted_content` 只能在这里补上——它要等推理全文到齐才能算出。
        # 客户端在 `output_item.done` 上取这个字段（issue #36：此前从没发过，
        # 于是客户端拿不到凭据，下一轮不带推理痕迹，上游报 11155）。
        item = _reasoning_item(''.join(self.reason_buf), self.reason_id)
        self.reason_buf.clear()
        self._record_item(index, item)
        return [_event('response.output_item.done', {
            'type': 'response.output_item.done',
            'output_index': index,
            'item': item,
        })]

    def _open_text(self) -> list[bytes]:
        self._check_item_budget()
        self.text_buf = []
        self.text_index = self.next_index
        self.next_index += 1
        self.text_id = 'msg_' + uuid.uuid4().hex[:20]
        index = self.text_index
        return [
            _event('response.output_item.added', {
                'type': 'response.output_item.added',
                'output_index': index,
                'item': {
                    'type': 'message',
                    'id': self.text_id,
                    'status': 'in_progress',
                    'role': 'assistant',
                    'phase': 'commentary',
                    'content': [],
                },
            }),
            _event('response.content_part.added', {
                'type': 'response.content_part.added',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'part': {'type': 'output_text', 'text': '', 'annotations': []},
            }),
        ]

    def _close_text(self, phase: str = 'commentary') -> list[bytes]:
        if self.text_index is None:
            return []
        index, self.text_index = self.text_index, None
        text = ''.join(self.text_buf)
        self.text_buf.clear()
        part = {'type': 'output_text', 'text': text, 'annotations': []}
        item = _message_item(text, self.text_id, phase)
        self._record_item(index, item)
        return [
            _event('response.output_text.done', {
                'type': 'response.output_text.done',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'text': text,
            }),
            _event('response.content_part.done', {
                'type': 'response.content_part.done',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'part': part,
            }),
            _event('response.output_item.done', {
                'type': 'response.output_item.done',
                'output_index': index,
                'item': item,
            }),
        ]

    def _open_tool(self, seq: int, call_id: str, name: str) -> list[bytes]:
        self._check_item_budget()
        index = self.next_index
        self.next_index += 1
        state = {
            'index': index,
            'id': 'fc_' + uuid.uuid4().hex[:20],
            'call_id': call_id,
            'name': name,
            'args': '',
        }
        self.tools[seq] = state
        self.tool_order.append(seq)
        # A custom tool's name may arrive in several upstream fragments.
        # Buffer tool events until the final name/arguments can be validated.
        if self.buffer_tool_events:
            return []
        return [_event('response.output_item.added', {
            'type': 'response.output_item.added',
            'output_index': index,
            'item': {
                'type': 'function_call',
                'id': state['id'],
                'call_id': call_id,
                'name': name,
                # 必须给空串（不能省略）：客户端据此决定是否开始累积参数
                'arguments': '',
                'status': 'in_progress',
            },
        })]

    def _close_tools(self) -> list[bytes]:
        out: list[bytes] = []
        from ..outputlimits import tool_object
        identities=set()
        for state in self.tools.values():
            if not state['call_id'] or not state['name'] or state['call_id'] in identities:
                raise ToolArgumentsError('Missing or duplicate upstream tool identity')
            self.bridge.validate_output_name(state['name'])
            identities.add(state['call_id'])
            if max(len(state['call_id'].encode()),len(state['name'].encode()))>4096:
                raise ToolArgumentsError('Upstream tool metadata exceeds the supported limit')
            if state['name'] not in self.custom_tool_names and state['name'] not in self.bridge.search_names:
                try:tool_object(state['args'])
                except ValueError as exc:raise ToolArgumentsError(str(exc)) from exc
        custom_inputs = {
            seq: _custom_input(state['args'])
            for seq, state in self.tools.items()
            if state['name'] in self.custom_tool_names
        }
        # Validate the complete buffered batch before exposing any executable
        # call. A bad search must not leave an earlier tool partially emitted.
        for state in self.tools.values():
            if state['name'] in self.bridge.search_names:
                _search_arguments(state['args'])
        for seq in self.tool_order:
            state = self.tools.get(seq)
            if not state or state.get('closed'):
                continue
            state['closed'] = True
            # 「是不是 custom」与「取哪份入参」必须用**同一个判据**：若判据说
            # custom、而 `custom_inputs` 里没有这一项，下面取值就会 KeyError 并把
            # 整条流打断。`custom_inputs` 的键恰好就是 custom 的判据
            # （名字在 custom_names 里的 seq），所以两处都用它。
            restored_name, _kind, namespace = self.bridge.restore(state['name'])
            if state['name'] in self.bridge.search_names:
                item = _search_call_item(state['call_id'], state['id'], state['args'])
                self._record_item(state['index'], item)
                out.extend([
                    _event('response.output_item.added', {'type': 'response.output_item.added',
                        'output_index': state['index'], 'item': {**item, 'arguments': {}, 'status': 'in_progress'}}),
                    _event('response.output_item.done', {'type': 'response.output_item.done',
                        'output_index': state['index'], 'item': item}),
                ])
                continue
            custom = seq in custom_inputs
            value = custom_inputs[seq] if custom else state['args']
            field = 'input' if custom else 'arguments'
            family = 'custom_tool_call_input' if custom else 'function_call_arguments'
            if custom:
                item = _custom_call_item(
                    state['call_id'], state['id'], restored_name, value, namespace)
            else:
                item = _function_call_item(
                    state['call_id'], state['id'], restored_name, value, namespace)
            self._record_item(state['index'], item)
            if self.buffer_tool_events:
                out.append(_event('response.output_item.added', {
                    'type': 'response.output_item.added',
                    'output_index': state['index'],
                    'item': {**item, field: '', 'status': 'in_progress'},
                }))
                out.append(_event(f'response.{family}.delta', {
                    'type': f'response.{family}.delta',
                    'output_index': state['index'],
                    'item_id': state['id'],
                    'delta': value,
                }))
            out += [
                _event(f'response.{family}.done', {
                    'type': f'response.{family}.done',
                    'output_index': state['index'],
                    'item_id': state['id'],
                    field: value,
                }),
                _event('response.output_item.done', {
                    'type': 'response.output_item.done',
                    'output_index': state['index'],
                    'item': item,
                }),
            ]
        return out

    # ── 主循环 ──
    def _check_item_budget(self):
        if self.next_index >= MAX_OUTPUT_ITEMS:
            from ..outputlimits import OutputLimitExceeded
            raise OutputLimitExceeded('Upstream response exceeds the output item limit')

    @bounded_events
    def feed(self, obj: dict) -> list[bytes]:
        """喂一个上游 SSE 的 data 对象，返回要下发的事件。"""
        out: list[bytes] = []
        # 收尾后不再吐事件：上游若在 finish_reason 之后继续发内容帧（它自己有
        # bug，或被打穿），客户端会收到终止事件之后的事件，协议被污染。
        if self.finished:
            return out
        self.output_budget.add(obj)
        if not self.started:
            out += self._created()

        usage = obj.get('usage')
        if isinstance(usage, dict):
            observability.merge_usage(self.usage, usage)
        if self.pending_finish is not None:
            # Chat stream_options.include_usage sends a separate final usage
            # chunk after finish_reason. Keep it, but ignore any later content.
            return out

        choices = obj.get('choices')
        if not isinstance(choices, list) or not choices:
            return out
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message_mode = isinstance(choice.get('message'),dict) and not choice.get('delta')
        delta = choice.get('delta') or choice.get('message') or {}
        if not isinstance(delta, dict):
            delta = {}

        reasoning = delta.get('reasoning_content')
        if isinstance(reasoning, str) and reasoning:
            if self.reason_index is None:
                out += self._close_text()
                out += self._open_reason()
            self.reason_buf.append(reasoning)
            out.append(_event('response.reasoning_summary_text.delta', {
                'type': 'response.reasoning_summary_text.delta',
                'output_index': self.reason_index,
                'item_id': self.reason_id,
                'delta': reasoning,
            }))

        text = delta.get('content')
        if isinstance(text, str) and text:
            self.saw_content = True
            if self.reason_index is not None:
                out += self._close_reason()
            if self.text_index is None:
                out += self._open_text()
            self.text_buf.append(text)
            out.append(_event('response.output_text.delta', {
                'type': 'response.output_text.delta',
                'output_index': self.text_index,
                'content_index': 0,
                'item_id': self.text_id,
                'delta': text,
            }))

        calls=delta.get('tool_calls') or []
        if not isinstance(calls,list):raise ToolArgumentsError('Invalid upstream tool call list')
        for call_position, call in enumerate(calls):
            if not isinstance(call, dict):
                raise ToolArgumentsError('Invalid upstream tool call')
            seq = call.get('index',call_position if message_mode else None)
            if type(seq) is int and seq >= MAX_OUTPUT_ITEMS:
                raise ToolArgumentsError('Upstream response exceeds the output item limit')
            if type(seq) is not int or not 0<=seq<MAX_OUTPUT_ITEMS:
                raise ToolArgumentsError('Invalid upstream tool index')
            fn = call.get('function') or {}
            if not isinstance(fn,dict):raise ToolArgumentsError('Invalid upstream tool function')
            name = fn.get('name')
            if (name is not None and not isinstance(name,str)) or (call.get('id') is not None and not isinstance(call['id'],str)):
                raise ToolArgumentsError('Invalid upstream tool metadata')
            if seq not in self.tools:
                if len(self.tools) >= MAX_OUTPUT_ITEMS:
                    raise ToolArgumentsError('Too many upstream tool calls')
                if self.text_index is not None:
                    out += self._close_text()
                if self.reason_index is not None:
                    out += self._close_reason()
                out += self._open_tool(
                    seq,
                    str(call.get('id') or ''),
                    str(name or ''),
                )
            state = self.tools[seq]
            if self.buffer_tool_events:
                # The first fragment is already stored by _open_tool. Later
                # fragments may continue a split name; repeated full names
                # are ignored so they do not become "BashBash".
                if state.get('seen_fragment'):
                    if isinstance(name, str) and name != state['name']:
                        state['name'] = name if name.startswith(state['name']) else state['name'] + name
                    if isinstance(call.get('id'), str):
                        fragment=call['id']
                        if fragment != state['call_id']:
                            state['call_id'] = fragment if fragment.startswith(state['call_id']) else state['call_id'] + fragment
                state['seen_fragment'] = True
            # 分片参数原样透传，拼接交给客户端
            args = fn.get('arguments')
            if isinstance(args, str) and args:
                if not self.tool_error:
                    state['args'] += args
                if self.bridge.search_names and len(state['args'].encode()) > MAX_SSE_BUFFER:
                    self.tool_error = ToolSearchArgumentsError('Buffered tool arguments exceed the supported limit.')
                    state['args'] = ''
                if not self.buffer_tool_events:
                    out.append(_event('response.function_call_arguments.delta', {
                        'type': 'response.function_call_arguments.delta',
                        'output_index': state['index'],
                        'item_id': state['id'],
                        'delta': args,
                    }))

        finish = choice.get('finish_reason')
        if finish:
            if self.defer_finish:
                self.pending_finish = str(finish)
            else:
                out += self.finish(str(finish))
        return out

    @bounded_events
    def finish(self, finish_reason: str | None = None, *, force: bool = False) -> list[bytes]:
        """收尾：关掉打开的输出项并下发终止事件（幂等）。"""
        if self.finished:
            return []
        finish_reason = finish_reason or self.pending_finish
        self.finished = True
        self.finish_reason = finish_reason
        out: list[bytes] = []
        if not self.started:
            out += self._created()

        out += self._close_text(_message_phase(finish_reason, bool(self.tools)))
        out += self._close_reason()

        # 上游出现过工具调用却没给 finish_reason 时，仍按工具收尾更贴近实际：
        # 漏掉 arguments.done 会让客户端的参数累积停在半截。
        if force and finish_reason is None and self.tools:
            finish_reason = 'tool_calls'
        try:
            if self.tool_error:
                raise self.tool_error
            has_custom = any(
                state['name'] in self.custom_tool_names
                for state in self.tools.values()
            )
            if has_custom and finish_reason not in ('stop', 'tool_calls', 'length'):
                raise CustomToolArgumentsError(
                    'Custom tool response ended without a complete tool turn.')
            if self.custom_tool_names and any(
                not state['name'] for state in self.tools.values()
            ):
                raise CustomToolArgumentsError(
                    'Upstream tool call has no complete tool name.')
            has_search = any(state['name'] in self.bridge.search_names for state in self.tools.values())
            if has_search and finish_reason not in ('stop', 'tool_calls', 'length'):
                raise ToolSearchArgumentsError('Tool search response ended without a complete tool turn.')
            if finish_reason == 'length' and not has_custom:
                pass  # Never execute a truncated discovery call.
            elif finish_reason == 'length' and has_custom:
                # A complete wrapper at a length stop is still incomplete and
                # must not be exposed as an executable custom call.
                for state in self.tools.values():
                    if state['name'] in self.custom_tool_names:
                        _custom_input(state['args'])
            else:
                out += self._close_tools()
        except (CustomToolArgumentsError, ToolSearchArgumentsError) as exc:
            self.failed = True
            out.append(_event('response.failed', {
                'type': 'response.failed',
                'response': {
                    'id': self.resp_id,
                    'object': 'response',
                    'created_at': self.created_at,
                    'status': 'failed',
                    'model': self.model,
                    'output': self.items,
                    'error': {
                        'code': 'invalid_tool_arguments' if isinstance(exc, ToolArgumentsError) else 'invalid_tool_search_arguments' if isinstance(exc, ToolSearchArgumentsError) else 'invalid_custom_tool_arguments',
                        'message': str(exc),
                    },
                    'usage': _usage_object(self.usage),
                },
            }))
            return out

        if finish_reason == 'length':
            status, event_name = 'incomplete', 'response.incomplete'
            incomplete_details: dict | None = {'reason': 'max_output_tokens'}
        else:
            status, event_name = 'completed', 'response.completed'
            incomplete_details = None

        out.append(_event(event_name, {
            'type': event_name,
            'response': {
                'id': self.resp_id,
                'object': 'response',
                'created_at': self.created_at,
                'status': status,
                'model': self.model,
                'output': self.items,
                'incomplete_details': incomplete_details,
                'error': None,
                'usage': _usage_object(self.usage),
            },
        }))
        return out


# SSE 解析缓冲上限（与 Anthropic 层同口径）：上游若持续吐不含换行的数据，
# 缓冲会一直长下去直至吃光内存。
MAX_SSE_BUFFER = 1 << 20


async def _handle(request: Request) -> JSONResponse | StreamingResponse:
    """两个注册路径共用（`/v1/responses` 与 `/responses`）。"""
    body, err = await gateway._read_json_body(request)
    if err:
        return err

    model = body.get('model')
    if not isinstance(model, str) or not model.strip():
        return _failed('model 必须是字符串', 400, 'invalid_request_error', 'invalid_model')

    # 鉴权：与 gateway._authorize 同一套检查、同一顺序（含版本隔离与配额）
    # 映射先算：版本归属判的是**映射后**的实际模型名（issue #47）
    mapped = gateway._map_model(model)
    key, ip, auth_err = gateway._authorize(request, model, mapped=mapped)
    if auth_err:
        return auth_err

    from .. import outputlimits
    try:
        outputlimits.inspect(body, 'responses')
    except outputlimits.Invalid as exc:
        observability.mark_error(exc.code)
        return _failed(str(exc), 400, 'invalid_request_error', exc.code)

    # 越界的 max_output_tokens 会被上游包装成 503（见 gateway.clamp_max_tokens
    # 的说明）；转换前压回上限，to_chat_request 拿到的就是已收敛的值。
    gateway.clamp_max_tokens(body)

    ua = request.headers.get('user-agent')
    stream = bool(body.get('stream'))
    try:
        bridge = _ToolBridge(body.get('tools'), body.get('input'))
        custom_tool_names = bridge.custom_names
        payload = to_chat_request(body, custom_tool_names, bridge)
    except StructuredOutputError as exc:
        # U13：`text.format` 映射不了 → **转发前** 400 + 稳定 code，
        # 绝不静默降级成纯文本（客户端会拿到一段它无法解析的自由文本）。
        await gateway._record_async(key, ip, model, mapped or '', 400, 0, 0, 0, ua, str(exc), False)
        return _failed(str(exc), 400, 'invalid_request_error', exc.code)
    except Exception as exc:  # noqa: BLE001
        await gateway._record_async(key, ip, model, mapped or '', 400, 0, 0, 0, ua, str(exc), False)
        return _failed(f'请求转换失败：{exc}', 400)

    # 会话键注入（A2 / SWO-85）：与 `anthropic.py:1332` 同一个位置口径 ——
    # 转换之后、发上游之前。Responses 路由此前**完全没有注入**，同会话在这个
    # 协议上每请求随机换号，上游会话粘性与前缀缓存都用不上。
    # 注入返回的就是**注入前**客户端原值的摘要；下面每个记账调用点都显式传它，
    # 与 Chat / Messages 两条协议同一形态。不要退回「靠注入写 state + `_record`
    # 兜底」：那条链上少一环，本协议就会静默不计数（不报错、也不红）。
    session_key = gateway._inject_session_key(payload, request)

    if not payload.get('messages'):
        return _failed('input 为空：Responses 请求必须带 input 或 instructions',
                       400, 'invalid_request_error', 'empty_input')

    if mapped:
        payload['model'] = mapped
    if stream:
        payload.setdefault('stream_options', {})
        if isinstance(payload['stream_options'], dict):
            payload['stream_options'].setdefault('include_usage', True)

    resp_id = 'resp_' + uuid.uuid4().hex[:24]
    # 上游按密钥解析（多上游 / 分组隔离）；绑定缺失或停用时明确报错，不回落。
    upstream, upstream_error = gateway._upstream_for(
        key, ip=ip, model=model, mapped=mapped or '', ua=ua)
    if upstream_error is not None:
        return upstream_error
    gateway._stamp_route(upstream, model, mapped or model)
    url = f'{upstream["base_url"]}/v1/chat/completions'
    wire = await gateway._prepare_forward_async(key,payload, request=request)
    if isinstance(wire, JSONResponse):
        return wire
    started = time.time()

    # U13（2026-10-28）：与 gateway `_chat` **共用同一套预算对象**（连接 / 首包 /
    # 流中空闲 / 总时长 / 取消）。改动前这里只有
    # `http_client(UPSTREAM_TIMEOUT, connect=5)`：连接有 5s 预算，其余全压在
    # httpx 的 read timeout 上 —— 首包没有单独口径，**总时长完全没有上界**。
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
                        value, started, ua))
                usage = gateway._response_usage(data)
            except OutputLimitExceeded:
                raise
            except Exception:  # noqa: BLE001
                data = None
            if resp.status_code < 400:
                if observability.budget_exhausted_response(data):
                    # 与 chat（`gateway._chat`）、messages（`to_anthropic_response`
                    # → `OutputBudgetExhausted`）同一条判据，只留在
                    # `observability.budget_exhausted_response` 一处（D-21）。
                    # 原来这里照样回 200 + `status: incomplete` + 空 output：
                    # 客户端把它当「正常完成」并原样重试，每一次都计费，而模
                    # 型什么都没交付。上游与账号都健康，所以回 400 而不是 502，
                    # 也不把账号推进冷却。
                    message = observability.BUDGET_EXHAUSTED_MESSAGE
                    await gateway._record_async(key, ip, model, mapped or '', 400,
                                    _as_int(usage.get('prompt_tokens')),
                                    _as_int(usage.get('completion_tokens')), latency,
                                    ua, message, False, usage=usage, session_key=session_key)
                    return _failed(message, 400, 'invalid_request_error', 'output_budget_exhausted')
                try:
                    if not gateway._valid_chat_response(data):
                        raise ValueError('invalid upstream chat response')
                    converted = JSONResponse(to_responses_object(data, model, resp_id, custom_tool_names, bridge))
                except Exception as exc:
                    if isinstance(exc,OutputLimitExceeded):gateway._mark_output_limit_failure()
                    else:gateway._mark_invalid_response()
                    await gateway._record_async(key, ip, model, mapped or '', 502,
                                    _as_int(usage.get('prompt_tokens')),
                                    _as_int(usage.get('completion_tokens')), latency,
                                    ua, str(exc), False, usage=usage, session_key=session_key)
                    code = ('upstream_output_limit' if isinstance(exc,OutputLimitExceeded)
                            else 'invalid_tool_arguments' if isinstance(exc, ToolArgumentsError)
                            else 'invalid_tool_search_arguments' if isinstance(exc, ToolSearchArgumentsError)
                            else 'invalid_custom_tool_arguments' if isinstance(exc, CustomToolArgumentsError)
                            else 'upstream_invalid_body')
                    return _failed('上游返回了无法解析的响应：' + str(exc), 502, 'api_error', code)
            # 整份 usage 交过去（而不是只取 credit）：扣费与提示词缓存三段
            # 都在这一份里，分开取就会出现「某条协议缓存永远是空的」（issue #69）。
            await gateway._record_async(
                key, ip, model, mapped or '', resp.status_code,
                _as_int(usage.get('prompt_tokens')), _as_int(usage.get('completion_tokens')),
                latency, ua, None if resp.status_code < 400 else str(data)[:500], False,
                usage=usage, session_key=session_key)
            if resp.status_code >= 400:
                return gateway._upstream_error_response(data, resp, fallback=resp.text[:4096])
            return converted
        except deadline_mod.RetainedMemoryExceeded:
            await gateway._record_async(key, ip, model, mapped or '', 503, 0, 0,
                            int((time.time() - started) * 1000), ua,
                            'response memory capacity full', False, session_key=session_key)
            return gateway._response_capacity_error()
        except OutputLimitExceeded:
            gateway._mark_output_limit_failure()
            message='Upstream output exceeds the configured byte limit'
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0,
                            int((time.time() - started) * 1000), ua, message, False, session_key=session_key)
            return _failed(message, 502, 'api_error', 'upstream_output_limit')
        except (CustomToolArgumentsError, ToolSearchArgumentsError) as exc:
            return _failed(
                str(exc), 502, 'api_error',
                'invalid_tool_search_arguments' if isinstance(exc, ToolSearchArgumentsError)
                else 'invalid_custom_tool_arguments')
        except deadline_mod.BudgetExceeded as exc:
            # U13：时间预算用尽 → 仍是 502 api_error（不新增 504，不改既有语义），
            # 文案指明是哪一类预算。
            failure = deadline_mod.classify_budget_exceeded(exc)
            gateway._mark_pre_stream_failure(exc)
            latency = int((time.time() - started) * 1000)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua,
                            failure.message, False, session_key=session_key)
            return _failed(failure.message, 502, 'api_error', 'upstream_timeout')
        except Exception as exc:  # noqa: BLE001
            latency = int((time.time() - started) * 1000)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua, str(exc), False, session_key=session_key)
            return gateway._oai_error_with_blip(gateway._public_upstream_error(upstream), 502, exc)

    # ── 流式 ──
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
                        int((time.time() - started) * 1000), ua, 'client cancelled before stream', True, session_key=session_key)
        raise
    except deadline_mod.BudgetExceeded as exc:
        await gateway._close_pending_response(resp, client, budgets)
        failure = deadline_mod.classify_budget_exceeded(exc)
        gateway._mark_pre_stream_failure(exc)
        latency = int((time.time() - started) * 1000)
        await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua,
                        failure.message, True, session_key=session_key)
        return _failed(failure.message, 502, 'api_error', 'upstream_timeout')
    except Exception as exc:  # noqa: BLE001
        await gateway._close_pending_response(resp, client, budgets)
        latency = int((time.time() - started) * 1000)
        await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0, latency, ua, str(exc), True, session_key=session_key)
        return gateway._oai_error_with_blip(gateway._public_upstream_error(upstream), 502, exc)

    # 上游直接报错：**开流之前**用真实状态码回掉。
    # 若开始流式（HTTP 200 已定），状态码就没法再改了——错误只能裹进事件里，
    # 而客户端会把「流正常结束」当成成功，错误就显得像「空回答」。
    if resp.status_code >= 400:
        raw = b''
        try:
            # send(..., stream=True) returns an HTTPX Response, which does not
            # implement the async context-manager protocol. Read it directly.
            raw = await deadline_mod.read_error_body(resp, request_deadline, preserve_status=True)
        except (asyncio.CancelledError, GeneratorExit) as exc:
            gateway._mark_pre_stream_failure(exc)
            await gateway._record_async(key, ip, model, mapped or '', 499, 0, 0,
                            int((time.time() - started) * 1000), ua, 'client cancelled before stream', True, session_key=session_key)
            raise
        except (deadline_mod.BudgetExceeded, deadline_mod.ErrorBodyTooLarge) as exc:
            gateway._mark_pre_stream_failure(exc)
            await gateway._record_async(key, ip, model, mapped or '', 502, 0, 0,
                            int((time.time() - started) * 1000), ua, str(exc), True, session_key=session_key)
            code = 'upstream_timeout' if isinstance(exc, deadline_mod.BudgetExceeded) else 'upstream_invalid_body'
            return _failed(str(exc), 502, 'api_error', code)
        except Exception:  # noqa: BLE001
            raw = b''
        finally:
            await gateway._close_pending_response(resp, client, budgets)
        text = raw.decode('utf-8', errors='replace')[:500]
        parsed = None
        try:
            parsed = json.loads(raw)
        except ValueError:
            pass
        latency = int((time.time() - started) * 1000)
        usage = gateway._response_usage(parsed)
        await gateway._record_async(key, ip, model, mapped or '', resp.status_code,
                        _as_int(usage.get('prompt_tokens')), _as_int(usage.get('completion_tokens')),
                        latency, ua, text, True, usage=usage, session_key=session_key)
        return gateway._upstream_error_response(parsed, resp, fallback=text)

    # U13：流中失败的帧要带上游请求 ID。开流之后状态码已定，ID 是客户端唯一
    # 还能拿去对上游工单的线索；取不到就是 None，不编造。
    upstream_request_id = gateway._upstream_request_id(resp)

    async def gen():
        translator = _StreamTranslator(
            model, resp_id, custom_tool_names=custom_tool_names, bridge=bridge,
            defer_finish=True)
        audit=observability.StreamAudit(MAX_SSE_BUFFER)
        error_text: str | None = None
        first_token_ms: int | None = None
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
            # close_stream 在 client_cancel_s 内有界关闭上游。
            async for chunk in deadline_mod.iterate_with_budgets(
                    deadline_mod.decoded_bytes(resp), request_deadline,
                    on_first_chunk=_mark_first_byte):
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
            if not error_text and audit.budget_exhausted:
                # 与 chat / messages 同一口径：输出预算耗尽**不是**「正常截断」。
                # 漏掉这一步的后果是这里落进 `translator.finish(force=False)`，
                # 发出 `response.completed`／`incomplete` + 空 output —— 客户端把
                # 「没钱了 / 预算用完了」读成「模型没说话」，既不重试也不提示，
                # 而账单上已经扣过费。chat 与 messages 都有这个判定，只有这里没有。
                error_text = _apply_budget_exhausted(audit, error_text, state)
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
        except Exception as exc:
            error_text=f'上游流传输或协议异常：{type(exc).__name__}'
            audit.error_stage='stream_read'
            logger.warning('stream failed request_id=%s error=%s',state.request_id if state else None,type(exc).__name__)
        finally:
            try:
                if not cancelled:
                    if error_text:
                        # U13：流中失败的契约与流前 JSON 错误对齐 —— 保留上游
                        # 业务 code、gateway_hint、上下游两个 ID。既有字段
                        # （type/response.*）不变，新增字段只在能确定时出现。
                        _error = {'code': audit.error_code or 'stream_incomplete',
                                  'message': error_text}
                        if audit.error_hint:
                            _error['gateway_hint'] = audit.error_hint
                        _payload = {'type': 'response.failed', 'response': {
                            'id': resp_id, 'object': 'response',
                            'created_at': translator.created_at, 'status': 'failed',
                            'model': model, 'output': [] if audit.error_code=='upstream_output_limit' else translator.items,
                            'error': _error}}
                        if state:
                            _payload['request_id'] = state.request_id
                        if upstream_request_id:
                            _payload['upstream_request_id'] = upstream_request_id
                        if audit.error_code=='upstream_output_limit':
                            _payload=output_limit_failure('responses',response_id=resp_id,
                                created_at=translator.created_at,model=model,
                                request_id=state.request_id if state else None,upstream_request_id=upstream_request_id)
                        yield _event('response.failed', _payload)
                    else:
                        for event in translator.finish(translator.pending_finish,force=True):
                            yield event
                        if getattr(translator,'failed',False):
                            error_text='上游工具参数不完整'
                            audit.error=error_text
                            audit.error_stage='protocol'
            except (asyncio.CancelledError,GeneratorExit):
                cancelled=True
                raise
            except OutputLimitExceeded:
                error_text='Upstream output exceeds the configured byte limit'
                audit.error_stage='protocol'
                audit.error_code='upstream_output_limit'
                translator.failed=True
                yield _event('response.failed',output_limit_failure('responses',response_id=resp_id,
                    created_at=translator.created_at,model=model,request_id=state.request_id if state else None))
            finally:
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
                        usage=usage,first_token=first_token_ms, session_key=session_key)

    return observability.ManagedStreamingResponse(gen(),cleanup=lambda:observability.close_stream(resp,client,timeout=deadline_mod.close_timeout(budgets)), status_code=200, media_type='text/event-stream')


@router.post('/v1/responses')
async def responses_v1(request: Request):
    """OpenAI Responses API（SDK 的 baseURL 带 `/v1` 时走这里）。"""
    return await _handle(request)


@router.post('/responses')
async def responses_root(request: Request):
    """OpenAI SDK 的 `responses.create` 是 `{baseURL}/responses`：
    baseURL 只填到域名（不含 `/v1`）时走的是这条路径。"""
    return await _handle(request)

from .. import observability
