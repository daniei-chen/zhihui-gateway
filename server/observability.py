"""Request identity, bounded SSE audit, and per-request outcome bookkeeping.

本模块不保留消息正文或凭据，只保留身份、时序、终态与用量摘要。

## 两套 ID：服务端执行 ID 与调用方关联 ID

* **执行 ID**（`RequestAudit.request_id`）：本进程用 `uuid.uuid4().hex` 生成，
  调用方**无法指定**。它是这一笔执行的唯一所有权键：`budget_reservations` /
  `budget_adjustments` 主键、`request_logs.request_id`、`request_outcomes`
  主键、ledger / attempt_events 的 `request_id` 全部用它，一笔执行一个键。
* **调用方关联 ID**（`RequestAudit.client_request_id`）：只来自请求头
  `X-Request-ID`，沿用 `_CALLER_REQUEST_ID` 的字符集/长度校验，不合法就是
  `None`（**不**回退成执行 ID 写进这个字段 —— 那等于伪造调用方的值）。
  它只做跨系统相关性：落 `request_logs.client_request_id` /
  `request_outcomes.client_request_id`，转发上游时作为 `X-Request-ID` 透传，
  同时用 `X-Manager-Request-ID` 带上执行 ID。它**不参与任何主键**。

为什么必须这样（RV01，已在本地复现）：外部 `X-Request-ID` 曾被原样采纳为
执行 ID，于是同一调用方重发同一个 ID 会撞预算主键（第二个请求 500，上游只
收到第一笔）；不同租户写同一个 ID 会共用同一个全局命名空间；匿名请求先以
401 占下某个 ID，后续合法请求的成功结果被 `INSERT OR IGNORE` 丢弃，终态停在
先前的 401/rejected。**字符合法不等于身份可信，也不等于全局唯一。**

## 外部 ID 不是幂等键（本轮不实现幂等）

`X-Request-ID` 一类的 correlation ID **不是**幂等键，不得拿它冒充幂等机制：

* 幂等键必须绑定「主体（用户/密钥）+ 端点 + 请求摘要 + 有效期 + 处理中/
  已完成状态」，并明确定义并发下第二次请求返回什么（重放首个结果还是 409）；
* 关联 ID 由调用方任意填写，可重复、可猜测、跨主体共用命名空间。拿它做幂等
  会让 A 用户的重复 ID 命中 B 用户的结果，或者让一次真实重试被当成新请求。

当前没有幂等 API；真正的幂等需要独立的键表与状态机。本轮只做「执行 ID 单一
所有权 + 关联 ID 独立保存」，DDL 见 `migrations._request_identity`。
"""
from __future__ import annotations
import codecs
import contextvars
import json
import logging
import re
import os
import sys
from collections import Counter
import time
import uuid
import anyio
import threading
import asyncio
from .requestbody import (BodyReadTimeout, BodyReadWindow, BodyDisconnected,
                          BodyEncodingError, BodySizeExceeded, body_frames, content_encoding)
from starlette.responses import JSONResponse, StreamingResponse
from dataclasses import dataclass
from . import auditidentity

# 调用方可以自带 X-Request-ID（K47：edge → Manager → 引擎全链路关联），但它
# 只是**关联 ID**，不再是执行 ID（RV01）。字符集与长度仍然必须收紧：这个值会
# 进响应头、转发头和日志列，放开就等于允许头注入 / 日志伪造 / 超长取值。
_CALLER_REQUEST_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')

#: 调用方关联 ID 的请求头名（ASGI `scope["headers"]` 的形态）。
CLIENT_REQUEST_ID_HEADER = b'x-request-id'

#: 响应头：调用方关联 ID 的回显；只在通过校验时出现。
CLIENT_REQUEST_ID_RESPONSE_HEADER = b'x-client-request-id'


def new_request_id() -> str:
    """服务端执行 ID：32 位 uuid hex，调用方不可控制（RV01）。

    所有账本/预算/终态主键都从这里取值；它不是「随机兜底」，而是唯一来源。
    """
    return uuid.uuid4().hex


def client_request_id_from_headers(headers: dict) -> str | None:
    """只提取**调用方关联 ID**；缺失或不合法一律返回 None。

    这个函数**不生成任何 ID**：执行 ID 必须来自 `new_request_id()`。把两者
    混在一处（不合法就用生成的 ID 顶上）正是 RV01 的成因，也会让「调用方到
    底给了什么」变得不可区分。latin-1 是 ASGI 头的字节语义，正常必然成功解码；
    try 只是防御非字节输入。
    """
    raw = headers.get(CLIENT_REQUEST_ID_HEADER)
    if not raw:
        return None
    try:
        text = raw.decode('latin-1')
    except (UnicodeDecodeError, AttributeError):
        return None
    return text if _CALLER_REQUEST_ID.fullmatch(text) else None


# ── U05：输出上限被预算收缩时的响应头 ────────────────────────────────────
#
# 为什么用响应头而不是 `usage` 扩展字段：
#   1. 三条协议（chat / messages / responses）的 usage 结构各不相同，加字段要改
#      三套 schema，还要各自处理流式末帧；响应头一套就够。
#   2. 收缩发生在 `budget.prepare`（转发**之前**），所以流式响应在开流那一刻
#      就已经能带上头；写进 usage 则只有流末事件才拿得到。
#   3. 未登记的响应头对客户端是**透明**的：DSH / OpenAI SDK / Anthropic SDK
#      都只读自己认识的字段，多出来的头不会报错（HTTP 层没有严格模式）。
#
# 只在**真的收缩**（effective < requested）时出现；未收缩时零标记，
# 因此「有没有这个头」本身就是信号，不需要再带一个布尔位。
MAX_TOKENS_REQUESTED_HEADER = b'x-manager-max-tokens-requested'
MAX_TOKENS_EFFECTIVE_HEADER = b'x-manager-max-tokens-effective'
MAX_TOKENS_REASON_HEADER = b'x-manager-max-tokens-shrink-reason'
#: 收缩原因：目前只有一种（token 配额不足，见 budget.prepare）。
MAX_TOKENS_REASON_BUDGET = b'budget_quota'
#: 本中间件独占的响应头（下游路由自带的同名头先剥后加）。
MAX_TOKENS_HEADERS = (MAX_TOKENS_REQUESTED_HEADER, MAX_TOKENS_EFFECTIVE_HEADER,
                      MAX_TOKENS_REASON_HEADER)


