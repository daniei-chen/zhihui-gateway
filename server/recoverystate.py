"""恢复包的数据根不变量（G-09 / D-12）。

**为什么单独一个模块**：`backup_application.py` 在 `import fcntl` 时就只能在 POSIX
上加载，而「根下每个文件要么进包、要么带理由排除」这条判据本身与平台无关。
放在这里才能在任何机器上直接对它做红→绿与变异验证，而不是靠「反正 CI 在 Linux 跑」。

不变量：

    STATE_ROOTS 下每个普通文件 ∈ 进包 ∪ 带理由排除

上一版（2026-11-28 之前）是 5 个硬编码文件名 + 三个**只写目录条目**的数据根，
于是 `tar -tzf` 里能看到 `manager/data` 却一个文件都没有：清单看起来覆盖了，
内容是空的。新增的状态文件默认漏掉，而备份照样报 `ok`。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from contextlib import closing
import os
from pathlib import Path
import stat
import sqlite3
import tarfile
import time

#: 数据根：`家族` + 相对该家族的目录。家族只有两个 —— 恢复包里的
#: `manager/…` 与 `gateway/…` 前缀就是这么来的。
STATE_ROOTS = (('manager', 'data'), ('gateway', 'data'), ('gateway', 'auths'),
               ('manager', 'engine/var'))

#: 显式排除：`家族` + 根内相对路径 glob + **理由**。
#: 没有理由的排除等于没排除（测试会断言理由非空）。
STATE_EXCLUSIONS = (
    ('manager', 'manager.db', '用 sqlite backup API 打一致性快照 → manager/data/manager.db'),
    ('manager', 'manager.db-wal', '与 manager.db 同源，一致性快照里由 sqlite 处理'),
    ('manager', 'manager.db-shm', '与 manager.db 同源，一致性快照里由 sqlite 处理'),
    ('manager', '*.tmp', '原子写的临时文件，随时会被 os.replace 吃掉'),
    ('manager', '*.lock', '进程锁，恢复后无意义'),
    ('manager', 'update-package.tar.gz', '更新过程中的中间包，可重新下载'),
    ('manager', 'update.log', '更新日志，恢复后可重建'),
    ('manager', 'version-check.json', '版本检查缓存，可重建'),
    ('manager', 'archives/**', '导出产物，不是运行时状态（可由恢复包本身重新生成）'),
)

#: 只有本次真的打了 paired snapshot 才排除这三项 —— 否则它们必须按默认路径进包，
#: 不然「没有门户库」的部署会把账本 spool 静默漏在包外。
PAIRED_STATE = (
    ('manager', 'user-portal.sqlite3', 'paired snapshot 里的一致性副本'),
    ('manager', 'user-portal-auths/**', 'paired snapshot 里的一致性副本'),
    ('manager', 'ledger-spool/**', 'paired snapshot 里的一致性副本'),
)

#: Known gaps remain explicit. engine/var now follows the same inventory and
#: SQLite snapshot checks as the other application state roots.
UNCOVERED_STATE_ROOTS = ()


def sqlite_state(path):
    """Recognize SQLite state without following links or blocking on a FIFO."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(descriptor, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RuntimeError('database source is not a regular file')
        header = source.read(16)
    return (header == b'SQLite format 3\0'
            or path.suffix in ('.db', '.sqlite', '.sqlite3'))


def snapshot_database(source, destination, *, maximum_bytes, timeout=900):
    """Take a pinned, bounded SQLite read snapshot while WAL writers continue.

    A paged backup without an explicit read transaction restarts on every
    concurrent commit. Pin the read view before copying so busy ledgers make
    finite progress. The transaction ends before archive compression starts.
    """
    started = time.monotonic()
    destination = Path(destination)
    source = Path(source).absolute()
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=1)) as reader:
        reader.execute('PRAGMA query_only=ON')
        reader.execute('BEGIN')
        reader.execute('SELECT rootpage FROM sqlite_master LIMIT 1').fetchall()
        page_size = reader.execute('PRAGMA page_size').fetchone()[0]
        def progress(status, remaining, total):
            if (total * page_size > maximum_bytes
                    or time.monotonic() - started >= timeout):
                raise RuntimeError('database snapshot exceeds size or time budget')
        with closing(sqlite3.connect(destination)) as writer:
            reader.backup(writer, pages=256, progress=progress, sleep=0.01)
            if writer.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('database snapshot invalid')
    destination.chmod(0o600)


