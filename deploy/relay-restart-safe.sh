#!/bin/bash
# 不停机重启转发层。
#
# 为什么需要它：转发层是独立进程，不在滚动交接范围内。uvicorn 收到 SIGTERM 后
# 走优雅关闭，会等既有连接（含 nginx 的 keep-alive 空闲连接）自然结束 —— 实测
# 从发出停止到新进程就绪有约 11 秒的窗口，那段时间所有推理请求得到 502。
#
# 做法：入站流量的目标是一个 map 变量。先把变量切到主服务（直连），reload 之后
# 新连接不再经过转发层；此时重启转发层不会影响任何在途请求；就绪后再切回来。
# reload 是平滑的（旧 worker 处理完存量连接才退出），本身不产生中断。
#
# 前置条件：/etc/nginx/conf.d/zhihui-relay-upstream.conf 已存在，且
# zhihui-rolling-relay.location.conf 用的是 `proxy_pass $zhihui_relay_upstream`。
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
    /usr/bin/python3 -I -S -B - "$1" "$work/workers.json" <<'PY'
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
else:
    host.barrier(json.loads(journal.read_text()), timeout=600)
PY
}

# Every inference listener must use the same map while the relay is removed.
# A hard-coded loopback location would otherwise keep calling the stopped port.
nginx -T 2>/dev/null | /usr/bin/python3 -c '
import re, sys
text = sys.stdin.read()
if not text or re.search(r"proxy_pass\s+http://(?:127\.0\.0\.1|localhost|\[::1\]):7867(?:/|;|\s)", text):
    raise SystemExit("nginx 仍有直写中继端口的 location，请先接入统一切流变量")
'
direct_code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$DIRECT/readyz" || true)
[ "$direct_code" = 200 ] || { echo '主网关未就绪，中继维护未开始' >&2; exit 1; }

switch_to() {
    local target="$1"
    cp -a -- "$MAP" "$work/map.before"
    printf 'map $host $zhihui_relay_upstream {\n    default %s;\n}\n' "$target" > "$work/map.next"
    chmod 644 "$work/map.next"
    cp -- "$work/map.next" "$MAP.next"
    mv -f -- "$MAP.next" "$MAP"
    if ! nginx -t >/dev/null 2>&1; then
        cp -a -- "$work/map.before" "$MAP.next"
        mv -f -- "$MAP.next" "$MAP"
        echo 'nginx -t 失败，已恢复磁盘配置，流量继续使用现有配置' >&2
        return 1
    fi
    if ! nginx -s reload; then
        cp -a -- "$work/map.before" "$MAP.next"
        mv -f -- "$MAP.next" "$MAP"
        nginx -t >/dev/null 2>&1 && nginx -s reload
        return 1
    fi
}

ready() {
    # 401 = 进程已经在监听并处理请求（这个端点需要认证）。
    local code
    code=$(curl -s -o /dev/null -m 2 -w '%{http_code}' "$RELAY/v1/models" 2>/dev/null || true)
    [ "$code" = "401" ] || [ "$code" = "200" ]
}

echo "1/4 把入站流量切到主服务（直连 $DIRECT）"
workers capture
switch_to "$DIRECT"
if ! workers drain; then
    echo '旧 nginx 代仍有连接，中继继续运行，推理入口保持直连主服务' >&2
    exit 1
fi

echo "2/4 重启 $UNIT"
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
switch_to "$RELAY"
echo "完成：转发层已重启，入站已回到转发层"