def _limit_int(value: object) -> int | None:
    """只接受**正整数**（bool 是 int 的子类，必须排除）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def record_max_tokens_contract(state, field: object, requested: object,
                               effective: object) -> None:
    """记录「本次输出上限是否被 budget.prepare 收缩」（U05）。

    只**读**收缩前后的值，不改 budget.py，也不影响硬预算：配额不足时
    `budget.prepare` 仍然照旧抛 `BudgetRejected`（429），这里只在**成功预留**
    之后补一个客户端可见的说明。
    """
    if state is None:
        return
    want, got = _limit_int(requested), _limit_int(effective)
    if want is None or got is None:
        return
    state.max_tokens_field = str(field)[:32]
    state.max_tokens_requested = want
    state.max_tokens_effective = got


#: 统计「上游实际输出超过请求上限」的次数。
#:
#: ## 为什么需要它
#:
#: 上面对 `record_max_tokens_contract` 的说明只覆盖了**收缩**（我们把请求的上限调小，
#: 通过响应头告知）。但还有一个方向从未被观测过：**上游生成得比我们请求的多**。
#:
#: 2026-11-15 实测（/trae 引擎，绕过网关直连）：
#:
#: | 请求 | 实际 completion_tokens |
#: | --- | --- |
#: | `max_tokens: 80` | **560** |
#: | `max_completion_tokens: 80` | **185**，换一次又变 **338** |
#:
#: 也就是说那个引擎对这个参数**不守约** —— 而计费按实际 token 算。客户端以为自己
#: 要了 80 个 token 的回答，实际拿到 3～7 倍，账单和延迟都跟着变。
#:
#: 网关无法替上游守约（token 是在上游生成的），但**至少要能回答「发生过多少次」**。
#: 这里只做计数，不改任何行为。
_output_over_limit = 0


#: 请求体读取超时的分类计数。
#:
#: ## 为什么要分开数
#:
#: 2026-11-15 查历史记录时看到 8 次 `body_read_timeout`，耗时分布在 60 秒到 180 秒之间。
#: 一开始以为其中 5 次是误分类 —— 后来才想明白：超时有两种。
#:
#: | 类型 | 含义 | 用户该做什么 |
#: | --- | --- | --- |
#: | `idle` | 连续若干秒**一个字节都没收到** | 查上传链路 |
#: | `total` | 累计上传时间超过上限 | 精简上下文或换链路 |
#:
#: 两种的处置完全不同，但历史上它们在同一个错误码下面，从指标上分不出来。
#:
#: 用 `Counter` 而不是普通字典：**漏初始化的键会在自增时抛**，v1.2.83 就是这么崩的。
_body_timeouts = Counter()


def note_body_timeout(reason) -> None:
    """记一次请求体读取超时。

    `reason` 只认 `idle` 与 `total` —— 那是超时对象自己带的分类。**别的值不计入**：
    猜一个桶（比如默认算 idle）会让指标说谎，而这条指标存在的意义正是区分两种成因。
    """
    if reason not in ('idle', 'total'):
        return
    _body_timeouts[reason] += 1


def body_timeout_counts() -> dict:
    """返回 `{'idle': n, 'total': n}`，两个键始终存在。"""
    return {'idle': _body_timeouts['idle'], 'total': _body_timeouts['total']}


def note_output_over_limit(requested, actual) -> None:
    """记录一次「实际输出超过请求上限」。热路径调用，只做整数比较与自增。"""
    global _output_over_limit
    try:
        want = _limit_int(requested)
        got = _limit_int(actual)
    except (TypeError, ValueError):
        return
    if want is None or got is None or want <= 0:
        return
    if got > want:
        _output_over_limit += 1


def output_over_limit_count() -> int:
    return _output_over_limit


def _max_tokens_headers(state) -> list[tuple[bytes, bytes]]:
    want = _limit_int(getattr(state, 'max_tokens_requested', None))
    got = _limit_int(getattr(state, 'max_tokens_effective', None))
    if want is None or got is None or got >= want:
        return []
    return [(MAX_TOKENS_REQUESTED_HEADER, str(want).encode()),
            (MAX_TOKENS_EFFECTIVE_HEADER, str(got).encode()),
            (MAX_TOKENS_REASON_HEADER, MAX_TOKENS_REASON_BUDGET)]


def _response_headers(state: "RequestAudit") -> list[tuple[bytes, bytes]]:
    """本中间件负责的响应头（先剥后加，见 `RequestAuditMiddleware.send_audited`）。"""
    out = [(b'x-request-id', state.request_id.encode()),
           (b'x-workbuddy-release', RELEASE_ID.encode())]
    # 只在调用方真的给了合法值时才回显；None 表示「没给或不合法」，
    # 不能拿执行 ID 冒充，也不能回显未校验的原值。
    if state.client_request_id:
        out.append((CLIENT_REQUEST_ID_RESPONSE_HEADER, state.client_request_id.encode()))
    # U05：仅在输出上限被预算收缩时追加（未收缩时零标记）。
    out.extend(_max_tokens_headers(state))
    return out


def _release_id() -> str:
    from . import release_identity
    return release_identity.current()


RELEASE_ID = _release_id()
log = logging.getLogger("workbuddy.audit")


#: 恒为心跳、失败另有告警渠道的端点：**成功**时不落 `request_outcomes`。
#:
#: 目的不是省空间，而是别把错误信号稀释掉：7 天 553k 行里有 26% 是 daemon
#: 心跳（21,786 次 204）。分母混进四分之一的无意义请求后，「错误率」永远算
#: 不准，告警也就没法按比例设阈值。
#:
#: 失败仍然照常记录 —— 心跳失败恰恰是最需要看见的那种。
_NOT_RECORDED_ON_SUCCESS = frozenset({
    '/api/system/internal-session-verify',   # daemon 心跳，正常恒 204
    '/v1/usage',                             # 客户端额度轮询，占全部请求 27%
    # new-api 兼容的令牌余额接口。与 `/v1/usage` 是同一件事（客户端轮询额度），
    # 但同一个清单里只写了一个、漏了另一个：2026-11-26 实测 24 小时 1,632 条
    # 全是 200 completed，而 `/v1/usage` 因为已豁免，只剩 45 条 401 失败记录 ——
    # 差别就是这一行。错误率的分母平白多背一千多条。
    '/api/usage/token',
})


def _record_outcome(path: str, status: int) -> bool:
    """这个请求的成功态要不要写进 `request_outcomes`。"""
    # 尾斜杠不改变语义：`/api/usage/token` 与 `/api/usage/token/` 两条路由都注册了
    # （gateway 里成对出现），不归一化就会漏掉一半 —— 豁免清单自己再漂一次。
    if path.rstrip('/') not in _NOT_RECORDED_ON_SUCCESS:
        return True
    return not (200 <= int(status) < 300)


@dataclass
class RequestAudit:
    request_id: str
    endpoint: str
    method: str
    protocol: str
    started: float
    http_status: int = 0
    terminal_state: str | None = None
    error_stage: str | None = None
    #: 失败原因（可读文本）。**必须落库**：`terminal_state` + `error_stage` 只能说明
    #: 「哪个阶段失败了」，说明不了「为什么」。
    #:
    #: 之前这里没有这个字段，而 `set_stream_state` 收到的 `error` 参数被直接丢弃 ——
    #: 于是流中失败只留下 `transport_error` / `stream_read`，错误文本虽然发给了
    #: 客户端，却没有进数据库。2026-11-14 审计时发现 7 天里有 269 条这样的记录，
    #: 全部无法归因。
    error: str | None = None
    account: str | None = None
    first_byte_ms: int | None = None
    first_token_ms: int | None = None
    metrics_model: str | None = None
    performance: object | None = None
    recorded: bool = False
    key_slot: int | None = None
    key_id: int | None = None
    budget_reserved: bool = False
    #: 结算事务是否已经把这一行预算预留迁走（`settled`/`released`/`unknown`）。
    #:
    #: `budget.finish` 的兜底 UPDATE 只在"结算没跑成"时才有活干。结算一旦提交，
    #: 它条件里的 `state IN ('reserved','forwarded')` 就再也匹配不到，于是每次
    #: 请求都多付一个空事务：`BEGIN IMMEDIATE` + 0 行 + commit + fsync。
    #: 这个标记只在结算事务**提交成功后**才置位（回滚时保持 False），所以兜底
    #: 语义一点没变。
    budget_settled: bool = False
    #: 调用方关联 ID（`X-Request-ID`，校验过）；None = 未提供或不合法。
    #: **不参与任何主键**，只是相关性提示；见模块 docstring。
    client_request_id: str | None = None
    # ── U05（2026-10-28）：输出上限契约 ────────────────────────────────
    # `budget.prepare()` 在 token 配额不足时会把 `body[output_field]` 收缩成
    # `remaining - estimated_input`，但**不产生任何客户端可见信号**。这三个字段
    # 只用来把「客户端要了多少 / 实际发了多少」带到响应头，budget.py 一行不改。
    #: 客户端在转发体里给出的输出上限（`budget.prepare` **之前**的值）。
    max_tokens_requested: int | None = None
    #: `budget.prepare` **之后**真正发给上游的值。
    max_tokens_effective: int | None = None
    #: 承载该上限的字段名（`max_tokens` / `max_completion_tokens`）。
    max_tokens_field: str | None = None
    # ── U21（2026-10-28）：稳定错误码 ────────────────────────────────────
    #: 稳定错误码（上游业务码或网关内部分类码）；None = 尚未标注。
    #: 只允许 `[A-Za-z0-9._:-]{1,64}` —— 这个字符集从结构上排除了 URL（含 `/`）、
    #: 空白、中文文案与 `Bearer xxx` 之类凭据片段进入这一列。
    error_code: str | None = None
    #: 码的来源：`upstream`（上游业务码）/ `gateway`（网关分类）/ `client`（取消）。
    error_source: str | None = None
    compatibility_version: str | None = None
    compatibility_rules: tuple[str, ...] = ()
    provider_attempts_remaining: int = 8
    provider_budget_enabled: bool = False

current: contextvars.ContextVar[RequestAudit | None] = contextvars.ContextVar("wb_request_audit", default=None)
_key_slots={}
_key_lock=threading.RLock()
_outcome_writes=0

#: F3（2026-10-27）：中间件实例引用，供 /metrics 读取实时准入水位。
#: 单进程单实例是本部署的既定契约（限流/并发闸均在进程内存），
#: 这里只登记首个实例，行为与契约一致。
_middleware_ref = None


# ── U21（2026-10-28）：稳定 error_code ──────────────────────────────────────
#
# 问题：`request_outcomes` 只有 `terminal_state` + `error_stage` 两个宽泛枚举，
# 「429 到底是限流、密钥并发还是预算拒绝」「502 是上游拒绝还是我们连不上」都
# 分不出来，发布后想回答「哪类错误变多了」只能去翻文案。
#
# 稳定码的来源顺序（与审计口径一致）：
#   1. **上游业务码优先**：上游错误体里的 `error.code`（如 `11102`、
#      `no_healthy_account`）—— 那是唯一能区分「上游说不行」与「我们说不行」的
#      事实，直接沿用，不重新发明一套；
#   2. **网关内部分类**：鉴权 / 预算 / 容量 / 协议 / 传输 / 取消，由
#      `terminal_state` + `error_stage` + `http_status` 确定性推导；
#   3. 都拿不到 → `gateway.unknown`（不猜成成功，也不留空冒充"没出错"）。
#
# 落 `request_outcomes.error_code` / `error_source`；`request_logs.error` 仍然
# 保存**已脱敏**的原消息（本项不改它的语义）。两列都不允许承载提示词、凭据或
# URL —— 靠下面的字符集白名单在写入前就挡住，而不是靠调用方自觉。
ERROR_CODE_NONE = 'none'
ERROR_CODE_UNKNOWN = 'gateway.unknown'
ERROR_SOURCE_UPSTREAM = 'upstream'
ERROR_SOURCE_GATEWAY = 'gateway'
ERROR_SOURCE_CLIENT = 'client'
ERROR_SOURCE_NONE = 'none'

#: 稳定码的字符集（也是长度上限）。写库前必须通过它。
_ERROR_CODE_RE = re.compile(r'[A-Za-z0-9._:-]{1,64}\Z')

#: U21：`request_outcomes` 需要补的列（幂等补，见 `ensure_outcome_schema`）。
_OUTCOME_EXTRA_COLUMNS = (('error_code', 'TEXT'), ('error_source', 'TEXT'), ('key_id', 'INTEGER'))
#: 每个连接只探测一次 schema；`conn` 用连接对象身份做键（测试会换连接）。
_OUTCOME_SCHEMA: dict = {'conn': None, 'ready': False}


def sanitize_error_code(value) -> str | None:
    """把候选码收成 `[A-Za-z0-9._:-]{1,64}`；不合法一律 None（不截断成半截码）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if _ERROR_CODE_RE.match(text) else None


def mark_error(code, source: str = ERROR_SOURCE_GATEWAY) -> str | None:
    """在当前请求上标注稳定错误码；返回最终生效的码。

    上游业务码优先：已经标了 `upstream` 来源的码不会被后来的网关分类覆盖
    （网关只知道"哪一步失败"，不知道上游为什么拒绝）。
    """
    state = current.get()
    if state is None:
        return None
    clean = sanitize_error_code(code)
    if clean is None:
        return None
    if (getattr(state, 'error_code', None)
            and getattr(state, 'error_source', None) == ERROR_SOURCE_UPSTREAM):
        return state.error_code
    state.error_code = clean
    state.error_source = source
    return clean


