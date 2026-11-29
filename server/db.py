"""SQLite 存储层：密钥、日志、用量、IP 规则与全局设置。"""
from __future__ import annotations

import json
import logging
import os
import contextvars
import datetime
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from . import config

logger = logging.getLogger('workbuddy.db')

# 2026-10-23 审计：request_logs 原先没有平台维度，三平台合一后无法按平台核算
_REQUEST_PLATFORM: contextvars.ContextVar = contextvars.ContextVar(
    'request_platform', default='')

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

#: U27（2026-10-28）：写事务的**等待预算**（毫秒）。原先只有
#: `sqlite3.connect(timeout=5.0)` 的隐式默认，代码里不可见；现在显式设置并
#: 在 `transaction()` 里记录实际等待。**不改变行为**：仍然是「等不到就抛
#: `database is locked`」，不做应用层重试（重试会把尾延迟放大成雪崩）。
_BUSY_TIMEOUT_MS = 5000

#: 写事务等待的可观测计数。只做记录，不参与任何决策。
#: * `transactions`：`transaction()` 的**进入次数（含嵌套层）**；
#: * `lock_wait_*`：进程内 RLock 的排队时间（同一进程的线程在这里串行）；
#: * `begin_*`：`BEGIN IMMEDIATE` 的真实耗时（跨进程写锁竞争的体现）；
#: * `busy_errors`：等满 `busy_timeout` 仍拿不到写锁的次数（**这才是「等待预算
#:   被击穿」的信号**，SQLite 内部不重试，所以没有「重试次数」可记）。
_TXN_STATS: dict = {
    'transactions': 0, 'lock_wait_total_ms': 0.0, 'lock_wait_max_ms': 0.0,
    'slow_lock_50ms': 0, 'slow_lock_500ms': 0,
    'begin_total_ms': 0.0, 'begin_max_ms': 0.0,
    'slow_begin_50ms': 0, 'slow_begin_500ms': 0,
    'busy_errors': 0, 'busy_timeout_ms': _BUSY_TIMEOUT_MS,
}


def _record_lock_wait(ms: float) -> None:
    stats = _TXN_STATS
    stats['transactions'] += 1
    stats['lock_wait_total_ms'] += ms
    if ms > stats['lock_wait_max_ms']:
        stats['lock_wait_max_ms'] = ms
    if ms >= 50.0:
        stats['slow_lock_50ms'] += 1
    if ms >= 500.0:
        stats['slow_lock_500ms'] += 1


def _record_begin(ms: float) -> None:
    stats = _TXN_STATS
    stats['begin_total_ms'] += ms
    if ms > stats['begin_max_ms']:
        stats['begin_max_ms'] = ms
    if ms >= 50.0:
        stats['slow_begin_50ms'] += 1
    if ms >= 500.0:
        stats['slow_begin_500ms'] += 1


def _record_busy(exc: Exception) -> None:
    text = str(exc).lower()
    if 'locked' in text or 'busy' in text:
        _TXN_STATS['busy_errors'] += 1


def transaction_stats() -> dict:
    """U27：写事务等待预算的只读快照（给 /metrics 或运维脚本用）。

    `busy_timeout_ms` 是**真实生效**的值（从连接读 `PRAGMA busy_timeout`），
    不是常量副本 —— 两者若不一致，这里能看出来。
    """
    stats = dict(_TXN_STATS)
    count = stats['transactions'] or 0
    stats['lock_wait_mean_ms'] = round(stats['lock_wait_total_ms'] / count, 3) if count else 0.0
    stats['begin_mean_ms'] = round(stats['begin_total_ms'] / count, 3) if count else 0.0
    stats['lock_wait_total_ms'] = round(stats['lock_wait_total_ms'], 3)
    stats['begin_total_ms'] = round(stats['begin_total_ms'], 3)
    stats['lock_wait_max_ms'] = round(stats['lock_wait_max_ms'], 3)
    stats['begin_max_ms'] = round(stats['begin_max_ms'], 3)
    try:
        row = query_one('PRAGMA busy_timeout')
        stats['busy_timeout_ms'] = int(row[0]) if row else None
    except Exception:  # noqa: BLE001 - 快照不可读不影响调用方
        stats['busy_timeout_ms'] = None
    return stats


#: 「每日」的唯一口径：固定 UTC+8。
#:
#: 原实现用 `time.localtime`，口径跟着进程的 `TZ` 走；而用户账本
#: （`portalstore`）一直硬编码 UTC+8。生产主机恰好是 Asia/Shanghai，两者一致，
#: 所以这个分叉从来没有暴露过 —— 但它是**可移植性**隐患：换一台 `TZ` 不同的
#: 机器，两份账本会在每天的前 8 小时里各自记成不同的「今天」，配额与计费口径
#: 随之分开。把日边界钉死之后，它不再依赖任何环境变量。
_DAY_TZ = datetime.timezone(datetime.timedelta(hours=8))


def day_of(ts: int | float | None = None) -> str:
    """把时间戳换算成「哪一天」，全库统一用 **UTC+8**。

    必须统一口径：写入用量（bump_usage）与回填用量（backfill_usage_from_logs）
    过去一个用本地日期、一个用 UTC 日期，在 UTC+8 机器上凌晨 00:00-08:00 的调用
    会被算进两个不同的 day，导致回填把同一次调用重复计数。展示层（stats.py 的
    today/_since）也走这里，故一律取 UTC+8。

    注意：这里**不再**用 `time.localtime` —— 那个口径跟着进程 TZ 变，而用户账本
    用固定 UTC+8。两者必须同一个时区，哪怕主机配置被改成 UTC 也一样。
    """
    t = time.time() if ts is None else float(ts)
    return datetime.datetime.fromtimestamp(t, _DAY_TZ).strftime('%Y-%m-%d')


def day_sql(column: str = 'ts') -> str:
    """在 SQL 里按本地时区取日期的表达式（与 day_of 口径一致）。

    注意 SQLite 的 date(ts,'unixepoch') 是 UTC，不能直接用它——那正是
    之前造成口径不一致的原因。这里用 'unixepoch','+8 hours' 两个修饰符：
    **固定偏移而不是 'localtime'**，理由与 `day_of` 相同（不依赖进程 TZ）。

    **当心索引失效**：这个表达式把 `ts` 包在函数里，SQLite 无法再走 `ts` 上的
    索引（查询计划会退化成 SCAN，即全表扫描）。实测 5 万行时一次过滤要 13.8ms，
    而改成范围条件只要 6.0ms，且数据越多差距越大。

    所以：**只按天过滤**（`day >= X` / `day = X`）的场景请改用
    `day_start_ts()` 把它换算成时间戳范围（见那里的说明）；只有确实要**按天
    分组聚合**（GROUP BY 日期）时才用它——那种场景没法避免表达式。
    """
    return f"strftime('%Y-%m-%d', {column}, 'unixepoch', '+8 hours')"


def hour_of(ts: float | None = None) -> int:
    """UTC+8 的小时（0-23）。与 `day_of` 同一口径：**固定偏移**，不跟随进程 TZ。"""
    t = time.time() if ts is None else float(ts)
    return datetime.datetime.fromtimestamp(t, _DAY_TZ).hour


def hour_sql(column: str = 'ts') -> str:
    """在 SQL 里按 UTC+8 小时分桶（'2026-09-29 09'）——「今日」按小时聚合用。

    与 day_sql 同样的注意事项：表达式包住列就没法走索引，所以过滤条件仍应写成
    `ts >= ?`（用 day_start_ts / hour_start_ts 换算），只有 GROUP BY 才用它。
    """
    return f"strftime('%Y-%m-%d %H', {column}, 'unixepoch', '+8 hours')"


def hour_start_ts(day: str | None = None, hour: int = 0) -> int:
    """某天某小时（UTC+8）的**起点时间戳**。day 为 None 时取今天。"""
    d = day or day_of()
    y, m, dd = (int(x) for x in d.split('-'))
    return int(datetime.datetime(y, m, dd, max(0, min(23, int(hour))),
                                 tzinfo=_DAY_TZ).timestamp())


def day_start_ts(day: str | None = None) -> int:
    """某一天（本地时区）的**零点时间戳**；day 为 None 时取今天。

    为什么需要它：`day_sql(ts) >= '2026-09-15'` 这种写法会把 `ts` 包在函数里，
    导致 `ts` 上的索引失效、退化成全表扫描。而「本地日期 >= X」与
    「ts >= X 当地零点」在语义上**完全等价**（两者都是「本地日期不早于 X」），
    换成后者就能走索引。

    ## 等价性的边界（已逐行验证，不要凭直觉改）

    两种写法都只有**下界**、没有上界 —— 也就是说未来的时间戳两边都算进来。
    `day_sql` 的写法看起来像「日期字符串比较」，但因为它同样没有上界，所以
    「本地日期 == 明天」的行在两种口径下都被包含。这一点用边界样本
    （当天零点前后一秒、次日零点）逐行比对过，结果完全一致。

    ## 时区

    用 `time.mktime(time.strptime(...))` 按**本地时区**解释 —— 与 `day_sql` 的
    `'localtime'` 修饰符同口径。两者都跟随本机时区，所以部署到不同时区的机器上
    仍然一致（这也是当初统一到本地时区的原因，见 `day_of` 的说明）。
    """
    if day is None:
        day = day_of()
    # 与 `day_sql` 的 `'+8 hours'` 严格同口径：用固定时区而不是 `time.mktime`
    # （后者按进程 TZ 解释，会把「本地日期 ≥ X」和「ts ≥ X 当地零点」这对本该
    # 等价的条件在非 +8 机器上拆开）。
    return int(datetime.datetime.strptime(day, '%Y-%m-%d')
               .replace(tzinfo=_DAY_TZ).timestamp())


