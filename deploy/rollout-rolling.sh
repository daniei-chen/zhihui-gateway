#!/usr/bin/env bash
# 智汇网关零停机滚动发布：切换发布指针之后要做的事，按正确顺序执行并自证。
#
# 顺序是有讲究的，颠倒就白做：
#   1) 先让中继跑上新代码（它含启动空窗重试）—— 此时网关还在服务旧代码，影响面为零
#   2) 确认接流端可用，暂停旧主实例准入并等在途归零，然后才重启网关
# 若先重启网关再重启中继，中断依旧会发生，只是多了一跳。
#
# 用法：
#   ./rollout-rolling.sh --check                 # 只体检，不动任何东西
#   ./rollout-rolling.sh 1.5.59                  # 常态发布（默认蓝绿：候选实例先接管流量）
#   ./rollout-rolling.sh 1.5.59 --relay-changed  # 中继代码也变了，需要一并重启
#   ./rollout-rolling.sh 1.5.59 --no-blue-green  # 没有候选实例时，退回「重启 + 中继重试」
#
# 退出码：0 必需检查通过；1 前置/切换失败；2 切换后检查失败、窗口有 5xx，
# 或无法确认实例已排空并干净退出。排空前失败会保留实例供重试。
# request_outcomes 只证明已进入网关且已完成的请求，不证明入口和在途长流零中断。
set -uo pipefail

SITE=/etc/nginx/sites-enabled/zhihui.kaogong.art
SNIPPET=/etc/nginx/snippets/zh-relay-inference.location.conf
MAPFILE=/etc/nginx/conf.d/zhihui-relay-upstream.conf
RELEASES=/opt/workbuddy-manager/releases
# 判据读网关自己记的请求终态，而不是 nginx 的共享 access.log。
# 2026-11-26 实测：那份日志里混着另一个站点（zhijing.kaogong.art）转发到境外
# 上游的 7 条 502，时间正好落在本次重启窗口里，被算成了「本次发版丢了 7 个
# 请求」；而真正进入网关的 8 条请求全部 200。误报的判据比没有判据更糟。
DB=/opt/workbuddy-manager/data/manager.db
RELAY=zhihui-rolling-relay
GATEWAY=workbuddy-web
#: 候选实例：同一份发布树、同一份数据，端口 7865、不跑后台作业
#: （WB_BACKGROUND_JOBS=0）。发布前先用它确认「这一版能起来」。
HELPER=workbuddy-web-helper
CANDIDATE_PORT=7865
#: 候选实例的 unit 的 TimeoutStopSec（deploy/workbuddy-web-helper.service）。
#: 脚本的等待上限必须比它小：留出余量，才能在 systemd 动手 SIGKILL 之前自己判定
#: 「排不空」并显式失败，而不是让正在跑的流被无声截断。
CANDIDATE_STOP_TIMEOUT=330
#: 主实例和候选实例分别使用的在途等待上限（秒）。
#:
#: 120 秒的 SSE 也要能跑完，所以这个值必须大于最长回答；unit 的优雅关闭窗口
#: （WB_GRACEFUL_SHUTDOWN_S=320）要 >= 它，TimeoutStopSec 要 > 它。
DRAIN_TIMEOUT="${WB_ROLLOUT_DRAIN_TIMEOUT:-300}"
#: 候选实例报在途数的探针（只回环、只读，见 server/main.py 的 /api/health/inflight）。
INFLIGHT_URL="http://127.0.0.1:$CANDIDATE_PORT/api/health/inflight"
MAIN_INFLIGHT_URL=http://127.0.0.1:7866/api/health/inflight
# 普通模式无第二个接流实例。中继重试总共约 22.5 秒，暂停准入最多用 5 秒，
# 给启动保留余量。暂停前撞进来的流若仍未跑完，恢复准入并推迟本次重启。
RESTART_FENCE_MS=5000
# 只允许撤销本轮发给同一代主进程的预排空。中断时 EXIT 也走这个路径。
MAIN_DRAIN_GENERATION=''
#: 中继按这个文件决定把推理流量发给哪个后端实例；写它就能改流量去向。
#: 中继在每次请求时重读，改完立即生效，不需要重启它。
DATA_DIR=/opt/workbuddy-manager/data
ROUTE_FILE=/opt/workbuddy-manager/data/relay-route.json
#: 每次发布的结果追加一行到这里（JSONL）。发版中途断了、终端超时了，也能事后查。
#: 2026-11-26 就发生过：通过远程会话发版，命令 30 秒超时，脚本自己的统计输出全丢，
#: 只能事后翻请求终态表反推窗口数据 —— 结论没留痕，等于没有结论。
ROLLOUT_LOG=/opt/workbuddy-manager/data/rollout-log.jsonl
RECORDED=0
CHECK_ONLY=0
LOG_VERSION='unknown'
LOG_MODE='重启'
STARTED_AT=$(date '+%Y-%m-%dT%H:%M:%S%z')
#: 脚本自身所在目录 —— 配置校验工具与它同目录，不能靠调用者的 cwd 找。
SELF_DIR=$(cd "$(dirname "$0")" && pwd)

step() { printf '\n== %s\n' "$*"; }
die() { printf '!! %s\n' "$*" >&2; exit 1; }

#: 把这次发布的结果追一行进 ROLLOUT_LOG。
#:
#: 为什么落盘：发布窗口的结论（几条请求、几个 5xx）此前只活在脚本的 stdout 里。
#: 2026-11-26 09:45 那次走远程会话发版，命令 30 秒超时，stdout 全丢，只能事后
#: 翻 request_outcomes 反推 —— 而且「这次用的蓝绿还是重启」「脚本是正常结束还是
#: 中途退出」根本没法反推。巡检也就能看到「最近一次发版」到底成没成。
record_rollout() {
    local version="$1" mode="$2" requests="$3" failures="$4" status="$5" note="$6"
    [ "$RECORDED" = 1 ] && return 0
    RECORDED=1
    printf '{"started_at":"%s","ended_at":"%s","version":"%s","mode":"%s","requests":%s,"failures":%s,"exit":%s,"note":"%s","evidence_scope":"gateway_completed_requests","zero_downtime_verified":false}\n' \
        "$STARTED_AT" "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$version" "$mode" \
        "${requests:-null}" "${failures:-null}" "$status" "$note" \
        >> "$ROLLOUT_LOG" 2>/dev/null \
        || printf '   注意：发布记录没写进 %s（不影响发布本身）\n' "$ROLLOUT_LOG"
}

#: 中途 die 或收到可捕获的退出信号时也留一条。
on_exit() {
    local code=$?
    trap '' HUP INT TERM
    resume_main_if_owned
    if [ "$RECORDED" = 0 ] && [ "$CHECK_ONLY" != 1 ]; then
        record_rollout "$LOG_VERSION" "$LOG_MODE" '' '' "$code" '未走到统计环节（脚本中途退出）'
    fi
}