def exclusion_reason(relative, family, patterns):
    """`relative` 命中哪条排除；没命中返回 `None`。"""
    for owner, pattern, reason in patterns:
        if owner != family:
            continue
        if pattern.endswith('/**'):
            prefix = pattern[:-2]
            if relative == pattern[:-3] or relative.startswith(prefix):
                return reason
        elif fnmatch.fnmatchcase(relative, pattern):
            return reason
    return None


def file_kind(mode):
    """`st_mode` 的人类可读类型，用在「无法归类」的理由里。

    只说「不是普通文件」不够：运维要能一眼看出是 FIFO 还是 socket，
    否则他去现场还得再猜一次。
    """
    for predicate, label in ((stat.S_ISFIFO, 'fifo'), (stat.S_ISSOCK, 'socket'),
                             (stat.S_ISCHR, 'char device'), (stat.S_ISBLK, 'block device'),
                             (stat.S_ISDIR, 'directory'), (stat.S_ISLNK, 'symlink')):
        if predicate(mode):
            return label
    return 'unknown'


_RECEIPT_ROOT = 'provider-events-v2'
_RECEIPT_NAME = re.compile(r'[A-Za-z0-9_.:-]{1,128}-[0-9]{2}-[0-9]{2}-(?:sending|headers|transport_unknown)\.json')
_RECEIPT_FIELDS = ('request_id', 'dispatch_id', 'rotation', 'provider_attempt', 'phase',
                   'ts', 'account_uid', 'model', 'realm', 'path', 'status')


def _in_snapshot(db, name, raw):
    """Only a matching immutable row in the copy being archived covers a receipt."""
    event = json.loads(raw)
    if (not isinstance(event, dict) or event.get('event') != 'workbuddy_provider_attempt_v2'
            or set(event) != {'event', *_RECEIPT_FIELDS}
            or not all(type(event[k]) is int for k in ('rotation', 'provider_attempt', 'ts', 'status'))
            or not all(isinstance(event[k], str) for k in ('request_id', 'dispatch_id', 'phase',
                                                           'account_uid', 'model', 'realm', 'path'))
            or name != '{dispatch_id}-{rotation:02d}-{provider_attempt:02d}-{phase}.json'.format(**event)):
        raise RuntimeError('invalid provider receipt')
    row = db.execute('SELECT ts, account_uid, model, realm, path, status, event_sha256 '
                     'FROM provider_attempt_events_v2 WHERE request_id=? AND dispatch_id=? '
                     'AND rotation=? AND provider_attempt=? AND phase=?',
                     tuple(event[k] for k in _RECEIPT_FIELDS[:5])).fetchone()
    if row is None:
        return False
    canonical = json.dumps(event, sort_keys=True, separators=(',', ':')).encode()
    if row != (*[event[k] for k in _RECEIPT_FIELDS[5:]], hashlib.sha256(canonical).hexdigest()):
        raise RuntimeError('provider receipt conflicts with snapshot')
    return True


def _receipt_files(folder):
    """Stream one directory. Do not follow links into an unrelated state tree."""
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or folder.is_symlink():
        raise RuntimeError('unsafe provider receipt directory')
    with os.scandir(folder) as children:
        for child in children:
            yield Path(child.path)