SCHEMA = """
-- 登录防爆破计数的持久化镜像（2026-10-27 F2）：security 层写穿透缓存，
-- 重启后回载窗口内的计数，锁定不再因发布重启被清零。旁路表：读不到不影响登录。
-- 粘性会话的连败计数（A2 / SWO-85）。上游没有解绑接口，连败到阈值只能换会话键。
-- 独立小表而不是进程内 dict：重启后坏账号不能重新粘上；也不查 request_logs
-- （`session_key` 只有列、没有索引，见本文件 request_logs 的定义）。
CREATE TABLE IF NOT EXISTS session_pin_state (
  session_key TEXT    PRIMARY KEY,
  failures    INTEGER NOT NULL DEFAULT 0,
  epoch       INTEGER NOT NULL DEFAULT 0,
  updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS login_fails_ip (
  ip      TEXT PRIMARY KEY,
  fails   INTEGER NOT NULL,
  first   REAL    NOT NULL,
  updated REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS login_fails_user (
  username TEXT PRIMARY KEY,
  fails    INTEGER NOT NULL,
  first    REAL    NOT NULL,
  updated  REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT    NOT NULL,
  key_hash      TEXT    NOT NULL,
  prefix        TEXT    NOT NULL,
  enabled       INTEGER NOT NULL DEFAULT 1,
  expires_at    INTEGER,
  max_ips       INTEGER NOT NULL DEFAULT 0,
  ip_allowlist  TEXT    NOT NULL DEFAULT '[]',
  models        TEXT    NOT NULL DEFAULT '[]',
  platforms     TEXT    NOT NULL DEFAULT '["workbuddy","qoder","trae"]',
  -- 版本归属（cn / global / 空 = 不限制）：这把密钥只能调用该版本的模型。
  -- 空值是**历史密钥**的存量形态（本列引入前创建的），保持其原有行为不变，
  -- 界面上单独标注以便管理员补填。新建密钥一律要选一个版本。
  realm         TEXT    NOT NULL DEFAULT '',
  quota         INTEGER NOT NULL DEFAULT 0,
  used_tokens   INTEGER NOT NULL DEFAULT 0,
  -- 积分额度与已用量（issue #27）：与 token 限额**各自独立**，0 = 不限。
  -- 两者可以同时设，任一超限即拒绝；用 REAL 是因为上游 credit 是小数
  -- （如 0.05 表示一次调用的倍率扣费）。
  quota_credit  REAL    NOT NULL DEFAULT 0,
  used_credit   REAL    NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  last_used_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_keys_prefix ON api_keys(prefix);

CREATE TABLE IF NOT EXISTS key_daily_usage (
  key_id INTEGER NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL DEFAULT 0,
  credit_units INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(key_id,day)
);

CREATE TABLE IF NOT EXISTS api_key_ips (
  key_id     INTEGER NOT NULL,
  ip         TEXT    NOT NULL,
  first_seen INTEGER NOT NULL,
  PRIMARY KEY (key_id, ip)
);

CREATE TABLE IF NOT EXISTS request_logs (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  ts                INTEGER NOT NULL,
  key_id            INTEGER,
  ip                TEXT,
  model             TEXT,
  mapped_model      TEXT,
  status            INTEGER DEFAULT 0,
  prompt_tokens     INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  latency_ms        INTEGER DEFAULT 0,
  -- 首字延迟（time-to-first-token，毫秒）：仅流式请求有意义。
  -- 与 latency_ms 不同——后者含模型生成全部内容的耗时，回答越长越大，
  -- 无法反映上游响应速度；首字延迟才是「上游多久开始回话」。
  -- NULL = 未采集到（非流式请求，或该版本之前的历史记录）。
  first_token_ms    INTEGER,
  ua                TEXT,
  error             TEXT,
  stream            INTEGER DEFAULT 0,
  -- 本次调用的真实扣费（来自上游 usage.credit）；NULL = 上游未返回，不等于 0
  credit            REAL,
  -- 版本（cn / global）：由请求的模型名前缀判定（上游的路由协议）。
  -- 为什么必须存：界面按版本切换时，日志与统计要跟着切；不存就无法回溯过滤。
  -- NULL = 该字段上线前的历史记录（或模型名无前缀）——按 cn 归类，见 realm_of_model。
  realm             TEXT,
  channel           TEXT,
  -- 会话键（sha256 前 16 位；NULL = 客户端未提供也无法推导）
  session_key       TEXT
);
CREATE INDEX IF NOT EXISTS idx_logs_ts ON request_logs(ts);

CREATE TABLE IF NOT EXISTS usage_daily (
  day               TEXT    NOT NULL,
  key_id            INTEGER NOT NULL,
  model             TEXT    NOT NULL,
  requests          INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  -- 当日实际扣费合计（来自上游 usage.credit；上游未返回时不计入）
  credit            REAL    NOT NULL DEFAULT 0,
  -- 版本（cn / global）；NULL 归 cn。主键含它，使两个版本的同名模型分开累计。
  realm             TEXT    NOT NULL DEFAULT 'cn',
  PRIMARY KEY (day, key_id, model, realm)
);

-- 主键是 (day, key_id, model, realm)：`WHERE key_id = ? AND day >= ?` 只能走
-- day 的范围扫描，再逐行过滤 key_id —— `/v1/usage` 与按密钥的用量统计因此
-- 会扫过全站所有密钥的当日行。这条索引把「某个密钥最近 N 天」变成范围读。
CREATE INDEX IF NOT EXISTS idx_usage_daily_key_day ON usage_daily(key_id, day);

-- 按小时的用量累计：给「今日」趋势图用（粒度随范围走，见 stats 页）。
-- 为什么不直接查下面那张业务无关的请求日志：日志会被保留期裁剪、也能被用户
-- 手动清空（「日志」页有清除入口），而页头卡片来自 usage_daily —— 两处一旦
-- 不同源，清完日志就会出现「卡片 338、图上一片空」的自相矛盾。
-- 所以小时维度**与 usage_daily 同一写入路径、同一口径**，只是多一个 hour 列。
CREATE TABLE IF NOT EXISTS usage_hourly (
  day               TEXT    NOT NULL,
  hour              INTEGER NOT NULL,
  key_id            INTEGER NOT NULL,
  model             TEXT    NOT NULL,
  requests          INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  credit            REAL    NOT NULL DEFAULT 0,
  realm             TEXT    NOT NULL DEFAULT 'cn',
  PRIMARY KEY (day, hour, key_id, model, realm)
);
CREATE INDEX IF NOT EXISTS idx_usage_hourly_day ON usage_hourly(day);

-- 管理端审计日志：登录、改密码、增删用户、改安全配置等敏感操作留痕。
-- 为什么单独一张表：这些操作不产生请求日志（那是网关的），出了事无从追溯。
CREATE TABLE IF NOT EXISTS audit_logs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER NOT NULL,
  actor    TEXT NOT NULL DEFAULT '',   -- 操作者用户名（anonymous = 未认证）
  action   TEXT NOT NULL DEFAULT '',   -- login / update_user / delete_user ...
  target   TEXT NOT NULL DEFAULT '',   -- 被操作对象（如被改的用户名）
  detail   TEXT NOT NULL DEFAULT '',
  ip       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts);

CREATE TABLE IF NOT EXISTS ip_rules (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT    NOT NULL,
  cidr       TEXT    NOT NULL,
  note       TEXT    NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ip_access_logs (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      INTEGER NOT NULL,
  ip      TEXT,
  path    TEXT,
  blocked INTEGER NOT NULL DEFAULT 0,
  ua      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ip_logs_ts ON ip_access_logs(ts);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- 账号备注（issue #67）：给账号起个「人记得住」的名字。
--
-- 为什么本端存而不是写进账号文件：账号文件是**上游的**文件（它按自己 schema 读写，
-- 也会原子回写），往里塞自定义字段既可能被上游覆盖，也超出它的 schema。备注是
-- 「我们这边怎么看这些号」，按 uid 关联即可——uid 是账号的稳定标识，改文件名
-- （临时停用）或重新启用都不变，所以备注不会因为用户点了停用就丢。
CREATE TABLE IF NOT EXISTS account_notes (
  uid        TEXT PRIMARY KEY,
  note       TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

-- 签到 / 保活结果记录。上游只在失败时打日志、成功静默，
-- 因此本表用于留下我们自己触发的签到结果，便于事后追溯。
CREATE TABLE IF NOT EXISTS checkin_logs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER NOT NULL,
  uid      TEXT,
  nickname TEXT,
  source   TEXT NOT NULL DEFAULT 'manual',
  kind     TEXT NOT NULL DEFAULT 'checkin',
  success  INTEGER NOT NULL DEFAULT 0,
  code     INTEGER,
  message  TEXT
);
CREATE INDEX IF NOT EXISTS idx_checkin_ts ON checkin_logs(ts);

-- 上游自动任务日志（旅行 / 活跃上报 / 签到 / 保活）的结构化留痕。
-- 上游把这些结果打在容器日志里，容器重建（更新上游）后日志就没了，
-- 所以采集器解析后落到本表长期保留。dedup_key 由「容器日志时间戳 + 行内容」
-- 生成，重复采集同一条日志时用 INSERT OR IGNORE 天然去重。
CREATE TABLE IF NOT EXISTS task_logs (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        INTEGER NOT NULL,
  uid       TEXT,
  kind      TEXT NOT NULL,
  level     TEXT NOT NULL DEFAULT 'ok',
  credits   INTEGER NOT NULL DEFAULT 0,
  message   TEXT,
  dedup_key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_task_logs_ts ON task_logs(ts);

-- 管理面**作用域化 API Token**（见 docs/api-tokens.md）。
--
-- 与 api_keys（数据面网关密钥）是**两套东西**：api_keys 只授权模型调用，
-- 与后台权限无关；本表授权的是管理面 /api/*，所以要求更严：
--   · 明文形如 wbt_<base64url>，**库中只存 SHA-256 哈希**，明文仅在创建时返回一次；
--   · prefix 用于定位（先按前缀取候选行，再常量时间比哈希），避免全表扫描；
--   · scope 决定角色（readonly → viewer，admin → admin）；
--   · 可吊销（enabled）与可过期（expires_at），鉴权时逐次校验、即时生效。
--
-- 历史教训：2026-09-14 的事故源于 users.json 里一个直接授予 admin 的
-- X-API-Key 数组。本表的形态与它**刻意不同**：在数据库而非配置文件、
-- 只存哈希、有 scope、可吊销、全程审计。
CREATE TABLE IF NOT EXISTS api_tokens (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT    NOT NULL,
  token_hash   TEXT    NOT NULL,
  prefix       TEXT    NOT NULL,
  scope        TEXT    NOT NULL,
  enabled      INTEGER NOT NULL DEFAULT 1,
  expires_at   INTEGER,
  -- 签发人（users.json 里该用户）在**签发那一刻**的会话版本 sv。鉴权时要求它与
  -- 签发人当前的 sv 相等：改密码 / 改角色 / 手动吊销会话（都是 sv+1）因此天然
  -- 收回该用户签发的全部令牌。NULL = 本次升级之前签发的旧令牌（没有可校验的
  -- 版本），一律 fail-closed，必须重新签发（见 docs/api-tokens.md）。
  session_version INTEGER,
  created_at   INTEGER NOT NULL,
  created_by   TEXT    NOT NULL DEFAULT '',
  last_used_at INTEGER,
  last_used_ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_tokens_prefix ON api_tokens(prefix);

-- 红包：一次创建 N 个密钥，额度按拼手气或均分分配（见 server/redpacket.py）。
--
-- 为什么只记「这批是怎么来的」，不重复存密钥信息：密钥本体（配额、用量、
-- 启停、过期）都在 api_keys 里，这里只用 key_id 指向它。同一件事存两份，
-- 迟早会出现「红包说额度 100、密钥实际是 80」的不一致。
CREATE TABLE IF NOT EXISTS red_packets (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  title         TEXT    NOT NULL DEFAULT '',
  -- 额度类别：credit（限制真实扣费）/ token（限制 token 数）。两者口径不同，
  -- 见 redpacket.py 模块头。
  quota_kind    TEXT    NOT NULL,
  total_amount  REAL    NOT NULL,
  shares        INTEGER NOT NULL,
  -- 分配方式：lucky（拼手气）/ even（均分）
  mode          TEXT    NOT NULL,
  -- 抽奖码（分享链接用）。高熵随机串，**没有它就拿不到红包里的密钥**，
  -- 所以它本身就是凭据 —— 界面上只展示给管理员，不写进日志。
  code          TEXT,
  -- 这批密钥限定的模型（JSON 数组）。
  --
  -- **token 红包必须非空，积分红包必须为空**（见 redpacket.validate）：
  -- 积分是「钱」（按真实扣费算，任何模型都能用），token 是「量」（与模型强
  -- 相关——同一段上下文在不同模型下的 token 数、输出长度、上下文窗口都不同，
  -- 不限定的话「10 万 token」这个说法就是浮动的）。记下来是为了在详情页
  -- 能回答「这个红包当初限的是哪几个模型」——密钥本身也有这份白名单，
  -- 但红包视角下看更直接。
  models        TEXT    NOT NULL DEFAULT '[]',
  created_by    TEXT    NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL,
  -- 这批密钥的失效时刻。默认 7 天（发出去的东西收不回，给个期限让它们自动清理）。
  expires_at    INTEGER NOT NULL
);

-- 每一份红包 = 一个密钥。amount 是这一份分到的额度，各份之和
-- **精确等于** red_packets.total_amount（浮点余数由 split_amount 兜底到最后一份）。
--
-- 为什么存明文 token（而 api_keys 里只存哈希）
-- -------------------------------------------
-- 密钥通常在创建时返回一次明文、之后只留哈希——但红包要**过一段时间**才由
-- 领取者抽走，抽的那一刻必须把明文给他。两个选择：
--   a) 抽奖时现场生成密钥（那就不能同时支持「管理员直接把 key 发出去」）；
--   b) 创建时把明文存下来，抽奖时取出来。
-- 这里选了 b，因为一个红包要能**同时**支持两种分发（管理员自己发 / 分享链接）。
--
-- 代价说清楚：库被读走 = 这批红包的密钥泄露。缓解措施是它们的**寿命短**
-- （默认 7 天）且**额度有限**（红包的本质就是小额分发）；而库里本来就有
-- 同等敏感的东西。真要更严，得引入加密依赖——但项目刻意保持窄依赖
-- （只有 fastapi/uvicorn/httpx/pydantic），自己写加密比明文更危险
-- （会让人以为它是安全的）。
CREATE TABLE IF NOT EXISTS red_packet_shares (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  packet_id INTEGER NOT NULL,
  key_id    INTEGER NOT NULL,
  amount    REAL    NOT NULL,
  -- 密钥明文。抽奖时原样返回给领取者；管理员自己发时也不用再查别处。
  token     TEXT    NOT NULL DEFAULT '',
  -- 领取者 IP 与时刻。NULL = 还没人抽到这一份。
  -- **每 IP 对同一个红包只能抽一次**，由 redpacket.draw 在事务里保证
  -- （不去建 UNIQUE 约束：SQLite 加约束要重建表，而这里靠事务已足够）。
  claimed_by_ip TEXT,
  claimed_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_packet_shares ON red_packet_shares(packet_id);
-- 反查「这把密钥是不是红包份额（以及它分到多少）」用：消费侧的额度判定
-- （budget.prepare）在不限额密钥上要读一次，不能全表扫。
CREATE INDEX IF NOT EXISTS idx_packet_shares_key ON red_packet_shares(key_id);

-- 多上游接入点（账号池分组）。
--
-- 为什么需要：本服务是**转发型**反代 —— 账号由上游挑，本端只做鉴权 / 限流 /
-- 记日志。要让「不同下游密钥走不同账号池」，本端唯一能落地的形态就是配置多个
-- 上**游接入点**，再让密钥绑定其中之一；每个接入点天然就是一个账号池分组。
--
-- 默认上游（环境变量 / 上游 config.json 那套）**不在这里** —— 它不是一行数据，
-- 而是 config.WB2API_BASE + config.upstream_api_key() 的运行时结果。这样存量
-- 部署升级后一行都不用改：密钥的 upstream_id 为空 = 走默认上游，行为与从前一致。
--
-- api_key 明文存储：与上游 config.json 里的 api_key 同等敏感，而本库权限已收到
-- 仅属主可读写（见 _restrict_db_permissions）。不引加密依赖的理由同 red_packet_shares
-- 的注释：自己写加密比明文更危险（会让人以为它是安全的）。
CREATE TABLE IF NOT EXISTS upstreams (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT    NOT NULL,
  base_url   TEXT    NOT NULL,
  api_key    TEXT    NOT NULL DEFAULT '',
  note       TEXT    NOT NULL DEFAULT '',
  enabled    INTEGER NOT NULL DEFAULT 1,
  -- 该分组的**本地账号目录**：面板按它列账号 / 添号 / 移动账号（见迁移注释）。
  auth_dir   TEXT    NOT NULL DEFAULT '',
  -- 该分组上游实例的容器名（可选）：面板「重启该分组」按它 docker restart。
  container  TEXT    NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
"""