# 排空和恢复信号发出时，先记下退出请求。待发送结果及代次记录一致后再退出。
rollout_interrupted() {
    if [[ "${signal_in_progress:-0}" == 1 ]]; then
        pending_exit="$1"
    else
        exit "$1"
    fi
}

db_scalar() {
    sqlite3 -readonly "$DB" "$1" 2>/dev/null | head -1
}

db_rows() {
    sqlite3 -readonly -separator ' | ' "$DB" "$1" 2>/dev/null
}

check_prereqs() {
    step '体检'
    systemctl cat "$RELAY.service" >/dev/null 2>&1 || die "中继服务不存在：$RELAY"
    verify_relay_target
    command -v sqlite3 >/dev/null 2>&1 \
        || die '缺少 sqlite3：无法统计重启窗口的请求终态'
    [ -r "$DB" ] || die "读不到请求终态表：$DB"
    printf '   ok 中继在跑，推理入口已配置为中继\n'
}

# 与 relay-restart-safe.sh 接受的两种配置一致。只检查推理入口，管理面可直连主服务。
# nginx -T 展开磁盘上的配置；维护期间旧 worker 的排空由维护入口负责。
verify_relay_target() {
    systemctl is-active --quiet "$RELAY" || die "中继没在运行：$RELAY"
    nginx -T 2>/dev/null | python3 -I -S -B -c '
from pathlib import Path
import re, sys

def clean(data):
    return re.sub(rb"#[^\r\n]*", b"", data).strip()

def require(ok):
    if not ok:
        raise SystemExit(1)

mapping, snippet, site = map(Path, sys.argv[1:])
dump = clean(sys.stdin.buffer.read())
require(not mapping.is_symlink())
def loaded(path):
    require(path.is_file())
    body = clean(path.read_bytes())
    require(body and body in dump)
    return body

config, inference, server = map(loaded, (mapping, snippet, site))
include = re.compile(rb"(?:^|[;{}])\s*include\s+" + re.escape(bytes(snippet)) + rb"\s*;")
# 普通 /v1/ 前缀和管理面可以直连。推理路径的单独配置不能抢在中继片段之前直连主服务。
locations = re.findall(rb"\blocation\s+([^{};]+)\{([^{}]*)\}", server)
found = False
for selector, directives in locations:
    if not re.search(rb"(?:chat/completions|responses|messages|v1/models)\b", selector):
        continue
    require(include.search(directives) and not re.search(rb"\bproxy_pass\s+", directives))
    found = True
require(found)
address = rb"127\.0\.0\.1:7867"
if re.fullmatch(rb"map\s+\$host\s+\$zhihui_relay_upstream\s*\{\s*default\s+http://"
                + address + rb"\s*;\s*\}", config):
    target = b"$zhihui_relay_upstream"
else:
    group = re.fullmatch(rb"upstream\s+zhihui_relay\s*\{([^{}]*)\}", config)
    require(group)
    body = group[1]
    require(not re.search(rb"\binclude\s+", body))
    peers = re.findall(rb"\bserver\s+([^;]+);", body)
    require(len(peers) == 1 and re.fullmatch(address + rb"(?:\s+[^;]*)?", peers[0]))
    require(not re.search(rb"\b(?:down|backup)\b", peers[0]))
    target = b"http://zhihui_relay"
require(dump.count(b":7867") == 1)
passes = re.findall(rb"\bproxy_pass\s+([^;]+);", inference)
require(len(passes) == 1 and passes[0].strip() in (target, target + b"/"))
' "$MAPFILE" "$SNIPPET" "$SITE" || die '无法确认推理入口经中继 7867，禁止停止主实例'
}

current_release() {
    local target
    target=$(readlink -f "$RELEASES/current" 2>/dev/null) || return 1
    [[ -d "$target" && "${target%/*}" == "$(readlink -f "$RELEASES")" ]] || return 1
    basename "$target"
}

verify_handoff_state() {
    local release route
    release=$(current_release) && [[ "$release" == "$1" ]] \
        || die '发布指针已改变或不可读，保留当前服务并中止发布'
    verify_relay_target
    route=$(candidate_route) && [[ "$route" == "$2" ]] \
        || die '中继路由目标或代次已改变或不可读，保留当前服务并中止发布'
}

switch_inference() {
    local target="$1" port backup
    case "$target" in
        relay) port=7867 ;;
        direct) port=7866 ;;
        *) die "未知的推理入口：$target" ;;
    esac
    # nginx 的 map 是静态文本，改推理入口只能改写这一行再 reload。
    # reload 是平滑的：旧 worker 把在途的流处理完才退出，新连接立刻按新配置走 ——
    # 所以切入口这一步本身不丢请求。2026-11-26 实测过两端：直连时请求出现在网关
    # 日志、切回后出现在中继日志。
    backup="$MAPFILE.zhihui-bak"
    cp -a "$MAPFILE" "$backup" || die "备份 $MAPFILE 失败"
    sed -i "s#http://127.0.0.1:[0-9]*#http://127.0.0.1:$port#" "$MAPFILE" || {
        cp -a "$backup" "$MAPFILE"
        die "改写 $MAPFILE 失败，已还原"
    }
    if ! nginx -t >/dev/null 2>&1; then
        cp -a "$backup" "$MAPFILE"
        die 'nginx 配置校验没过，已还原（推理入口没动）'
    fi
    if ! systemctl reload nginx; then
        cp -a "$backup" "$MAPFILE"
        nginx -t >/dev/null 2>&1 && systemctl reload nginx
        die 'nginx reload 失败，已还原推理入口'
    fi
    rm -f "$backup"
    if [ "$target" = relay ]; then
        printf '   推理入口 -> 中继（%s）\n' "$port"
    else
        printf '   推理入口 -> 直连网关（%s）\n' "$port"
    fi
}

restart_relay() {
    step '排空旧连接并平滑维护中继'
    local maintenance
    maintenance="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/relay-restart-safe.sh"
    [ -f "$maintenance" ] || die '发行包缺少平滑中继维护入口'
    bash "$maintenance" || die '中继维护未完成，请按维护入口回执检查当前切流状态'
}