def _gateway_code(terminal, stage, status) -> tuple[str, str]:
    """由 (终态, 阶段, 状态码) 确定性地推出网关侧分类码。"""
    if terminal == 'client_cancelled' or status == 499:
        return 'client.cancelled', ERROR_SOURCE_CLIENT
    if terminal == 'completed' or (terminal is None and 200 <= status < 400):
        return ERROR_CODE_NONE, ERROR_SOURCE_NONE
    if terminal == 'rejected':
        if status in (401, 403):
            return 'gateway.auth.denied', ERROR_SOURCE_GATEWAY
        if status == 429:
            return 'gateway.rate_limited', ERROR_SOURCE_GATEWAY
        if status == 503:
            return 'gateway.capacity.rejected', ERROR_SOURCE_GATEWAY
        if status == 413:
            return 'gateway.request.too_large', ERROR_SOURCE_GATEWAY
        if stage == 'request_body':
            return 'gateway.request.body_error', ERROR_SOURCE_GATEWAY
        return 'gateway.request.invalid', ERROR_SOURCE_GATEWAY
    if terminal == 'protocol_incomplete':
        return 'gateway.protocol.incomplete', ERROR_SOURCE_GATEWAY
    if terminal == 'transport_error':
        return 'gateway.transport.error', ERROR_SOURCE_GATEWAY
    if terminal == 'upstream_error':
        # 上游阶段失败 → 责任在上游，不在网关。
        #
        # 这里原先是 ERROR_SOURCE_GATEWAY，与规范 §3.4 冲突：那张表写着
        # 「上游瞬时失败 → 否，记下来即可」，即不算发版责任。而错误码名字
        # 本身就叫 `gateway.upstream.error`，名字说上游、归属说我们，
        # 统计口径自相矛盾。
        #
        # 判定依据是可靠的：`upstream_error` 只在 `error_stage == 'upstream'`
        # 时被设置（见本文件下方 settle 逻辑），含义就是「请求死在上游那一环」。
        #
        # 只改 `error_source`，**不改 `error_code`** —— 这样控制台按错误码看
        # 的历史趋势完全连续，只有「该由谁负责」这一列变准。
        # 历史行不重标注：那是账本，改它等于改账（规范 §1.2）。
        return 'gateway.upstream.error', ERROR_SOURCE_UPSTREAM
    if terminal == 'application_error':
        return 'gateway.application.error', ERROR_SOURCE_GATEWAY
    if terminal == 'interrupted':
        return 'gateway.interrupted', ERROR_SOURCE_GATEWAY
    if status >= 500:
        return 'gateway.application.error', ERROR_SOURCE_GATEWAY
    if status >= 400:
        return 'gateway.request.invalid', ERROR_SOURCE_GATEWAY
    if status:
        return ERROR_CODE_NONE, ERROR_SOURCE_NONE
    return ERROR_CODE_UNKNOWN, ERROR_SOURCE_GATEWAY


def classify_error(state=None, *, terminal_state=None, error_stage=None,
                   http_status: int = 0) -> tuple[str, str]:
    """返回 `(error_code, error_source)`：上游业务码优先，其次网关内部分类。

    成功一律是 `none` —— 即使请求中途标注过错误码（例如一次上游抖动后被重试
    成功），成功的结果不该带上错误码。
    """
    state = state if state is not None else current.get()
    terminal = terminal_state if terminal_state is not None else getattr(
        state, 'terminal_state', None)
    stage = error_stage if error_stage is not None else getattr(state, 'error_stage', None)
    status = int(http_status or (getattr(state, 'http_status', 0) or 0))
    if terminal == 'completed' or (terminal is None and 200 <= status < 400):
        return ERROR_CODE_NONE, ERROR_SOURCE_NONE
    code = getattr(state, 'error_code', None) if state is not None else None
    if code:
        return code, (getattr(state, 'error_source', None) or ERROR_SOURCE_GATEWAY)
    return _gateway_code(terminal, stage, status)


#: U21：探针端点（每分钟都在打，不能算进真实流量的失败率）。
PROBE_ENDPOINTS = ('/healthz', '/api/healthz', '/readyz', '/api/readyz', '/metrics')

#: U21：与 `traffic_class()` **同一口径**的 SQL 表达式（列名必须是 `endpoint`）。
#: 两份实现必然漂移，所以统计与检索都用这一条；Python 侧只在单行展示时用
#: `traffic_class()`，两者由测试锁定一致。
def traffic_class_sql(column: str = 'endpoint') -> str:
    """返回分类表达式；`column` 要带表别名（联表查询里 `endpoint` 会歧义）。"""
    return (
        f"CASE WHEN {column} IN ('/healthz','/api/healthz','/readyz','/api/readyz','/metrics') "
        f"OR {column} LIKE '/metrics%' THEN 'probe' "
        f"WHEN {column} LIKE '/api/%' THEN 'admin' "
        f"WHEN {column} LIKE '/v1/%' OR {column} LIKE '/v2/%' THEN 'inference' "
        f"ELSE 'other' END")


def traffic_class(endpoint, method=None) -> str:
    """把一条轨迹归到 `inference` / `admin` / `probe` / `other`（U21）。

    为什么需要它：`/healthz`、`/api/readyz` 这类探针每分钟都在打，`/api/*` 是
    管理动作，只有 `/v1|/v2` 才是真实推理流量。三者混在一起算"失败率"时，一次
    面板刷新或一轮探针就能把失败率抬起来，而真实流量其实全好；反过来，
    「真实/探针/测试混在一起」也正是台账 U21 要关的那条。
    """
    path = str(endpoint or '')
    if path in PROBE_ENDPOINTS or path.startswith('/metrics'):
        return 'probe'
    if path.startswith('/api/'):
        return 'admin'
    if path.startswith('/v1/') or path.startswith('/v2/'):
        return 'inference'
    return 'other'


def ensure_outcome_schema() -> bool:
    """幂等补列 `request_outcomes.error_code` / `error_source`（U21）。

    迁移安全性（为什么可以在运行期做、为什么不需要版本步骤）：

    * SQLite 的 `ALTER TABLE ... ADD COLUMN` **只改 schema 元数据、不重写表**，
      在 20 万行的 `request_outcomes` 上是 O(1)（毫秒级），不阻塞读写；
    * 两列都可空 → 历史行保持 NULL，语义是「未分类/历史」，**不猜、不回填**
      （回填会给出看似精确的错因，实际是从终态反推的猜测）；
    * 幂等：先 `PRAGMA table_info` 探测；并发启动（蓝绿部署两个进程同时起）
      撞出 `duplicate column name` 时吞掉并重新探测；
    * `schemaver` 的守卫只禁止**删除**表/列，新增列属 expand-safe，
      不需要 `CODE_SCHEMA_VERSION` 递增；`migrations.BASELINE_COLUMNS` 不列它，
      所以旧库/新库都能通过 baseline 校验。
    """
    from . import db
    try:
        conn = db.connect()
    except Exception:  # noqa: BLE001 - 拿不到连接就不写这两列
        log.exception('request_outcomes schema ensure skipped (no connection)')
        return False
    if _OUTCOME_SCHEMA['conn'] is conn:
        return bool(_OUTCOME_SCHEMA['ready'])
    try:
        columns = {str(row[1]) for row in conn.execute('PRAGMA table_info(request_outcomes)')}
    except Exception:  # noqa: BLE001
        log.exception('request_outcomes schema probe failed')
        return False
    if not columns:
        return False                      # 表还没建出来：本轮不写这两列
    for name, declaration in _OUTCOME_EXTRA_COLUMNS:
        if name in columns:
            continue
        try:
            with db.transaction() as tx:
                tx.execute(f'ALTER TABLE request_outcomes ADD COLUMN {name} {declaration}')
        except Exception:  # noqa: BLE001 - 并发撞车/只读库：下面重新探测定论
            log.exception('request_outcomes add column failed name=%s', name)
    try:
        columns = {str(row[1]) for row in conn.execute('PRAGMA table_info(request_outcomes)')}
    except Exception:  # noqa: BLE001
        return False
    ready = all(name in columns for name, _ in _OUTCOME_EXTRA_COLUMNS)
    _OUTCOME_SCHEMA.update(conn=conn, ready=ready)
    return ready


def admission_snapshot(*, probe=False) -> dict | None:
    """当前全局/大请求准入占用（in-flight）；未启动时返回 None。

    ## 2026-11-15：两个分支的键集不一致，害得三个指标静默消失

    共享准入开启时（生产就是）走上面那个分支，它从协调库拿到
    `leases/active/large/body_bytes/preauth/queued`，再补几个进程内计数。
    但**漏了 `key_slots`、`queue_timeouts`、`queue_overflows`** —— 而没开共享时
    的分支是齐的。

    于是 `/metrics` 里 `snap['queue_timeouts']` 抛 `KeyError`，被外层宽泛的
    `except` 吞掉，只打一行 `Metrics admission snapshot unavailable (KeyError)`。
    结果是：**排队超时、排队溢出、键槽占用三个指标一直没输出**，而它们恰恰是
    回答「为什么 503」时最该看的数字。

    这类问题的共同点是「少一个键 → 整段静默」：异常被捕获、服务照常、日志一行
    警告容易被忽略。所以除了补齐键，`main.py` 那侧也改成了逐项容错。

    两个分支现在返回**同一组键**，缺数据时给 0 而不是干脆不返回。
    """
    inst = _middleware_ref
    if inst is None:
        return None
    # 三个计数在两条分支里都要有；此处一次算好，避免两处各写一遍而漂移。
    fair = getattr(inst, 'fair_gate', None)
    queue_keys = {
        'key_slots': len(_key_slots),
        'queue_timeouts': int(getattr(fair, 'timeouts', 0)),
        'queue_overflows': int(getattr(fair, 'overflows', 0)),
        'lifetime_active': int(getattr(inst, 'lifetime_active', 0)),
        'lifetime_maximum': int(getattr(inst, 'lifetime_maximum', 0)),
        'lifetime_rejections': int(getattr(inst, 'lifetime_rejections', 0)),
        'control_active': int(getattr(inst, 'control_active', 0)),
    }
    if getattr(inst, 'shared', None) is not None:
        try:
            result = inst.shared.probe() if probe else inst.shared.snapshot()
            return {**result, **queue_keys,
                    'maximum': inst.maximum, 'large_maximum': inst.large_maximum,
                    'process_active': inst.active, 'process_preauth': inst.preauth_active,
                    'inflight_body_bytes': result['body_bytes'],
                    'maximum_body_bytes': inst.maximum_body_bytes,
                    'capacity_rejections': inst.capacity_rejections}
        except Exception:
            return {'scope': 'same_host_shared', 'healthy': False, 'active': None,
                    'inflight_body_bytes': None, 'reason': 'coordination_unavailable',
                    **queue_keys}
    return {'active': int(getattr(inst, 'active', 0)),
            'preauth_active': int(getattr(inst, 'preauth_active', 0)),
            'large': int(getattr(inst, 'large', 0)),
            'maximum': int(getattr(inst, 'maximum', 0)),
            'large_maximum': int(getattr(inst, 'large_maximum', 0)),
            'inflight_body_bytes': int(getattr(inst, 'inflight_body_bytes', 0)),
            'maximum_body_bytes': int(getattr(inst, 'maximum_body_bytes', 0)),
            'capacity_rejections': int(getattr(inst, 'capacity_rejections', 0)),
            'queued': int(getattr(fair, 'pending', 0)),
            **queue_keys}