def _receipt_bytes(path):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    original = path.lstat()
    if not stat.S_ISREG(original.st_mode):
        raise RuntimeError('unsafe provider receipt file')
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(original, info)
                or info.st_size > 8192 or info.st_nlink > 2):
            raise RuntimeError('unsafe provider receipt file')
        raw = stream.read(8193)
        after = os.fstat(stream.fileno())
        if len(raw) != info.st_size or (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError('provider receipt changed while reading')
        return raw, (info.st_uid, info.st_gid)


def capture_receipts(gateway_root, snapshot, staging):
    """Stage only receipts absent from the frozen ledger. Never change the live spool.

    Read the inbox before the processed tree. If a rename races an open, the
    destination must account for that exact name before the backup can succeed.
    Rejected bytes are preserved separately and never become retry inputs.
    """
    counts = {'temporary': 0, 'in_snapshot': 0, 'staged': 0, 'rejected': 0, 'duplicates': 0}
    data = Path(gateway_root) / 'data'
    root = data / _RECEIPT_ROOT
    if data.is_symlink() or root.is_symlink():
        raise RuntimeError('unsafe provider receipt directory')
    if not root.exists():
        return [], counts
    staging = Path(staging)
    staging.mkdir(mode=0o700)
    staged, missing = [], set()
    prefix = 'gateway/data/' + _RECEIPT_ROOT + '/'

    def keep(path, raw, owners, rejected=False):
        relative = path.relative_to(root).as_posix() if rejected else path.name
        if len(staged) >= 100000:
            raise RuntimeError('provider receipt staging limit exceeded')
        target = staging / str(len(staged))
        with target.open('xb') as output:
            output.write(raw)
        staged.append((prefix + relative, target, owners))
        counts['rejected' if rejected else 'staged'] += 1

    def capture(path, inbox=False):
        if not _RECEIPT_NAME.fullmatch(path.name):
            raise RuntimeError('unexpected provider receipt filename')
        try:
            raw, owners = _receipt_bytes(path)
        except FileNotFoundError:
            if not inbox:
                raise
            missing.add(path.name)
            return
        missing.discard(path.name)
        # The filename contains the dispatch but not the request ID. Compare
        # copies before allowing the frozen ledger to cover either of them.
        digest = hashlib.sha256(raw).digest()
        inserted = seen.execute('INSERT INTO receipts VALUES (?, ?) ON CONFLICT(name) DO NOTHING',
                                (path.name, digest))
        if not inserted.rowcount:
            if seen.execute('SELECT digest FROM receipts WHERE name=?', (path.name,)).fetchone() != (digest,):
                raise RuntimeError('provider receipt conflict')
            counts['duplicates'] += 1
            return
        if _in_snapshot(db, path.name, raw):
            counts['in_snapshot'] += 1
            return
        keep(path, raw, owners)

    uri = Path(snapshot).resolve(strict=True).as_uri() + '?mode=ro'
    # Historical receipts can outnumber the files in the archive by orders of
    # magnitude. Keep the comparison index in private scratch, outside both
    # the read-only ledger and the archive. One transaction, discarded on close.
    with closing(sqlite3.connect(uri, uri=True)) as db, closing(sqlite3.connect(staging / 'seen.db')) as seen:
        db.execute('PRAGMA query_only=ON')
        seen.execute('PRAGMA cache_size=-1024')
        seen.execute('CREATE TABLE receipts(name TEXT PRIMARY KEY, digest BLOB NOT NULL) WITHOUT ROWID')
        seen.execute('BEGIN')
        for path in _receipt_files(root):
            if path.name in ('processed', 'rejected'):
                continue
            if re.fullmatch(r'\.pending-[0-9]+', path.name):
                try:
                    if not stat.S_ISREG(path.lstat().st_mode):
                        raise RuntimeError('unsafe temporary receipt')
                except FileNotFoundError:
                    pass
                counts['temporary'] += 1
                continue
            capture(path, inbox=True)
        for kind in ('processed', 'rejected'):
            folder = root / kind
            if not folder.exists() and not folder.is_symlink():
                continue
            for day in _receipt_files(folder):
                if not re.fullmatch('[0-9]{8}', day.name):
                    raise RuntimeError('unexpected provider receipt partition')
                for path in _receipt_files(day):
                    if kind == 'processed':
                        capture(path)
                    else:
                        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,180}\.json', path.name):
                            raise RuntimeError('unexpected rejected receipt filename')
                        raw, owners = _receipt_bytes(path)
                        keep(path, raw, owners, rejected=True)
                        missing.discard(path.name)
    if missing:
        raise RuntimeError('provider receipt disappeared during backup')
    return staged, counts


def _ordinary_state_paths(root, skip_receipts):
    # Prune at the root before traversal. A sorted recursive glob would retain
    # every historical receipt in memory and race the live importer again.
    for child in sorted(root.iterdir()):
        if skip_receipts and child.name == _RECEIPT_ROOT:
            if not stat.S_ISDIR(child.lstat().st_mode) or child.is_symlink():
                raise RuntimeError('unsafe provider receipt directory')
            continue
        yield child
        if not child.is_symlink() and child.is_dir():
            yield from sorted(child.rglob('*'))


