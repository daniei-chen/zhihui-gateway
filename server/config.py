"""运行期配置：全部通过环境变量覆盖，默认值适配 1Panel 单机部署。"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .configcontract import validate_environment

# Some consumer modules parse numeric environment values during import. Validate
# first so a malformed value never falls back silently or leaks through a raw
# int()/float() exception before the application's lifespan guard runs.
#
# 部署层变量（`WB_UPSTREAM_PORT` 之类）只属于独立运行的更新器：服务照常启动，
# 但要说清楚它被忽略了 —— 运维照着更新器注释写进服务 drop-in 是能预见的事，
# 而「起不来」是全站不可用，比「照常跑 + 一条告警」坏得多。
_CONFIGURATION = validate_environment()


def _log_config_notices(configuration: dict) -> None:
    """把「设了但服务不读」的部署层变量在启动时说出来，而不是静默忽略。"""
    logger = logging.getLogger('workbuddy.config')
    for notice in configuration.get('notices') or []:
        logger.warning('config notice name=%s code=%s: %s', notice.get('name'),
                       notice.get('code'), notice.get('hint', ''))


_log_config_notices(_CONFIGURATION)

ROOT = Path(__file__).resolve().parent.parent  # 仓库根目录


def _env(name: str, default: str) -> str:
    v = os.environ.get(name, '').strip()
    return v or default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, '').strip() or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    """布尔开关。空值取默认；其余按 1/true/yes/on 判真（与既有 `== '1'` 写法兼容）。"""
    v = os.environ.get(name, '').strip().lower()
    if not v:
        return default
    return v in ('1', 'true', 'yes', 'on')


PORT = _env_int('WB_MANAGER_PORT', 7864)
HOST = _env('WB_MANAGER_HOST', '0.0.0.0')
LAUNCH_ARGUMENTS = None  # managed launcher records explicit CLI/environment resolution

# ── U16（2026-10-28）：配置的权威顺序与「允许的默认值差异」─────────────────
#
# 一个设置值可能同时存在于四处：schema 默认值、下面这些 `_env*` 的第二参数、
# systemd unit/drop-in 的 `Environment=`、进程实际环境。四者会漂移，因此定死顺序：
#
#   1. **`server/config-schema.json` 是唯一配置模型**：它声明每个 `WB_*` 的类型、
#      单位、默认值与是否敏感。没登记的变量一旦出现在环境里，`validate_environment`
#      会让服务**启动失败**（宁可拒绝启动，也不要带着没被模型描述的配置运行）。
#   2. **源码默认值必须等于 schema 默认值**：下面 `_env*('X', <默认>)` 里的字面量
#      是「未设置时真正生效的值」，schema 的 `default` 必须描述它（不是反过来）。
#      表达式型默认值（`str(ROOT / 'data')` 这类）按**文本**比较，与 schema 的
#      `default_expression` 逐字一致。漂移由 `server/tests/test_config_drift.py`
#      在 CI 阶段拦截 —— 不在 import 时抛错：默认值写错不该让线上起不来。
#   3. **unit/drop-in 只写「与 schema 默认不同的项」**，且一个键只允许出现在一个
#      文件里（两个 drop-in 各写一份 = 谁生效取决于文件名排序，没人读得出来）。
#   4. 进程值是运行时事实；`GET /api/system/config`（admin）把四源并排输出并标出
#      漂移，其中「unit 声明值 != 进程实际值」代表**改了没重启**。
#
# 允许的例外必须登记在下面这张表里（键 → 为什么允许），并由测试强制：
# 表里没有的差异一律算缺陷。当前**没有**例外：schema 与源码默认值已经对齐。
SCHEMA_DRIFT_ALLOWED: dict[str, str] = {}
# 发布排空（K12）：进程收到退出信号后，等待在途请求归零的上限（秒）。
# 必须 <= systemd TimeoutStopSec，否则会在"还在等"的时候被 SIGKILL；
# 该值只决定"最多等多久"，不决定"接不接新请求"（那由 /api/readyz 负责）。
DRAIN_TIMEOUT_SEC = _env_int('WB_DRAIN_TIMEOUT_SEC', 25)
GATEWAY_BODY_READ_TIMEOUT_S = _env_int('WB_GATEWAY_BODY_READ_TIMEOUT_S', 180)
GATEWAY_BODY_IDLE_TIMEOUT_S = _env_int('WB_GATEWAY_BODY_IDLE_TIMEOUT_S', 60)
GATEWAY_MAX_RESPONSE_MB = _env_int('WB_GATEWAY_MAX_RESPONSE_MB', 64)

# 上游 workbuddy2api（Go）
WB2API_BASE = _env('WB2API_BASE', 'http://127.0.0.1:7863').rstrip('/')
WB2API_KEY = _env('WB2API_KEY', '')
WB2API_CONTAINER = _env('WB2API_CONTAINER', 'zhihui-workbuddy')
WB2API_MODE = _env('WB2API_MODE', 'docker').lower()  # docker | native

# 上游数据文件（与 workbuddy2api 共享）
AUTH_DIR = Path(_env('WB_AUTH_DIR', '/opt/workbuddy2api/auths'))
UPSTREAM_CONFIG = Path(_env('WB_UPSTREAM_CONFIG', '/opt/workbuddy2api/config.json'))
UPSTREAM_DIR = Path(_env('WB_UPSTREAM_DIR', str(UPSTREAM_CONFIG.parent)))
WB2API_START_SCRIPT = Path(_env(
    'WB2API_START_SCRIPT', str(UPSTREAM_DIR / 'start-workbuddy2api.cmd'),
))
WB2API_STOP_SCRIPT = Path(_env(
    'WB2API_STOP_SCRIPT', str(UPSTREAM_DIR / 'stop-workbuddy2api.cmd'),
))
WB2API_LOG_FILE = Path(_env(
    'WB2API_LOG_FILE', str(UPSTREAM_DIR / 'data' / 'server.err.log'),
))

# 本管理端数据
DATA_DIR = Path(_env('WB_DATA_DIR', str(ROOT / 'data')))
BACKUP_STATUS_FILE = Path(_env('WB_BACKUP_STATUS_FILE', '/var/lib/zhihui-gateway/backup-status.json'))
DB_PATH = Path(_env('WB_DB', str(DATA_DIR / 'manager.db')))
USERS_FILE = Path(_env('WB_USERS_FILE', str(DATA_DIR / 'users.json')))
STATIC_DIR = Path(_env('WB_STATIC_DIR', str(ROOT / 'web' / 'out')))
# Operator-owned files, never returned by the settings API or written by the model.
STEWARD_SMTP_FILE = _env('WB_STEWARD_SMTP_FILE', '')
STEWARD_KEY_FILE = _env('WB_STEWARD_KEY_FILE', '')
# Independent scrape credential. It is never accepted by management/inference auth.
# A 0600 file supports atomic rotation without restarting the gateway.
METRICS_TOKEN_FILE = _env('WB_METRICS_TOKEN_FILE', '')
METRICS_TOKEN = _env('WB_METRICS_TOKEN', '')
# Shared only by Manager and QTG; Nginx receives per-request assertions, no secret.
# Empty means the optional identity bridge fails closed (503).
QTG_IDENTITY_SECRET_FILE = _env('WB_QTG_IDENTITY_SECRET_FILE', '')

# ── QTG 适配器契约（U3 阶段 2）：Manager 读引擎侧数据的反向通道 ──────────────
# K26 的 read_api 是「QTG 读 Manager」；这里是对称的「Manager 读 QTG」。引擎侧的
# 账号运行态 / 模型目录 / 真实用量 / 上游健康只有 QTG 能拿到（它直连各适配器），
# Manager 自己的库里只有「同步过来的副本」，两者不是同一份数据。
#
# 三条语义都重要：
#   1. BASE 为空 = 未启用。端点必须如实返回 available=false + reason，绝不能
#      静默返回空列表——那会让面板显示「引擎上零账号」，比直接报错更难排查；
#   2. 令牌走文件、不走环境变量：避免它出现在 systemd unit 与进程环境快照里
#      （与 WB_METRICS_TOKEN_FILE 同一考虑）；
#   3. 调用必须直连、不吃出口代理：内部通道被面板设置的代理劫持会变成
#      「时好时坏」，而这种间歇故障最难归因。
QTG_ADAPTER_BASE = _env('WB_QTG_ADAPTER_BASE', '').rstrip('/')
QTG_ADAPTER_TOKEN_FILE = _env('WB_QTG_INTERNAL_TOKEN_FILE',
                              '/opt/workbuddy-manager/engine/secrets/internal_service_token')
QTG_ADAPTER_TIMEOUT_S = _env_int('WB_QTG_ADAPTER_TIMEOUT_S', 3)

# 子路径部署时的 URL 前缀，留空 = 根路径部署（默认）。
#
# 反向代理把 `/workbuddy-manager/...` 剥掉前缀再转发给本服务，所以路由本身不需要
# 感知前缀；但**服务端主动发出的绝对地址**会漏掉它——目前只有 RSC 兜底重定向
# （`main._rsc_page_for`）会发出 `Location: /dashboard` 这种根路径，浏览器跟过去就
# 落到域名根上（通常是另一个站点，404）。该值须与前端构建时的
# `NEXT_PUBLIC_BASE_PATH` 保持一致。
_BASE_PATH_RAW = _env('WB_BASE_PATH', '').strip('/')
BASE_PATH = f'/{_BASE_PATH_RAW}' if _BASE_PATH_RAW else ''

# 网络
UPSTREAM_TIMEOUT = _env_int('WB_UPSTREAM_TIMEOUT', 300)
#: 按平台的超时覆盖。
#:
#: ## 为什么要按平台分
#:
#: 2026-11-15 实测：`qoder` 平台只有**一个**上游账号，那次它被上游限流
#: （403 / 10605）。qoder 的代理不是快速失败，而是**等约 183 秒**才回 502 ——
#: 那时调用方早已超时，用户只看到「卡住」，看不到任何原因。
#:
#: 而 qoder 自己的历史延迟是：近 7 天 43 次请求，平均 **2.2 秒**、最大 **12.8 秒**。
#: 所以给它 60 秒的窗口完全够用，同时能让「不可用」在**一分钟内**变成可见的错误。
#:
#: 其它平台不在此表里，仍沿用 `UPSTREAM_TIMEOUT` —— 不设默认值就不影响它们。
#:
#: 为什么不能整体下调 `UPSTREAM_TIMEOUT`：workbuddy 侧实测有 158 次首字节超过
#: 60 秒（长 prompt 的固有 prefill），最长 186 秒。那是正常业务，切断它才是问题。
PLATFORM_TIMEOUT = {
    # trae（2026-11-22 实测数据）：近 3 天 51 次请求，平均 1.2 秒、最大 3.7 秒。
    # 默认 300 秒意味着一旦 hub 卡住，调用方要等五分钟才看到错误。给 120 秒：
    # 仍比历史最大延迟高 30 倍，但「不可用」能在两分钟内变成可见的错误。
    # 不跟随 workbuddy 下调：那边有 158 次首字节超过 60 秒（长 prompt 的固有
    # prefill，最长 186 秒），切断它才是问题。
    'trae': _env_int('WB_TRAE_TIMEOUT', 120),
}
TENCENT_TIMEOUT = _env_int('WB_TENCENT_TIMEOUT', 15)
# 「全部签到」的并发上限：太低会拖到前端超时（几十个账号时），
# 太高又容易触发腾讯风控。5 是保守且够快的取值。
CHECKIN_CONCURRENCY = max(1, _env_int('WB_CHECKIN_CONCURRENCY', 5))
# 「一键刷新令牌」的并发上限：与签到同理，太低会拖到前端超时，太高容易被
# 腾讯风控当成异常来源。刷新走的是刷新接口（比签到更敏感），默认取 3。
REFRESH_CONCURRENCY = max(1, _env_int('WB_REFRESH_CONCURRENCY', 3))
# 「刷新积分」的并发上限（issue #161）：
# 这个接口对**全部账号**扇出（页面加载与「刷新积分」按钮都走它），而它们共用
# 同一个 httpx 连接池。以前没有上限：账号一多就把池占满，排队超过 pool 超时
# （`WB_TENCENT_TIMEOUT`）就抛 PoolTimeout；而单号测活借的是同一个池，于是
# 「测活失败」先报到用户面前（真凶是这批批量请求）。8 与页面节奏匹配：缓存
# 命中时不发请求，冷启动也够快。
CREDITS_CONCURRENCY = max(1, _env_int('WB_CREDITS_CONCURRENCY', 8))
TRUST_PROXY = _env('WB_TRUST_PROXY', '1') == '1'
# 可信反向代理跳数：用于从 X-Forwarded-For 右侧取真实客户端 IP。
# 前面直接是 1Panel/OpenResty 时保持 1；若还挂了 CDN 则设为 CDN+反代的层数。
TRUSTED_PROXY_HOPS = _env_int('WB_TRUSTED_PROXY_HOPS', 1)
# 可信代理的**来源网段**（逗号分隔，支持 CIDR）。
#
# 为什么需要它：仅凭「配置里开了 TRUST_PROXY」就无条件采信 X-Real-IP 是错的——
# 服务直接暴露（systemd 默认 0.0.0.0）时，X-Real-IP 只是普通客户端头，
# 任何人加一个 `X-Real-IP: 9.9.9.9` 就能冒充任意来源 IP，从而绕过
# 全局 IP 白/黑名单、密钥 IP 白名单与 max_ips、以及登录失败按 IP 锁定。
# 现在只在**TCP 对端确实来自这些网段**时才采信转发头，否则一律用对端地址。
#
# 默认**只信回环**（反代与面板同机，最常见也最安全）。
#
# 以前默认包含全部 RFC1918：同一局域网 / 同一 Docker 网络里的任意主机都能
# 伪造 `X-Real-IP`，绕过登录失败锁定、密钥 IP 白名单与红包限领。反代在另一台
# 机器（或 CDN 回源）时，把那台的网段**显式**加进 WB_TRUSTED_PROXY_CIDRS。
TRUSTED_PROXY_CIDRS = [
    c.strip() for c in _env(
        'WB_TRUSTED_PROXY_CIDRS',
        '127.0.0.0/8,::1/128',
    ).split(',') if c.strip()
]
# 是否暴露 /docs、/openapi.json、/redoc。生产环境建议关闭（默认关闭）。
ENABLE_DOCS = _env('WB_ENABLE_DOCS', '0') == '1'

# 调用抓包总开关（默认关闭）。
#
# 开启后会把**请求与响应的正文**落到 data/traffic/（本地独立目录，不进数据库）。
# 正文属于用户内容，所以这里刻意为「显式开启」：默认关闭时热路径只剩一次布尔
# 判断，不读取、不缓存、不落盘任何正文。
#
# 这是**总开关**：置 0 时数据库里的 traffic.tap 也不生效，避免「以为自己关着、
# 其实还在记」。
TRAFFIC_TAP = _env_bool('WB_TRAFFIC_TAP', False)

# 后台作业总开关（2026-10-27 零停机发布改造）：
# 主实例（systemd 管理）保持默认开启；零停机发布的过渡实例以
# WB_BACKGROUND_JOBS=0 启动——只对外服务请求，不运行签到/任务/巡检等
# 调度器与日志采集器，避免过渡窗口内双实例重复执行后台动作。
BACKGROUND_JOBS = _env_bool('WB_BACKGROUND_JOBS', True)
SHARED_ADMISSION = _env_bool('WB_SHARED_ADMISSION', False)
ARCHIVE_ENABLED = _env_bool('WB_ARCHIVE_ENABLED', True)
ARCHIVE_INTERVAL_SEC = max(60, min(86400, _env_int('WB_ARCHIVE_INTERVAL_SEC', 300)))
ARCHIVE_BATCH_ROWS = max(1, min(1000, _env_int('WB_ARCHIVE_BATCH_ROWS', 200)))
# `usage_events` 是**不可变**表（`no_update` / `no_delete` 触发器），只能导出
# 快照、不能删除。这条保留期只决定「多老的行进入归档快照」，**不删除任何行**。
# 没有它，那张表只会按请求速率无限增长 —— 而拒绝路径的写入速率没有上限。
USAGE_EVENTS_ARCHIVE_DAYS = max(1, min(3650, _env_int('WB_USAGE_EVENTS_ARCHIVE_DAYS', 365)))
# 入站访问日志（安全页的「IP 访问日志」）是否记录**放行**的请求。
#
# 默认关闭：那张表的用途是安全审计（谁在扫我、谁被挡了），记全量会把信号淹没。
# 实测线上 7877 行里只有 17 行是拦截记录（0.2%），而表有 2 万行滚动上限，
# 被正常流量占满后保留窗口从数月压到约 17 天——真出事时记录可能已被挤掉。
# 放行的明细在「请求日志」页有完整记录，这里不重复记不丢信息。
#
# 需要核对「某个 IP 到底来过什么」时临时设 1 恢复全量记录。
AUDIT_ALL_ACCESS = _env('WB_AUDIT_ALL_ACCESS', '0') == '1'
# 显式出口代理（可选，如 http://127.0.0.1:7890）。
# 留空时所有请求都不使用任何代理：httpx 默认 trust_env=True 会读取系统/环境代理，
# 会把内网请求（如 127.0.0.1:7863）也交给系统代理，导致连接被劫持或长时间超时。
HTTP_PROXY = _env('WB_HTTP_PROXY', '')
# 出口代理探测用的地址（界面上「测试」按钮；默认回出口 IP 与归属地）
PROXY_PROBE_URL = _env('WB_PROXY_PROBE_URL', 'https://ipinfo.io/json')
DEFAULT_ACCOUNT_PROXY = _env('WB_DEFAULT_ACCOUNT_PROXY', '')

# 本机一键导入：允许把新密钥直接写进**本机的** cc-switch / ZCode 配置。
#
# 默认关闭。理由：这是本面板唯一会写用户桌面应用数据的动作，写坏的代价是
# 客户端里原本可用的供应商一起受影响。而且它只在「面板与客户端同一台机器」
# 时才有意义，所以端点还会再校验**来源必须是回环地址**
# （见 routers/keys.py 的 `_require_local_caller`），仅靠开关不足以开启。
#
# 路径可用 WB_CCSWITCH_DIR / WB_ZCODE_DIR 覆盖（非默认安装位置），
# 见 services/keyimport.py。
LOCAL_IMPORT_ENABLED = _env_bool('WB_LOCAL_IMPORT', False)
# 会话**总时长**上限（天）：登录后最多维持这么久，到点必须重新登录。
#
# 下限钳到 1 天：0（或负数）会让 cookie 的 exp 等于签发时刻，即「登录成功但
# 立刻过期」——用户被锁在门外，而报错只会说「未登录」，看不出是配置写错了。
# 想「几乎不过期」就把值调大（如 30），而不是写 0。
SESSION_DAYS = max(1, _env_int('WB_SESSION_DAYS', 1))
# 会话**空闲**上限（小时）：距上次活动超过它就失效（滑动续期的窗口）。
# **0 = 关闭空闲判定**，只按总时长失效（`security.idle_expired` 显式处理）。
#
# 为什么要有这个、而不只是把总时长调短：只减总时长会惩罚**天天用**的人
# （每天都要重登一次），却对「登录一次就再也不碰」的会话没有额外约束。
# 滑动续期把两件事分开——常用的人不断续、不被打扰；放着不用的会话自己过期。
SESSION_IDLE_HOURS = _env_int('WB_SESSION_IDLE_HOURS', 12)
COOKIE_NAME = 'wb_session'
SECURE_COOKIE = _env('WB_SECURE_COOKIE', 'auto')  # auto | true | false

# 本站公网来源（D-41）：写端点同源校验的**权威锚点**，如
# `https://zhihui.kaogong.art`（可逗号分隔多个）。留空时逐级回退：WB_CORS_ORIGINS
# → 可信反代的 X-Forwarded-Host → 不可能被 DNS rebinding 的 Host
# （IP 字面量 / localhost / 单标签内网名）。判定细节见 security.origin_anchors。
PUBLIC_ORIGIN = _env('WB_PUBLIC_ORIGIN', '')
# 允许的 CORS 来源（同源部署时留空即可）
CORS_ORIGINS = [o for o in _env('WB_CORS_ORIGINS', '').split(',') if o]
# 逃生门（D-41）：显式允许「用域名直连、又没声明 WB_PUBLIC_ORIGIN」的部署继续跑。
# 打开后写端点的同源锚点退回**修前的 Host**（跨站 Origin/Referer 仍会拦），代价是
# DNS rebinding 重新变成可利用面 —— 属于**主动放宽**，启动时必须醒目告警。
ALLOW_UNCONFIGURED_ORIGIN = _env_bool('WB_ALLOW_UNCONFIGURED_ORIGIN', False)
# 是否采信可信反代送来的 `X-Forwarded-Host` 作为来源锚点（D-41 第二轮收紧）。
#
# 默认**关**：`X-Forwarded-Host` 不在 Fetch 的 forbidden header 名单里，DNS
# rebinding 之后的同源 fetch 可以直接带；nginx 默认又会把客户端的未知头原样
# 转发给上游，于是「对端是可信反代」并不能说明这个头是反代写的 —— 它可能一直
# 是浏览器自己写的。上一版把「可信反代」当成「XFH 可信」，等于把锚点从请求自己
# 的 Host 换成了请求自己的另一个头。
#
# 打开它 = 部署方声明「我的反代**覆盖写** X-Forwarded-Host，客户端那份到不了
# 应用」，并且 `deploy/release.py` 的站点检查要求每个 proxy 块显式设置该头。
# 正路仍然是 WB_PUBLIC_ORIGIN。
TRUST_FORWARDED_HOST = _env_bool('WB_TRUST_FORWARDED_HOST', False)


def _warn_origin_anchoring() -> None:
    """启动时把「写端点的来源锚点」真实状态说出来（不能静默）。

    两种形态必须告警，且都在服务启动（import 本模块）时发生：
      ① 设了逃生门：锚点退回 Host，DNS rebinding 重新可用；
      ② 既没声明公网来源、也没跨源白名单：写请求只能靠可信反代的
         X-Forwarded-Host 或 IP/localhost/单标签内网名，用域名直连会被拒。
    """
    log = logging.getLogger('workbuddy.config')
    if ALLOW_UNCONFIGURED_ORIGIN:
        log.warning(
            'WB_ALLOW_UNCONFIGURED_ORIGIN=1 是**主动放宽**：写端点的同源锚点退回'
            '「只信请求的 Host」，DNS rebinding 可再次通过；跨站 Origin/Referer '
            '仍会拦。请尽快改设 WB_PUBLIC_ORIGIN 并关掉这个开关。')
    elif not PUBLIC_ORIGIN and not CORS_ORIGINS:
        log.warning(
            '未设置 WB_PUBLIC_ORIGIN / WB_CORS_ORIGINS：写请求的同源锚点只剩 '
            'IP/localhost/单标签内网名直连%s；用域名直连的表单提交会被拒'
            '（403，detail=origin_unconfigured）—— 管理页会显示提示与修复方式。',
            '（WB_TRUST_FORWARDED_HOST=1 时额外采信可信反代的 X-Forwarded-Host）'
            if TRUST_FORWARDED_HOST else '')


_warn_origin_anchoring()

TENCENT_BASE = 'https://copilot.tencent.com'
TENCENT_BILLING_BASE = 'https://www.codebuddy.cn'  # 国内版 billing 基址
TENCENT_CHECKIN = 'https://www.codebuddy.cn/v2/billing/meter/daily-checkin'
# 积分余额查询（与上游 BillingBaseCN 一致）
TENCENT_BILLING = 'https://www.codebuddy.cn/v2/billing/meter/get-user-resource'
# 国内版通用请求头。国际版用 realm.headers('global') 取（Origin/UA 都不同）——
# 这里的常量保留为 CN 默认值，供既有调用点与不区分版本处使用。
#
# 当前所有腾讯出站都走 realm.headers()（含风控头 X-CodeBuddy-Request /
# Accept-Language，见 realm.py 注释），本常量暂无调用点。保留但它也必须与
# 那边口径一致：否则将来有人照着这里取值，就会发出「形态不像官方客户端」
# 的请求（Accept 的宽松值与 D6 收紧后的口径相矛盾）。
TENCENT_HEADERS = {
    'Content-Type': 'application/json',
    'Accept': 'application/json',
    'Accept-Language': 'zh-CN',
    'X-Requested-With': 'XMLHttpRequest',
    'X-CodeBuddy-Request': '1',
    'User-Agent': 'CLI/2.63.2 CodeBuddy/2.63.2',
    'Origin': 'https://www.codebuddy.cn',
    'Referer': 'https://www.codebuddy.cn/',
}


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)


#: 上一次读到的 upstream `api_key`，按文件指纹（dev/ino/mtime_ns/size）缓存。
#:
#: 推理主路径每个请求都会问一次 `upstream_api_key()`，原来每次都
#: `read_text` + `json.loads`（30～150 µs，且在事件循环上）。文件被原子替换
#: 时 inode 或 mtime 一定变，所以指纹命中就等于"内容没变"，不存在"改了没看见"。
_UPSTREAM_KEY_CACHE: dict[str, object] = {'marker': None, 'value': ''}


def upstream_api_key() -> str:
    """优先环境变量，其次读取 workbuddy2api 的 config.json。"""
    if WB2API_KEY:
        return WB2API_KEY
    try:
        info = UPSTREAM_CONFIG.stat()
        marker = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        # 文件不在就是没有 key；顺手清掉缓存，免得文件被删后还返回旧值。
        _UPSTREAM_KEY_CACHE['marker'] = None
        _UPSTREAM_KEY_CACHE['value'] = ''
        return ''
    cached = _UPSTREAM_KEY_CACHE
    if cached['marker'] == marker:
        return cached['value']  # type: ignore[return-value]
    try:
        cfg = json.loads(UPSTREAM_CONFIG.read_text(encoding='utf-8'))
        value = str(cfg.get('api_key') or '')
    except Exception:
        value = ''
    cached['marker'], cached['value'] = marker, value
    return value


DEFAULT_POOL = {
    'enabled': False,
    'strategy': 'priority',
    'interval_seconds': 300,
}
STRATEGIES = ('priority', 'round_robin', 'random', 'least_connections')

# least_connections 用「最近调用次数」近似连接数：面板发出的都是短请求（登录/签到/
# 积分/模型），排队长度基本等于最近这段时间的调用量 —— 与其报一个假的并发数，
# 不如用这个能自圆其说的近似，并在界面上写明口径。
_RECENT_CALLS: dict[str, list[float]] = {}
_RECENT_WINDOW = 60.0
_ROUND_ROBIN = {'cursor': 0}
_ROUTE_STATE_LOCK = threading.Lock()


def _raw_routes() -> dict[str, dict]:
    """线路表的**原始**形态：名字 → {url, weight, enabled}。

    值允许三种写法（老配置不用动）：
      `"名字": "地址"`                      → 权重 100、启用
      `"名字": {"url": "地址", "weight": 30}` → 权重 30、启用
      `"名字": {"url": "地址", "enabled": false}` → 停用（池里跳过，绑定它的账号报错）
    """
    try:
        table = json.loads(UPSTREAM_CONFIG.read_text(encoding='utf-8')).get('proxies') or {}
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(table, dict):
        return {}
    out: dict[str, dict] = {}
    for name, value in table.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if isinstance(value, str):
            if value.strip():
                out[name] = {'url': value, 'weight': 100, 'enabled': True}
        elif isinstance(value, dict):
            url = value.get('url')
            if not isinstance(url, str) or not url.strip():
                continue
            weight = value.get('weight', 100)
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
                weight = 100
            out[name] = {'url': url, 'weight': int(weight),
                         'enabled': value.get('enabled', True) is not False}
    return out


def proxy_routes() -> dict[str, str]:
    """读取线路表（名字 → 地址）。客户端只能取得线路名，不能取得凭据。"""
    return {name: entry['url'] for name, entry in _raw_routes().items()}


def proxy_route_weights() -> dict[str, int]:
    """线路名 → 权重（按权重分摊/挑选时用；老写法默认 100）。"""
    return {name: entry['weight'] for name, entry in _raw_routes().items()}


def proxy_route_enabled() -> dict[str, bool]:
    """线路名 → 是否启用（池里只挑启用的；停用的线路仍可被账号显式绑定）。"""
    return {name: entry['enabled'] for name, entry in _raw_routes().items()}


def proxy_pool_config() -> dict:
    """代理池配置：开关 / 策略 / 间隔（存面板设置，缺项补默认值）。"""
    try:
        from . import db
        stored = db.get_setting('proxy_pool', {}) or {}
    except Exception:            # noqa: BLE001 —— 读不到就用默认（池默认关闭）
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    strategy = str(stored.get('strategy') or DEFAULT_POOL['strategy'])
    if strategy not in STRATEGIES:
        strategy = DEFAULT_POOL['strategy']
    try:
        interval = int(stored.get('interval_seconds', DEFAULT_POOL['interval_seconds']))
    except (TypeError, ValueError):
        interval = DEFAULT_POOL['interval_seconds']
    return {
        'enabled': bool(stored.get('enabled', DEFAULT_POOL['enabled'])),
        'strategy': strategy,
        'interval_seconds': max(0, interval),
    }


def pool_routes() -> dict[str, str]:
    """池里**可供自动挑选**的线路（启用中）。"""
    return {name: entry['url'] for name, entry in _raw_routes().items() if entry['enabled']}


def _validate_route(name: str, url: str) -> None:
    try:
        parsed = urlsplit(url)
        # socks5 / socks5h 由 httpx + socksio 支持（socks5h 把域名解析交给代理）。
        # socks4/socks4a 实测 httpx 直接报 Unknown scheme，不放进来。
        valid = (parsed.scheme in ('http', 'https', 'socks5', 'socks5h')
                 and bool(parsed.hostname) and parsed.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f'代理线路 {name!r} 配置无效（需要 HTTP/HTTPS/SOCKS5 代理）')


def note_route_use(name: str) -> None:
    """记一次调用（least_connections 策略用它做近似）。"""
    if not name:
        return
    now = time.time()
    cutoff = now - _RECENT_WINDOW
    with _ROUTE_STATE_LOCK:
        _RECENT_CALLS[name] = [stamp for stamp in _RECENT_CALLS.get(name, [])
                               if stamp >= cutoff] + [now]
        if len(_RECENT_CALLS) > 500:
            stale = [key for key, values in _RECENT_CALLS.items()
                     if not values or values[-1] < cutoff]
            for key in stale:
                _RECENT_CALLS.pop(key, None)


def choose_pool_route(names: list[str]) -> str:
    """按池策略从候选里挑一条（names 都已确认可用且启用）。"""
    pool = proxy_pool_config()
    strategy = pool['strategy']
    weights = proxy_route_weights()
    ordered = sorted(names, key=lambda n: (-weights.get(n, 100), n))
    if strategy == 'priority':
        return ordered[0]
    if strategy == 'round_robin':
        with _ROUTE_STATE_LOCK:
            cursor = _ROUND_ROBIN['cursor'] = (_ROUND_ROBIN['cursor'] + 1) % len(ordered)
        return ordered[cursor]
    if strategy == 'least_connections':
        cutoff = time.time() - _RECENT_WINDOW
        with _ROUTE_STATE_LOCK:
            for name in ordered:
                _RECENT_CALLS[name] = [stamp for stamp in _RECENT_CALLS.get(name, [])
                                       if stamp >= cutoff]
            return min(ordered, key=lambda name: len(_RECENT_CALLS[name]))
    # random：按权重加权随机（权重越大越常被选中）
    total = sum(max(1, int(weights.get(n, 100))) for n in ordered)
    point = secrets.randbelow(total)
    for name in ordered:
        point -= max(1, int(weights.get(name, 100)))
        if point < 0:
            return name
    return ordered[-1]


def _sticky_pick(auth: dict, candidates: list[str]) -> str:
    """池内选择：间隔窗口内沿用上次那条，窗口过了再按策略重挑并记下。

    为什么要有窗口：一会儿换一个出口在风控眼里就是特征（mihomo 的 sticky-sessions
    是同一个道理）。窗口长度就是池配置里的「间隔」。
    """
    interval = proxy_pool_config()['interval_seconds']
    if len(candidates) == 1 or interval <= 0:
        return choose_pool_route(candidates)
    uid = str(auth.get('uid') or '').strip() or '?'
    try:
        from . import db
        table = db.get_setting('proxy_sticky', {}) or {}
    except Exception:            # noqa: BLE001 —— 读不到就当作没有粘性
        table = {}
    entry = table.get(uid) if isinstance(table, dict) else None
    if isinstance(entry, dict):
        last = str(entry.get('route') or '')
        at = int(entry.get('at') or 0)
        if last in candidates and time.time() - at < interval:
            return last
    chosen = choose_pool_route(candidates)
    try:
        from . import db
        table = db.get_setting('proxy_sticky', {}) or {}
        if not isinstance(table, dict):
            table = {}
        table[uid] = {'route': chosen, 'at': int(time.time())}
        if len(table) > 2000:      # 上限：粘性过期后自然被覆盖，不会无限膨胀
            keep = sorted(table.items(), key=lambda kv: int(kv[1].get('at') or 0),
                          reverse=True)[:2000]
            table = dict(keep)
        db.set_setting('proxy_sticky', table)
    except Exception:            # noqa: BLE001 —— 写不进去只是少了粘性
        pass
    return chosen


# ── 兼容 1.0.84 的 `{account}` 会话模板 ─────────────────────────────────
# 那一版让用户把 `{account}` 写在线路地址里，每个账号渲染出自己的会话名（住宅代理
# 按会话名给粘性 IP）。现在的方案是「池策略 + 账号绑定」，界面上不再有会话这个概念；
# 但**已经那么写过的地址不能突然发不出去**，所以命中占位符时仍按账号渲染。会话名
# 沿用账号文件里存下来的 `proxy_session`（那正是它当初被存下来的原因：改昵称不该
# 悄悄换掉出口 IP），没有就按昵称 / uid 现算。
SESSION_PLACEHOLDER = '{account}'


def route_session_name(auth: dict) -> str:
    """这个账号在会话模板里用的会话名。"""
    stored = str(auth.get('proxy_session') or '').strip()
    if stored:
        return stored
    nickname = str(auth.get('nickname') or '').strip()
    # 只留 ASCII 字母数字：住宅代理的用户名里带中文会被百分号编码，多数服务商不认
    slug = ''.join(ch.lower() if (ch.isascii() and ch.isalnum()) else '-'
                   for ch in nickname)
    while '--' in slug:
        slug = slug.replace('--', '-')
    slug = slug.strip('-')[:24]
    if len(slug) >= 3:
        return slug
    return str(auth.get('uid') or '').strip()[:8] or 'acct'


def render_route_url(template: str, session: str) -> str:
    """把 `{account}` 换成会话名；没有占位符就原样返回（= 这条线路人人都一样）。"""
    return template.replace(SESSION_PLACEHOLDER, session)


def _render_for(auth: dict, url: str) -> str:
    return render_route_url(url, route_session_name(auth)) \
        if SESSION_PLACEHOLDER in url else url


def resolve_account_proxy(auth: dict) -> str | None:
    """这个账号这次该走哪条线路。顺序（与参考项目的语义一致）：

      1. **账号绑定的线路**（「指定代理」）—— 存在就必须可用：线路被删或地址非法时
         抛错，而不是悄悄换出口（出口被换掉在风控里是特征变化）；
         绑定的线路被**停用**同样报错，让用户明确知道「这条线暂停了」。
      2. **代理池**（开启且有启用中的线路）→ 按策略挑一条（间隔内粘住）。
      3. **全局上游代理**（开启且配了地址）。
      4. 直连。
    """
    bound = str(auth.get('proxy') or '').strip()
    if bound:
        # 走公开访问器（而不是自己重读文件）：既有调用点/测试按这两个函数打桩，
        # 绕过它们会出现「线路表长什么样」的第二个真相来源。
        on = proxy_route_enabled()
        table = {name: {'url': url, 'enabled': on.get(name, True)}
                 for name, url in proxy_routes().items()}
        entry = table.get(bound)
        if entry is None:
            raise ValueError(f'账号绑定的代理线路 {bound!r} 不存在')
        if not entry['enabled']:
            raise ValueError(f'账号绑定的代理线路 {bound!r} 已停用')
        _validate_route(bound, entry['url'])
        note_route_use(bound)
        return _render_for(auth, entry['url'])

    pool = proxy_pool_config()
    if pool['enabled']:
        available = pool_routes()
        if available:
            chosen = _sticky_pick(auth, list(available))
            _validate_route(chosen, available[chosen])
            note_route_use(chosen)
            return _render_for(auth, available[chosen])

    global_proxy = global_http_proxy()
    if global_proxy:
        _validate_route('全局上游代理', global_proxy)
        return global_proxy
    return None


#: 全局出口代理的进程内缓存（代际 + TTL）。
#:
#: 推理主路径每请求至少问一次（`http_client` → `effective_http_proxy`），而它要
#: 读 2 条 settings（`global_proxy_enabled` 与 `http_proxy`）—— 两次 SQLite 查询
#: 全压在事件循环上。代理是"运维改一次、几天不变"的配置，所以：
#:   * 同一代际内 2 秒复用（同请求内的多次调用直接命中）；
#:   * `set_setting` 保存这两条时调 `invalidate_global_proxy()`，同进程立刻生效；
#:   * 另一实例（MAIN 与 helper 是两个进程）最多陈旧 2 秒。
#: 不做更长 TTL，也不做通用 settings 缓存：`settings` 表里还有协调类键，给它们
#: 加缓存会把"栅栏刚被别的 owner 拿走"这类判断读成旧值（v1.2.31 试过，被
#: `test_task_leases` 的 lease 抢占用例当场抓住）。
_GLOBAL_PROXY_CACHE: dict[str, object] = {'generation': -1, 'at': 0.0, 'value': ''}
_GLOBAL_PROXY_GENERATION = 0
_GLOBAL_PROXY_TTL = 2.0


def invalidate_global_proxy() -> None:
    """让下次 `global_http_proxy()` 重新读库（保存代理设置时调用）。"""
    global _GLOBAL_PROXY_GENERATION
    _GLOBAL_PROXY_GENERATION += 1


def global_http_proxy() -> str:
    """全局上游代理：面板设置里配了且开启时生效，否则回落环境变量 WB_HTTP_PROXY。

    位置与参考项目的「Global Proxy」一致：池不可用（关了 / 没有启用中的线路）时的
    兜底出口。
    """
    generation = _GLOBAL_PROXY_GENERATION
    cached = _GLOBAL_PROXY_CACHE
    if (cached['generation'] == generation
            and time.monotonic() - float(cached['at']) < _GLOBAL_PROXY_TTL):
        return cached['value']  # type: ignore[return-value]
    try:
        from . import db
        if db.get_setting('global_proxy_enabled', True) is False:
            value = ''
        else:
            stored = str(db.get_setting('http_proxy', '') or '').strip()
            value = stored or HTTP_PROXY
    except Exception:            # noqa: BLE001
        value = HTTP_PROXY
    cached['generation'], cached['at'], cached['value'] = generation, time.monotonic(), value
    return value


def account_proxy(auth: dict) -> str | None:
    """无绑定时沿用既有出口；绑定无效时拒绝发出请求（对外保持原签名）。"""
    return resolve_account_proxy(auth)


def new_secret() -> str:
    return secrets.token_urlsafe(48)


# ── 出站客户端池（issue #144）────────────────────────────────
#
# 为什么不再每次新建：Windows 上构造 httpx.AsyncClient 会去加载系统证书库建 SSL
# 上下文，实测 **~1 秒**（Linux 上没这么夸张，所以这个问题只在原生 Windows 部署
# 上暴露）。面板的每个页面切换都要问上游几次（账号/状态/模型），于是「每次出站
# 新建客户端」直接表现成「切页面慢 1~3 秒」。共享之后同一套配置只建一次。
#
# 键里带**事件循环**：httpx 的客户端（连接池）绑在创建它的那个循环上，跨循环
# 复用会炸（同步路由里 `asyncio.run` 另起循环那条路就是例子，见
# `modelcatalog.fetch_ids_blocking`）。不同循环各建一个，互不干扰。
_CLIENTS: dict = {}
# 24 个桶时，租户数一旦超过它，**每个新密钥的首次请求**都要"退役一个空闲 transport
# → `await` 关闭 → 新建 TLS/TCP"。门户场景密钥数 ≈ 用户数，这条会常态触发。
# 提到 32 只是缓解；真正的倍增来自每桶的连接上限，见下。
_CLIENTS_MAX = max(1, _env_int('WB_HTTP_MAX_POOLS', 32))
_HTTP_POOL = None
_HTTP_POOL_INIT_LOCK = threading.RLock()
# 每桶 8 条连接与并发上限（默认 8、生产 64）不成比例：某个密钥被并发打满时，
# 多出来的请求只能等池超时 —— 而池超时是"总超时"语义，最长能挂几分钟。16 条
# 让单桶能覆盖常见的突发，同时把空闲连接总量控制在 32 × 8 = 256 以内。
HTTP_POOL_CONNECTIONS = max(1, _env_int('WB_HTTP_POOL_CONNECTIONS', 16))
HTTP_POOL_KEEPALIVE = min(HTTP_POOL_CONNECTIONS, max(0, _env_int('WB_HTTP_POOL_KEEPALIVE', 8)))


def _transport_pool():
    global _HTTP_POOL
    with _HTTP_POOL_INIT_LOCK:
        if _HTTP_POOL is None:
            from .http_pool import TransportPool
            _HTTP_POOL = TransportPool(_CLIENTS)
        return _HTTP_POOL


def _http_limits():
    import httpx
    return httpx.Limits(max_connections=HTTP_POOL_CONNECTIONS,
                        max_keepalive_connections=HTTP_POOL_KEEPALIVE,
                        keepalive_expiry=15)


def _timeout_key(tmo) -> tuple:  # noqa: ANN001
    return (tmo.connect, tmo.read, tmo.write, tmo.pool)


_INTERNAL_SUFFIXES = ('.local', '.internal', '.lan', '.docker', '.localhost')


def _is_internal_host(host: str | None) -> bool:
    """这个目标算不算「内网 / 本机」——算的话不该交给外部代理。

    覆盖三类：回环与常见内网别名、私有 / 链路本地 / 保留网段的 IP、**单标签主机名**
    （容器服务名 `workbuddy2api` 这类；公网域名一定带点）。
    """
    h = (host or '').strip().lower().rstrip('.')
    if not h:
        return False
    if h in ('localhost', 'host.docker.internal', 'host.containers.internal'):
        return True
    if h.endswith(_INTERNAL_SUFFIXES) or '.' not in h:
        # 单标签 = 内网 DNS（容器服务名、`myhost` 之类）。公网目标必然带点。
        return True
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_unspecified)


def _proxy_transport(proxy: str):  # noqa: ANN202
    """「内网/本机直连、其余走代理」的 httpx transport。

    用自定义 transport 而不是 `mounts=`：mounts 只能按主机名模式匹配，表达不了
    「私有网段」「单标签主机名」这两类，而它们恰恰是容器部署的常态（`workbuddy2api`、
    `host.docker.internal`、`10.x`…）。

    类建在这里而不是模块顶层，是因为 httpx 在本模块是**按需导入**的（保持冷启动
    不加载它）；每个 (循环, 超时, 代理) 组合只建一次客户端，这点构造开销可忽略。
    """
    import httpx

    class _DirectForInternalTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self._proxied = httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False, limits=_http_limits())
            self._direct = httpx.AsyncHTTPTransport(trust_env=False, limits=_http_limits())

        async def handle_async_request(self, request):  # noqa: ANN001, ANN201
            transport = (self._direct if _is_internal_host(request.url.host)
                         else self._proxied)
            return await transport.handle_async_request(request)

        async def aclose(self) -> None:
            await self._proxied.aclose()
            await self._direct.aclose()

    return _DirectForInternalTransport()


def _build_transport(proxy: str | None):
    import httpx
    if proxy:
        return _proxy_transport(proxy)
    return httpx.AsyncHTTPTransport(trust_env=False, limits=_http_limits())


def _build_client(tmo, proxy: str | None, *, bounded_response: bool = False):
    import httpx
    transport = _build_transport(proxy)
    headers = None
    if bounded_response:
        from .upstreambody import BoundedTransport
        transport = BoundedTransport(transport, GATEWAY_MAX_RESPONSE_MB * 1024**2)
        headers = {'Accept-Encoding': 'identity'}
    return httpx.AsyncClient(timeout=tmo, transport=transport, headers=headers, trust_env=False)


async def close_clients() -> None:
    """Retire this loop's transports; existing bodies retain their references.

    The loop lifetime guard performs final forced cleanup when the loop exits.
    Normal application shutdown first drains admitted requests.
    """
    if _HTTP_POOL is not None:
        await _HTTP_POOL.close_loop()


def stored_http_proxy() -> str:
    """面板设置里存的出口代理；空串 = 没设过（回落到环境变量）。"""
    try:
        from . import db          # 延迟导入：config 被 db 反过来 import，顶层会成环
        value = db.get_setting('http_proxy', '')
    except Exception:             # noqa: BLE001 —— 读不到就当没设过，别让出站挂掉
        return ''
    return str(value or '').strip()


def effective_http_proxy() -> str:
    """当前生效的**全局**出口代理（面板设置优先、环境变量兜底，开关可关）。

    注意它只影响「没有走账号线路/代理池」的那部分请求；账号出口的优先级见
    `resolve_account_proxy`（绑定线路 → 代理池 → 这里 → 直连）。
    """
    return global_http_proxy()


#: 等「池里空闲连接」的最长等待（秒）。
#:
#: httpx 的 `Timeout(total, connect=c)` 会把未显式指定的 read/write/**pool**
#: 全部设成 total。生产里 total 取 `WB_UPSTREAM_TIMEOUT`（300～600s），于是
#: 传输池被占满时，新请求会在 `pool` 上挂 5～10 分钟，同时一直占着准入名额，
#: 把网关整体拖成 503。而「还没拿到连接」属于**明确未发送**，PoolTimeout 已在
#: `deadline.RETRYABLE_ERROR_NAMES` 里，可以安全重试 —— 所以这里给它一个明确
#: 的短预算，而不是继承总超时。
_POOL_WAIT_MAX_S = 5.0


def _bounded_pool_timeout(tmo):  # noqa: ANN001
    """把 pool 等待夹到 `_POOL_WAIT_MAX_S`，其余三个字段原样保留。"""
    import httpx

    pool = tmo.pool
    if pool is not None and pool <= _POOL_WAIT_MAX_S:
        return tmo
    return httpx.Timeout(connect=tmo.connect, read=tmo.read,
                         write=tmo.write, pool=_POOL_WAIT_MAX_S)


def http_client(timeout, *, connect: float | None = None, proxy: str | None = None,
                lane: str = '', identity: str | None = None, bounded_response: bool = False):
    """统一的 httpx 客户端：默认忽略系统/环境代理，避免内网请求被代理劫持。

    需要走代理时显式设置 WB_HTTP_PROXY。

    timeout 可以传数字，也可以传已构造好的 httpx.Timeout。
    注意：httpx 不允许「Timeout 实例 + connect 关键字」同时传，
    因此传入实例时忽略 connect，避免 AssertionError。

    每次返回独立客户端，Cookie/headers 不跨调用共享。真正昂贵的 TLS/keepalive
    transport 按循环、超时、代理、lane 和身份复用。容量耗尽等待 pool 预算，
    不关闭在途响应；流的引用一直持有到正文完成或关闭。短生命周期循环退出时
    自动关闭其传输，主服务使用 close_clients + 应用排空。

    推理入口显式传 bounded_response=True：wire 与解压后累计正文受
    WB_GATEWAY_MAX_RESPONSE_MB 约束，SSE 也计入累计值。其它管理下载保留
    各自的大小/压缩策略，不因推理响应配置而截断合法的大文件。
    """
    import httpx

    if isinstance(timeout, httpx.Timeout):
        tmo = _bounded_pool_timeout(timeout)
    elif connect is not None:
        tmo = _bounded_pool_timeout(httpx.Timeout(timeout, connect=connect))
    else:
        tmo = _bounded_pool_timeout(httpx.Timeout(timeout))
    selected_proxy = effective_http_proxy() if proxy is None else proxy

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # 事件循环外（同步夹具/脚本场景）：不缓存，按老样子建一个即用即弃的，
        # 免得把一个绑在未知循环上的客户端留在池里。
        return _build_client(tmo, selected_proxy, bounded_response=bounded_response)

    import hashlib
    from .http_pool import LeaseTransport
    # Neither a diagnostic key nor its repr may contain proxy credentials.
    proxy_key = hashlib.sha256((selected_proxy or '').encode()).hexdigest()
    identity_key = hashlib.sha256((identity or '').encode()).hexdigest()
    key = (*_timeout_key(tmo), proxy_key, lane, identity_key)
    transport = LeaseTransport(_transport_pool(), key,
                               lambda: _build_transport(selected_proxy), lambda: _CLIENTS_MAX)
    headers = None
    if bounded_response:
        from .upstreambody import BoundedTransport
        transport = BoundedTransport(transport, GATEWAY_MAX_RESPONSE_MB * 1024**2)
        headers = {'Accept-Encoding': 'identity'}
    return httpx.AsyncClient(transport=transport, timeout=tmo, headers=headers,
                             trust_env=False, follow_redirects=False)
