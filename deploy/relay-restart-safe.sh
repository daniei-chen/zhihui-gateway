#!/bin/bash
# 不停机重启转发层。
#
# 为什么需要它：转发层是独立进程，不在滚动交接范围内。uvicorn 收到 SIGTERM 后
# 走优雅关闭，会等既有连接（含 nginx 的 keep-alive 空闲连接）自然结束 —— 实测
# 从发出停止到新进程就绪有约 11 秒的窗口，那段时间所有推理请求得到 502。
#
# 先切到主服务（直连），等旧 worker 排空中继连接后才重启中继。
# 切回中继后也要等直连期间建立的 SSE 结束，后续发布才能停主服务。
#
# 前置条件：/etc/nginx/conf.d/zhihui-relay-upstream.conf 已存在，且
# 所有推理入口共用 $zhihui_relay_upstream 或 zhihui_relay。
set -euo pipefail

MAP=/etc/nginx/conf.d/zhihui-relay-upstream.conf
DIRECT=http://127.0.0.1:7866
RELAY=http://127.0.0.1:7867
UNIT=zhihui-rolling-relay.service

[ "$(id -u)" = 0 ] || { echo '中继维护需要 root 运维入口' >&2; exit 1; }
exec 9>/run/zh-release.lock
flock -n 9 || { echo '发布正在执行，请等待当前事务结束' >&2; exit 1; }
exec 8</root/backups/zhihui-v2/backup.lock
flock -n 8 || { echo '恢复备份正在执行，请等待备份结束' >&2; exit 1; }
work=$(mktemp -d /opt/zhihui-release/.relay-maintenance-XXXXXX)
trap 'rm -rf -- "$work"' EXIT

# Capture generations before reload, then prove their gateway connections have
# drained. The installed, pinned host verifier keeps unrelated DSH WebSockets
# running and refuses any unclassified socket or live gateway connection.
workers() {
    /usr/bin/python3 -I -S -B - "$1" "$work/workers.json" "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/relay_ingress_proof.py" "${2:-}" "${3:-}" <<'PY'
import hashlib, json, re, runpy, sys
from pathlib import Path
entry = Path('/opt/zhihui-release/writer-guard/migration_entry.py')
source = Path('/opt/zhihui-release/container-maintenance/maintenance.py')
for leaf in (entry, source):
    for path in (leaf, *leaf.parents):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('unsafe installed maintenance dependency')
expected = re.search(r"^MAINTENANCE_SHA = '([0-9a-f]{64})'$", entry.read_text(), re.M)
if not expected or hashlib.sha256(source.read_bytes()).hexdigest() != expected[1]:
    raise RuntimeError('installed maintenance dependency drift')
host = runpy.run_path(str(source))['Host']()
journal = Path(sys.argv[2])
if sys.argv[1] == 'capture':
    master, rows = host.workers()
    journal.write_text(json.dumps({'nginx_master': master, 'old_workers': rows}))
elif sys.argv[1] == 'drain':
    host.barrier(json.loads(journal.read_text()), timeout=600)
elif sys.argv[1] == 'proof':
    stage, port = sys.argv[4:]
    if {'relay-before': '7867', 'direct': '7866', 'relay-after': '7867'}.get(stage) != port:
        raise SystemExit('invalid relay proof stage')
    proof = Path(sys.argv[3])
    for path in (proof, *proof.parents):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('unsafe relay proof dependency')
    capture = None if stage == 'relay-before' else json.loads(journal.read_text())
    runpy.run_path(str(proof))['verify_ingress'](host, capture, int(port))
    print(f'{stage} 14/14 nginx upstream 127.0.0.1:{port}')
else:
    raise SystemExit('invalid maintenance operation')
PY
}

ingress_proof() {
    workers proof "$1" "$2"
}

# Preserve the deployed format and ownership. Limit edits to one recognized
# loopback destination, including on hosts that use an upstream keepalive pool.
test -f "$MAP" && test ! -L "$MAP" || exit 1
cp -p -- "$MAP" "$work/original"
cp -p -- "$MAP" "$work/direct"
nginx -T 2>/dev/null > "$work/nginx.dump"
/usr/bin/python3 -I -S -B - "$work" "$MAP" <<'PY'
from pathlib import Path
import re, sys

root = Path(sys.argv[1])
config = (root / 'original').read_bytes()
dump = (root / 'nginx.dump').read_bytes()
comments = re.compile(rb'#[^\r\n]*')
clean = comments.sub(lambda m: b' ' * len(m[0]), config)
active = comments.sub(b'', dump)
# A matching directive in some other include cannot prove which file we edit.
parts = re.split(rb'(?m)^# configuration file ([^\r\n]+):\r?\n', dump)
def section(path):
    matches = [body for name, body in zip(parts[1::2], parts[2::2]) if name == path.encode()]
    if len(matches) != 1:
        raise SystemExit('未找到唯一的 Nginx 配置文件段')
    return matches[0]

if section(sys.argv[2]).rstrip(b'\r\n') != config.rstrip(b'\r\n'):
    raise SystemExit('当前转发配置与 Nginx 读取的配置不同')
snippet = comments.sub(b'', section('/etc/nginx/snippets/zh-relay-inference.location.conf'))
passes = re.findall(rb'(?:^|;)\s*proxy_pass\s+([^;]+);', snippet, re.M)
if len(passes) != 1:
    raise SystemExit('推理片段必须仅有一条 proxy_pass')