class CapacityError(Exception): pass
class BodyLimitError(Exception): pass

def admit_key(key):
    state=current.get()
    if state is None or state.key_slot is not None or state.protocol=='http': return True
    key_id=int(key['id'])
    # C-004：每密钥并发上限改为源码直读 env（默认值与历史硬编码一致）。
    # 有配额密钥默认 1（配额闸只能有 1 个在途），无配额默认 4。
    if key.get('quota') or key.get('quota_credit'):
        limit=_env_int('WB_KEY_CONCURRENCY_QUOTA', 1)
    else:
        limit=_env_int('WB_KEY_CONCURRENCY', 4)
    shared = getattr(state, 'shared_admission', None)
    if shared is not None:
        try:
            granted = shared.key(state.request_id, key_id, limit)
        except Exception:
            raise CapacityError('shared key coordination unavailable') from None
        if granted:
            state.key_slot = key_id
        return granted
    with _key_lock:
        if _key_slots.get(key_id,0)>=limit: return False
        _key_slots[key_id]=_key_slots.get(key_id,0)+1; state.key_slot=key_id
    return True

def release_key(state):
    if state.key_slot is None: return
    if getattr(state, 'shared_admission', None) is not None:
        # The middleware releases the entire lease after owned response cleanup.
        state.key_slot = None
        return
    with _key_lock:
        key=state.key_slot; _key_slots[key]=max(0,_key_slots.get(key,0)-1)
        if not _key_slots[key]: _key_slots.pop(key,None)
        state.key_slot=None

def usage_int(value):
    try:
        return min(2**53-1,max(0,int(value or 0)))
    except (ValueError,TypeError,OverflowError):
        return 0


def merge_usage(target: dict, incoming: dict) -> None:
    """Retain only bounded numeric evidence, never arbitrary provider metadata.

    A stream can send a new unknown usage key in every event. Updating a dict
    verbatim retains that entire history even when every event is small.
    Malformed known values remain present (as None/empty text) and cannot become
    evidence of valid zero usage.
    """
    def scalar(value):
        if isinstance(value, str):
            return value if len(value) <= 128 else ''
        return value if value is None or isinstance(value, (int, float, bool)) else ''

    for field in ('prompt_tokens', 'completion_tokens', 'total_tokens', 'credit', 'credits',
                  'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens', 'prompt_cache_write_tokens'):
        if field in incoming:
            target[field] = scalar(incoming[field])
    for field, keys in (('prompt_tokens_details', ('cached_tokens',)),
                        ('completion_tokens_details', ('reasoning_tokens',))):
        value = incoming.get(field)
        if isinstance(value, dict):
            target[field] = {key: scalar(value[key]) for key in keys if key in value}

#: U13：流中错误要携带的上游细节（业务 code / hint / 上游请求 ID）。
#:
#: 用 contextvar 而不是给 `sse_error` 加必填参数，是因为 `gateway.py` 的转发
#: 热路径被 `test_gateway_passthrough` 按**行文本**钉死：
#: `yield observability.sse_error(error_text)` 必须逐字出现且只有那几处。
#: 在调用点追加实参会改变该行文本，等于绕过那条断言；把细节放进上下文既
#: 保住了断言，又让三条协议的错误帧字段对齐。
_stream_error_detail: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    'wb_stream_error_detail', default=None)


def set_stream_error_detail(*, code: object = None, hint: object = None,
                            upstream_request_id: object = None) -> None:
    _stream_error_detail.set({'code': code, 'hint': hint,
                              'upstream_request_id': upstream_request_id})