verify_runtime_config() {
    step '用这一版的代码校验当前配置'
    # 2026-11-23 23:25 真实踩过：drop-in 先加了 WB_TRAFFIC_TAP=1，而后端代码的
    # schema 还不认识它，于是每次启动都被拒、每 3 秒重启一次，直到
    # StartLimitBurst=10 才停 —— 约 8 分钟完全不可用。
    #
    # 这件事**在重启前就能查出来**：校验读的是「当前环境」与「这一版的 schema」，
    # 两者在重启前都是已知的。原流程只是没人去比。
    local vdir
    vdir=$(readlink -f "$RELEASES/current" 2>/dev/null) || vdir=''
    [ -n "$vdir" ] || die '无法解析发布指针，不敢继续'
    [ -x "$SELF_DIR/verify-runtime-config.py" ] \
        || die "缺少 $SELF_DIR/verify-runtime-config.py"
    "$SELF_DIR/verify-runtime-config.py" "$vdir" "$GATEWAY" \
        || die '这一版的配置校验不通过 —— 重启会陷入崩溃重启循环，已中止（服务仍在跑旧代码）'
}

restart_gateway() {
    local version="$1" before
    # 参数可能带 `v` 前缀（`v1.5.92`）也可能不带（`1.5.92`）。
    #
    # `/api/release` 里两个字段的写法不一样：`version` 是 `1.5.92`，
    # `release_id` 是 `v1.5.92`。下面比对的是 `version`，所以必须先去掉
    # 前缀，否则 `v$version` 会拼出 `vv1.5.92`，永远匹配不上。
    #
    # 2026-11-25 发 v1.5.92 时就是这么误报的：服务已经正常返回
    # `{"version":"1.5.92",...}`，脚本却报「重启后 60 秒仍未返回 vv1.5.92」
    # 然后 die —— 发布本身是成功的，但后面的 5xx 统计没跑，退出码也没给，
    # 看起来就像一次失败的发版。调用方传哪种写法都该能用。
    version="${version#v}"
    # 判据用网关自己记的请求终态（request_outcomes），不是 nginx 的共享日志。
    #
    # 2026-11-26 实测：`/var/log/nginx/access.log` 里混着另一个站点
    # （zhijing.kaogong.art）转发到境外上游的 7 条 502，时间正好落在本次重启
    # 窗口内，被原来的 `/v1/` 过滤算成了「本次发版丢了 7 个请求」—— 而真正
    # 进入网关的 8 条请求全部 200。`/v1/` 这个前缀两个站点都有，路径过滤不够。
    #
    # 请求终态表只收网关真正处理过的请求，天然排除别的站点。
    before=$(db_scalar 'select ifnull(max(rowid),0) from request_outcomes;') || before=''
    case "$before" in
        ''|*[!0-9]*) die "读不到请求终态表（$DB），无法证明本次发版零中断";;
    esac
    restart_drained_gateway "$version" old || return "$?"

    # 最后几条终态的落库是请求结束时写的，留 2 秒再数。
    sleep 2
    local total failures
    total=$(db_scalar "select count(*) from request_outcomes where rowid > $before;") || total=''
    case "$total" in ''|*[!0-9]*)
        record_rollout "$version" '重启' '' '' 2 '无法读取发布窗口请求数'
        return 2;; esac
    failures=$(db_scalar "select count(*) from request_outcomes where rowid > $before and http_status >= 500;") || failures=''
    case "$failures" in ''|*[!0-9]*)
        record_rollout "$version" '重启' "$total" '' 2 '无法读取发布窗口失败数'
        return 2;; esac

    step '重启窗口内的流量（按网关自己的请求终态）'
    printf '   请求 %s 条，5xx %s 条\n' "$total" "$failures"
    if [ "$failures" -eq 0 ]; then
        if [ "$total" -gt 0 ]; then
            printf '   —— 已记录请求中未发现 5xx；入口失败和在途长流仍需独立证据\n'
        else
            printf '   —— 窗口内 0 条请求：不能据此宣称零中断\n'
        fi
    else
        printf '   明细：\n'
        db_rows "select datetime(ts,'unixepoch','+8 hours'), method, endpoint, http_status, coalesce(error_stage,'')
                 from request_outcomes where rowid > $before and http_status >= 500
                 order by rowid limit 10;" | sed 's/^/     /'
        printf '\n   说明：中继的重试只覆盖「连接阶段失败」。若失败集中在重启第一秒\n'
        printf '   之外，多半是中继没跑上新代码，或这一段流量绕过了中继。\n'
    fi

    # 必需检查完成后才能记录成功。中途退出由 EXIT trap 留下未完成记录。
    check_pages
    local checks_status=$?
    if [ "$checks_status" -ne 0 ]; then
        record_rollout "$version" '重启' "$total" "$failures" 2 '页面或 readyz 检查失败'
        return 2
    fi
    if [ "$failures" -eq 0 ]; then
        record_rollout "$version" '重启' "$total" "$failures" 0 "$([ "$total" -gt 0 ] && printf '窗口内零 5xx' || printf '窗口内 0 条请求')"
    else
        record_rollout "$version" '重启' "$total" "$failures" 2 '窗口内有 5xx'
    fi
    [ "$failures" -eq 0 ] || return 2
    return 0
}

# 路由、在途数和版本都必须是完整的 JSON。拒绝重复字段、嵌套的假零值和截断的响应。
candidate_json() {
    python3 -I -S -B -c '
import json, sys

def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)

def invalid_number(_):
    raise ValueError("invalid numeric value")

kind = sys.argv[1]
try:
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversized document")
    if kind != "route":
        raw, status = raw.rsplit(b"\n", 1)
        if status != b"200":
            raise ValueError("unexpected status")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_number)
    if type(data) is not dict:
        raise ValueError("expected object")
    if kind == "route":
        target, epoch = data["target"], data["epoch"]
        if (len(data) != 2 or target not in ("old", "new") or
                type(epoch) is not int or not 1 <= epoch < 10**18):
            raise ValueError("bad route")
        sys.stdout.write(f"{target}:{epoch}")
    elif kind == "inflight":
        total, counts = data["total_in_flight"], data["in_flight"]
        if (data["service"] != "zhihui-gateway" or type(total) is not int or total < 0 or
                type(counts) is not dict or any(type(n) is not int or n < 0 for n in counts.values()) or
                sum(counts.values()) != total or type(data["draining"]) is not bool):
            raise ValueError("bad count")
        # drain.snapshot 在同一把锁下采集分类、总数和准入状态。
        if len(sys.argv) > 2 and str(data["draining"]).lower() != sys.argv[2]:
            raise ValueError("wrong admission state")
        sys.stdout.write(str(total))
    elif kind == "ready":
        if data["ok"] is not True:
            raise ValueError("not ready")
    elif kind == "observed-release":
        import re
        version = data["version"]
        if (data["service"] != "zhihui-gateway" or type(version) is not str or
                not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version) or
                data["release_id"] != "v" + version):
            raise ValueError("unconfirmed release")
        sys.stdout.write(version)
    elif (kind != "release" or data["service"] != "zhihui-gateway" or
          data["version"] != sys.argv[2] or data["release_id"] != "v" + sys.argv[2]):
        raise ValueError("wrong release")
except (KeyError, ValueError, RecursionError):
    sys.exit(1)
