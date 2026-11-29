"""无价模型留痕（SWO-86 / A1）：判定说「有价」而成交是 0，必须留痕并告警。

## 为什么要有这个模块

`credit` 只来自上游 `usage` 自带的 `credit`（`metering.parse_credit`）。取不到就
NULL —— 对 `billing='upstream_credit'` 的平台，这等于「本该按上游计费收钱，这一笔
却记了 0」，而既不改口也不告警：`docs/PLATFORM-ONBOARDING.md §4` 自己写着
「密钥的每日额度对这个平台完全无效，而且**没有任何告警会告诉你**」。

## 三条口径（2026-11-29 大队长裁定）

1. **默认 `record`，`reject` 只能显式 opt-in**。默认拒单会把上游目录里还没收录的
   新模型全变成 400 —— 那是可用性事故，不是计费严谨。
2. **标记落自己的列 `request_logs.billing_unpriced`，不复用 `usage_source`**。
   后者描述「上游给没给 usage」，这一列描述「上游该收钱却没给金额」；两件事挤一
   列，以后谁都读不准。
3. **判定与记账的位置**：标记在 `_record` 一带（记账点）落，`reject` 的拦截放在
   `budget.prepare` **之后**。预算是判定、记账是事实，顺序反了会把「拒单」写进预留。

## `reject` 的语义（别读成「无价一律拒单」）

价格随上游响应到达（`usage.credit`），所以**第一笔无法在转发前判定**。于是
`reject` 拒的是「**已知**无价」的模型：窗口内出现过无价成交的同一模型，之后再来
就直接 400。第一笔照常放行并留痕 —— 它同时也是你发现「目录该补价」的证据。

### 这条边界的后果（写清楚，别让人以为 `reject` 密不透风）

`reject` 只能拦住「**已经观察到**无价」的模型；**每个新出现的无价模型在被观察到
之前会放行一次**，这一次不产生成交额，并会触发一条**带模型名**的告警。所以
`reject` 换来的是「同一个漏收模型不会被反复打」，不是「一分不漏」。要「一分不漏」
只能默认拒单（= 新模型全变 400），那被明确裁定为可用性事故，不是选项。
"""

from __future__ import annotations

import os

from . import db, platformpolicy

MODE_RECORD = 'record'
MODE_REJECT = 'reject'
MODES = (MODE_RECORD, MODE_REJECT)
#: 没有显式配置时的模式。**默认必须是 record**：默认拒单 = 可用性事故。
DEFAULT_MODE = MODE_RECORD
#: 健康端点与告警的回看窗口（秒）。15 分钟：够运维看见正在发生的事，又不至于
#: 把上周补过价的历史行一直挂在告警里。
DEFAULT_WINDOW_SECONDS = 900
#: 应用名（审计/标记用）。
MARKER_COLUMN = 'billing_unpriced'
REJECT_CODE = 'model_unpriced'
REJECT_MESSAGE = ('该模型的计价信息在上游没有返回 credit，且本平台已显式开启 '
                  'billing_unpriced=reject；请联系管理员为该模型补价，'
                  '或把 WB_BILLING_UNPRICED 改回 record。')


def configured_mode() -> str:
    """进程级模式（`WB_BILLING_UNPRICED`，config-schema 里已校验 choices）。

    值不合法时**回落到 record**，不抛异常：这个开关的意义是「别把可用性搞坏」，
    一个写错的环境变量不该让服务起不来，也不该让它变成拒单。
    """
    raw = (os.environ.get('WB_BILLING_UNPRICED') or '').strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


def mode(platform: str | None = None) -> str:
    """某个平台的模式：平台 spec 显式设置优先，否则进程级默认。"""
    spec = platformpolicy.spec(platform) if platform else None
    override = (getattr(spec, 'billing_unpriced', '') or '').strip().lower() if spec else ''
    return override if override in MODES else configured_mode()


def is_billed_platform(platform: str | None) -> bool:
    """这个平台是否「按上游 credit 计费」——只有这类平台才谈得上无价漏收。"""
    spec = platformpolicy.spec(platform) if platform else None
    return bool(spec and spec.billing == 'upstream_credit')


def is_unpriced(platform: str | None, *, prompt_tokens: int | None,
                completion_tokens: int | None, credit: float | None,
                billable: bool = True) -> bool:
    """这一笔是否「平台该按上游 credit 计费，却没有拿到正数 credit」。

    判据（每一句都能单独被证伪）：
      · 端点可计费（`billable=False` 的是不可计费路径，例如倍率/模型列表）；
      · 平台声明 `billing == 'upstream_credit'`（`billing='none'` 的平台本来不收钱）；
      · 本次确实产生了 token（0 token 的请求没有金额可漏，拒单/失败不属于这一类）；
      · `credit` 为 NULL（上游没给）**或** `<= 0`（上游给了 0：判定说有价却成交 0）。
    """
    if not billable:
        return False
    if not is_billed_platform(platform):
        return False
    if (int(prompt_tokens or 0) + int(completion_tokens or 0)) <= 0:
        return False
    if credit is None:
        return True
    try:
        return float(credit) <= 0
    except (TypeError, ValueError):
        return True


def recent(window_seconds: int | None = None, *, platform: str | None = None,
           limit: int = 10) -> dict:
    """最近窗口内的无价成交汇总（健康端点与告警共用的唯一读数）。"""
    return db.unpriced_recent(DEFAULT_WINDOW_SECONDS if window_seconds is None
                              else int(window_seconds), platform=platform, limit=limit)


def known_unpriced(platform: str | None, model: str | None,
                   window_seconds: int | None = None) -> bool:
    """该 (平台, 模型) 在窗口内是否出现过无价成交 —— `reject` 模式的唯一判据。"""
    if not model:
        return False
    return db.model_was_unpriced(model, platform=platform,
                                 window_seconds=DEFAULT_WINDOW_SECONDS
                                 if window_seconds is None else int(window_seconds))