target = passes[0].strip()
address = rb'127\.0\.0\.1:(7867)'
if re.fullmatch(rb'\s*upstream\s+zhihui_relay\s*\{[^{}]*\}\s*', clean):
    match = re.search(rb'(?:\{|;)\s*server\s+' + address + rb'(?=\s|;)', clean)
    if (not match or len(re.findall(rb'\bserver\s+', clean)) != 1
            or re.search(rb'\binclude\s+|\b(?:down|backup)\b', clean)
            or target != b'http://zhihui_relay'):
        raise SystemExit('无法确认唯一中继上游')
elif re.fullmatch(rb'\s*map\s+\$host\s+\$zhihui_relay_upstream\s*\{\s*default\s+http://'
                  + address + rb'\s*;\s*\}\s*', clean):
    match = re.search(address, clean)
    if target != b'$zhihui_relay_upstream':
        raise SystemExit('未找到中继变量引用')
else:
    raise SystemExit('无法识别中继配置，保留原文件')
if active.count(b':7867') != 1:
    raise SystemExit('中继配置未生效或存在其他中继端口引用')
# A non-zero worker shutdown timeout can turn a graceful reload into a hard cut.
timeouts = list(re.finditer(rb'\bworker_shutdown_timeout\b', active))
if len(timeouts) > 1 or (timeouts and not re.match(rb'\s+0(?:ms|s)?\s*;', active[timeouts[0].end():])):
    raise SystemExit('worker_shutdown_timeout 必须未配置或明确为零')
start, end = match.span(1)
(root / 'direct').write_bytes(config[:start] + b'7866' + config[end:])
PY
direct_ready() {
    local code
    code=$(curl -q -s --noproxy '*' -o /dev/null -m 5 -w '%{http_code}' "$DIRECT/readyz" 2>/dev/null) || return 1
    [ "$code" = 200 ]
}
direct_ready || { echo '主网关未就绪，中继维护未开始' >&2; exit 1; }

matches_config() {
    [[ -f "$MAP" && ! -L "$MAP" ]] && cmp -s -- "$MAP" "$1" &&
        [[ $(stat -c '%u:%g:%a' "$MAP") == "$(stat -c '%u:%g:%a' "$1")" ]]
}

replace_config() {
    local next
    next=$(mktemp "$MAP.next.XXXXXXXX")
    cp -p -- "$2" "$next"
    if ! matches_config "$1"; then
        rm -f -- "$next"
        echo '中继配置发生变化，停止维护并保留现场' >&2
        return 1
    fi
    mv -f -- "$next" "$MAP"
}

switch_to() {
    local before="$work/original" after="$work/direct"
    if [[ $1 == "$RELAY" ]]; then
        before="$work/direct"
        after="$work/original"
    fi
    replace_config "$before" "$after"
    if ! nginx -t >/dev/null 2>&1; then
        replace_config "$after" "$before"
        echo 'nginx -t 失败，已恢复磁盘配置，流量继续使用现有配置' >&2
        return 1
    fi
    if ! nginx -s reload; then
        replace_config "$after" "$before"
        nginx -t >/dev/null 2>&1 && nginx -s reload
        return 1
    fi
}

ready() {
    # 401 = 进程已经在监听并处理请求（这个端点需要认证）。
    local code
    code=$(curl -q -s --noproxy '*' -o /dev/null -m 2 -w '%{http_code}' "$RELAY/v1/models" 2>/dev/null) || return 1
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

ingress_proof relay-before 7867 || { echo '无法确认中继入口，未开始维护' >&2; exit 1; }
echo "1/4 把入站流量切到主服务（直连 $DIRECT）"
workers capture
switch_to "$DIRECT"
if ! workers drain; then
    echo '旧 nginx 代仍有连接，中继继续运行，推理入口保持直连主服务' >&2
    exit 1
fi

echo "2/4 重启 $UNIT"
matches_config "$work/direct" || { echo '排空时中继配置发生变化，停止重启' >&2; exit 1; }
if ! direct_ready; then
    echo '排空后主网关就绪检查失败，保留中继进程并中止发布' >&2
    if ready && matches_config "$work/direct"; then
        switch_to "$RELAY"
    fi
    exit 1
fi
ingress_proof direct 7866 || { echo '无法确认入口已直连，保留中继进程并中止发布' >&2; exit 1; }
direct_ready || { echo '入口核验后主网关未就绪，保持直连并保留中继进程' >&2; exit 1; }
matches_config "$work/direct" || { echo '入口核验期间配置发生变化，保留中继进程' >&2; exit 1; }
systemctl restart "$UNIT"

echo "3/4 等转发层就绪"
for _ in $(seq 1 30); do
    if ready; then break; fi
    sleep 1
done
if ! ready; then
    echo "转发层 30 秒内未就绪；入站仍直连主服务，请检查后再切回" >&2
    exit 1
fi
echo "    转发层已就绪"

echo "4/4 把入站流量交回转发层（$RELAY）"
if ! workers capture; then
    echo '无法记录直连 nginx 代，保留直连并停止发布' >&2
    exit 1
fi
switch_to "$RELAY"
# reload 只发出切换信号。旧 worker 仍可能通过 7866 直连主服务。
if ! workers drain; then
    echo '无法确认直连 nginx 代已排空，保留两端服务并停止发布' >&2
    exit 1
fi
matches_config "$work/original" || { echo '直连排空时中继配置发生变化，停止发布' >&2; exit 1; }
if ! ready; then
    echo '直连排空后中继未就绪，停止发布，请检查推理入口' >&2
    exit 1
fi
ingress_proof relay-after 7867 || { echo '无法确认入口已回到中继，保留两端服务并停止发布' >&2; exit 1; }
ready || { echo '入口核验后中继未就绪，保留两端服务并停止发布' >&2; exit 1; }
matches_config "$work/original" || { echo '入口核验期间配置发生变化，停止发布' >&2; exit 1; }
echo "完成：转发层已重启，入站已回到转发层"