def _bounded(value: object, limit: int, *, ascii_only: bool = False) -> str | None:
    """把上游给的值收成「可安全写进响应体」的短字符串；不可用就 None。

    只放行**可打印**字符串（控制字符一律丢弃：它们会进 SSE 帧与错误体，
    放开就等于允许上游往我们的输出里注入结构）。`ascii_only=True` 用于
    不透明 ID（上游请求 ID 只可能来自 HTTP 头，没有非 ASCII 的正当理由）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)[:limit]
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if not text.isprintable():
            return None
        if ascii_only and not text.isascii():
            return None
        return text[:limit]
    return None


#: 输出预算耗尽的对外文案。三个协议入口共用同一句，免得同一件事在三处
#: 给出三种说法（客户端要能按这句话决定「换策略」而不是「原样重试」）。
BUDGET_EXHAUSTED_MESSAGE = (
    '上游输出预算在产出任何正文与工具调用之前耗尽（思考占满了预算），'
    '本次没有可交付的内容'
)


def budget_exhausted_response(data):
    """聚合响应是否属于「预算耗尽、什么都没交付」。

    判据与流式的 `StreamAudit.budget_exhausted` 完全一致：
    `finish_reason == 'length'`，且没有**非空白**正文、没有工具调用。

    放在这里而不是转发层，有两个理由：
      · 三条协议、流式与聚合四个入口必须共用同一判据 —— 只有一个落点才不会
        改一处漏三处；
      · 转发层（`routers/gateway.py`）的信条是「不读也不改工具分片」，由
        `test_gateway_passthrough` 守着。判定放在观察层，转发层仍只做透传。
    """
    if not isinstance(data, dict):
        return False
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    choice = choices[0] if isinstance(choices[0], dict) else {}
    if str(choice.get("finish_reason") or "") != "length":
        return False
    message = choice.get("message")
    if not isinstance(message, dict):
        message = choice.get("delta")
    if not isinstance(message, dict):
        # 既没有 `message` 也没有 `delta`：**信息不足，不下结论**。把「不知道」
        # 判成「耗尽」会让一个畸形响应被报成预算不足，排障时走错方向。
        return False
    text = message.get("content")
    if isinstance(text, str) and text.strip():
        return False
    return not (message.get("tool_calls") or message.get("function_call"))


def sse_error(message, *, code: object = None, hint: object = None,
              upstream_request_id: object = None, leading_separator: bool = False):
    """OpenAI 形状的流中错误帧（`error` 事件 + 终止 `[DONE]`）。

    U13 契约：流前 JSON 错误与流中 SSE 错误必须表达同一件事——
    保留上游业务 `code`、`gateway_hint`、以及上下游两个 ID。

    * `code` 缺省仍是 `stream_incomplete`（既有语义，不改）；
      上游给了业务 code（例如 `no_healthy_account`）就换成它，
      这样客户端不必只凭文案判断该重试还是该改配置。
    * `request_id` 是本管理端的执行 ID；`upstream_request_id` 是上游的
      （来自上游响应头），两者都只在能确定时出现，不编造。
    """
    detail = _stream_error_detail.get() or {}
    state = current.get()
    err = {'type': 'api_error',
           'code': _bounded(code, 64) or _bounded(detail.get('code'), 64)
                   or 'stream_incomplete',
           'message': message}
    hint_text = _bounded(hint, 300) or _bounded(detail.get('hint'), 300)
    if hint_text:
        err['gateway_hint'] = hint_text
    payload: dict = {'error': err}
    if state is not None:
        payload['request_id'] = state.request_id
    upstream_id = (_bounded(upstream_request_id, 128, ascii_only=True)
                   or _bounded(detail.get('upstream_request_id'), 128, ascii_only=True))
    if upstream_id:
        payload['upstream_request_id'] = upstream_id
    prefix = b'\n\n' if leading_separator else b''
    return prefix + ('data: ' + json.dumps(payload, ensure_ascii=False)
                     + '\n\ndata: [DONE]\n\n').encode()

class StreamAudit:
    """Incremental UTF-8/SSE parser. Bounds an unfinished event, preserves raw transport."""
    def __init__(self, maximum=1024 * 1024):
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.pending = ""
        self.data = []
        self.event_size = 0
        self.maximum = maximum
        self.usage = {}
        self.done_seen = False
        self.finish_seen = False
        self.saw_useful = False
        # 生成文本（供调用轨迹回答「模型说了什么」）。用 list 累积，见 `_keep`。
        self.TEXT_CAP = 64 * 1024
        self.text_parts: list[str] = []
        self.text_bytes = 0
        self.text_truncated = False
        self.reasoning_parts: list[str] = []
        self.reasoning_bytes = 0
        self.reasoning_truncated = False
        # 首字时刻**不**记在这里：判定「上游开始交付」之后由调用方取一次时间戳
        # （见 gateway 里 `if audit.saw_useful and first_token_ms is None`）。
        # 这里曾有一个 `first_useful` 字段，从未被赋值过 —— 保留它只会让下一个
        # 读代码的人以为存在「精确的首字时刻」，而实际上没有。
        # 「预算耗尽」判定用的三个事实（口径见 `budget_exhausted`）：
        #   · finish_reason 的具体值 —— 只有 `length` 才算耗尽；
        #   · 是否交付过**非空白**正文 —— 纯空白不算交付；
        #   · 是否出现过工具增量 —— 有工具调用就不算「什么都没产出」。
        # `saw_useful` 不能替代：它把 `reasoning_content` 也算进去了，而思考
        # 占满预算正是要识别的场景 —— 拿它判定等于永远判不出来。
        self.finish_reason = None
        self.saw_visible_text = False
        self.saw_tool_delta = False
        # 只到过推理增量（`reasoning_content`）的记号：用来区分「上游返回空」
        # 与「思考把这一轮吃空了」—— 两者都不按账号失败记账，但后者必须在日志里
        # 留痕，否则「这个会话为什么是空的」没人能回答。
        self.saw_reasoning = False
        # 会话键摘要（sha256 前 16 位，注入后由 gateway._inject_session_key 写）。
        # `_record` 从这里取，省掉 18 个调用点各传一遍；也让 Responses 路由的
        # request_logs.session_key 从此不再恒为 NULL。
        self.session_key = None
        self.error = None
        self.error_stage = None
        self.error_hint = None
        self.error_code = None

    @property
    def completed(self):
        return (self.done_seen or self.finish_seen) and self.error is None

    @property
    def budget_exhausted(self):
        """上游把输出预算用完，却没有任何可交付内容。

        `finish_reason: "length"` 本身只表示「被截断了」，仍可能是「已交出半句
        正文」—— 那属于正常截断，客户端能拿到东西，不该报错。真正要报的是
        「思考吃满预算、正文和工具一个都没有」：此时客户端收到的是一个**空回答
        加成功终止**，它会原样无限重试，且每次都付费。

        三个入口用同一判据（Chat / Responses / Messages），免得同一件事在三条
        协议上给出三种结论。
        """
        return (self.finish_reason == 'length' and not self.saw_visible_text
                and not self.saw_tool_delta and self.error is None)

    #: 拆粘帧用的解码器。**不要**改用 `json.loads` 整段解析：一条 `data:` 行里
    #: 并列多个完整 JSON 对象的写法在上游真实出现过，`json.loads` 会抛错并把整条
    #: 流判成协议错误 —— 正文、工具分片和用量一起丢。`raw_decode` 才能逐个取出。
    _SPLITTER = json.JSONDecoder()

    def _split(self, raw):
        """把一段 `data:` 载荷拆成若干个顶层 JSON 对象（按出现顺序）。

        返回 `(对象列表, 是否有无法解析的残留)`。空载荷与 `[DONE]` 都不算残留。
        """
        objects, index, end = [], 0, len(raw)
        while index < end:
            while index < end and raw[index].isspace():
                index += 1
            if index >= end:
                break
            if raw.startswith("[DONE]", index):
                # 哨兵的规范形态是独占一行，但被拼进同一行时也不能当成解析失败。
                self.done_seen = True
                index += len("[DONE]")
                continue
            try:
                obj, index = self._SPLITTER.raw_decode(raw, index)
            except ValueError:
                return objects, True
            if isinstance(obj, dict):
                objects.append(obj)
        return objects, False

    def _event(self):
        raw = "\n".join(self.data).strip()
        self.data.clear()
        self.event_size = 0
        if not raw:
            return []
        objects, garbage = self._split(raw)
        if garbage:
            # 残留仍然按协议错误处理：解析不了的尾巴无法归因，继续转发等于把半个
            # 事件交给客户端（例如截断的工具参数会变成合法但错误的输入）。
            self.error = self.error or "上游 SSE 包含无法解析的 JSON 事件"
            self.error_stage = "protocol"
        out = []
        for obj in objects:
            self._absorb(obj)
            out.append(obj)
        return out

    def _absorb(self, obj):
        """把单个事件对象计入累计状态（用量、终止、首字、错误信封）。"""
        if isinstance(obj.get("error"), dict):
            # Error body can contain private text; retain only a bounded provider message.
            self.error = str(obj["error"].get("message") or obj["error"].get("code") or "上游流错误")[:500]
            self.error_stage = "upstream"
            hint=obj['error'].get('gateway_hint')
            self.error_hint=hint.strip()[:300] if isinstance(hint,str) and hint.strip() else None
            code=obj['error'].get('code')
            self.error_code=str(code)[:64] if code else None
        if isinstance(obj.get("usage"), dict):
            merge_usage(self.usage, obj["usage"])
        choices = obj.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                finish = choice.get("finish_reason")
                if finish is not None:
                    self.finish_seen = True
                    self.finish_reason = str(finish)
                delta = choice.get("delta") or choice.get("message") or {}
                if isinstance(delta, dict) and any(delta.get(k) for k in (
                        "content", "reasoning_content", "reasoning", "tool_calls", "function_call")):
                    self.saw_useful = True
                # 逐字判断是否真的交了东西出去（`saw_useful` 含推理，不够用）。
                if isinstance(delta, dict):
                    text = delta.get("content")
                    if isinstance(text, str) and text.strip():
                        self.saw_visible_text = True
                    if isinstance(text, str) and text:
                        self._keep("text", text)
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        self._keep("reasoning", reasoning)
                        self.saw_reasoning = True
                    if any(delta.get(key) for key in ("tool_calls", "function_call")):
                        self.saw_tool_delta = True

    def _keep(self, kind: str, chunk: str) -> None:
        """按上限累积生成文本。

        ## 为什么要留下生成内容

        调用轨迹要回答的是「模型为什么这么答」。只记终止原因与用量的话，用户
        拿着一条 ``finish_reason=length`` 的记录，还是不知道它中断在哪里、说了
        什么。2026-11-24 之前 `response.text` 一直是个**从未被赋值的字段**
        （和 `first_useful` 一样），面板上永远显示 null。

        ## 为什么要上限

        一次长回答可能是几 MB，而排障只需要看清开头与结尾。所以只保留前
        `TEXT_CAP` 个字符，超出后停止累积并置 `text_truncated`。用 list 累积、
        由调用方 join：每帧拼接字符串会反复拷贝已累积的内容，在长回答上是
        平方级开销，而这条路径在**每个流式帧**都会走到。
        """
        parts = getattr(self, kind + '_parts')
        used = getattr(self, kind + '_bytes')
        if used >= self.TEXT_CAP:
            setattr(self, kind + '_truncated', True)
            return
        parts.append(chunk)
        setattr(self, kind + '_bytes', used + len(chunk))
        if used + len(chunk) >= self.TEXT_CAP:
            setattr(self, kind + '_truncated', True)

    def collected(self, kind: str) -> str | None:
        """取累积的生成文本（没有内容时返回 None，而不是空串）。"""
        parts = getattr(self, kind + '_parts', None) or []
        return ''.join(parts) or None

    def _consume(self, text):
        self.pending += text
        out = []
        cursor = 0
        while True:
            end = self.pending.find("\n", cursor)
            if end < 0:
                break
            if end - cursor > self.maximum:
                raise ValueError("上游 SSE 行超过审计缓冲上限")
            line = self.pending[cursor:end].rstrip("\r")
            cursor = end + 1
            if not line:
                out.extend(self._event())
            elif line.startswith("data:"):
                item = line[5:].lstrip(" ")
                # Empty data lines still occupy memory and add a newline when
                # joined. Account for each retained string/list entry as well.
                self.event_size += len(item) + 64
                if self.event_size > self.maximum:
                    raise ValueError("上游 SSE 事件超过审计缓冲上限")
                self.data.append(item)
        # Slice the remaining suffix once; repeatedly splitting a coalesced
        # network chunk copies its entire remainder for every SSE line.
        self.pending = self.pending[cursor:]
        if len(self.pending) + self.event_size > self.maximum:
            raise ValueError("上游 SSE 事件超过审计缓冲上限")
        return out

    def feed(self, chunk):
        return self._consume(self.decoder.decode(chunk))

    def finish(self):
        out = self._consume(self.decoder.decode(b"", final=True))
        if self.pending:
            out.extend(self._consume("\n"))
        if self.data:
            out.extend(self._event())
        return out

def set_stream_state(observer, error=None, cancelled=False):
    state = current.get()
    if state is None:
        return
    # 交付事实（是否真的发出过正文 / 工具分片 / 推理）只存在于流解析器上，而
    # `_record` 读的是请求状态。不搬过来的话每一次正常的流式成功都会被判成
    # 「空回合」，连败计数一路涨到换键 —— A2 的四格表用例就是守这一行。
    for field in ('saw_visible_text', 'saw_tool_delta', 'saw_reasoning'):
        if hasattr(observer, field):
            setattr(state, field, bool(getattr(observer, field)))
    # U21：上游在 SSE 错误体里给了业务码（`error.code`，如 11102 /
    # no_healthy_account）就沿用 —— 那是唯一能区分「上游说不行」与「我们说不行」
    # 的事实。成功收尾时 classify_error 仍然会把它归成 none，不会给成功请求
    # 挂上错误码。
    if getattr(observer, 'error_code', None):
        mark_error(observer.error_code, ERROR_SOURCE_UPSTREAM)
    if cancelled:
        state.terminal_state, state.error_stage = "client_cancelled", "client"
    elif error and not observer.error:
        state.terminal_state = ('upstream_error' if observer.error_stage == 'upstream' else
                                'protocol_incomplete' if observer.error_stage in (None, 'protocol') else 'transport_error')
        state.error_stage = observer.error_stage or 'protocol'
        # 这个 `error` 是调用方（流读取的 except 分支）合成的可读原因，例如
        # 「上游流传输或协议异常：ReadTimeout」。它只被 yield 给了客户端，
        # **没有**任何字段承载 —— 落库时 `error` 列因此是空的，事后无法归因。
        # 存进 state，让 `_record` 在调用方没显式传 error 时回退到这里。
        state.error = str(error)[:500]
    elif observer.error:
        state.terminal_state = ("upstream_error" if observer.error_stage == "upstream" else
                                "protocol_incomplete" if observer.error_stage=='protocol' else "transport_error")
        state.error_stage = observer.error_stage or "stream_read"
        # 上游 SSE 里的错误文本（已在上游侧截断到 500 字符）。
        state.error = str(observer.error)[:500]
    elif observer.completed:
        state.terminal_state, state.error_stage = "completed", None
    else:
        state.terminal_state, state.error_stage = "protocol_incomplete", "protocol"

def mark_cleanup_unconfirmed():
    state = current.get()
    if state is not None:
        state.portal_cleanup_unconfirmed = True


class AuditedClientContext:
    """A failed client enter/exit must not become request-closure evidence."""
    def __init__(self, client):
        self.client = client

    async def __aenter__(self):
        try:
            return await self.client.__aenter__()
        except BaseException:
            mark_cleanup_unconfirmed()
            raise

    async def __aexit__(self, *exc_info):
        try:
            return await self.client.__aexit__(*exc_info)
        except BaseException:
            mark_cleanup_unconfirmed()
            raise


async def close_stream(response, client, *, timeout: float = 5.0):
    # Starlette uses level cancellation; shield cleanup and keep it bounded.
    # U13：窗口长度由 `deadline.Budgets.client_cancel_s` 传入（三条协议同一口径）；
    # 默认 5s 保持既有行为完全不变。
    try:
        with anyio.move_on_after(float(timeout), shield=True) as close_scope:
            try:
                if response is not None:
                    await response.aclose()
            finally:
                if client is not None:
                    await client.aclose()
        if close_scope.cancel_called:
            mark_cleanup_unconfirmed()
    except BaseException as exc:
        mark_cleanup_unconfirmed()
        if not isinstance(exc, Exception):
            raise
        state = current.get()
        log.exception('stream close failed request_id=%s',state.request_id if state else None)

class ManagedStreamingResponse(StreamingResponse):
    """Close the iterator even if ASGI send fails while the generator is paused at yield."""
    def __init__(self,*args,cleanup=None,**kwargs):
        self.cleanup=cleanup
        super().__init__(*args,**kwargs)
        if self.media_type == 'text/event-stream':
            from .sseheartbeat import comments
            self.body_iterator = comments(self.body_iterator)

    async def __call__(self,scope,receive,send):
        try:
            await super().__call__(scope,receive,send)
        except asyncio.CancelledError:
            state=current.get()
            if state and state.terminal_state is None:
                state.terminal_state,state.error_stage='client_cancelled','client'
            raise
        finally:
            try:
                with anyio.move_on_after(6,shield=True) as iterator_scope:
                    close=getattr(self.body_iterator,'aclose',None)
                    if close: await close()
                if iterator_scope.cancel_called:
                    mark_cleanup_unconfirmed()
            except BaseException as exc:
                mark_cleanup_unconfirmed()
                if not isinstance(exc, Exception):
                    raise
                log.exception('stream iterator cleanup failed')
            finally:
                try:
                    if self.cleanup: await self.cleanup()
                except BaseException:
                    mark_cleanup_unconfirmed()
                    raise

def _env_int(name, default):
    """读环境变量里的正整数；缺失/非法一律回落默认值（不抛异常）。

    C-004 修复（2026-10-27 审计 S1）：这些阈值此前**只**在
    /opt/workbuddy-manager/local-overrides/sitecustomize.py 里靠猴子补丁抬高，
    源码里是硬编码 8/2/4/1。后果是「用源码评估容量会错 7.5 倍」，
    且补丁锚点一旦漂移就静默回落到 8/2/4/1。现在源码自己读，默认值与
    历史硬编码一致，行为向后兼容。
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