def _restrict_db_permissions() -> None:
    """把数据库文件（含 WAL/SHM 伴生文件）收紧到仅属主可读写。

    为什么：库里存着 **API 密钥的哈希与前缀、全部请求日志（含来源 IP 与 UA）、
    审计日志**。默认创建的 SQLite 文件是 0644——同主机的其他用户，或任何能读到
    该目录的进程，都能直接读走：密钥前缀可用于针对性爆破，日志则暴露调用方与
    内部拓扑。

    WAL 模式下还有 `-wal` / `-shm` 两个伴生文件，同样含尚未落盘的数据，
    必须一并收紧（只 chmod 主库文件是不够的）。

    Windows 上 chmod 语义有限，失败静默忽略——不影响功能。
    """
    import os
    import stat as _stat
    for suffix in ('', '-wal', '-shm'):
        p = Path(str(config.DB_PATH) + suffix)
        try:
            if p.exists():
                os.chmod(p, _stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            pass


def _explain_db_open_failure(exc: Exception) -> str:
    """把 `unable to open database file` 翻译成「该怎么做」。

    这个报错的原始信息**完全无法定位**（issue #30）：它既不说哪个路径，
    也不说为什么。实测最常见的原因是**目录/文件的属主不对** ——
    容器以 uid 10001 运行，而 bind mount（`./data:/app/data`）的属主由宿主机
    决定：docker 首次自动创建 `./data` 时归 root，容器内的 10001 就写不进去。

    上游自己的 compose 对 `./data` 写了 chown 提示，我们的漏了 —— 于是同样的坑
    在管理端这边表现为一条 sqlite 报错，用户完全猜不到是权限。
    """
    import os as _os

    path = config.DB_PATH
    parent = path.parent
    lines = [f'无法打开数据库文件：{path}']
    reasons: list[str] = []

    try:
        if not parent.exists():
            reasons.append(f'目录不存在：{parent}')
        elif not _os.access(str(parent), _os.W_OK):
            reasons.append(f'目录不可写：{parent}')
        elif path.exists() and not _os.access(str(path), _os.W_OK):
            reasons.append(f'数据库文件不可写：{path}')
    except OSError:
        pass

    if reasons:
        lines.append('  原因：' + '；'.join(reasons))
    lines.append(f'  原始错误：{exc}')
    lines.append(
        '  最常见的成因是**目录属主不对**：容器以 uid 10001 运行，而 bind mount\n'
        '  （compose 里的 `./data:/app/data`）属主由宿主机决定 —— docker 首次自动\n'
        '  创建该目录时归 root，容器内的 10001 写不进去。宿主机执行一次即可：\n'
        '    chown -R 10001:10001 ./data\n'
        '  （在 docker-compose.yml 所在目录执行；10001 是镜像内 app 用户的 uid）\n'
        '  若目录是网络文件系统（NFS/SMB）且不支持属主修改，改用命名卷：\n'
        '    volumes:\n      - wb-manager-data:/app/data\n'
        '  volumes:\n    wb-manager-data:'
    )
    return '\n'.join(lines)


def connect() -> sqlite3.Connection:
    # Direct callers (background jobs, startup and schema maintenance) do not
    # necessarily hold query()/execute()'s lock. Serialize the entire first-open
    # and migration sequence so no thread can replace/leak another connection
    # or observe a half-initialized schema. RLock permits initialization helpers
    # to call back into query()/connect().
    with _lock:
        return _connect_locked()


def _connect_locked() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.ensure_dirs()
        try:
            _conn = sqlite3.connect(str(config.DB_PATH), check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            if _conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_wb_restore_quarantine'").fetchone():
                _conn.close()
                _conn = None
                raise RuntimeError('该数据库是隔离 PG 恢复产物；缺少钱包配对与离线激活证明，禁止作为现网主库启动')
            _conn.execute('PRAGMA journal_mode=WAL')
            _conn.execute('PRAGMA synchronous=FULL')
            # U27（2026-10-28）：把等待预算**显式化**。这个值原先来自
            # `sqlite3.connect(timeout=5.0)` 的驱动默认（实测 `PRAGMA busy_timeout`
            # 就是 5000），代码里看不到、也没人记录命中 —— 于是「某请求等了 4.9 秒」
            # 与「某请求 0.3 毫秒」在指标上完全一样。
            # 这里显式写成 5000（**值不变、行为不变**），并让 `transaction()`
            # 记录等待时间与 busy 错误，见 `transaction_stats()`。
            _conn.execute('PRAGMA busy_timeout=%d' % _BUSY_TIMEOUT_MS)
            _conn.executescript(SCHEMA)
            _migrate(_conn)
            # K23：schema 版本登记 + expand 计划（既有 _MIGRATIONS 补列之后执行，
            # 不替代它）。收缩步骤永远是 deferred；迁移失败直接抛出 —— 带着未知
            # schema 启动比启动失败更危险。
            from . import migrations as _migrations
            try:
                _migrations.ensure(_conn)
                _migrations.schemaver.assert_readable(
                    _conn, _migrations.CODE_SCHEMA_VERSION)
            except _migrations.schemaver.MigrationError as exc:
                # 与下面的 OperationalError 同样处理：不留半开连接，并给出可读原因
                try:
                    _conn.close()
                except Exception:  # noqa: BLE001
                    pass
                _conn = None
                raise RuntimeError(f'数据库 schema 迁移失败：{exc}') from exc
        except sqlite3.OperationalError as exc:
            # 失败时不要留下半开的连接：否则后续调用会拿到一个不能用的 _conn，
            # 报出更莫名的错误（例如「attempt to write a readonly database」）
            if _conn is not None:
                try:
                    _conn.close()
                except Exception:  # noqa: BLE001
                    pass
                _conn = None
            raise RuntimeError(_explain_db_open_failure(exc)) from exc
        _conn.commit()
        # 建表之后再收紧权限：库文件此刻才确定存在，WAL 伴生文件也在初始化后出现
        _restrict_db_permissions()
        # 升级兜底：usage_hourly 是后加的表，存量库升级后它是空的 —— 用户点开
        # 「今日」趋势图会是一片空白，而卡片数字明明有值。用请求日志补一次今天
        # （幂等、只补今天、失败不影响启动）。
        ensure_hourly_today()
        # 启动时也清一次侧表：低流量部署可能很久攒不够触发周期清理的写入量。
        _prune_side_tables()
    return _conn


def _close_connection_locked() -> None:
    """关掉共享连接。调用方必须持有 `_lock`。

    先做一次 TRUNCATE checkpoint：WAL 模式下未合并的页还在 `-wal` 里，只 close
    不 checkpoint 的话，随后删除伴生文件会连带丢掉最后那批已提交的数据。
    """
    global _conn
    conn, _conn = _conn, None
    if conn is None:
        return
    try:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except sqlite3.Error:
        pass
    try:
        conn.close()
    except sqlite3.Error:
        pass


def replace_database(staging: Path) -> None:
    """用 *staging* 替换当前数据库，并重新打开共享连接。

    **调用方不得持有 `_lock`**：这里是「先关闭、再改名、再重开」的窗口，
    只在替换的瞬间持锁（毫秒级）；耗时的那部分（把镜像写进临时库）由调用方
    在锁外完成 —— 这正是恢复不再阻塞网关的原因。

    staging 必须是本进程独占的完整 SQLite 库（调用方负责关闭它的连接）。
    """
    staging = Path(staging)
    if not staging.is_file():
        raise FileNotFoundError(f'待替换的数据库不存在：{staging}')

    target = Path(config.DB_PATH)
    old = Path(str(target) + '.swap-old')
    wal = Path(str(target) + '-wal')
    shm = Path(str(target) + '-shm')

    with _lock:
        # 上一次替换在第 1、2 步之间崩溃时，正式库不在、.swap-old 才是最后
        # 一份成功数据。先把它放回去再继续，绝不能当成残骸删掉。
        if not target.exists() and old.exists():
            os.replace(old, target)
        # 清掉上一次异常中断留下的残骸（正常路径下不存在）。
        try:
            old.unlink()
        except FileNotFoundError:
            pass

        _close_connection_locked()
        # 关闭连接时 SQLite 会做最后一次 checkpoint 并删除 WAL。若还剩非空
        # WAL，说明还有未合并的已提交数据（异常关闭/别的连接占着），此时
        # 删掉它就等于丢数据 —— 重开连接、放弃换库，让旧库连同 WAL 原样保留。
        if wal.exists() and wal.stat().st_size > 0:
            connect()
            raise RuntimeError('数据库 WAL 未能合并，已放弃替换以免丢数据')
        # WAL/SHM 必须在连接关闭之后删：Windows 上打开着的句柄不能删，
        # 硬删会抛 WinError 32；POSIX 上虽然能删，但旧 WAL 留在原地更危险。
        for path in (wal, shm):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        moved = False
        try:
            if target.exists():
                os.replace(target, old)
                moved = True
            os.replace(staging, target)
            # 旧库的 WAL/SHM **绝不能**留给新库：文件名相同，SQLite 会把它们
            # 当成新库自己的日志重放，轻则数据对不上，重则直接损坏。
            for path in (wal, shm):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            connect()
            if moved:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            # 回滚：关掉可能已经打开的新库，把旧文件放回去再重开。
            # 这一步失败意味着磁盘/权限出了大问题，只能留日志让人工处理。
            _close_connection_locked()
            try:
                if moved:
                    if target.exists():
                        target.unlink()
                    if old.exists():
                        os.replace(old, target)
                connect()
            except Exception:
                logger.exception('数据库替换回滚失败，需要人工检查：%s', target)
            raise


# 增量迁移：SQLite 的 CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，
# 因此新增字段必须显式 ALTER。每条用 PRAGMA 检测后再加，可重复执行。
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # (表名, 列名, 列定义)
    # 令牌绑定的会话版本（DAN-11）。可空：存量库升级后既有令牌为 NULL ——
    # 即「升级前签发、没有版本可校验」，鉴权时 fail-closed（必须重新签发）。
    # 不在这里给默认值：sv 是每个用户各自的，填 0 会让「签发人被删 / 已被吊销」
    # 的旧令牌重新可用，正是要修的洞。
    ('api_tokens', 'session_version', 'INTEGER'),
    ('request_logs', 'credit', 'REAL'),
    ('usage_daily', 'credit', 'REAL NOT NULL DEFAULT 0'),
    # 首字延迟：可空（历史记录与非流式请求为 NULL）
    ('request_logs', 'first_token_ms', 'INTEGER'),
    # 版本（cn / global）：界面按版本切换时日志与统计要跟着切。
    # 历史记录为 NULL —— 读的时候按 cn 归类（见 realm_of_model 的注释）。
    ('request_logs', 'realm', 'TEXT'),
    # usage_daily 的 realm 列。注意：**光加列不够**——写入侧用的是四列 UPSERT，
    # 而旧库主键仍是三列，会直接抛 ON CONFLICT 不匹配（issue #9：统计静默停摆）。
    # 主键的迁移由 _rebuild_usage_daily_pk 重建表完成（SQLite 不能 ALTER 主键）。
    ('usage_daily', 'realm', "TEXT NOT NULL DEFAULT 'cn'"),
    # API 密钥的版本归属（cn / global / 空 = 不限制）。
    # 存量密钥一律为空——即保持它们原本「两版都能调」的行为，不因为升级就把
    # 人家正在用的密钥悄悄限死（那会让线上调用突然 403）。管理员在界面上
    # 看到「未限定」标记后可按需补填。
    ('api_keys', 'realm', "TEXT NOT NULL DEFAULT ''"),
    # 密钥绑定的上游接入点（多上游 / 分组隔离）。可空 = **默认上游** ——
    # 存量密钥一律为空，行为与升级前完全一致（走 WB2API_BASE 那一套）。
    # 不设外键约束：SQLite 的外键要开 PRAGMA 且删除上游时语义是「级联删密钥」还是
    # 「拒绝删」都不合适 —— 本项目在应用层做「被引用就拒绝删」（见 upstreamsvc）。
    ('api_keys', 'upstream_id', 'INTEGER'),
    # 分组（账号池）的**本地账号目录**：面板据此列账号 / 添号 / 移动账号。
    # 空 = 不做账号管理（该分组只用于密钥转发）。默认分组的目录来自 WB_AUTH_DIR，
    # 是运行时结果、不落库——与「默认上游不是数据库里的一行」同一个道理。
    ('upstreams', 'auth_dir', "TEXT NOT NULL DEFAULT ''"),
    # 分组上游实例的容器名（可选）：面板的「重启」用 `docker restart <name>`。
    # 空 = 从面板重启该分组时明确报错；绝不猜一个名字去重启别的服务。
    ('upstreams', 'container', "TEXT NOT NULL DEFAULT ''"),
    # 积分额度与已用量（issue #27）。存量密钥为 0/0 = **不限积分**，行为不变。
    #
    # 为什么要在 token 之外单独记一笔：两者**不成比例** —— 同样 1M token，
    # 便宜模型与贵模型的实际扣费能差几十倍，按 token 限额估不出花了多少积分
    # （提需求的人遇到的正是这个问题）。上游从 2026-09-13 起在末帧 usage 里
    # 带回真实 credit，我们已按请求存进 request_logs.credit，所以这里算得准。
    # 提示词缓存的三段 token（issue #69）：腾讯在流式末帧 usage 里给
    # prompt_cache_hit_tokens / prompt_cache_miss_tokens / prompt_cache_write_tokens。
    # **可空**：老上游不给这三个字段时是 NULL（「没数据」），与「给了但是 0」不是
    # 一回事——后者代表这次请求真的没命中缓存，而前者代表我们不知道。
    # 三平台合一（2026-10-23）：记录本次请求实际走的平台，便于按平台核算。
    ('request_logs', 'platform', 'TEXT'),
    ('request_logs', 'cache_hit_tokens', 'INTEGER'),
    ('request_logs', 'cache_miss_tokens', 'INTEGER'),
    ('request_logs', 'cache_write_tokens', 'INTEGER'),
    # usage_daily 聚合层的缓存列（本地：命中率按天聚合展示）——
    # 官方 1.0.67 的建表不含（官方聚合层无缓存），由本补丁迁移补齐。
    ('usage_daily', 'cache_hit_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('usage_daily', 'cache_miss_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('api_keys', 'quota_credit', 'REAL NOT NULL DEFAULT 0'),
    ('api_keys', 'daily_token_quota', 'INTEGER NOT NULL DEFAULT 0'),
    ('api_keys', 'daily_credit_quota', 'REAL NOT NULL DEFAULT 0'),
    ('api_keys', 'assigned_to', "TEXT NOT NULL DEFAULT ''"),
    ('api_keys', 'used_credit', 'REAL NOT NULL DEFAULT 0'),
    # 密钥来源（K01-S1）：'manager' = 本管理端创建；'qtg-legacy' = 从 QTG 旧库迁移。
    # **先扩后收**：存量行一律默认 'manager'，升级后行为与从前完全一致；迁移脚本
    # 只会给新插入的权威行写 'qtg-legacy'，回退时可按它精确清理，不误删新 key。
    # 与 legacymig.API_KEYS_SOURCE_DECL 保持一致（test_legacy_keys 校验两处一致）。
    ('api_keys', 'source', "TEXT NOT NULL DEFAULT 'manager'"),
    # 入站请求被拦的**原因**（issue #33）。
    #
    # 此前这张表只有一个 blocked 布尔：界面显示「已拦截」，但看不出是「没带
    # 密钥」「密钥不认识」还是「IP 规则拦的」。三者的处置方式完全不同（改客户端
    # 配置 / 重新发密钥 / 改 IP 规则），只报「已拦截」等于把排查成本全推给用户
    # ——实测有用户发了 issue 也说不清是哪一种。
    # 存量记录为 NULL（那时没记原因），界面按「未记录」展示。
    ('ip_access_logs', 'reason', 'TEXT'),
    # 本次请求**实际用了哪个上游账号**（issue #69）。
    #
    # 为什么需要单独记：账号是**上游**选的，本端转发时并不知道。此前日志里
    # 只有「请求了什么」，没有「谁答的」，于是两件事都无法回答：
    #   · 同一把密钥的连续请求是否被分散到了不同账号（上游的轮换是否在工作）；
    #   · 某个账号是不是在拖后腿（错误率/延迟异常）。
    # 客户端的 system prompt 命中缓存时，同一账号才会命中同一份前缀缓存——
    # 所以这一列也是判断「为什么这次没走缓存」的线索。
    #
    # 值形如 `昵称(uid8)`，与上游日志里的写法一致；脱敏与截断在写入侧做。
    # NULL = 未关联上（采集不可用、或该条在上游日志里已滚掉），界面显示「—」。
    ('request_logs', 'account', 'TEXT'),
    ('request_logs', 'account_source', "TEXT DEFAULT 'legacy-unclassified'"),
    ('request_logs', 'account_attempt', 'INTEGER DEFAULT 0'),
    # 输入侧命中缓存的 token 数（上游 usage.prompt_cache_hit_tokens）。
    #
    # 为什么值得单独记：prompt_tokens 是**含**缓存的，光看它看不出这次省了
    # 多少——同一段 8k 前缀，命中与不命中的扣费能差约 17 倍（上游实测）。
    # 缓存是否生效与「账号是否稳定」强相关，和上面那列一起看才有意义。
    # NULL = 上游未返回该字段（旧版上游/非对话类请求），与「命中 0」是两回事。
    ('request_logs', 'cache_hit_tokens', 'INTEGER'),
    # 红包的抽奖支持：抽奖码 + 明文密钥 + 领取记录。
    #
    # 必须走迁移而不只是改建表语句：`CREATE TABLE IF NOT EXISTS` 对**已存在**
    # 的表什么都不做（红包那两张表在本功能的前半部分就建好了），不补列的话
    # 升级上来的部署一抽奖就报「no such column」。新装不受影响，两条路径
    # 都要能走通，所以建表语句与迁移两处都得有。
    ('red_packets', 'code', 'TEXT'),
    ('red_packet_shares', 'token', "TEXT NOT NULL DEFAULT ''"),
    ('red_packet_shares', 'claimed_by_ip', 'TEXT'),
    ('red_packet_shares', 'claimed_at', 'INTEGER'),
    ('request_logs', 'effort', 'TEXT'),
    ('request_logs', 'channel', 'TEXT'),
    ('request_logs', 'session_key', 'TEXT'),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _MIGRATIONS:
        try:
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        except sqlite3.Error:
            continue
        if not cols or column in cols:
            continue
        try:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
        except sqlite3.Error:
            # 并发启动时可能已被另一进程加过，忽略即可
            pass
    _rebuild_usage_daily_pk(conn)
    from .ledger import units
    for table, old, new in (('api_keys','used_credit','used_credit_units'),
                            ('usage_daily','credit','credit_units'),
                            ('usage_hourly','credit','credit_units')):
        cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        if new not in cols:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {new} INTEGER')
        for row in conn.execute(f'SELECT rowid,{old} FROM {table} WHERE {new} IS NULL').fetchall():
            conn.execute(f'UPDATE {table} SET {new}=? WHERE rowid=?', (units(row[1] or 0),row[0]))

    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_request_logs_request_id ON request_logs(request_id) WHERE request_id IS NOT NULL')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_key_daily_day ON key_daily_usage(day,key_id)')
    from . import dailyquota
    dailyquota.seed_existing(conn)


def _rebuild_usage_daily_pk(conn: sqlite3.Connection) -> bool:
    """把存量库的 usage_daily 主键从三列迁到四列（含 realm）。返回是否迁移了。

    为什么必须重建表：SQLite 不能改主键，`ALTER TABLE` 只加得上列。而写入侧
    用的是四列 UPSERT（`ON CONFLICT(day, key_id, model, realm)`），在旧库上会
    直接抛 `OperationalError: ON CONFLICT clause does not match any PRIMARY KEY
    or UNIQUE constraint`。**这个异常在网关里被兜住只记 warning**（旁路统计
    不该影响转发），于是表现为彻底静默：统计数字冻结在升级前、每笔请求刷一条
    日志，而页面看不出任何异常（issue #9 的现象）。

    上一版这里只做了 ADD COLUMN，注释里写「接受旧库在这一维度上的精度损失」
    —— 判断错了：精度损失指的是「两个版本的同名模型合并累计」，而实际后果是
    **一行都写不进去**，比精度损失严重得多。

    迁移要点：
      * 用 `INSERT OR REPLACE` 而非普通 INSERT：旧库合并累计的行在四列主键下
        不会冲突，但万一有重复（(day,key_id,model) 不同而 realm 相同的脏数据），
        替换比让整个迁移失败好——迁移失败会让服务起不来。
      * 先建新表、数据搬运、再 DROP 旧表、最后改名：**旧表在新表数据就位之前
        一直存在**，所以任何一步失败都不会丢数据。
      * 开头先 `DROP TABLE IF EXISTS usage_daily_new`：SQLite **不回滚 DDL**，
        迁移失败一次就会把那张半成品表留下，导致下次启动因重名再失败——形成
        永远修不好的死循环（实测确认，见 test_usage_daily_migration）。
      * realm 不需要 COALESCE 兜底：旧库该列是迁移时 `ADD COLUMN ... NOT NULL
        DEFAULT 'cn'` 建的，NULL 不存在于该列（实测写不进去）。
    """
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='usage_daily'"
        ).fetchone()
    except sqlite3.Error:
        return False
    if not row or not row[0]:
        return False  # 表不存在（全新库由 SCHEMA 建好，就是四列主键）
    ddl = row[0]
    # 已经是四列主键（新库）→ 无需处理。判据取 "realm" 是否出现在主键括号里，
    # 而不是简单看 DDL 里有没有 realm 字样——旧库也有 realm 列（ALTER 加的）。
    pk_part = ddl[ddl.upper().find('PRIMARY KEY'):] if 'PRIMARY KEY' in ddl.upper() else ''
    if 'realm' in pk_part.lower():
        return False

    try:
        # 先清掉可能残留的临时表。**这一步是必须的**（实测确认）：SQLite 的
        # 事务**不回滚 DDL** —— 在事务里 CREATE TABLE 之后即使抛异常回滚，
        # 那张表依然留在库里。于是只要迁移失败过一次，下次的 CREATE TABLE
        # 就会因重名失败，形成「每次启动都失败、统计永远修不好」的死循环。
        # 幂等的前提是能重来，所以先把上次的残骸清掉。
        conn.execute('DROP TABLE IF EXISTS usage_daily_new')
    except sqlite3.Error:
        pass

    try:
        with conn:  # 事务：任一步失败自动回滚
            conn.execute('''
                CREATE TABLE usage_daily_new (
                  day               TEXT    NOT NULL,
                  key_id            INTEGER NOT NULL,
                  model             TEXT    NOT NULL,
                  requests          INTEGER NOT NULL DEFAULT 0,
                  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                  completion_tokens INTEGER NOT NULL DEFAULT 0,
                  credit            REAL    NOT NULL DEFAULT 0,
                  realm             TEXT    NOT NULL DEFAULT 'cn',
                  cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
                  cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY (day, key_id, model, realm)
                )
            ''')
            conn.execute('''
                INSERT OR REPLACE INTO usage_daily_new
                  (day, key_id, model, requests, prompt_tokens, completion_tokens, credit, realm,
                   cache_hit_tokens, cache_miss_tokens)
                SELECT day, key_id, model, requests, prompt_tokens, completion_tokens,
                       credit, realm, COALESCE(cache_hit_tokens,0), COALESCE(cache_miss_tokens,0)
                FROM usage_daily
            ''')
            conn.execute('DROP TABLE usage_daily')
            conn.execute('ALTER TABLE usage_daily_new RENAME TO usage_daily')
            # 重建会带走旧表上的索引：这里补回来，否则「某个密钥最近 N 天」
            # 的查询要等到下次进程启动重新跑 schema 才重新有索引。
            conn.execute('CREATE INDEX IF NOT EXISTS idx_usage_daily_key_day '
                         'ON usage_daily(key_id, day)')
        logger.info('usage_daily 主键已迁移为四列（含 realm），历史数据已保留')
        return True
    except sqlite3.Error as exc:
        # 迁移失败不阻断启动（服务照常跑，统计在下次启动重试）——起不来比统计
        # 不准严重得多。但**必须留下 error 级日志**：这个缺陷当初之所以拖了
        # 好几个版本才被发现，正是因为它的表现是静默的（统计冻结、页面看不出
        # 异常）。迁移再失败一次不能还是没人知道。
        logger.error(
            'usage_daily 主键迁移失败，用量统计将无法累计（历史数据未受影响，'
            '重启会重试）：%s', exc,
        )
        try:
            conn.execute('DROP TABLE IF EXISTS usage_daily_new')
        except sqlite3.Error:
            pass
        return False


def query(sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
    with _lock:
        return list(connect().execute(sql, tuple(args)).fetchall())


def query_one(sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
    with _lock:
        return connect().execute(sql, tuple(args)).fetchone()


def execute(sql: str, args: Iterable[Any] = ()) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(sql, tuple(args))
        if not getattr(_atomic_state, "depth", 0):
            conn.commit()
        return int(cur.lastrowid or 0)


def execute_count(sql: str, args: Iterable[Any] = ()) -> int:
    """执行写语句并返回**受影响行数**。

    `INSERT OR IGNORE` 撞唯一索引时返回 0 —— 调用方据此判断"这一行本来就存在"，
    不必先做一次 `SELECT ... WHERE 唯一键=?` 再插入。
    """
    with _lock:
        conn = connect()
        cur = conn.execute(sql, tuple(args))
        changed = int(cur.rowcount)
        if not getattr(_atomic_state, "depth", 0):
            conn.commit()
        return changed


def executemany(sql: str, seq: Iterable[Iterable[Any]]) -> None:
    with _lock:
        conn = connect()
        conn.executemany(sql, [tuple(x) for x in seq])
        if not getattr(_atomic_state, "depth", 0):
            conn.commit()


# ── settings ─────────────────────────────────────────────
def get_setting(key: str, default: Any = None) -> Any:
    row = query_one('SELECT value FROM settings WHERE key = ?', (key,))
    if not row:
        return default
    try:
        return json.loads(row['value'])
    except Exception:
        return default


# ── 账号备注（issue #67）────────────────────────────────
#
# 备注按 **uid** 关联，不按文件名：临时停用会把文件改成 `.disabled`，按文件名存
# 会让备注在停用/启用之间丢掉。调用方负责先解析出 uid（见 accounts 路由）。
def set_account_note(uid: str, note: str) -> None:
    execute(
        'INSERT INTO account_notes(uid, note, updated_at) VALUES(?, ?, ?) '
        'ON CONFLICT(uid) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at',
        (str(uid), str(note), int(time.time())),
    )


def delete_account_note(uid: str) -> None:
    execute('DELETE FROM account_notes WHERE uid = ?', (str(uid),))


def account_notes() -> dict[str, str]:
    """全部备注 {uid: note}。账号列表一次取回，避免按账号逐条查。"""
    return {str(r['uid']): str(r['note']) for r in query('SELECT uid, note FROM account_notes')}


def set_setting(key: str, value: Any) -> None:
    execute(
        'INSERT INTO settings(key, value) VALUES(?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, json.dumps(value, ensure_ascii=False)),
    )
    # `config.global_http_proxy()` 按代际缓存出口代理；保存这两条时要让它立刻
    # 重读，否则运维改完代理最多要等 2 秒（跨进程）才生效。
    if key in ('http_proxy', 'global_proxy_enabled'):
        try:
            config.invalidate_global_proxy()
        except Exception:        # noqa: BLE001 —— 缓存失效失败不该让保存失败
            pass


# ── 用量累计 ─────────────────────────────────────────────
def bump_usage(
    key_id: int,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    credit: float | None = None,
    realm: str | None = None,
    cache: tuple[int, int] | None = None,
    *, ts: int | float | None = None,
) -> None:
    """累计当日用量。credit 为本次真实扣费，缺省不计入（不按 0 记）。

    realm（cn / global）由调用方按模型名前缀判定后传入；缺省归 cn
    （与 realm_of_model 的口径一致：无前缀即国内版）。
    """
    event_ts = time.time() if ts is None else ts
    day, hour = day_of(event_ts), hour_of(event_ts)
    r = realm if realm in ('cn', 'global') else realm_of_model(model)
    ch, cm = cache if cache else (0, 0)
    from .ledger import units, SCALE
    amount = units(credit or 0)
    # 一次 UPSERT 写完整行：`credit` 是由 `credit_units` 派生的展示值，两者在
    # 同一条语句里一起落，不再"先加浮点、再更新整数、再用整数反推浮点"三趟。
    #
    # SQLite 的 `DO UPDATE SET` 右侧表达式按**旧值**求值，所以下面两个赋值都
    # 读取"冲突发生前"的 `credit_units` —— 这正是"先加整数、再按新整数算浮点"
    # 想要的顺序。`excluded.credit_units` 是本次要加的量。
    execute(
        'INSERT INTO usage_daily(day, key_id, model, requests, prompt_tokens, '
        'completion_tokens, credit, credit_units, realm, cache_hit_tokens, cache_miss_tokens) '
        'VALUES(?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?) '
        'ON CONFLICT(day, key_id, model, realm) DO UPDATE SET '
        '  requests = requests + 1, '
        '  prompt_tokens = prompt_tokens + excluded.prompt_tokens, '
        '  completion_tokens = completion_tokens + excluded.completion_tokens, '
        '  credit_units = coalesce(credit_units, 0) + excluded.credit_units, '
        '  credit = (coalesce(credit_units, 0) + excluded.credit_units) * 1.0 / ?, '
        '  cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens, '
        '  cache_miss_tokens = cache_miss_tokens + excluded.cache_miss_tokens',
        (day, key_id, model, prompt_tokens, completion_tokens,
         amount * 1.0 / SCALE, amount, r, ch, cm, SCALE),
    )
    # 同一份数据的**小时**维度，给「今日」趋势图用。两处必须一起写：只写一处
    # 就会出现「卡片有数、小时图没有」或反过来的分歧（口径一致性见建表注释）。
    execute(
        'INSERT INTO usage_hourly(day, hour, key_id, model, requests, prompt_tokens, '
        'completion_tokens, credit, credit_units, realm) '
        'VALUES(?, ?, ?, ?, 1, ?, ?, ?, ?, ?) '
        'ON CONFLICT(day, hour, key_id, model, realm) DO UPDATE SET '
        '  requests = requests + 1, '
        '  prompt_tokens = prompt_tokens + excluded.prompt_tokens, '
        '  completion_tokens = completion_tokens + excluded.completion_tokens, '
        '  credit_units = coalesce(credit_units, 0) + excluded.credit_units, '
        '  credit = (coalesce(credit_units, 0) + excluded.credit_units) * 1.0 / ?',
        (day, hour, key_id, model, prompt_tokens, completion_tokens,
         amount * 1.0 / SCALE, amount, r, SCALE),
    )


def realm_of_model(model: str | None) -> str:
    """从模型名判定版本：上游的路由协议是 `cn:` / `global:` 前缀。

    为什么以模型名为准：网关把模型名原样转发给上游，由上游按前缀选择账号池
    ——所以「这次调用走的是哪个版本」完全由前缀决定，与调用方用哪个密钥无关。

    无前缀 → cn：存量客户端与历史数据都是这个形态（升级前只有一个版本），
    归到 cn 才能让它们落在原来的那一侧，不凭空改变历史归属。
    """
    m = str(model or '').strip().lower()
    if m.startswith('global:'):
        return 'global'
    return 'cn'


# ── 签到 / 保活记录 ──────────────────────────────────────
def add_checkin_log(
    uid: str,
    nickname: str,
    source: str,
    success: bool,
    code: int | None = None,
    message: str = '',
    kind: str = 'checkin',
) -> None:
    execute(
        'INSERT INTO checkin_logs(ts, uid, nickname, source, kind, success, code, message) '
        'VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
        (int(time.time()), uid or '', nickname or '', source, kind, 1 if success else 0, code, message),
    )


def checkin_done_since(ts_from: int) -> dict[str, int]:
    """每个账号在 `ts_from` 之后**最近一次成功**签到的时刻（uid → ts）。

    没有记录的账号不出现在结果里，调用方用 `.get(uid)` 判空即可。

    为什么成功判定直接用 `success = 1` 而不看 code：签到侧把两种都记成成功——
    `0`（本次签到成功）与 `10001`（今天已签过）——而这两者对「今天签没签」是
    同一个答案。`-2`（国际版无签到体系）与各种失败都是 `success = 0`，不会污染。
    换句话说：这里问的是「今天签到这件事有没有办成过」，不是「是谁办的」。

    仅取时间不取 code / source：界面要的是「签没签、什么时候签的」，多取列反而
    得为「同一 ts 多条」写去重。
    """
    rows = query(
        'SELECT uid, MAX(ts) AS ts FROM checkin_logs '
        "WHERE success = 1 AND ts >= ? AND uid != '' GROUP BY uid",
        (int(ts_from),),
    )
    return {str(r['uid']): int(r['ts']) for r in rows if r['ts'] is not None}


# days 参数的统一上限。**必须有上限**：超大整数在 SQLite 绑定时会溢出抛错
# （实测 /api/logs?days=999999999999999 返回 500）。db 层是唯一的收敛点，
# 在这里钳一次就覆盖了所有调用方（logs/stats/accounts 各处）。
_DAYS_MAX = 3650


def clamp_days(days: int | None) -> int | None:
    """把 days 钳到 [1, _DAYS_MAX]；None/非法值返回 None（= 不按时间过滤）。"""
    if days is None:
        return None
    try:
        d = int(days)
    except (TypeError, ValueError):
        return None
    return min(_DAYS_MAX, max(1, d))


def _checkin_where(uid: str | None = None, days: int | None = None) -> tuple[str, list[Any]]:
    where: list[str] = []
    args: list[Any] = []
    if uid:
        where.append('uid = ?')
        args.append(uid)
    d = clamp_days(days)
    if d:
        where.append('ts >= ?')
        args.append(int(time.time()) - d * 86400)
    return ((' WHERE ' + ' AND '.join(where)) if where else '', args)


def list_checkin_logs(
    limit: int = 200,
    uid: str | None = None,
    *,
    offset: int = 0,
    days: int | None = None,
) -> list[dict]:
    clause, args = _checkin_where(uid, days)
    rows = query(
        f'SELECT * FROM checkin_logs{clause} ORDER BY id DESC LIMIT ? OFFSET ?',
        (*args, min(2000, max(1, limit)), max(0, int(offset))),
    )
    return [
        {
            'id': r['id'],
            'ts': r['ts'],
            'uid': r['uid'],
            'nickname': r['nickname'],
            'source': r['source'],
            'kind': r['kind'],
            'success': bool(r['success']),
            'code': r['code'],
            'message': r['message'],
        }
        for r in rows
    ]


def count_checkin_logs(uid: str | None = None, days: int | None = None) -> int:
    """当前筛选下的总条数（分页用；不传筛选即全量）。"""
    clause, args = _checkin_where(uid, days)
    row = query_one(f'SELECT COUNT(*) AS n FROM checkin_logs{clause}', args)
    return int(row['n']) if row else 0


def clear_checkin_logs() -> None:
    execute('DELETE FROM checkin_logs')


# ── 上游自动任务日志 ─────────────────────────────────────
def add_task_logs(entries: list[dict]) -> int:
    """批量写入自动任务日志，返回**实际新增**条数（重复的按 dedup_key 忽略）。

    用 `INSERT OR IGNORE` + `total_changes` 差值统计，避免反复采集同一批
    日志时把「已存在」也算成新增。
    """
    if not entries:
        return 0
    rows = [
        (
            int(e.get('ts') or 0),
            str(e.get('uid') or ''),
            str(e.get('kind') or ''),
            str(e.get('level') or 'ok'),
            int(e.get('credits') or 0),
            str(e.get('message') or '')[:500],
            str(e.get('dedup_key') or ''),
        )
        for e in entries
    ]
    with _lock:
        conn = connect()
        before = conn.total_changes
        conn.executemany(
            'INSERT OR IGNORE INTO task_logs(ts, uid, kind, level, credits, message, dedup_key) '
            'VALUES(?, ?, ?, ?, ?, ?, ?)',
            rows,
        )
        conn.commit()
        return conn.total_changes - before


def _clean(text: object, limit: int = 500) -> str:
    """把外部文本清成单行：去控制字符并截断。

    为什么必须做：登录取的用户名、网关记的 UA/路径都来自外部输入，若含换行
    就能在日志/审计里**伪造出额外的行**，污染排查与事后追溯。日志是给人看的，
    单行是硬要求。
    """
    t = str(text if text is not None else '')
    # 先按字符过滤控制字符（含 \r \n），再兜底替换残留的转义序列
    t = ''.join(ch for ch in t if ch >= ' ')
    t = t.replace(chr(13), ' ').replace(chr(10), ' ')
    return t[:limit]


def add_audit_log(actor: str, action: str, target: str = '',
                  detail: str = '', ip: str = '') -> None:
    """写一条管理端审计日志。由 security.audit 调用（那里已兜底异常）。"""
    execute(
        'INSERT INTO audit_logs(ts, actor, action, target, detail, ip) VALUES(?, ?, ?, ?, ?, ?)',
        (int(time.time()), _clean(actor, 64), _clean(action, 32),
         _clean(target, 128), _clean(detail, 500), _clean(ip, 64)),
    )
    from . import ledger, observability
    state = observability.current.get()
    ledger.admin(actor, action, _clean(target, 128), request_id=state.request_id if state else None)


def unpriced_recent(window_seconds: int = 900, *, platform: str | None = None,
                    limit: int = 10) -> dict:
    """最近 *window_seconds* 内「该收钱却成交 0」的成交汇总（SWO-86）。

    返回值是**健康端点与告警共用的唯一读数**：告警文本里的模型名、端点里的
    `models` 必须来自同一份查询，否则两边会各说各话（一个说 X、一个说 Y）。
    模型名**必须**带上：没有模型名的告警等于没告警，运维不知道去补哪一行价。
    """
    window = max(1, int(window_seconds))
    cutoff = int(time.time()) - window
    clause = ' AND coalesce(actual_platform, platform)=?' if platform else ''
    args = (cutoff, platform) if platform else (cutoff,)
    rows = query(
        "SELECT coalesce(nullif(mapped_model,''), model) AS name,"
        " count(*) AS n, max(ts) AS last_ts,"
        " sum(CASE WHEN credit IS NULL THEN 1 ELSE 0 END) AS missing_credit"
        " FROM request_logs WHERE billing_unpriced=1 AND ts>=?" + clause +
        " GROUP BY name ORDER BY n DESC, last_ts DESC LIMIT ?",
        (*args, max(1, int(limit))))
    total = query_one("SELECT count(*) AS n FROM request_logs WHERE billing_unpriced=1"
                      " AND ts>=?" + clause, args)
    return {
        'window_seconds': window,
        'count': int(total['n'] if total else 0),
        'models': [{'model': row['name'], 'count': int(row['n'] or 0),
                    'last_ts': int(row['last_ts'] or 0),
                    'missing_credit': int(row['missing_credit'] or 0)} for row in rows],
    }


def oldest_unknown(archive_prefix: str = '') -> dict:
    """最老的一条「仍在人工队列里」的 unknown（SWO-86 / A1 第 4 件）。

    A1 的第 4 件要求：把 `budget.unresolved_summary` 的**最老 unknown 年龄**接到
    同一个健康端点。理由是人工队列「只进不出」，而这多半是因为**没人看得见它有多
    老**——只报条数、不报年龄，积压 6 小时和积压 6 天长得一样。

    只做**一次聚合查询**（`count` + `min(created_at)`）：`/api/health/alerts` 会被
    巡检反复拉，不能为了一个年龄去逐行 JOIN 请求日志（`unresolved_summary` 干的是
    那件事，它适合交互式面板，不适合被轮询的端点）。

    口径：`state='unknown'` 且**没有归档留痕**（`resolution` 不以
    `ARCHIVE_RESOLUTION_PREFIX` 开头）——即 `needs_human` 描述的那条队列。

    已知差异（写清楚，别让人误读成全等）：有零用量证据、可自动结清的
    `auto_reconcilable` 行在这里**仍被计入** `count`。判定它要 JOIN
    `request_logs`，正是这里刻意不做的事。
    """
    # `budget_reservations` 是 `budget.initialize()` 懒建的（第一次用到预算时）。
    # 健康端点可能在任何请求之前被巡检拉起来，那时表还不存在 —— 那不是错误，
    # 是「还没有任何预算活动」，所以先看表在不在，别让监控探针吃 500。
    if not query_one("SELECT 1 AS ok FROM sqlite_master"
                     " WHERE type='table' AND name='budget_reservations'"):
        return {'count': 0, 'oldest_created_at': 0, 'oldest_age_seconds': 0,
                'initialized': False}
    clause = " AND coalesce(resolution,'') NOT LIKE ?" if archive_prefix else ''
    args = ((archive_prefix + '%',) if archive_prefix else ())
    row = query_one(
        "SELECT count(*) AS n, min(created_at) AS oldest FROM budget_reservations"
        " WHERE state='unknown'" + clause, args)
    count = int((row['n'] if row else 0) or 0)
    oldest = int((row['oldest'] if row else 0) or 0)
    return {
        'count': count,
        'oldest_created_at': oldest,
        'oldest_age_seconds': (max(0, int(time.time()) - oldest) if oldest else 0),
        'initialized': True,
    }


def model_was_unpriced(model: str, *, platform: str | None = None,
                       window_seconds: int = 900) -> bool:
    """该模型在窗口内是否出现过无价成交（`reject` 模式的判据，SWO-86）。

    只回答「有没有」，用 `LIMIT 1`；不要为了布尔问题去聚合。
    """
    if not model:
        return False
    cutoff = int(time.time()) - max(1, int(window_seconds))
    clause = ' AND coalesce(actual_platform, platform)=?' if platform else ''
    args = [cutoff, model, model]
    if platform:
        args.append(platform)
    row = query_one(
        "SELECT 1 FROM request_logs WHERE billing_unpriced=1 AND ts>=?"
        " AND (model=? OR mapped_model=?)" + clause + " LIMIT 1", tuple(args))
    return row is not None


def list_audit_logs(limit: int = 200, offset: int = 0) -> list[dict]:
    rows = query(
        'SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?',
        (min(1000, max(1, limit)), max(0, int(offset))),
    )
    return [dict(r) for r in rows]


# 入站访问日志（ip_access_logs）保留的最大行数。
#
# 为什么必须有上限：这张表的写入点在网关鉴权**之前**（缺 token / token 无效
# 都会记一行），也就是**未鉴权可达**。此前它既无清洗也无上限、更没有清理机制，
# 于是任何匿名者都能用「无效 key + 超长 UA」反复写库把磁盘灌满，进而拖垮
# 管理端与上游（实测：2KB UA 每条约 1.3KB，百万请求约 2GB）。
#
# 取 2 万行：按每次拒绝一行估算足够回溯近期攻击，占用约几 MB；超出后按最旧丢弃
# （滚动窗口），写入成本是常数级的。
_IP_ACCESS_LOG_MAX = 20000

# 清理的触发间隔：不必每次写入都查一次 COUNT（那是一趟全表扫描）。
# 每 500 次写入检查一次，超限时一次删到上限以下，均摊成本可忽略。
_IP_ACCESS_LOG_CHECK_EVERY = 500
_ip_log_writes = 0


# 请求日志（request_logs）的保留期（天）。
#
# 为什么需要：这张表**每笔请求都写一行**（无条件，区别于用量汇总），线上实测
# 每天 1400+ 行。此前没有任何清理机制——`ip_access_logs` 有行数上限，它没有。
# 按当前速率一年约 50 万行、上百 MB，`/api/logs` 的查询与页面都会越来越慢。
#
# 取 90 天：统计页最长的展示窗口是 30 天（`_DAYS_MAX` 之外的实际用法），
# 「修复统计 / 重建统计」也只需覆盖到用量表还有意义的时段；再久的明细对用户
# 没有用途，而按月归档属于另一件事（真要长期留存应导出，不是留在大表里）。
#
# 注意与 `rebuild_usage_from_logs` 的关系：重建以 request_logs 为唯一依据，
# 删掉 90 天前的日志后，那段时期的用量统计**不能再重建**（现有数据不受影响，
# 只是无法重算）。这是刻意的：90 天前的用量早已定稿，不值得为它永久保留明细。
_REQUEST_LOG_RETAIN_DAYS = 90

# 清理间隔：按行数触发（每 2000 次写入检查一次），与 ip 日志同款思路——
# 不必每次写入都查一次。检查本身用索引列 ts，成本可忽略。
_REQUEST_LOG_CHECK_EVERY = 2000
_request_log_writes = 0
#: 侧表清理到期标记。置位由写入方做，真正的 DELETE 交给事务**之外**执行。
#:
#: 原先这段清理直接挂在 `add_request_log` 里，而它是在结算事务内被调用的 ——
#: 于是每两千次结算就有一次账本事务要多跑四条 DELETE（含一条 `OFFSET 20000`
#: 的子查询）。那是旁路工作，没有理由占用账本的写窗口。
_prune_pending = False


# 侧表保留策略（审计 2026-10-18）：这几张表以前只增不减。
#   · usage_hourly：每天 × 每密钥 × 每模型 × 24 行，长期跑会拖慢查询与备份；
#   · task_logs：采集器持续写入；
#   · audit_logs：**未认证路径也能写**（失败令牌会留痕），没有上限等于给了一个
#     填磁盘的入口（请求日志有 90 天保留，审计反而没有）。
_HOURLY_RETAIN_DAYS = 90
_TASK_LOG_RETAIN_DAYS = 90
_AUDIT_LOG_MAX_ROWS = 20000


def _prune_side_tables() -> None:
    """给只增不减的侧表加保留期 / 条数上限。旁路操作，失败绝不影响主流程。"""
    now = int(time.time())
    hourly_cutoff = time.strftime('%Y-%m-%d',
                                  time.localtime(now - _HOURLY_RETAIN_DAYS * 86400))
    task_cutoff = now - _TASK_LOG_RETAIN_DAYS * 86400
    for sql, args in (
        # request_outcomes 只增不减且无触发器保护，按同一保留期滚动清理
        ('DELETE FROM request_performance WHERE ts < ?', (int(time.time()) - 7 * 86400,)),
        ('DELETE FROM usage_hourly WHERE day < ?', (hourly_cutoff,)),
        ('DELETE FROM task_logs WHERE ts < ?', (task_cutoff,)),
        # 保留最新 N 行：删除 id <= 第 N+1 新那行的 id；不足 N 行时子查询为 NULL，
        # `id <= NULL` 不成立，什么都不会删。
        ('DELETE FROM audit_logs WHERE id <= (SELECT id FROM audit_logs '
         'ORDER BY id DESC LIMIT 1 OFFSET ?)', (_AUDIT_LOG_MAX_ROWS,)),
    ):
        try:
            execute(sql, args)
        except Exception:  # noqa: BLE001
            pass


def _prune_request_logs() -> None:
    """按保留期清理请求日志（滚动删除最旧的），顺手清理侧表。

    旁路操作：任何失败都不能影响写入本身（更不能影响转发）。
    """
    try:
        from . import archiveworker
        archiveworker.notify()
    except Exception:  # noqa: BLE001
        pass
    _prune_side_tables()


def prune_if_pending() -> None:
    """事务**之外**的侧表清理入口。

    写入方只置标记，清理由调用方在账本事务提交后执行。清理本身已经是旁路操作
    （内部逐条 try/except），所以这里再包一层：它失败绝不能让结算看起来失败。
    """
    global _prune_pending
    if not _prune_pending:
        return
    _prune_pending = False
    try:
        _prune_request_logs()
    except Exception:        # noqa: BLE001
        pass


def add_request_log(**fields: object) -> int:
    """落一行请求日志。返回受影响行数（0 = 这一行本来就存在，幂等命中）。

    列由固定元组决定，缺省字段写 NULL。

    `client_request_id`（RV01）：调用方自带的 `X-Request-ID`，已由
    `observability.client_request_id_from_headers` 校验过。它可以缺省（None）——
    NULL 表示「调用方没给或不合法」，**绝不**用 `request_id`（服务端执行 ID）
    回填，两者语义不同：前者是可伪造的相关性提示，后者是账本主键。
    """
    global _request_log_writes
    columns=('ts','key_id','ip','model','mapped_model','status','prompt_tokens','completion_tokens',
             'latency_ms','first_token_ms','ua','error','stream','credit','realm','account',
             'cache_hit_tokens','cache_miss_tokens','cache_write_tokens',
             'request_id','endpoint','method','protocol','http_status','terminal_state','error_stage',
             'release_id','usage_source','usage_complete','first_byte_ms','platform',
             # K27：实际路由到的平台/上游（v4 迁移新增；NULL = 未记录，不是 workbuddy）
             'actual_platform','upstream_ref',
             # RV01：调用方关联 ID（X-Request-ID，校验过）。可空：NULL = 未提供/不合法，
             # 且**绝不**用服务端 request_id 回填。它不是主键，只用于跨系统相关性。
             'client_request_id',
             'effort','channel','session_key','compatibility_version','compatibility_rules',
             # SWO-86：这一笔「平台声明按上游 credit 计费，却没有拿到正数 credit」。
             # 0/1，NULL 不会出现（老行由迁移回填 0）。**故意不复用 usage_source**：
             # 那一列描述「上游给没给 usage」，这一列描述「该收钱却没给金额」。
             'billing_unpriced')
    # `billing_unpriced` 是 `NOT NULL DEFAULT 0` 的列，而这里的 INSERT 用的是
    # `OR IGNORE`：调用方没传（或传 None）时若原样塞 NULL，整行会被**静默丢掉**
    # —— 落库看起来成功、查询却一行没有。这个坑在本地小批量回归里没露头，是
    # Linux CI 上 61 条 + 19 条报错暴露的（`test_access_log_reason` 等模块直接
    # 调 `add_request_log`，不经过 gateway 的 `facts`）。缺失即 0，不传就是「不是
    # 无价成交」。
    fields['billing_unpriced'] = 1 if fields.get('billing_unpriced') else 0
    if not fields.get('platform'):
        try:
            from .routers import gateway as _gw
            fields['platform'] = _gw.forced_platform.get() or 'workbuddy'
        except Exception:  # noqa: BLE001
            pass
    # `OR IGNORE` 撞 `idx_request_logs_request_id` 时返回 0 行 —— 幂等由唯一索引
    # 直接提供，调用方不必先 `SELECT ... WHERE request_id=?` 再插入。
    inserted = execute_count(
        'INSERT OR IGNORE INTO request_logs('+','.join(columns)+') VALUES('+','.join('?' for _ in columns)+')',
        tuple(fields.get(c) for c in columns))
    _request_log_writes += 1
    if _request_log_writes >= _REQUEST_LOG_CHECK_EVERY:
        _request_log_writes=0
        # 只置标记：真正的清理由 `prune_if_pending()` 在事务提交后执行。
        global _prune_pending
        _prune_pending = True
    return inserted


# 账号回填的匹配窗口（秒）。
#
# 上游日志的时间戳是「请求结束」时刻，与本端 `request_logs.ts` 同义（也在
# 请求结束时取的 `int(time.time())`），所以能直接比。实测两者相差 < 1 秒
# （RTT + 双方时钟），窗口给 3 秒覆盖慢链路与时钟漂移。
_ACCOUNT_MATCH_WINDOW = 3


def attach_request_accounts(entries: Iterable[dict]) -> int:
    """把从上游日志采集到的账号回填到对应的请求日志行（issue #69）。返回回填条数。

    entries 形如 `[{'ts': 结束时刻(epoch 秒), 'model': 上游侧模型名,
    'account': '昵称(uid8)'}]`。

    匹配规则：**同模型 + 时间最接近 + 尚未回填**。

    为什么用「最接近」而不是相等：本端记的是 `int(time.time())`（秒级截断），
    上游给的是纳秒 —— 两者不可能相等，只能就近匹配。实测「最近的一行」总是
    正确的那条；但**同一秒内有多个同模型请求**时无法区分，所以只挑
    `account IS NULL` 的行，避免把已经填对的行改错（宁可漏填，不可填错）。

    模型名两边都取**映射后**的名字（`mapped_model`），另兼看 `model` ——
    映射表变更时两边可能只对得上一个。
    """
    filled = 0
    for e in entries:
        ts = e.get('ts')
        acct = _clean(e.get('account'), 64)
        # bool 是 int 的子类：`ts=True` 会当成「1970-01-01 00:00:01」，虽然只会
        # 匹配到空窗（几乎没有这种行），但没有时间戳就不该参与匹配。
        if not isinstance(ts, int) or isinstance(ts, bool) or not acct:
            continue
        model = _clean(e.get('model'), 128)
        # 模型名为空时**不能**匹配：`model = ''` 会命中「模型列也是空」的那些行
        # （历史记录里存在），等于把账号填到一条毫不相干的日志上。宁可漏填。
        if not model:
            continue
        try:
            row = query_one(
                'SELECT id FROM request_logs '
                'WHERE account IS NULL AND ts BETWEEN ? AND ? '
                '  AND (mapped_model = ? OR model = ?) '
                'ORDER BY ABS(ts - ?) LIMIT 1',
                (ts - _ACCOUNT_MATCH_WINDOW, ts + _ACCOUNT_MATCH_WINDOW,
                 model, model, ts),
            )
            if row is None:
                continue
            execute("UPDATE request_logs SET account = ?, account_source='timestamp-heuristic' WHERE id = ?",
                    (acct, row['id']))
            filled += 1
        except Exception:  # noqa: BLE001
            # 回填是旁路：任何异常都不能影响采集循环的其余部分
            continue
    return filled


def add_ip_access_log(ip: object, path: object, blocked: bool, ua: object,
                      reason: object = None) -> None:
    """写入一条入站访问日志：清洗 + 截断 + 行数上限。

    清洗与截断是**硬要求**（不只是节省空间）：`ua` / `path` / `reason` 来自
    外部输入，含换行就能在日志界面上伪造出额外行，污染事后排查。审计表一直
    这么做（见 `add_audit_log`），但网关这张表此前漏了 —— 文档里「日志写入前
    统一 `_clean()`」的说法与实际不符，这里补齐。

    reason 是**被拦的原因**（issue #33）：只有 blocked 布尔时，界面上的
    「已拦截」无法区分「没带密钥」「密钥不认识」「IP 规则拦的」——三者的处置
    方式完全不同，用户只能靠猜或来提 issue。
    """
    global _ip_log_writes
    # 空原因存 NULL 而不是空串：读的那一侧要区分「没记原因」（升级前的历史
    # 记录 / 放行）与「记了一个空字符串」，两者在库里的语义不同。
    cleaned_reason = _clean(reason, 200) or None
    execute(
        'INSERT INTO ip_access_logs(ts, ip, path, blocked, ua, reason) '
        'VALUES(?, ?, ?, ?, ?, ?)',
        (int(time.time()), _clean(ip, 64), _clean(path, 256),
         1 if blocked else 0, _clean(ua, 512), cleaned_reason),
    )
    _ip_log_writes += 1
    if _ip_log_writes < _IP_ACCESS_LOG_CHECK_EVERY:
        return
    _ip_log_writes = 0
    try:
        row = query_one('SELECT COUNT(*) AS n FROM ip_access_logs')
        n = int(row['n']) if row else 0
        if n > _IP_ACCESS_LOG_MAX:
            # 删掉最旧的一批，留出余量（避免下一次写入又立刻触发清理）
            execute(
                'DELETE FROM ip_access_logs WHERE id IN ('
                '  SELECT id FROM ip_access_logs ORDER BY id LIMIT ?'
                ')',
                (n - _IP_ACCESS_LOG_MAX + _IP_ACCESS_LOG_MAX // 10,),
            )
    except Exception:  # noqa: BLE001
        # 清理是旁路，失败不能影响写入本身（更不能影响转发）
        pass


def count_audit_logs() -> int:
    row = query_one('SELECT COUNT(*) AS n FROM audit_logs')
    return int(row['n']) if row else 0


def clear_audit_logs() -> None:
    execute('DELETE FROM audit_logs')


def _task_log_where(
    uid: str | None = None,
    kind: str | None = None,
    days: int | None = None,
) -> tuple[str, list[Any]]:
    where: list[str] = []
    args: list[Any] = []
    if uid:
        where.append('uid = ?')
        args.append(uid)
    if kind:
        where.append('kind = ?')
        args.append(kind)
    d = clamp_days(days)
    if d:
        where.append('ts >= ?')
        args.append(int(time.time()) - d * 86400)
    return ((' WHERE ' + ' AND '.join(where)) if where else '', args)


def list_task_logs(
    limit: int = 200,
    uid: str | None = None,
    kind: str | None = None,
    *,
    offset: int = 0,
    days: int | None = None,
) -> list[dict]:
    clause, args = _task_log_where(uid, kind, days)
    rows = query(
        f'SELECT * FROM task_logs{clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?',
        (*args, min(2000, max(1, limit)), max(0, int(offset))),
    )
    return [
        {
            'id': r['id'],
            'ts': r['ts'],
            'uid': r['uid'],
            'kind': r['kind'],
            'level': r['level'],
            'credits': r['credits'],
            'message': r['message'],
        }
        for r in rows
    ]


def count_task_logs(
    uid: str | None = None,
    kind: str | None = None,
    days: int | None = None,
) -> int:
    """当前筛选下的总条数（分页用）。

    分页必须用筛选后的总数：此前界面徽章取的是全局统计，而列表只取前 500 条，
    会出现「徽章说 2200 条、实际只能看到 500 条」且更早记录翻不到的情况。
    """
    clause, args = _task_log_where(uid, kind, days)
    row = query_one(f'SELECT COUNT(*) AS n FROM task_logs{clause}', args)
    return int(row['n']) if row else 0


def task_log_stats(days: int | None = None) -> dict:
    """按类型汇总条数与累计积分，用于页面上方的概览。

    days 让概览与列表的时间范围保持一致，否则筛选后数字会对不上。
    """
    clause, args = _task_log_where(days=days)
    rows = query(
        'SELECT kind, COUNT(*) AS n, COALESCE(SUM(credits), 0) AS credits '
        f'FROM task_logs{clause} GROUP BY kind',
        args,
    )
    by_kind = {r['kind']: {'count': int(r['n']), 'credits': int(r['credits'])} for r in rows}
    total = query_one(
        f'SELECT COUNT(*) AS n, COALESCE(SUM(credits),0) AS credits FROM task_logs{clause}',
        args,
    )
    return {
        'by_kind': by_kind,
        'total': int(total['n']) if total else 0,
        'total_credits': int(total['credits']) if total else 0,
    }


def clear_task_logs() -> None:
    execute('DELETE FROM task_logs')


# ── 用量回填 ─────────────────────────────────────────────
# 归一化表达式：**必须同时**用在 SELECT 与 GROUP BY，且空串要与 Python 的
# `or 'cn'` 同一规则。为什么这么讲究，见 rebuild_usage_from_logs 的长注释
# （GROUP BY 复用别名会绑定到源列 → 撞 usage_daily 主键 → 接口 500）。
# 收成常量是为了让「按天」与「按小时」两条回填路径共用同一份规则 —— 分别写就会漂移。
_USAGE_MODEL_EXPR = "COALESCE(NULLIF(model,''),'')"
_USAGE_REALM_EXPR = "COALESCE(NULLIF(realm,''),'cn')"


def _usage_expected_rows(bucket_expr: str) -> list[dict]:
    """按 `bucket_expr`（`day_sql('ts')` 或 `hour_sql('ts')`）聚合请求日志。

    返回的每一行是「这个桶 × 密钥 × 模型 × 版本」应有的用量 —— 回填与重建都以
    它为准（请求日志是唯一的原始事实）。
    """
    return query(
        f"SELECT {bucket_expr} AS bucket, key_id, "
        f"{_USAGE_MODEL_EXPR} AS model, {_USAGE_REALM_EXPR} AS realm, "
        "COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS pt, "
        "COALESCE(SUM(completion_tokens),0) AS ct, COALESCE(SUM(credit),0) AS cr, "
        "COALESCE(SUM(cache_hit_tokens),0) AS ch, COALESCE(SUM(cache_miss_tokens),0) AS cm "
        "FROM request_logs WHERE key_id IS NOT NULL "
        f"GROUP BY {bucket_expr}, key_id, {_USAGE_MODEL_EXPR}, {_USAGE_REALM_EXPR}"
    )

def _require_legacy_repair():
    if query_one('SELECT 1 FROM usage_events LIMIT 1'):
        raise ValueError('新账本已经启用，不能仅用可清理的请求日志覆盖财务汇总；请使用账本对账流程。')


def _sync_legacy_credit_units(conn):
    """Legacy-only repair must update the integer and display projections together."""
    from . import ledger
    for table in ('usage_daily', 'usage_hourly'):
        for row in conn.execute('SELECT rowid,credit FROM '+table).fetchall():
            amount = ledger.units(row['credit']) or 0
            conn.execute('UPDATE '+table+' SET credit_units=?,credit=? WHERE rowid=?',
                         (amount, amount / ledger.SCALE, row['rowid']))
    if not getattr(_atomic_state, 'depth', 0):
        conn.commit()


def backfill_usage_from_logs() -> dict:
    """把 request_logs 里尚未计入 usage_daily 的用量补进统计。

    用途：修复历史缺陷（曾因统计函数缺失，导致部分调用的用量没有累计）。
    以「已记录的调用」推算应有用量，再把差额写入 usage_daily，
    因此可重复执行而不会重复计数。
    """
    _require_legacy_repair()
    _credit_before = credit_units_snapshot()
    # 应有用量（按天 × 密钥 × 模型）
    # 必须与 bump_usage 用同一时区口径（本地），否则凌晨的调用会被算成两天
    #
    # 归一化表达式同样要**同时**用在 SELECT 与 GROUP BY，且空串也要折成默认值
    # （原因见 rebuild_usage_from_logs 里的说明：GROUP BY 复用别名会绑定到源列；
    #   SQL 的 COALESCE 不处理空串、Python 的 `or` 会 —— 两边规则必须一致）。
    model_expr = _USAGE_MODEL_EXPR
    realm_expr = _USAGE_REALM_EXPR
    day_expr = day_sql('ts')
    expected = query(
        f"SELECT {day_expr} AS day, key_id, {model_expr} AS model, {realm_expr} AS realm, "
        "COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS pt, "
        "COALESCE(SUM(completion_tokens),0) AS ct, COALESCE(SUM(credit),0) AS cr, "
        "COALESCE(SUM(cache_hit_tokens),0) AS ch, COALESCE(SUM(cache_miss_tokens),0) AS cm "
        f"FROM request_logs WHERE key_id IS NOT NULL "
        f"GROUP BY {day_expr}, key_id, {model_expr}, {realm_expr}"
    )
    # 键含 realm：两个版本的同名模型是不同行，否则回填会把它们并成一条
    current = {
        (r['day'], r['key_id'], r['model'], r['realm'] or 'cn'): r
        for r in query(
            'SELECT day, key_id, model, realm, requests, prompt_tokens, completion_tokens, credit, cache_hit_tokens, cache_miss_tokens FROM usage_daily'
        )
    }

    fixed = 0
    added_requests = added_tokens = 0
    for row in expected:
        key = (row['day'], row['key_id'], row['model'], row['realm'] or 'cn')
        cur = current.get(key)
        cur_req = int(cur['requests']) if cur else 0
        cur_pt = int(cur['prompt_tokens']) if cur else 0
        cur_ct = int(cur['completion_tokens']) if cur else 0
        cur_ch = int(cur['cache_hit_tokens'] or 0) if cur else 0
        cur_cm = int(cur['cache_miss_tokens'] or 0) if cur else 0

        d_req = int(row['requests']) - cur_req
        d_pt = int(row['pt']) - cur_pt
        d_ct = int(row['ct']) - cur_ct
        d_ch = int(row['ch']) - cur_ch
        d_cm = int(row['cm']) - cur_cm
        if d_req <= 0 and d_pt <= 0 and d_ct <= 0 and d_ch <= 0 and d_cm <= 0:
            continue
        execute(
            'INSERT INTO usage_daily(day, key_id, model, requests, prompt_tokens, completion_tokens, credit, realm, cache_hit_tokens, cache_miss_tokens) '
            'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(day, key_id, model, realm) DO UPDATE SET '
            '  requests = MAX(requests, excluded.requests), '
            '  prompt_tokens = MAX(prompt_tokens, excluded.prompt_tokens), '
            '  completion_tokens = MAX(completion_tokens, excluded.completion_tokens), '
            '  credit = MAX(credit, excluded.credit), '
            '  cache_hit_tokens = MAX(cache_hit_tokens, excluded.cache_hit_tokens), '
            '  cache_miss_tokens = MAX(cache_miss_tokens, excluded.cache_miss_tokens)',
            (row['day'], row['key_id'], row['model'], int(row['requests']),
             int(row['pt']), int(row['ct']), float(row['cr'] or 0),
             str(row['realm'] or 'cn'), int(row['ch'] or 0), int(row['cm'] or 0)),
        )
        fixed += 1
        added_requests += max(0, d_req)
        added_tokens += max(0, d_pt) + max(0, d_ct)

    # 小时维度用同一套规则再补一遍（「今日」趋势图读这张表）。与上面**同源同规则**：
    # 请求日志 → 应有值 → 与现值比差额 → MAX 写入，所以重复执行不会重复计数。
    fixed_h = _backfill_hourly_from_logs()
    _sync_legacy_credit_units(connect())
    assert_credit_units_unchanged(_credit_before, "backfill_usage_from_logs")
    return {
        'repaired': fixed,
        'repaired_hourly': fixed_h,
        'requests': added_requests,
        'tokens': added_tokens,
    }


def _backfill_hourly_from_logs() -> int:
    """按小时回填 usage_hourly（幂等，MAX 语义，与按天那条同一规则）。返回修复桶数。"""
    expected = _usage_expected_rows(hour_sql('ts'))
    current = {
        (r['day'], r['hour'], r['key_id'], r['model'], r['realm'] or 'cn'): r
        for r in query('SELECT day, hour, key_id, model, realm, requests, prompt_tokens, '
                       'completion_tokens FROM usage_hourly')
    }
    fixed = 0
    for row in expected:
        bucket = str(row['bucket'] or '')
        if len(bucket) < 13:            # 'YYYY-MM-DD HH' —— 形态不对就跳过（不猜）
            continue
        day, hour = bucket[:10], int(bucket[11:13])
        key = (day, hour, row['key_id'], row['model'], row['realm'] or 'cn')
        cur = current.get(key)
        cur_req = int(cur['requests']) if cur else 0
        cur_pt = int(cur['prompt_tokens']) if cur else 0
        cur_ct = int(cur['completion_tokens']) if cur else 0
        if (int(row['requests']) <= cur_req and int(row['pt']) <= cur_pt
                and int(row['ct']) <= cur_ct):
            continue
        execute(
            'INSERT INTO usage_hourly(day, hour, key_id, model, requests, prompt_tokens, '
            'completion_tokens, credit, realm) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(day, hour, key_id, model, realm) DO UPDATE SET '
            '  requests = MAX(requests, excluded.requests), '
            '  prompt_tokens = MAX(prompt_tokens, excluded.prompt_tokens), '
            '  completion_tokens = MAX(completion_tokens, excluded.completion_tokens), '
            '  credit = MAX(credit, excluded.credit)',
            (day, hour, row['key_id'], row['model'], int(row['requests']),
             int(row['pt']), int(row['ct']), float(row['cr'] or 0),
             str(row['realm'] or 'cn')),
        )
        fixed += 1
    _sync_legacy_credit_units(connect())
    return fixed


def ensure_hourly_today() -> bool:
    """升级兜底：今天的小时表若还是空的，就用请求日志补一次（幂等）。

    为什么需要它：这张表是后加的，存量库升级后它一行都没有 —— 用户点开「今日」
    趋势图会看到一片空白，而卡片数字明明有值（那正是最不想看到的观感）。
    只补**今天**：它只被「今日」用到，补历史没有意义；代价是一次聚合查询。
    返回是否真的补了。
    """
    try:
        today = day_of()
        if query_one('SELECT 1 FROM usage_hourly WHERE day = ? LIMIT 1', (today,)):
            return False
        if not query_one('SELECT 1 FROM request_logs WHERE ts >= ? LIMIT 1',
                         (day_start_ts(today),)):
            return False                # 今天还没有任何请求（或日志被清过）：无从补起
        _backfill_hourly_from_logs()
        return True
    except Exception:                   # noqa: BLE001
        return False                    # 旁路操作：失败不影响启动


def hourly_rows(day: str, realm: str | None = None) -> list[dict]:
    """某天**按小时**的用量（`/api/stats/hourly` 用）。realm 为空不过滤。"""
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    args: tuple = (day,) + ((realm,) if rf else ())
    return query(
        'SELECT hour, SUM(requests) AS requests, '
        'SUM(prompt_tokens) AS prompt_tokens, '
        'SUM(completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(credit),0) AS credit '
        f'FROM usage_hourly WHERE day = ?{rf} GROUP BY hour ORDER BY hour ASC',
        args,
    )


def rebuild_usage_from_logs() -> dict:
    """以请求日志为准**重建**用量统计（会替换 usage_daily 的内容）。

    用途：修复历史时区口径不一致造成的污染——凌晨的调用曾被同时算进
    本地日与 UTC 日两行，导致总量偏高。回填（MAX 语义）只能补缺口、
    无法删除多出来的行，因此需要一次重建。

    注意：本操作以 request_logs 为唯一依据。若请求日志曾被清空，
    那部分历史汇总会随之丢失（接口上已明确标注）。
    """
    _require_legacy_repair()
    _credit_before = credit_units_snapshot()
    # 归一化表达式必须**同时**用在 SELECT 与 GROUP BY 上，不能只在 SELECT 里写
    # 别名、GROUP BY 里复用别名。
    #
    # 原因（线上 bug）：SQLite 解析 `GROUP BY realm` 时，因为 FROM 的表里**也有**
    # 名为 realm 的列，该名字绑定到**源列**而不是输出别名 `COALESCE(realm,'cn')`。
    # 于是 `realm IS NULL` 与 `realm='cn'` 被分成两组，但两组的输出值都是 'cn' ——
    # 随后 INSERT 就撞上 usage_daily 的主键 (day,key_id,model,realm)，
    # 报 `UNIQUE constraint failed`，接口 500（界面上是「Internal Server Error」）。
    # model 列同理（`COALESCE(model,'')` vs 源列 model）。
    #
    # 历史日志里 realm 为 NULL 是常态（该列是后加的），所以这不是理论风险。
    #
    # 第二处必须对齐：**空串也要归一**。SQL 的 COALESCE 只处理 NULL，而 Python 的
    # `x or 'cn'` 连空串一起兜住 —— 两边规则不同就会出现「SQL 分成两组、写库时
    # 都变成 cn」的第二次撞键。所以 SQL 侧用 NULLIF 把空串也折成 NULL，
    # 与 Python 的 `or 'cn'` 完全一致。
    model_expr = _USAGE_MODEL_EXPR
    realm_expr = _USAGE_REALM_EXPR
    day_expr = day_sql('ts')
    expected = query(
        f"SELECT {day_expr} AS day, key_id, {model_expr} AS model, {realm_expr} AS realm, "
        "COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS pt, "
        "COALESCE(SUM(completion_tokens),0) AS ct, COALESCE(SUM(credit),0) AS cr, "
        "COALESCE(SUM(cache_hit_tokens),0) AS ch, COALESCE(SUM(cache_miss_tokens),0) AS cm "
        f"FROM request_logs WHERE key_id IS NOT NULL "
        f"GROUP BY {day_expr}, key_id, {model_expr}, {realm_expr}"
    )
    before = query_one('SELECT COUNT(*) AS c, COALESCE(SUM(requests),0) AS r, '
                       'COALESCE(SUM(prompt_tokens+completion_tokens),0) AS t FROM usage_daily')
    # 删除与重建必须在**同一个事务**里。此前是「先 DELETE（已提交）再逐条 INSERT」，
    # 一旦插入中途失败（就是上面那个归一化 bug），统计表已经被清空、只剩半份数据，
    # 而 request_logs 完好 —— 用户看到的就是「今天有 N 次调用、统计却是 0」，
    # 且**每次点重建都在继续破坏数据**。原子化之后，失败就整体回滚，
    # 原有的统计原样保留（宁可暂时不准，也不能把仅有的数据弄丢）。
    conn = connect()
    with _lock:
        try:
            from . import ledger
            # `credit_units` 与规范化的 `credit` 在**插入时**就一起算好。原先先插入
            # 原始浮点、再逐行 `SELECT rowid` + `UPDATE` 反推 —— 那是一次 N+1，
            # 上万行时在写锁里跑几秒，而这段时间全站的 DB 访问都在排队。
            def _amounts(value):
                units = ledger.units(value or 0) or 0
                return units, units / ledger.SCALE

            conn.execute('BEGIN')
            conn.execute('DELETE FROM usage_daily')
            conn.executemany(
                'INSERT INTO usage_daily(day, key_id, model, requests, prompt_tokens, '
                'completion_tokens, credit, credit_units, realm, cache_hit_tokens, '
                'cache_miss_tokens) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [(row['day'], row['key_id'], row['model'], int(row['requests']),
                  int(row['pt']), int(row['ct']), _amounts(row['cr'])[1],
                  _amounts(row['cr'])[0],
                  str(row['realm'] or 'cn'),
                  int(row['ch'] or 0), int(row['cm'] or 0)) for row in expected],
            )
            # 小时维度与按天**同一事务**重建：只重建一处会让「今日」图与卡片
            # 在重建后对不上，而那正是分两张表要避免的事。
            conn.execute('DELETE FROM usage_hourly')
            hourly_rows = _usage_expected_rows(hour_sql('ts'))
            conn.executemany(
                'INSERT INTO usage_hourly(day, hour, key_id, model, requests, '
                'prompt_tokens, completion_tokens, credit, credit_units, realm) '
                'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [(str(row['bucket'])[:10], int(str(row['bucket'])[11:13]), row['key_id'],
                  row['model'], int(row['requests']), int(row['pt']), int(row['ct']),
                  _amounts(row['cr'])[1], _amounts(row['cr'])[0],
                  str(row['realm'] or 'cn'))
                 for row in hourly_rows if len(str(row['bucket'] or '')) >= 13],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    assert_credit_units_unchanged(_credit_before, "rebuild_usage_from_logs")
    after = query_one('SELECT COUNT(*) AS c, COALESCE(SUM(requests),0) AS r, '
                      'COALESCE(SUM(prompt_tokens+completion_tokens),0) AS t FROM usage_daily')
    return {
        'rows_before': int(before['c']) if before else 0,
        'rows_after': int(after['c']) if after else 0,
        # 差值可正可负：负数说明此前确实被重复计数了
        'requests_delta': int(after['r'] or 0) - int(before['r'] or 0),
        'tokens_delta': int(after['t'] or 0) - int(before['t'] or 0),
    }


from contextlib import contextmanager
_atomic_state=threading.local()

@contextmanager
def transaction():
    # All operations hold the existing RLock; nesting never commits the outer transaction.
    #
    # U27（2026-10-28）：语义**一字不改**（RLock 串行 + BEGIN IMMEDIATE + 外层提交/
    # 回滚 + 深度计数），只是把「等了多久」记下来：
    #   * RLock 排队时间 = 同进程线程间的串行化成本；
    #   * BEGIN IMMEDIATE 耗时 = 跨进程写锁竞争（另一实例 / 定时任务 / 备份）；
    #   * 等满 busy_timeout 仍失败 → busy_errors +1，异常照原样抛出。
    # 不加重试：应用层重试会把尾延迟放大成雪崩，这里只做**可观测**。
    started = time.perf_counter()
    _lock.acquire()
    try:
        _record_lock_wait((time.perf_counter() - started) * 1000.0)
        conn=connect()
        depth=getattr(_atomic_state,'depth',0)
        if depth == 0:
            begin_started = time.perf_counter()
            try:
                conn.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                _record_busy(exc)
                raise
            _record_begin((time.perf_counter() - begin_started) * 1000.0)
        _atomic_state.depth=depth+1
        try:
            yield conn
            if depth == 0:
                conn.commit()
        except BaseException:
            if depth == 0:
                conn.rollback()
            raise
        finally:
            _atomic_state.depth=depth
    finally:
        _lock.release()

_MIGRATIONS += (
    ('request_logs','request_id','TEXT'),
    ('request_logs','endpoint','TEXT'),
    ('request_logs','method','TEXT'),
    ('request_logs','protocol','TEXT'),
    ('request_logs','http_status','INTEGER'),
    ('request_logs','terminal_state','TEXT'),
    ('request_logs','error_stage','TEXT'),
    ('request_logs','release_id','TEXT'),
    ('request_logs','usage_source','TEXT'),
    ('request_logs','usage_complete','INTEGER'),
    ('request_logs','first_byte_ms','INTEGER'),
    ('request_logs','compatibility_version','TEXT'),
    ('request_logs','compatibility_rules','TEXT'),
)
SCHEMA += '''
-- 0.1.19: 回执表原本在门户请求的热路径上按需 CREATE（budget.prepare 每个请求一次，
-- 独立事务且会 commit/fsync）。表结构固定、无迁移需求，直接并入启动 schema，
-- 运行期不再执行 DDL。portalwallet.RECEIPTS 常量保留供测试使用。
CREATE TABLE IF NOT EXISTS portal_spend_receipts(
 request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_outcomes(
 request_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, endpoint TEXT, method TEXT, protocol TEXT,
 http_status INTEGER, terminal_state TEXT, error_stage TEXT, latency_ms INTEGER, release_id TEXT,
 -- RV01：调用方关联 ID（可空，NULL = 调用方未提供或不合法；旧库由 migrations v6 补列）
 client_request_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_request_outcomes_ts ON request_outcomes(ts);
'''
from .requestperf import SCHEMA as _PERFORMANCE_SCHEMA
SCHEMA += _PERFORMANCE_SCHEMA
from .ledger import SCHEMA as _LEDGER_SCHEMA
SCHEMA += _LEDGER_SCHEMA
from .providerevents import SCHEMA as _PROVIDER_EVENTS_SCHEMA
SCHEMA += _PROVIDER_EVENTS_SCHEMA
SCHEMA += '''CREATE TABLE IF NOT EXISTS request_lifetime_ends_v2(
 request_id TEXT PRIMARY KEY,key_id INTEGER NOT NULL,owner TEXT NOT NULL,ended_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_resolution_evidence_v2(
 request_id TEXT PRIMARY KEY,actor TEXT NOT NULL,reason TEXT NOT NULL,evidence TEXT NOT NULL,created_at INTEGER NOT NULL
);'''
# K01-S1：QTG 旧 key 迁移台账（legacy_qtg_keys）。DDL 由 legacymig 维护——
# 与 ledger 的用法同一模式：表的所有者写建表语句，db 只在初始化路径里执行，
# 避免两处 DDL 各写一遍然后漂移（CREATE TABLE IF NOT EXISTS 可重复执行）。
from .legacymig import SCHEMA as _LEGACY_QTG_SCHEMA
SCHEMA += _LEGACY_QTG_SCHEMA
SCHEMA += 'CREATE TABLE IF NOT EXISTS readiness_probe(id INTEGER PRIMARY KEY CHECK(id=1), ts INTEGER NOT NULL);'
# 2026-11-25：运维告警的「当前状态」需要跨进程重启存活。
#
# 原来 `operational.alerts` 只是内存字典，部署重启后清空，monitor 下一轮看到
# `old is None` 就当成「状态进入」，把同一条从未恢复的告警又投递一遍 ——
# 实测 24 小时内 `low_accounts` 报了 35 次，而当天只有 7 次部署。
#
# 只存「当前仍处于告警中」的行：进入告警时写，恢复时删。不存历史，
# 所以它表达的事实和内存字典完全一致，只是多了跨重启的能力。
#
# 建表语句写在这里而不是 operational.SCHEMA：`operational` 自身 import db，
# 反向 import 会循环。这个文件历来是 DDL 的唯一执行点（见上面 readiness_probe）。
SCHEMA += ('CREATE TABLE IF NOT EXISTS operational_alerts('
           'name TEXT PRIMARY KEY, since INTEGER NOT NULL, detail TEXT NOT NULL);')


# ── U03：重建/修复入口不得改写 api_keys.used_credit_units ──────────────────
#
# 背景（2026-10-28 审计 U03，P0）：`request_logs` 受 **90 天保留期裁剪**
# （`_prune_request_logs`），而 `api_keys.used_credit_units` 是**终身累计**的
# 配额执法值。任何"用 SUM(request_logs.credit) 覆盖 used_credit_units"的做法，
# 在裁剪发生之后都会把已消耗的配额**退回去**——用户白嫖一段历史，越老越严重。
#
# 因此本模块立下三条不变量：
#   1. 重建/修复（rebuild_usage_from_logs / backfill_usage_from_logs）只允许
#      改写 usage_daily / usage_hourly 投影，**不得**触碰 api_keys
#      ——由 assert_credit_units_unchanged 在收尾处结构性自检；
#   2. 需要修漂移时，基线只能用**不可变事件** usage_events（有 no_update/
#      no_delete 触发器，永不裁剪）；修正落 adjustment_events（同样不可变，
#      仅作审计凭据、**不计入基线**，否则自我叠加会重复加钱），
#      并且只能做**增量**调整；
#   3. 任何调整**只允许上调**（补记漏记），绝不下调——下调即等于返还配额；
#      enforced > expected 一律只报告不写库。

def credit_units_snapshot() -> dict:
    """当前每个密钥的 used_credit_units 快照（用于证明重建没有改写它）。"""
    return {int(r['id']): int(r['used_credit_units'] or 0)
            for r in query('SELECT id, used_credit_units FROM api_keys')}


def assert_credit_units_unchanged(before: dict, operation: str) -> None:
    """重建/修复收尾自检：api_keys.used_credit_units 必须一字未改。

    这是**结构性**约束，不是靠自觉：request_logs 可被 90 天裁剪，
    used_credit_units 不可，两者绝不能互相覆盖（U03）。
    """
    after = credit_units_snapshot()
    if before == after:
        return
    changed = {k: (before.get(k), after.get(k))
               for k in set(before) | set(after) if before.get(k) != after.get(k)}
    raise RuntimeError(
        '%s 改写了 api_keys.used_credit_units（%s）—— 重建只能改写 '
        'usage_daily/usage_hourly 投影；累计额度只能按不可变事件增量调整'
        % (operation, changed))


def reconcile_credit_from_events(actor: str, reason: str, *, apply: bool = False) -> dict:
    """用**不可变事件**核对并（可选）增量修正 used_credit_units。

    与已废弃的危险做法（deploy/reconcile_credits.py --apply：把
    SUM(request_logs.credit) 直接写回 api_keys）的区别：
      * 基线不是 request_logs（90 天会被裁掉），而是 usage_events
        （不可变事件、永不裁剪）；adjustment_events 只是修正的**审计凭据**，
        不计入基线（否则自我叠加，重复执行会一直加钱）；
      * 只做**增量**调整，且**只允许上调**。enforced > expected 只报告不写库
        ——下调就是返还已消耗配额，正是 U03 要封的风险；
      * 每次实际写入都落 adjustment_events（含 actor/reason，不可变）+
        audit_logs，满足审计要求。

    幂等：delta 由当前库值现算，重复执行第二次 delta=0，不产生新事件。
    expected 只覆盖账本上线之后，因此**偏小是正常的**，不代表多扣。
    """
    actor = str(actor or '').strip()
    reason = str(reason or '').strip()
    if not actor or not reason:
        raise ValueError('需要 actor 与 reason（审计要求）')
    rows = [dict(r) for r in query(
        'SELECT k.id, k.used_credit_units, '
        '  COALESCE((SELECT SUM(e.credit_units) FROM usage_events e '
        "            WHERE e.key_id = k.id), 0) - COALESCE((SELECT event_units_before "
        "FROM usage_reset_events r WHERE r.key_id=k.id ORDER BY r.id DESC LIMIT 1),0) AS expected "
        'FROM api_keys k ORDER BY k.id')]
    adjustable, protected = [], []
    for r in rows:
        cur = int(r['used_credit_units'] or 0)
        want = int(r['expected'] or 0)
        item = {'key_id': int(r['id']), 'enforced_units': cur,
                'expected_units': want, 'delta_units': want - cur}
        if want > cur:
            adjustable.append(item)
        elif want < cur:
            protected.append(item)
    applied = []
    if apply and adjustable:
        with transaction():
            for item in adjustable:
                kid = item['key_id']
                # 事务内重读：并发下 delta 可能已变小甚至为 0
                fresh = query_one('SELECT used_credit_units FROM api_keys WHERE id = ?',
                                  (kid,))
                if fresh is None:
                    continue
                cur = int(fresh['used_credit_units'] or 0)
                latest=query_one('SELECT COALESCE(SUM(credit_units),0) - COALESCE('
                    '(SELECT event_units_before FROM usage_reset_events WHERE key_id=? ORDER BY id DESC LIMIT 1),0) '
                    'AS expected, COALESCE((SELECT id FROM usage_reset_events WHERE key_id=? ORDER BY id DESC LIMIT 1),0) '
                    'AS reset_epoch FROM usage_events WHERE key_id=?',(kid,kid,kid))
                item['expected_units']=int(latest['expected'])
                delta = item['expected_units'] - cur
                if delta <= 0:
                    continue
                execute('UPDATE api_keys SET used_credit_units = used_credit_units + ? '
                        'WHERE id = ?', (delta, kid))
                execute('UPDATE api_keys SET used_credit = used_credit_units * 1.0 / ? '
                        'WHERE id = ?', (1000000, kid))
                event_id = 'reconcile:%d:%d' % (kid, item['expected_units'])
                if latest['reset_epoch']:
                    event_id='reconcile:%d:epoch:%d:%d' % (kid,latest['reset_epoch'],item['expected_units'])
                execute('INSERT OR IGNORE INTO adjustment_events VALUES(?,?,?,?,?,?,?,?)',
                        (event_id, event_id, int(time.time()), kid, 0, delta,
                         actor[:128], reason[:500]))
                add_audit_log(actor, 'credit.reconcile', 'key:%d' % kid,
                              '%s delta_units=%d' % (reason[:400], delta))
                applied.append({'key_id': kid, 'delta_units': delta})
    return {
        'apply': bool(apply),
        'scale': 'credit_units',
        'adjustable_keys': adjustable,
        'protected_keys': protected,
        'applied': applied,
        'applied_units': sum(x['delta_units'] for x in applied),
        'note': 'expected 基线为不可变事件 usage_events（不裁剪）；修正落 adjustment_events（不可变审计凭据）；'
                '只上调不下调，下调等于返还已消耗配额；'
                'expected 只覆盖账本上线后，偏小属正常',
    }