' "$@"
}

candidate_route() {
    [ -f "$ROUTE_FILE" ] && [ ! -L "$ROUTE_FILE" ] && candidate_json route < "$ROUTE_FILE"
}

candidate_probe() {
    local url="$1"
    shift
    curl -q -fsS --noproxy '*' --max-time 3 --max-filesize 4096 -w '\n%{http_code}' "$url" 2>/dev/null \
        | candidate_json "$@"
}

serving_release() {
    local base="http://127.0.0.1:$1"
    candidate_probe "$base/api/release" release "$2" && candidate_probe "$base/readyz" ready
}

# 入口只暴露推理路径，没有 /snapshot。与中继维护入口一致，无凭据的 models 请求
# 应收到网关的 401 或 200。主实例暂停准入后仍需验证中继确实可向候选实例转发。
relay_forwarding() {
    local code
    code=$(curl -q -sS --noproxy '*' -o /dev/null --max-time 3 -w '%{http_code}' \
        http://127.0.0.1:7867/v1/models 2>/dev/null) || return 1
    [[ "$code" == 401 || "$code" == 200 ]]
}

prestart_candidate() {
    local version="${1#v}" keep="${2:-0}" route state
    step '发布前先在旁边起一个候选实例'
    route=$(candidate_route) || die '无法确认中继路由，保留候选实例并中止发布'
    if [[ "$route" == new:* && "$keep" != 1 ]]; then
        die '候选实例仍在接流，不能使用普通重启路径。请按原版本重试蓝绿交接'
    fi
    # 2026-11-23 真实发生过：drop-in 加了一个新版 schema 不认识的变量，重启后每
    # 3 秒崩一次，直到 StartLimitBurst 才停 —— 前后约 8 分钟完全不可用。
    # 配置校验（上一步）能挡那一类，但挡不住 import 失败、数据库迁移失败、
    # 静态资源缺失：那三样只有真启动才知道。
    #
    # 仓库里早就有候选实例的 unit（7865，WB_BACKGROUND_JOBS=0，共享入账），
    # 但发布脚本从来没用过 —— 于是每次都拿线上的 6 秒空窗去赌「这一版能起来」。
    # 起一次实测 6 秒，失败时线上一个请求都没被动过。
    if ! systemctl cat "$HELPER.service" >/dev/null 2>&1; then
        [[ "$route" == old:* ]] || die '中继正在使用候选实例，无法确认 unit，禁止降级重启'
        printf '   没有候选实例的 unit（%s）\n' "$HELPER"
        if [ "$keep" = 1 ]; then
            printf '   这台机器上没法蓝绿发布，退回「重启 + 中继重试」的方式。\n'
            return 1
        fi
        printf '   跳过这一步；这一版无法提前发现「起不来」，失败只能在重启后暴露。\n'
        return 0
    fi
    # start 对已运行的 unit 是空操作。先区分上次未排空的候选与仍在接流的候选。
    state=$(systemctl show "$HELPER" -p ActiveState --value) || die '无法确认候选实例状态，保留服务'
    case "$state" in
        active)
            if [[ "$route" == old:* ]]; then
                step '先排空上次保留的候选实例'
                if ! retire_candidate; then
                    record_rollout "$version" "$LOG_MODE" '' '' 2 '上次候选实例在途未排空或退出未确认'
                    printf '   上次候选实例未确认安全退出，保留当前服务，待排空后重跑发布。\n' >&2
                    exit 2
                fi
            fi ;;
        inactive|failed) ;;
        *) die "候选实例状态不确定（$state），保留服务并中止发布" ;;
    esac
    if [[ "$route" == old:* || "$state" != active ]]; then
        if ! systemctl start "$HELPER" 2>/dev/null; then
            [[ "$route" == old:* ]] && die "候选实例启动失败（$HELPER），已中止；线上仍在跑旧代码"
            die '中继仍指向候选实例，恢复启动失败，请检查服务状态'
        fi
    fi

    local ready=0 i
    for i in $(seq 1 30); do
        sleep 1.5
        if candidate_probe "http://127.0.0.1:$CANDIDATE_PORT/readyz" ready; then
            ready=1
            break
        fi
        # unit 已经退出就没什么可等的了，直接去看日志。
        systemctl is-active --quiet "$HELPER" || break
    done

    if [ "$ready" != 1 ]; then
        if wait_candidate_idle "$route" 0; then
            systemctl stop "$HELPER" 2>/dev/null || die '未就绪候选实例停止失败'
        fi
        printf '\n   候选实例没有就绪，日志最后 20 行：\n' >&2
        journalctl -u "$HELPER" -n 20 --no-pager 2>/dev/null | sed 's/^/   /' >&2
        die '候选实例没有就绪，已中止发布，未切换中继路由'
    fi

    if ! candidate_probe "http://127.0.0.1:$CANDIDATE_PORT/api/release" release "$version"; then
        if wait_candidate_idle "$route" 0; then
            systemctl stop "$HELPER" 2>/dev/null || die '版本不符的候选实例停止失败'
        fi
        die "无法确认候选实例版本为 $version，已中止发布，未切换中继路由"
    fi

    if [ "$keep" = 1 ]; then
        printf '   候选实例就绪（版本 %s，约 %s 秒），保持运行等着接管流量\n' "$version" "$((i * 3 / 2))"
        return 0
    fi

    wait_candidate_idle "$route" 0 || die '候选实例仍在接流或排空未确认，保留服务并中止重启'
    systemctl stop "$HELPER" 2>/dev/null || die '候选实例停止失败，已中止重启'
    printf '   候选实例就绪（版本 %s，约 %s 秒），已停止\n' "$version" "$((i * 3 / 2))"
    printf '   到这一步为止线上没有被动过。\n'
}

route_switch() {
    # main 持锁期间保存预期版本和路由。候选启动或主服务恢复期间也可能有配置变化。
    local target="$1" epoch="${expected_route#*:}" tmp
    verify_handoff_state "$pointing" "$expected_route"
    [[ "$epoch" =~ ^[1-9][0-9]{0,17}$ ]] && (( epoch < 999999999999999999 )) \
        || die '路由代次超出可安全递增的范围'
    if [[ "$target" == new ]]; then
        (( epoch < 999999999999999998 )) || die '路由代次不足以完成蓝绿交接'
        serving_release "$CANDIDATE_PORT" "${pointing#v}" || die '候选实例未就绪，保留主实例'
    else
        serving_release 7866 "${pointing#v}" || die '主实例未就绪，保持候选实例接流'
    fi
    # 同目录 + rename：中继随时可能在读，半截文件会被当成 invalid_or_stale_route。
    tmp=$(mktemp "$DATA_DIR/.relay-route.XXXXXXXX") || die '无法创建路由临时文件'
    printf '{"epoch":%d,"target":"%s"}\n' "$((epoch + 1))" "$target" > "$tmp" \
        || die "写不了路由临时文件（$tmp）"
    chmod 600 "$tmp" && chown 10001:10001 "$tmp" || { rm -f "$tmp"; die '无法设置中继路由权限'; }
    verify_handoff_state "$pointing" "$expected_route"
    mv -f "$tmp" "$ROUTE_FILE" || { rm -f "$tmp"; die "路由切换失败（$target）"; }
    expected_route="$target:$((epoch + 1))"
    printf '   中继路由 -> %s（epoch %s）\n' "$target" "$((epoch + 1))"
    relay_forwarding || die '切流后中继无法转发，保留当前服务'
    verify_handoff_state "$pointing" "$expected_route"
}