class RequestAuditMiddleware:
    """Pure ASGI wrapper; mutable context survives streaming tasks and is reset per request."""
    #: 控制路径走独立的小并发额度：业务容量打满时，巡检与发布判据仍然答得上来。
    #: `/api/health/inflight` 是发布脚本判断「候选实例在途归零」的依据（D-04）。
    CONTROL_PATHS = frozenset(('/healthz', '/readyz', '/api/healthz', '/api/readyz',
                              '/api/readyz/detail', '/api/system/drain', '/metrics',
                              '/api/health/inflight'))
    PUBLIC_PROBES = frozenset(('/healthz', '/readyz', '/api/healthz', '/api/readyz',
                              '/api/health/inflight'))

    def __init__(self, app, shared=None):
        self.app = app
        from .fairadmission import FairGate, wait_seconds
        self.fair_gate = FairGate(maximum=max(1, _env_int('WB_GATEWAY_QUEUE_DEPTH', 64)),
                                  per_key=max(1, _env_int('WB_GATEWAY_QUEUE_PER_KEY', 4)))
        self.queue_wait = wait_seconds(os.environ.get('WB_GATEWAY_QUEUE_WAIT_MS'))
        # One worker: bounded admission before body allocation, no unbounded queue.
        # 默认 8/2 与历史硬编码一致；生产由 systemd drop-in 抬高（见 zz-gateway-concurrency.conf）。
        self.active=0; self.large=0; self.preauth_active=0
        self.inflight_body_bytes = 0
        # U21：启动时幂等补 request_outcomes.error_code / error_source。
        # 放在这里是因为中间件在 app 启动时构造一次，而 main.py 不在本轮可改范围。
        try:
            ensure_outcome_schema()
        except Exception:  # noqa: BLE001 - 补列失败只降级，不影响接请求
            log.exception('outcome schema ensure failed at startup')
        self.capacity_rejections = 0
        self.maximum = _env_int('WB_GATEWAY_MAX_CONCURRENCY', 8)
        self.large_maximum = _env_int('WB_GATEWAY_LARGE_MAX_CONCURRENCY', 2)
        # Bound whole request owners, including rejected/administrative requests
        # waiting to persist. Limiting executor submissions alone would move an
        # unbounded queue into awaiting coroutines. A separate small control lane
        # keeps probes/drain reachable during a slow writer without bypassing auth.
        self.lifetime_maximum = max(16, self.maximum * 2 + self.fair_gate.maximum)
        self.lifetime_active = self.control_active = self.lifetime_rejections = 0
        # Raw workspaces, decoded JSON graphs and output stay charged until the
        # complete response and its owned persistence have finished.
        self.maximum_body_bytes = _env_int('WB_GATEWAY_MAX_INFLIGHT_BODY_BYTES', 64 * 1024**2)
        # The input factor covers retained raw bytes and copying/encoding work.
        # JSON graph bounds are independent. Output reserves its actual buffered
        # bytes and parsed graph; do not multiply a token-based promise by this.
        self.body_physical_factor = max(1, _env_int('WB_GATEWAY_BODY_PHYSICAL_FACTOR', 3))
        self.minimum_body_bytes = min(self.maximum_body_bytes,
            _env_int('WB_GATEWAY_MIN_BODY_RESERVATION_BYTES', 64 * 1024))
        from . import config
        self.shared = shared
        if self.shared is None and config.SHARED_ADMISSION:
            from .sharedadmission import Coordinator
            self.shared = Coordinator(config.DB_PATH.parent / 'admission-cohort.db', {
                'active': self.maximum, 'large': self.large_maximum,
                'bytes': self.maximum_body_bytes, 'preauth': self.maximum,
                'queue': self.fair_gate.maximum, 'queue_per_key': self.fair_gate.per_key,
                'key_default': _env_int('WB_KEY_CONCURRENCY', 4),
                'key_quota': _env_int('WB_KEY_CONCURRENCY_QUOTA', 1)})
        global _middleware_ref
        if _middleware_ref is None or config.SHARED_ADMISSION:
            _middleware_ref = self
        print('[admission] 全局并发上限 maximum=%d large_maximum=%d（源码直读 env）'
              % (self.maximum, self.large_maximum), file=sys.stderr, flush=True)

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self._call(scope, receive, send)
        from . import config
        path = scope.get('path', '')
        if config.BASE_PATH and (path == config.BASE_PATH or path.startswith(config.BASE_PATH + '/')):
            path = path[len(config.BASE_PATH):] or '/'
        control = path.rstrip('/') in self.CONTROL_PATHS
        available = self.control_active < 4 if control else self.lifetime_active < self.lifetime_maximum
        if not available:
            # No business action, provider call or usage fact exists yet. Refuse
            # before reading any body, and do not queue another audit write for
            # the refusal itself. Fixed counters retain overload visibility.
            from . import protocolerrors
            self.lifetime_rejections += 1
            self.capacity_rejections += 1
            request_id = new_request_id()
            client_id = client_request_id_from_headers(dict(scope.get('headers', [])))
            headers = {'Retry-After': '1', 'Connection': 'close',
                       'X-Request-ID': request_id, 'X-Workbuddy-Release': RELEASE_ID}
            if client_id:
                headers[CLIENT_REQUEST_ID_RESPONSE_HEADER.decode('ascii')] = client_id
            response = protocolerrors.response(
                {'error': {'type': 'server_error', 'code': 'gateway_capacity_exceeded',
                           'message': '网关请求收尾容量已满，请稍后重试'}},
                503, protocol=protocolerrors.protocol_for_path(path),
                headers=headers, request_id=request_id)
            return await response(scope, receive, send)
        if control:
            self.control_active += 1
        else:
            self.lifetime_active += 1
        try:
            return await self._call(scope, receive, send)
        finally:
            if control:
                self.control_active -= 1
            else:
                self.lifetime_active -= 1

    async def _call(self, scope, receive, send):
        global _outcome_writes
        if scope["type"] != "http":
            try:
                return await self.app(scope, receive, send)
            finally:
                if scope['type'] == 'lifespan' and self.shared is not None:
                    from . import drain
                    from .services import persistence
                    if (not self.lifetime_active and not self.control_active
                            and not drain.total_in_flight()
                            and not persistence.snapshot()['owned_calls']):
                        self.shared.close()
                    else:
                        log.error('Shared admission kept open after incomplete shutdown; '
                                  'request owners still exist')
        path = scope.get("path", "")
        from . import config
        if config.BASE_PATH and (path == config.BASE_PATH or path.startswith(config.BASE_PATH + '/')):
            path = path[len(config.BASE_PATH):] or '/'
        protocol = ("anthropic" if "/messages" in path else
                    "responses" if path.endswith("/responses") else
                    "openai" if "/chat/completions" in path or path.endswith('/playground/chat') else "http")
        headers = dict(scope.get('headers', []))
        # RV01：执行 ID 一律服务端生成；调用方只能提供关联 ID。
        state = RequestAudit(new_request_id(), path[:256], scope.get("method", ""),
                             protocol, time.monotonic(),
                             client_request_id=client_request_id_from_headers(headers))
        token = current.set(state)
        # 下游路由/审计读 scope["state"]：执行 ID 与关联 ID 分开暴露，名字不能混。
        scope_state = scope.setdefault("state", {})
        scope_state["request_id"] = state.request_id
        scope_state["client_request_id"] = state.client_request_id
        tracked = path.startswith(("/v1/", "/v2/", "/api/", "/qoder/v1/", "/trae/v1/")) or path in ("/responses", "/messages")
        if path.rstrip('/') in self.PUBLIC_PROBES and state.method in ('GET', 'HEAD'):
            tracked = False
        inference=state.protocol!='http' and state.method=='POST'
        state.shared_admission = self.shared if inference else None
        from . import requestperf
        if inference:
            state.performance = requestperf.Trace(state.started)
        # ── 在途内存记账（两个独立量，语义不同，绝不混算） ──────────────
        #
        # `reserved` 是**线缆字节的逻辑水位**（用于计算输入/输出增量），
        # `charged` 是**保留内存预算**（本地与共享协调器使用同一数值）。
        #
        # 输入工作区使用原始字节倍率，JSON 对象图单独预留。
        # 输出按实际缓冲/对象大小增长，不给 token 提示的承诺上限乘输入倍率。
        #
        # 释放时按 `charged` 归还，因此加减始终配对。
        admitted=False; large=False; received=0; reserved=0; charged=0
        inbound_retained=0; wire_reserved=0; output_reserved=0; decoded_reserved=0
        preparation_headroom = 0
        reading_body=False
        per_request_limit=None
        if inference:
            from .routers import gateway
        try: declared=max(0,int(headers.get(b'content-length',b'0')))
        except ValueError: declared=0
        initial_reservation = max(declared, self.minimum_body_bytes)
        def preparation_bytes(size):
            # Admit large uploads with room for their next allocation phase.
            # Otherwise two uploads can fill the byte budget and both fail
            # when JSON parsing starts. Dense JSON still uses its scanned bound.
            if size <= 16 * 1024 * 1024:
                return 0
            from .outputlimits import maximum_bytes, FAILURE_ENVELOPE_BYTES
            graphs = 2 if protocol in ('anthropic', 'responses') else 1
            return graphs * size + maximum_bytes() + FAILURE_ENVELOPE_BYTES
        def shared_reserve(size, is_large):
            if self.shared is None:
                return True
            try:
                return self.shared.reserve(state.request_id, size, is_large)
            except Exception:
                # No local fallback: losing the coordinator must not double limits.
                return False
        def reserve_capacity():
            nonlocal admitted, reserved, charged, large, preparation_headroom
            headroom = preparation_bytes(initial_reservation)
            initial_charge = initial_reservation * self.body_physical_factor + headroom
            if (self.active >= self.maximum
                    or declared > 1024*1024 and self.large >= self.large_maximum
                    or self.inflight_body_bytes + initial_charge > self.maximum_body_bytes):
                return False
            if not shared_reserve(initial_charge, declared > 1024*1024):
                return False
            self.active += 1
            admitted = True
            reserved = initial_reservation
            preparation_headroom = headroom
            charged = initial_charge
            self.inflight_body_bytes += initial_charge
            if declared > 1024*1024:
                self.large += 1
                large = True
            return True
        def capacity_rejected(reason=None):
            if state.error_stage != 'admission':
                self.capacity_rejections += 1
            state.terminal_state,state.error_stage='rejected','admission'
            if reason and state.performance is not None and state.performance.capacity_reason is None:
                state.performance.capacity_reason = reason
        def reserve_wire_body(size):
            nonlocal reserved, charged, large, wire_reserved, preparation_headroom
            if not admitted or not inference:
                return
            if size <= wire_reserved:
                return
            needed = max(reserved, inbound_retained + size + output_reserved)
            extra = needed - reserved
            # 转发体是**输入体的序列化副本**，与输入同性质：它也是一段字节，
            # 但它的量级与输入同阶，所以按输入倍率记账。
            extra_charge = extra * self.body_physical_factor
            covered = min(preparation_headroom, extra_charge)
            extra_charge -= covered
            needs_large = size > 1024*1024 and not large
            if (self.inflight_body_bytes + extra_charge > self.maximum_body_bytes
                    or needs_large and self.large >= self.large_maximum
                    or (extra > 0 or needs_large) and not shared_reserve(charged + extra_charge, large or needs_large)):
                capacity_rejected('forward_body')
                raise CapacityError('aggregate transformed-body capacity exceeded')
            self.inflight_body_bytes += extra_charge
            charged += extra_charge
            preparation_headroom -= covered
            reserved, wire_reserved = needed, size
            if needs_large:
                self.large += 1; large=True
        state.reserve_wire_body = reserve_wire_body
        def reserve_output_body(size):
            nonlocal reserved, charged, output_reserved, preparation_headroom
            if not admitted or not inference or size<=output_reserved:
                return
            needed=max(reserved,inbound_retained+wire_reserved+size)
            extra=needed-reserved
            covered = min(preparation_headroom, extra)
            extra -= covered
            # Callers include actual decoded byte buffers and JSON graph bounds;
            # the input copying factor is not applied to an output promise.
            if (self.inflight_body_bytes+extra>self.maximum_body_bytes
                    or extra>0 and not shared_reserve(charged + extra,large)):
                capacity_rejected('response_body')
                raise CapacityError('aggregate response-body capacity exceeded')
            self.inflight_body_bytes+=extra
            charged+=extra
            preparation_headroom -= covered
            reserved,output_reserved=needed,size
        state.reserve_output_body=reserve_output_body
        def reserve_decoded_body(size):
            nonlocal charged, decoded_reserved, preparation_headroom
            if not admitted or not inference or size <= decoded_reserved:
                return
            extra_charge = size - decoded_reserved
            covered = min(preparation_headroom, extra_charge)
            extra_charge -= covered
            if (self.inflight_body_bytes + extra_charge > self.maximum_body_bytes
                    or not shared_reserve(charged + extra_charge, large)):
                capacity_rejected('decoded_json')
                raise CapacityError('aggregate decoded-object capacity exceeded')
            self.inflight_body_bytes += extra_charge
            charged += extra_charge
            preparation_headroom -= covered
            decoded_reserved = size
        state.reserve_decoded_body = reserve_decoded_body
        def release_raw_body():
            nonlocal charged, reserved, inbound_retained, preparation_headroom
            # The JSON reader has dropped its raw frames and joined the worker.
            # Keep the minimum reservation and independently charged object graph.
            if not admitted or not inbound_retained or wire_reserved or output_reserved:
                return
            remaining = min(reserved, self.minimum_body_bytes)
            returned = (reserved - remaining) * self.body_physical_factor
            if preparation_bytes(inbound_retained):
                # Carry the released upload workspace into encoding. Returning
                # it to another uploader here recreates the phase-transition
                # deadlock that the admission headroom is intended to prevent.
                preparation_headroom += returned
                reserved = remaining
                inbound_retained = 0
                return
            if returned and self.shared is not None:
                try:
                    self.shared.release_body_bytes(state.request_id, returned)
                except Exception:
                    # Keep the local and shared accounting conservative on failure.
                    log.warning('shared request workspace release deferred')
                    return
            self.inflight_body_bytes -= returned
            charged -= returned
            reserved = remaining
            inbound_retained = 0
            self.fair_gate.notify()
        state.release_raw_body = release_raw_body
        def release_preparation():
            nonlocal charged, preparation_headroom
            returned = preparation_headroom
            if not returned:
                return
            if self.shared is not None:
                try:
                    self.shared.release_body_bytes(state.request_id, returned)
                except Exception:
                    log.warning('shared preparation workspace release deferred')
                    return
            self.inflight_body_bytes -= returned
            charged -= returned
            preparation_headroom = 0
            self.fair_gate.notify()
        state.release_preparation = release_preparation
        def reserve_input(size):
            nonlocal received,large,reserved,charged,preparation_headroom
            received=size
            if inference:
                needed = max(reserved, received + output_reserved)
                extra = needed - reserved
                # 输入体：按物理倍率记账（它会被解析成对象图）。
                extra_charge = extra * self.body_physical_factor
                headroom = max(preparation_headroom, preparation_bytes(received))
                extra_charge += headroom - preparation_headroom
                needs_large = received > 1024*1024 and not large
                # No await between checking and reserving: atomic within this
                # ASGI worker, including chunked or understated-length requests.
                if (self.inflight_body_bytes + extra_charge > self.maximum_body_bytes
                        or needs_large and self.large >= self.large_maximum
                        or (extra > 0 or needs_large) and not shared_reserve(charged + extra_charge, large or needs_large)):
                    capacity_rejected('request_body')
                    raise CapacityError('aggregate request-body capacity exceeded')
                self.inflight_body_bytes += extra_charge
                charged += extra_charge
                preparation_headroom = headroom
                reserved = needed
                if needs_large:
                    self.large+=1; large=True
        async def receive_audited():
            message=await receive()
            reserve_input(received + len(message.get('body',b'')))
            if inference and received > per_request_limit:
                raise BodyLimitError()
            return message
        async def send_audited(message):
            if message["type"] == "http.response.start":
                requestperf.mark('response_headers')
                state.http_status = message["status"]
                message = dict(message)
                # 先剥掉下游路由可能自带的同名头，再由本中间件唯一负责写入。
                # 未校验的值绝不能进响应头（RV01 契约第 5 条）。
                out_headers = [(k, v) for k, v in message.get("headers", [])
                               if k.lower() not in (b"x-request-id",
                                                    CLIENT_REQUEST_ID_RESPONSE_HEADER,
                                                    b"x-workbuddy-release",
                                                    *MAX_TOKENS_HEADERS)]
                out_headers.extend(_response_headers(state))
                message["headers"] = out_headers
            await send(message)
        async def reject_capacity(reason=None):
            capacity_rejected(reason)
            await reject_response(gateway._oai_error(
                '网关处理容量已满，请稍后重试', 503, 'server_error',
                'gateway_capacity_exceeded', retry_after=1))
        async def acquire_capacity():
            with requestperf.measure('admission_wait'):
                if self.shared is None:
                    return await self.fair_gate.acquire(state.key_id, reserve_capacity, self.queue_wait)
                # A peer's release does not notify this process's local asyncio queue.
                if not self.fair_gate.pending and reserve_capacity():
                    return True
                if self.queue_wait <= 0:
                    return False
                try:
                    if not self.shared.queue(state.request_id):
                        return False
                except Exception:
                    return False
                async def wake_peers():
                    while True:
                        await asyncio.sleep(0.05)
                        self.fair_gate.notify()
                notifier = asyncio.create_task(wake_peers())
                try:
                    return await self.fair_gate.acquire(state.key_id, reserve_capacity, self.queue_wait)
                finally:
                    notifier.cancel()
                    await asyncio.gather(notifier, return_exceptions=True)
                    try:
                        self.shared.end_queue(state.request_id)
                    except Exception:
                        log.warning('shared admission queue cleanup deferred')
        async def reject_response(response):
            from . import protocolerrors
            response = protocolerrors.adapt(response, protocol=protocol,
                                            request_id=state.request_id)
            await response(scope,receive,send_audited)
        try:
            auth_error = None
            if inference and path in ('/v1/chat/completions', '/v2/chat/completions',
                                       '/v1/messages', '/v1/messages/count_tokens',
                                       '/v1/responses', '/responses'):
                from starlette.requests import Request
                from .services.asyncwork import joined_thread
                # Bound thread submissions independently of admitted bodies.
                if self.preauth_active >= self.maximum:
                    await reject_capacity('preauthorization')
                    return
                if self.shared is not None:
                    try:
                        permitted = self.shared.preauthorize(state.request_id)
                    except Exception:
                        permitted = False
                    if not permitted:
                        await reject_capacity('preauthorization')
                        return
                self.preauth_active += 1
                try:
                    with requestperf.measure('preauthorization'):
                        auth_error = await joined_thread(gateway.preauthorize_body, Request(scope),
                                                         anthropic=protocol == 'anthropic')
                finally:
                    self.preauth_active -= 1
                    if self.shared is not None:
                        try:
                            self.shared.end_preauthorize(state.request_id)
                        except Exception:
                            log.warning('shared preauthorization cleanup deferred')
            if inference and auth_error is None:
                per_request_limit = gateway.max_body_bytes()
            if auth_error is not None:
                state.terminal_state, state.error_stage = 'rejected', 'authorization'
                await reject_response(auth_error)
            elif inference and declared > per_request_limit:
                state.terminal_state,state.error_stage='rejected','validation'
                await reject_response(gateway._payload_too_large(per_request_limit))
            elif inference and not await acquire_capacity():
                await reject_capacity('request_queue')
            else:
                if inference:
                    # Validate and reserve the JSON body before entering FastAPI.
                    # Otherwise its body parser can turn a receive-side capacity
                    # exception into HTTP 500 before this wrapper can reject it.
                    reading_body=True
                    chunks=[]
                    body_window=BodyReadWindow()
                    # 下游还会再读一遍 body（`_read_json_body` 从重放流里读）。让它
                    # 沿用同一个窗口，否则两份窗口各自从零开始计时：一次慢速上传
                    # 的总预算就从一份变成两份，占着准入名额的窗口也随之翻倍。
                    scope['wb_body_window'] = body_window
                    encoding=content_encoding(scope.get('headers', []))
                    with requestperf.measure('body_receive'):
                        async for message in body_frames(receive, encoding, per_request_limit,
                                                         window=body_window, reserve=reserve_input):
                            if message.get('body') or not message.get('more_body',False):
                                chunks.append(message)
                    del message
                    requestperf.mark('body_received')
                    state.performance.size('received_bytes', received)
                    reading_body=False
                    inbound_retained=received
                    if encoding == 'gzip':
                        # Downstream parsers see decompressed JSON exactly once.
                        scope['headers']=[(k,v) for k,v in scope.get('headers', [])
                                          if k.lower() not in (b'content-encoding', b'content-length')]
                        scope['headers'].append((b'content-length', str(sum(len(m.get('body',b'')) for m in chunks)).encode()))
                    cursor=0
                    async def replay_body():
                        nonlocal cursor
                        if cursor < len(chunks):
                            message=chunks[cursor]
                            chunks[cursor]=None
                            cursor+=1
                            return message
                        return await receive()
                    await self.app(scope,replay_body,send_audited)
                else:
                    await self.app(scope,receive_audited,send_audited)
        except BodyDisconnected:
            state.http_status=499
            state.terminal_state,state.error_stage='client_cancelled','request_body'
        except BodyEncodingError as exc:
            state.terminal_state,state.error_stage='rejected','request_body'
            state.error_code,state.error_source=str(exc),ERROR_SOURCE_GATEWAY
            unsupported=str(exc)=='unsupported_content_encoding'
            await reject_response(gateway._oai_error(
                '请求体编码仅支持 identity 或 gzip' if unsupported else 'gzip 请求体损坏或未完整传输',
                415 if unsupported else 400,'invalid_request_error',str(exc)))
        except (BodyLimitError, BodySizeExceeded):
            state.terminal_state,state.error_stage='rejected','validation'
            await reject_response(gateway._payload_too_large(per_request_limit))
        except BodyReadTimeout as exc:
            if not reading_body:
                raise
            state.terminal_state,state.error_stage='rejected','request_body'
            state.error_code,state.error_source='body_read_timeout',ERROR_SOURCE_GATEWAY
            # 两种超时的处置不同（查链路 vs 精简上下文），指标上要能分开看。
            note_body_timeout(getattr(exc, 'reason', None))
            await reject_response(gateway._oai_error(exc.message,408,'invalid_request_error','body_read_timeout'))
        except CapacityError:
            if state.http_status:
                raise
            await reject_capacity()
        except BaseException:
            if state.terminal_state is None:
                state.terminal_state, state.error_stage = "interrupted", "application"
            raise
        finally:
            if tracked:
                try:
                    from .runtimemetrics import METRICS
                    status = state.http_status or 500
                    terminal = state.terminal_state or ('rejected' if 400 <= status < 500 else
                               'application_error' if status >= 500 else 'completed')
                    METRICS.observe(protocol=protocol, traffic=traffic_class(path),
                        http_status=status, terminal=terminal,
                        latency_ms=(time.monotonic()-state.started)*1000,
                        first_token_ms=state.first_token_ms, model=state.metrics_model,
                        error_code=state.error_code or _gateway_code(terminal, state.error_stage, status)[0],
                        rules=state.compatibility_rules)
                except Exception:
                    log.warning('bounded request metrics unavailable')
            def persist_completion():
                global _outcome_writes
                from . import db
                try:
                    if tracked and _record_outcome(path, state.http_status or 500):
                        status = state.http_status or 500
                        terminal = state.terminal_state or ("rejected" if 400 <= status < 500 else
                                   "application_error" if status >= 500 else "completed")
                        # U21：稳定错误码。上游业务码（stream 路径在 set_stream_state、
                        # 非流式在 gateway 里标好）优先，其次按终态/阶段/状态码推导。
                        error_code, error_source = classify_error(
                            state, terminal_state=terminal, http_status=status)
                        if ensure_outcome_schema():
                            db.execute(
                                "INSERT OR IGNORE INTO request_outcomes(request_id, client_request_id, ts, endpoint, "
                                "method, protocol, http_status, terminal_state, error_stage, latency_ms, release_id, "
                                "error_code, error_source, key_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (state.request_id, state.client_request_id, int(time.time()), state.endpoint,
                                 state.method, state.protocol, status, terminal, state.error_stage,
                                 int((time.monotonic()-state.started)*1000), RELEASE_ID,
                                 error_code, error_source,
                                 # 0.1.0 / O-1：补 key_id 以便把前置拒绝（如
                                 # portal_wallet_pending 429）归因到具体密钥/用户。
                                 # 此前只能看到「有 1,086 次拒绝」却查不出是谁被挡。
                                 getattr(state, 'key_id', None)))
                        else:
                            # 补列失败（只读库/并发竞态）：仍然落轨迹，只是没有稳定码。
                            db.execute(
                                "INSERT OR IGNORE INTO request_outcomes(request_id, client_request_id, ts, endpoint, "
                                "method, protocol, http_status, terminal_state, error_stage, latency_ms, release_id) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (state.request_id, state.client_request_id, int(time.time()), state.endpoint,
                                 state.method, state.protocol, status, terminal, state.error_stage,
                                 int((time.monotonic()-state.started)*1000), RELEASE_ID))
                        if path.startswith('/api/'):
                            # B-003 修复（2026-10-27 审计 S1）：原条件是
                            #   method not in ('GET','HEAD','OPTIONS') or status >= 400
                            # 于是任何匿名 GET 只要不是 2xx 就落一条 admin_events，
                            # 而这张表有禁删触发器 —— 扫描器与未登录探针把审计链变成了
                            # 噪声日志（24h 内 645/892 条是匿名 4xx，历史累计 19,558 行
                            # 匿名 /api/me 401），且永久增长。
                            # 只保留四类有追溯价值的：
                            #   1) 有身份的写操作或失败请求
                            #   2) 匿名 + 写方法 + **已知端点** 上被 401/403（真实越权尝试）
                            #   3) 任何 5xx（服务端错误与身份无关）
                            #   4) 有身份但路由未匹配（打错的路径也要能追）
                            # 普通成功 GET/HEAD/OPTIONS 轮询不追加永久哈希链，避免
                            # 身份恢复后把面板刷新变成同步写放大。敏感读取仍由端点
                            # 显式 security.audit 留证；所有请求仍保留 request_outcomes。
                            # 匿名 GET 4xx 与匿名未匹配探针不再入链。
                            route = scope.get('route')
                            matched = route is not None
                            actor_obj = scope.get('state', {}).get('audit_actor') or {}
                            actor_name = auditidentity.actor_name(actor_obj)
                            has_identity = bool(actor_obj) and actor_name != 'anonymous'
                            is_write = state.method not in ('GET', 'HEAD', 'OPTIONS')
                            if ((has_identity and (is_write or status >= 400 or not matched))
                                    or (is_write and status in (401, 403) and matched)
                                    or status >= 500):
                                from . import ledger
                                action = state.method + ' ' + (getattr(route, 'path', '/api/unmatched') if matched else '/api/unmatched')
                                ledger.admin(actor_name, action,
                                             outcome='denied' if status in (401,403) else 'failed' if status >= 400 else 'completed',
                                             status=status, request_id=state.request_id)
                        _outcome_writes+=1
                        if _outcome_writes>=2000:
                            _outcome_writes=0
                            from . import archiveworker
                            archiveworker.notify()
                except Exception:
                    log.exception("request outcome persistence failed request_id=%s", state.request_id)
                finally:
                    from . import budget
                    try:
                        with requestperf.measure('finalize'):
                            budget.finish(state)
                            if state.budget_reserved and not getattr(state, 'portal_cleanup_unconfirmed', False):
                                row = db.query_one('SELECT key_id,owner FROM budget_reservations WHERE request_id=?', (state.request_id,))
                                if row:
                                    db.execute('INSERT OR IGNORE INTO request_lifetime_ends_v2 VALUES(?,?,?,?)',
                                               (state.request_id, row['key_id'], row['owner'], int(time.time())))
                    except Exception:
                        log.exception("budget finalization failed request_id=%s",state.request_id)
            try:
                from .services import persistence
                if tracked or state.budget_reserved or getattr(state, 'portal_owner', None):
                    await persistence.run(persist_completion)
            finally:
                try:
                    # This telemetry is independent of billing and never contains bodies.
                    from .services import persistence
                    if admitted or state.performance is not None and state.performance.capacity_reason:
                        await persistence.run(requestperf.record, state)
                except Exception:
                    log.warning('request performance persistence unavailable')
                finally:
                    release_key(state)
                    if inference and self.shared is not None:
                        try:
                            self.shared.release(state.request_id)
                        except Exception:
                            log.error('shared admission release deferred; capacity retained')
                    if admitted:
                        self.active-=1
                        # 按 `charged` 归还：它与累加时的量严格配对。
                        # 用 `reserved * factor` 会算错 —— `reserved` 是输入+输出+
                        # 转发体的逻辑预留，其中输出那部分从未乘过倍率。
                        self.inflight_body_bytes -= charged
                    if large: self.large-=1
                    self.fair_gate.notify()
                    state.reserve_wire_body = None
                    state.reserve_output_body = None
                    state.reserve_decoded_body = None
                    state.release_raw_body = None
                    state.release_preparation = None
                    current.reset(token)