def collect_state_entries(manager_root, gateway_root, paired, *, receipts_captured=False):
    """把每个数据根解析成「进包 / 带理由排除 / 无法归类」。

    返回 `(entries, excluded, unexpected)`：
    `entries` 是 `(包内路径, 源文件)`；`excluded` / `unexpected` 是
    `{'path':…, 'reason':…}` 的列表。`unexpected` 非空时调用方**必须**让备份失败：
    那意味着根下出现了无法归类的条目（符号链接，或数据根本身是链接），
    静默跳过就是这次修复要消灭的那类谎。
    """
    roots = {'manager': Path(manager_root), 'gateway': Path(gateway_root)}
    patterns = tuple(STATE_EXCLUSIONS) + (tuple(PAIRED_STATE) if paired else ())
    entries, excluded, unexpected = [], [], []
    for family, directory in STATE_ROOTS:
        root = roots[family] / directory
        if root.is_symlink():
            unexpected.append({'path': family + '/' + directory, 'reason': '数据根是符号链接'})
            continue
        if not root.is_dir():
            continue
        skip_receipts = receipts_captured and (family, directory) == ('gateway', 'data')
        for path in _ordinary_state_paths(root, skip_receipts):
            relative = path.relative_to(root).as_posix()
            name = family + '/' + directory + '/' + relative
            if path.is_symlink():
                unexpected.append({'path': name, 'reason': '符号链接'})
                continue
            if path.is_dir():
                continue
            # FIFO / socket / 设备节点**不能当普通文件收**：`open('rb')` 在 FIFO 上是
            # **阻塞**而不是异常 —— 当晚备份会一直挂住，没有异常、没有退出码，
            # 第二天只能靠人发现「备份没跑完」。挂住比失败更难发现，而备份是保护
            # 数据的那条线。所以这里按 `lstat` 判类型（不跟随链接，链接上面已经挡掉）。
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode):
                unexpected.append({'path': name,
                                   'reason': '不是普通文件（%s）' % file_kind(mode)})
                continue
            reason = exclusion_reason(relative, family, patterns)
            if reason:
                excluded.append({'path': name, 'reason': reason})
            else:
                entries.append((name, path))
    return entries, excluded, unexpected


def uncovered_roots():
    """当前已知但未覆盖的数据根，给报告/状态用。"""
    return [{'root': name, 'reason': reason} for name, reason in UNCOVERED_STATE_ROOTS]


def add_state_file(archive, name, path, *, owners=None):
    """流式写一个状态文件，返回 `(uid, gid)`。

    不能用整份读内存的写法：`admission-cohort.db` 这类文件可以很大，
    2026-11-25 那次 OOM 就是整份读进内存导致的。

    枚举那一刻判过类型，但枚举与打开之间还有窗口：那一瞬被换成 symlink 或 FIFO，
    `open` 要么跟随到别的文件、要么**在 FIFO 上阻塞**。`O_NOFOLLOW | O_NONBLOCK`
    让两种情形都变成立即报错而不是挂住，随后用 `fstat` 复核类型 —— 元数据也取自
    同一个 fd，不再二次 `stat`。
    """
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    if not stat.S_ISREG(metadata.st_mode):
        kind = file_kind(metadata.st_mode)
        os.close(descriptor)
        raise RuntimeError(
            'state file is not a regular file (%s): %s' % (kind, name))
    info = tarfile.TarInfo(name)
    info.size = metadata.st_size
    info.mode = 0o600
    info.mtime = int(metadata.st_mtime)
    info.uid, info.gid = owners or (metadata.st_uid, metadata.st_gid)
    with os.fdopen(descriptor, 'rb') as stream:
        archive.addfile(info, stream)
    return info.uid, info.gid


def empty_archive_directories(archive):
    """目录条目下没有任何文件的那些条目名。

    `add_state_directory()` 只写一行 DIRTYPE，于是 `tar -tzf` 里能看到
    `manager/data` 却一个文件都没有 ——「清单里有这个目录」不等于「内容备份了」。
    """
    members = archive.getmembers()
    files = [member.name for member in members if member.isfile()]
    return sorted({member.name for member in members if member.isdir()
                   and not any(name.startswith(member.name + '/') for name in files)})