#: 停候选实例之前，等它的在途请求跑完。返回 0 = 已归零且干净退出，1 = 不成立（必须当失败）。
#:
#: ## 判据
#:
#: 主信号是**候选实例自己报的在途计数**：`GET /api/health/inflight`（只回环、只读，
#: 见 server/main.py）。切回旧实例之后轮询它，归零才停 —— 墙钟只是安全上限。
#:
#: 2026-11-28 审计 D-04：这里以前是 `sleep 1` 之后直接 `systemctl stop`，没有任何在途
#: 判据。候选实例的 unit 当时是 `TimeoutStopSec=90`，超过 90 秒的 SSE 必被 SIGKILL；
#: 而脚本后面用 `request_outcomes` 统计窗口 5xx —— 流被截断通常落 200 或根本没有终态，
#: 于是故障被静默，发布照样记成功。**一个会误报的判据比没有判据更糟**，所以这里宁可
#: 拿不到证据就失败，也不把「读不到」当成「排空了」。
#:
#: 为什么不用别的东西：
#:   * `request_outcomes` 只有终态（上面那条）；
#:   * 端口 7865 上的 ESTABLISHED 连接数会被中继的连接池污染 ——
#:     server/rollingrelay.py:109-112 给 httpx 配了 max_keepalive_connections，
#:     空闲的 keep-alive 连接和正在跑的流在 `ss` 里长得一样；
#:   * `GET /api/system/drain` 有同样的计数，但只对面板读者开放
#:     （server/routers/system.py:210-212），root 的 shell 脚本没有会话凭据。
#:
#: 停之后还要核对一遍「没有流被截断」：uvicorn 超过优雅关闭窗口会打
#: `Cancel N running task(s), timeout graceful shutdown exceeded`
#: （uvicorn/server.py:303），应用侧 lifespan 还会打
#: `Shutdown reached cleanup with requests outstanding`（server/main.py:333-336）。
#: 计数归零到 SIGTERM 之间仍有一个极窄的竞态（中继手里最后一条请求），
#: 这两条日志就是那个窗口的兜底。
wait_candidate_idle() {
    local route="$1" timeout="$2" elapsed=0 total started
    # 即使暂时空闲，指向候选实例的路由仍会随时接收新请求。
    if [[ "$route" != old:* ]]; then
        printf '   无法确认中继已切回主实例，保留候选实例。\n' >&2
        return 1
    fi
    started=$(drain_clock_ms) || return 1
    while :; do
        if ! total=$(candidate_probe "$INFLIGHT_URL" inflight); then
            printf '   读不到候选实例的在途计数（%s）。\n' "$INFLIGHT_URL" >&2
            printf '   没有在途判据就不停它 —— 这一版是不是没带 /api/health/inflight？\n' >&2
            return 1
        fi
        if [[ "$(candidate_route)" != "$route" ]]; then
            printf '   排空期间中继路由改变或不可读，保留候选实例。\n' >&2
            return 1
        fi
        if (( timeout > 0 )); then
            within_deadline "$((started + timeout * 1000))" || return 1
        fi
        if [ "$total" = 0 ]; then
            break
        fi
        if [ "$elapsed" -ge "$timeout" ]; then
            printf '   候选实例 %s 秒后仍有 %s 条在途请求（上限 %s 秒）。\n' \
                "$elapsed" "$total" "$timeout" >&2
            return 1
        fi
        sleep 1
        elapsed=$((elapsed + 1))
        if [ $((elapsed % 5)) -eq 0 ]; then
            printf '   等候选实例排空：已等 %s 秒，在途 %s 条\n' "$elapsed" "$total"
        fi
    done
    printf '   候选实例在途已归零（%s 秒）\n' "$elapsed"
}

validate_drain_timeout() {
    if [[ ! "$DRAIN_TIMEOUT" =~ ^[1-9][0-9]{0,2}$ ]] || ((DRAIN_TIMEOUT >= CANDIDATE_STOP_TIMEOUT)); then
        printf '!! WB_ROLLOUT_DRAIN_TIMEOUT 必须在 1..%s 秒之间：%s\n' \
            "$((CANDIDATE_STOP_TIMEOUT - 1))" "$DRAIN_TIMEOUT" >&2
        return 1
    fi
}

retire_candidate() {
    local route stamp
    validate_drain_timeout || return 1
    route=$(candidate_route) || { printf '   无法确认中继路由，保留候选实例。\n' >&2; return 1; }
    [[ "$route" == "${expected_route:-$route}" ]] || return 1
    wait_candidate_idle "$route" "$DRAIN_TIMEOUT" || return 1
    stamp=$(date +%s) || return 1
    if ! systemctl stop "$HELPER" 2>/dev/null; then
        printf '   停候选实例失败（%s），请检查服务状态。\n' "$HELPER" >&2
        return 1
    fi

    verify_clean_stop "$HELPER" 候选实例 "$stamp"
}

verify_clean_stop() {
    local unit="$1" label="$2" stamp="$3" result journal
    # 证据拿不到就是失败：把「journalctl 读不了」当成「没有截断」，正是这个洞的成因。
    journal=$(journalctl -u "$unit" --since "@$stamp" --no-pager 2>/dev/null) || {
        printf '   读不到%s的停止日志（journalctl 失败），无法证明没有流被截断。\n' "$label" >&2
        return 1
    }
    result=$(systemctl show "$unit" -p Result --value 2>/dev/null) || result=''
    # 用 here-string 而不是 `printf | grep -q`：日志大时 grep 会先退出，printf 吃到
    # SIGPIPE，pipefail 让整条管道判成「没匹配」—— 截断证据正好被吃掉。
    if grep -Eq 'timeout graceful shutdown exceeded|status=9/KILL|Failed with result .timeout.' <<<"$journal"; then
        printf '   %s的优雅关闭被超时截断或进程被强杀。\n' "$label" >&2
        return 1
    fi
    if grep -q 'requests outstanding' <<<"$journal"; then
        printf '   %s退出时仍有在途请求（日志：requests outstanding）。\n' "$label" >&2
        return 1
    fi
    if [ "$result" != success ]; then
        printf '   %s的停止结果是 %s（不是 success）—— 多半是被 SIGKILL 了。\n' \
            "$label" "${result:-未知}" >&2
        return 1
    fi
    return 0
}

