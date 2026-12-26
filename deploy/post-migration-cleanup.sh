#!/bin/bash
# 持有发布和备份锁的宿主控制器负责验收。此处不修改启动门禁或定时器。
set -uo pipefail

if [[ $# -ne 1 || ! $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}$ ]]; then
    printf '%s\n' '用法 post-migration-cleanup.sh <transaction-id>' >&2
    exit 2
fi

if ! /usr/bin/python3 -I -S -B -X pycache_prefix=/opt/zhihui-release/python-cache \
    /opt/zhihui-release/writer-guard/migration_entry.py verify-complete "$1"; then
    printf '%s\n' '收尾核验失败，请保留当前服务并核对事务、启动门禁和定时器。' >&2
    exit 1
fi
printf '%s\n' '收尾完成且全部恢复项已复核'