# 只有 server.serve 单进程启动器约定了 USR1/USR2。默认动作可能是终止进程。
# 每次核对 systemd MainPID、启动时刻、监听 socket 和两个 handler；用 pidfd 发给
# 已验证的进程，拒绝退回裸 PID kill 或向整个 unit 发信号。
gateway_process() {
    local pid
    systemctl is-active --quiet "$GATEWAY" || return 1
    pid=$(systemctl show "$GATEWAY" -p MainPID --value) || return 1
    [[ "$pid" =~ ^[1-9][0-9]{0,8}$ ]] || return 1
    python3 -I -S -B - "$pid" "$@" <<'PY'
import os, signal, sys
from pathlib import Path

def require(ok):
    if not ok:
        raise SystemExit("无法核实主进程身份、监听端口或排空信号处理器")

pid, action, *expected = sys.argv[1:]
require(int(pid) > 1)
fd = os.pidfd_open(int(pid))
proc = Path("/proc") / pid
start = (proc / "stat").read_text().rsplit(") ", 1)[1].split()[19]
require(start.isdecimal() and int(start) > 0)
generation = f"{pid}:{start}"
args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
require(args[0] == b"/opt/workbuddy-manager/venv/bin/python" and args.count(b"-m") == 1)
module = args.index(b"-m")
require(args[module:module+6] == [b"-m", b"server.serve", b"--host", b"127.0.0.1", b"--port", b"7866"])
caught = int(next(line.split()[1] for line in (proc / "status").read_text().splitlines()
                  if line.startswith("SigCgt:")), 16)
signals = {"begin": signal.SIGUSR1, "resume": signal.SIGUSR2}
require(all(caught & (1 << (sig - 1)) for sig in signals.values()))
listeners = [row[9] for line in (proc / "net/tcp").read_text().splitlines()[1:]
             if (row := line.split())[1] == f"0100007F:{7866:04X}" and row[3] == "0A"]
require(len(listeners) == 1)
for path in (proc / "fd").iterdir():
    try:
        if os.readlink(path) == f"socket:[{listeners[0]}]":
            break
    except FileNotFoundError:
        continue
else:
    require(False)
if action == "identify":
    print(generation)
else:
    require(expected == [generation])
    if action != "check":
        signal.pidfd_send_signal(fd, signals[action])
PY
}

resume_main_if_owned() {
    [[ -n "$MAIN_DRAIN_GENERATION" ]] || return 0
    local generation="$MAIN_DRAIN_GENERATION" signal_in_progress=1 pending_exit=0 confirmed=0
    # 发送失败时保留代次，EXIT 会重新验证原进程再试一次。发送成功后只复核，
    # 避免因一次探针异常重复发送 USR2，撤销后来才发起的其他排空操作。
    if (trap '' HUP INT TERM; gateway_process resume "$generation"); then
        MAIN_DRAIN_GENERATION=''
        if (trap '' HUP INT TERM; candidate_probe "$MAIN_INFLIGHT_URL" inflight false >/dev/null &&
                gateway_process check "$generation"); then
            confirmed=1
        fi
    fi
    signal_in_progress=0
    (( pending_exit == 0 )) || exit "$pending_exit"
    if [[ "$confirmed" != 1 ]]; then
        printf '!! 未能确认原主实例恢复准入，请检查进程代次和排空状态。\n' >&2
        return 1
    fi
}

drain_clock_ms() {
    python3 -I -S -B -c 'import time; print(time.monotonic_ns() // 1000000)'
}

within_deadline() {
    local now
    now=$(drain_clock_ms) && [[ "$now" =~ ^[0-9]+$ ]] && (( now < $1 )) || {
        printf '!! 无法确认在等待上限内排空，保留服务。\n' >&2
        return 1
    }
}

drain_main() {
    local target="$1" generation now deadline total draining=false
    local signal_in_progress=0 pending_exit=0
    [[ "$target" == "${expected_route%:*}" ]] || return 1
    now=$(drain_clock_ms) || return 1
    deadline=$((now + DRAIN_TIMEOUT * 1000))
    generation=$(gateway_process identify) || return 1
    [[ -z "${2:-}" || "$generation" == "$2" ]] || return 1
    while within_deadline "$deadline"; do
        total=$(candidate_probe "$MAIN_INFLIGHT_URL" inflight "$draining") || {
            printf '!! 主实例在途计数或准入状态不可信，保留服务。\n' >&2
            return 1
        }
        if [[ "$target" == new ]]; then
            serving_release "$CANDIDATE_PORT" "${pointing#v}" && relay_forwarding || return 1
        elif [[ "$draining" == false && "$total" == 0 ]]; then
            relay_forwarding || return 1
        fi
        verify_handoff_state "$pointing" "$expected_route"
        gateway_process check "$generation" && within_deadline "$deadline" || return 1
        if [[ "$draining" == false && ( "$target" == new || "$total" == 0 ) ]]; then
            # 普通模式先等空闲，尽量缩短拒绝新请求的窗口；此零值决不能授权停机。
            if [[ "$target" == old ]]; then
                now=$(drain_clock_ms) || return 1
                if (( now + RESTART_FENCE_MS < deadline )); then
                    deadline=$((now + RESTART_FENCE_MS))
                fi
            fi
            signal_in_progress=1
            if (trap '' HUP INT TERM; gateway_process begin "$generation"); then
                MAIN_DRAIN_GENERATION="$generation"
            fi
            signal_in_progress=0
            (( pending_exit == 0 )) || exit "$pending_exit"
            [[ "$MAIN_DRAIN_GENERATION" == "$generation" ]] || return 1
            draining=true
            continue
        fi
        if [[ "$draining" == true && "$total" == 0 ]]; then
            # 最终复查，防止中继/候选探测期间主实例被恢复准入。
            total=$(candidate_probe "$MAIN_INFLIGHT_URL" inflight true) && [[ "$total" == 0 ]] || return 1
            verify_handoff_state "$pointing" "$expected_route"
            gateway_process check "$generation" && within_deadline "$deadline"
            return "$?"
        fi
        sleep 1 || return 1
    done
    return 1
}

# 仅在入锁时已经由候选实例接流的情况下执行。未确认版本不能授权停机。
# 返回 0 表示主实例已就绪，1 表示确认需要启动或更换，2 表示保留现场。
inspect_rejoining_main() {
    local version="$1" now deadline state generation observed
    now=$(drain_clock_ms) || return 2
    deadline=$((now + DRAIN_TIMEOUT * 1000))
    while within_deadline "$deadline"; do
        verify_handoff_state "$pointing" "$expected_route"
        serving_release "$CANDIDATE_PORT" "$version" && relay_forwarding || return 2
        state=$(systemctl show "$GATEWAY" -p ActiveState --value) || return 2
        case "$state" in
            inactive|failed) return 1 ;;
            activating) ;;
            active)
                if generation=$(gateway_process identify) &&
                        observed=$(candidate_probe http://127.0.0.1:7866/api/release observed-release); then
                    gateway_process check "$generation" && within_deadline "$deadline" || return 2
                    if [[ "$observed" != "$version" ]]; then
                        previous_generation="$generation"
                        return 1
                    fi
                    if serving_release 7866 "$version" &&
                            candidate_probe "$MAIN_INFLIGHT_URL" inflight false >/dev/null; then
                        verify_handoff_state "$pointing" "$expected_route"
                        gateway_process check "$generation" && within_deadline "$deadline" || return 2
                        return 0
                    fi
                fi ;;
            *) return 2 ;;
        esac
        sleep 1 || return 2
    done
    return 2
}

restart_drained_gateway() {
    local version="$1" target="$2" stamp state clean=1
    local previous_generation='' status
    step '核实主实例排空后再重启'
    validate_drain_timeout || return 1
    if [[ "${3:-}" == rejoin ]]; then
        inspect_rejoining_main "$version"
        status=$?
        if [[ "$status" == 0 ]]; then
            return 0
        elif [[ "$status" != 1 ]]; then
            record_rollout "$version" "$LOG_MODE" '' '' 2 '主实例恢复未确认，保持候选实例接流'
            return 2
        fi
    fi
    state=$(systemctl show "$GATEWAY" -p ActiveState --value) || return 1
    if [[ "${3:-}" == rejoin && -z "$previous_generation" && "$state" == active ]]; then
        return 2
    fi
    if [[ "$target" == new && ( "$state" == inactive || "$state" == failed ) ]]; then
        # 上次已经切走但主服务没能起来：没有旧进程要停，只尝试恢复启动。
        local pid
        pid=$(systemctl show "$GATEWAY" -p MainPID --value) && [[ "$pid" == 0 ]] || return 1
        verify_handoff_state "$pointing" "$expected_route"
    else
        stamp=$(date +%s) || return 1
        if [[ "$state" != active ]] || ! drain_main "$target" "$previous_generation"; then
            resume_main_if_owned
            record_rollout "$version" "$LOG_MODE" '' '' 2 '主实例在途未排空或准入状态未确认'
            printf '!! 无法确认主实例已排空，保留当前服务。\n' >&2
            return 2
        fi
        if [[ "$target" == new ]]; then
            systemctl stop "$GATEWAY" || die '停旧实例失败，保留候选实例'
        else
            systemctl restart "$GATEWAY" || die '重启网关失败'
        fi
        MAIN_DRAIN_GENERATION=''
        verify_clean_stop "$GATEWAY" 主实例 "$stamp" || clean=0
    fi
    if [[ "$target" == new ]] && ! systemctl start "$GATEWAY"; then
        printf '   修好后重跑本脚本，不要先停掉 %s。\n' "$HELPER" >&2
        die '主实例启动失败（线上仍由候选实例服务）'
    fi
    if [[ "$clean" != 1 ]]; then
        record_rollout "$version" "$LOG_MODE" '' '' 2 '主实例退出未确认或在途请求被截断'
        return 2
    fi
    for _ in $(seq 1 40); do
        sleep 1.5
        if serving_release 7866 "$version"; then
            relay_forwarding || die '主实例恢复后中继转发未确认，保留当前路由'
            verify_handoff_state "$pointing" "$expected_route"
            return 0
        fi
    done
    die "重启后仍未确认主实例 v$version 就绪，保持当前路由"
}

check_pages() {
    step '页面与就绪探针'
    local url code failed=0
    for url in / /portal/ /keys/ /dashboard/ /members/; do
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://zhihui.kaogong.art$url" 2>/dev/null) || code=000
        printf '   %-12s %s\n' "$url" "$code"
        if [ "$code" != 200 ]; then
            printf '   ^^ 这个页面不是 200\n' >&2
            failed=1
        fi
    done
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:7866/readyz 2>/dev/null) || code=000
    printf '   readyz       %s\n' "$code"
    [ "$code" = 200 ] || failed=1
    return "$failed"
}

rollout_blue_green() {
    local version="${1#v}" before total failures
    before=$(db_scalar 'select ifnull(max(rowid),0) from request_outcomes;') || before=''
    case "$before" in
        ''|*[!0-9]*) die "读不到请求终态表（$DB），无法证明本次发版零中断";;
    esac

    # 首次切换需要一次切出、一次切回。重试时若已切出，只预留切回的代次。
    # 在启动或回收任何实例之前确认余量，写入时 route_switch 还会再次核对。
    local mode=initial
    if [[ "${expected_route:-}" == new:* ]]; then
        (( ${expected_route#*:} < 999999999999999999 )) || die '路由代次不足以切回主实例'
        mode=rejoin
    elif [[ "${expected_route:-}" == old:* ]]; then
        (( ${expected_route#*:} < 999999999999999998 )) || die '路由代次不足以完成蓝绿交接'
    fi

    # 候选实例先起来并一直留着 —— 这次不是用它做检查，而是让它真的接流量。
    # 起不来就没有第二个实例可切，返回 3 让调用方退回普通发布（不在这里 die：
    # 「这台机器没有候选实例」不该让发版失败）。
    prestart_candidate "$version" 1 || return 3

    if [[ "$mode" == initial ]]; then
        step '把中继流量切到候选实例'
        route_switch new
    fi
    restart_drained_gateway "$version" new "$mode" || return "$?"

    step '主实例已就绪，把流量切回来'
    route_switch old
    # 切回来之后，候选实例上还留着切流前接下的请求（SSE 可以跑几分钟）。
    # 以前这里是 sleep 1 然后 stop —— 判据是「等了一秒」，不是「在途跑完了」。
    step '等候选实例的在途请求跑完再停'
    if ! retire_candidate; then
        # 排空前失败时保留服务。若已经停过但日志或退出结果异常，也不能重复停机。
        record_rollout "$version" '蓝绿' '' '' 2 '候选实例在途未排空或退出未确认'
        printf '\n!! 候选实例未确认安全退出，发布失败（退出码 2）。\n' >&2
        printf '   请检查路由、在途计数和停止日志。仍在运行的候选实例会保留，待排空后可重跑发布。\n' >&2
        return 2
    fi

    # 最后几条终态的落库是请求结束时写的，留 2 秒再数。
    sleep 2
    total=$(db_scalar "select count(*) from request_outcomes where rowid > $before;") || total=''
    case "$total" in ''|*[!0-9]*)
        record_rollout "$version" '蓝绿' '' '' 2 '无法读取发布窗口请求数'
        return 2;; esac
    failures=$(db_scalar "select count(*) from request_outcomes where rowid > $before and http_status >= 500;") || failures=''
    case "$failures" in ''|*[!0-9]*)
        record_rollout "$version" '蓝绿' "$total" '' 2 '无法读取发布窗口失败数'
        return 2;; esac

    step '发布窗口内的流量（按网关自己的请求终态）'
    printf '   请求 %s 条，5xx %s 条\n' "$total" "$failures"
    if [ "$failures" -eq 0 ]; then
        if [ "$total" -gt 0 ]; then
            printf '   —— 已记录请求中未发现 5xx；入口失败和在途长流仍需独立证据\n'
        else
            printf '   —— 窗口内 0 条请求：不能据此宣称零中断\n'
        fi
    else
        printf '   明细：\n'
        db_rows "select datetime(ts,'unixepoch','+8 hours'), method, endpoint, http_status, coalesce(error_stage,'')
                 from request_outcomes where rowid > $before and http_status >= 500
                 order by rowid limit 10;" | sed 's/^/     /'
    fi

    # 页面/readyz 是发布门禁，不得在它们执行之前写一条成功记录。
    check_pages
    local checks_status=$?
    if [ "$checks_status" -ne 0 ]; then
        record_rollout "$version" '蓝绿' "$total" "$failures" 2 '页面或 readyz 检查失败'
        return 2
    fi
    if [ "$failures" -eq 0 ]; then
        record_rollout "$version" '蓝绿' "$total" "$failures" 0 '窗口内零 5xx'
    else
        record_rollout "$version" '蓝绿' "$total" "$failures" 2 '窗口内有 5xx'
    fi
    [ "$failures" -eq 0 ] || return 2
    return 0
}

main() {
    local version='' relay_changed=0 check_only=0 blue_green=1 arg
    # 站点配置是 0600 root，重启服务也要 root。所以整个脚本按 root 跑，
    # 不做"只读模式降级"—— 半套检查比没有检查更容易误导。
    #
    # 这段放在 main 里而不是文件顶层：测试要 source 本文件来单独跑
    # `retire_candidate` 这类函数（假的 systemctl/journalctl），source 不该要求 root。
    if [ "$(id -u)" -ne 0 ]; then
        printf '需要 root（要读 0600 的 nginx 配置、要重启服务）：请用 sudo 运行\n' >&2
        exit 1
    fi
    trap on_exit EXIT
    trap 'rollout_interrupted 129' HUP
    trap 'rollout_interrupted 130' INT
    trap 'rollout_interrupted 143' TERM
    STARTED_AT=$(date '+%Y-%m-%dT%H:%M:%S%z')
    for arg in "$@"; do
        case "$arg" in
            --check) check_only=1 ;;
            --relay-changed) relay_changed=1 ;;
            --blue-green) blue_green=1 ;;
            --no-blue-green) blue_green=0 ;;
            -*) die "未知参数：$arg" ;;
            *) version="$arg" ;;
        esac
    done
    # 供 EXIT 兜底记录用：中途 die 时也要能写清「哪个版本、哪种方式」。
    CHECK_ONLY="$check_only"
    LOG_VERSION="${version#v}"
    if [ "$blue_green" = 1 ]; then LOG_MODE='蓝绿'; else LOG_MODE='重启'; fi

    check_prereqs
    if [ "$check_only" = 1 ]; then
        step '发布指针'
        printf '   current -> %s\n' "$(current_release || echo '(无法解析)')"
        # --check 也跑配置校验：这是只读的，而且正是「体检」该报的东西。
        verify_runtime_config
        step '体检通过，未做任何改动'
        return 0
    fi

    [ -n "$version" ] || die '用法：rollout-rolling.sh <版本号> [--check|--relay-changed]'
    validate_drain_timeout || die '排空超时配置无效，未变更服务'
    local pointing expected_route
    pointing=$(current_release) || die '无法解析发布指针，已中止发布'
    [[ "$pointing" == "v${version#v}" ]] || die "发布指针还是 $pointing，请先 release.py activate $version"
    printf '\n   ok 发布指针已指向 %s\n' "$pointing"
    expected_route=$(candidate_route) || die '无法确认中继路由，已中止发布'
    if [[ "$expected_route" == new:* && ( "$relay_changed" = 1 || "$blue_green" != 1 ) ]]; then
        die '候选实例仍在接流，请先按原版本恢复蓝绿交接，暂缓中继维护和普通重启'
    fi

    if [ "$relay_changed" = 1 ]; then
        restart_relay
    else
        step '跳过中继重启（中继代码未变）'
        printf '   中继代码有改动时请加 --relay-changed，否则它会继续跑旧代码，\n'
        printf '   而旧代码没有空窗重试 —— 那样这次发布仍会打断在途调用。\n'
    fi

    # 平滑维护入口内部已持有发布锁，待其返回后再加锁，覆盖路由检查、切换和停机。
    exec 9>>/run/zh-release.lock || die '无法打开发布锁'
    flock -n 9 || die '已有发布正在执行，保留当前服务并中止发布'

    # 等锁或中继维护期间可能有另一轮发布完成。路由切回原目标也会推进 epoch。
    verify_handoff_state "$pointing" "$expected_route"

    # 重启前先确认这一版能接受当前配置 —— 2026-11-23 那次 8 分钟崩溃重启
    # 就是这一步的缺失造成的。检查在重启之前，所以失败时服务仍在跑旧代码。
    verify_runtime_config

    if [ "$blue_green" = 1 ]; then
        # 蓝绿：候选实例先接推理流量，再排空、重启主实例，确认就绪后切回来。
        rollout_blue_green "$version"
        local status=$?
        if [ "$status" -ne 3 ]; then
            step '完成'
            [ "$status" -eq 0 ] && printf '   v%s 已上线（蓝绿切换，重启期间流量在候选实例上）\n' "${version#v}"
            return "$status"
        fi
        printf '   改用重启方式发布。\n'
        LOG_MODE='重启'
    fi

    # 再往前一步：真的起一次。配置校验只看静态契约，起不来只有真启动才知道；
    # 这一步失败时线上还在跑旧代码，代价只有几秒的 CPU。
    prestart_candidate "$version"

    verify_handoff_state "$pointing" "$expected_route"
    restart_gateway "$version"
    local status=$?

    step '完成'
    [ "$status" -eq 0 ] && printf '   v%s 已上线，必需页面与就绪检查通过（不代表已证明零中断）\n' "${version#v}"
    return "$status"
}

# 只有直接执行才进 main：`source deploy/rollout-rolling.sh` 只取函数定义，
# 供测试在假 systemctl/journalctl 下单独跑排空判据。
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
