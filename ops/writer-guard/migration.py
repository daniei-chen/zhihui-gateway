"""Durable first-writer migration controller; host effects remain explicit.

No CLI and no implicit production paths: a reviewed host adapter must provide
publication/backup ownership, ingress fencing and complete process quiescence.
Recovery repeats the safe fence/drain/stop sequence, never restores old data or
automatically launches an incompatible predecessor.
"""
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

from state_guard import Capabilities, Rejected, _json
from launch_guard import protected

_LABEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')
PHASES = {'prepared', 'fencing', 'fenced', 'draining', 'drained', 'stopping',
          'stopped', 'floor-pending', 'floor-persisted', 'pointing', 'pointed',
          'starting', 'started', 'checking-ready', 'ready', 'resuming', 'complete', 'failed',
          'rolling-floor-pending', 'rolling-floor-persisted', 'rolling-pointing',
          'rolling-pointed', 'rolling-helper-starting', 'rolling-helper-started',
          'rolling-helper-checking', 'rolling-helper-ready', 'rolling-routing-helper',
          'rolling-routed-helper', 'rolling-fencing', 'rolling-fenced',
          'rolling-draining', 'rolling-drained', 'rolling-stopping-primary',
          'rolling-stopped-primary', 'rolling-main-starting', 'rolling-main-started',
          'rolling-main-checking', 'rolling-main-ready', 'rolling-routing-main',
          'rolling-routed-main', 'rolling-helper-stopping', 'rolling-helper-stopped'}


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


class Journal:
    def __init__(self, paths, authority, transaction=None):
        self.paths, self.authority = paths, authority
        self.transaction = transaction
        self.current_path = paths.floor.parent / 'current-transaction.json'
        self.binding_witness = paths.floor.parent / 'current-transaction-initialized.json'
        self.root = paths.floor.parent / 'migration'
        if transaction is not None:
            if type(transaction) is not str or not _LABEL.fullmatch(transaction):
                raise Rejected('invalid isolated migration transaction')
            self.root = paths.floor.parent / 'transactions' / transaction
        self.path = self.root / 'active.json'

    def _authorized(self, permit):
        if self.authority.validate(permit) is not None:
            raise Rejected('publication and backup authority must raise on failure')

    def _read(self, path):
        protected(path, self.paths)
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 16384
                    or os.name == 'posix' and stat.S_IMODE(info.st_mode) != 0o600
                    or (info.st_dev, info.st_ino) != (path.stat().st_dev, path.stat().st_ino)):
                raise Rejected('unsafe migration journal')
            raw = handle.read(16385)
        if len(raw) > 16384:
            raise Rejected('oversized migration journal')
        return raw

    def _atomic(self, path, raw, *, create_only=False):
        protected(path.parent, self.paths, directory=True)
        temporary = path.with_name('.migration-' + secrets.token_hex(16) + '.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if create_only:
                # Link the fully synced file without replacing a concurrent
                # publisher's entry. Drop the temporary name before readback.
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    raise Rejected('migration binding already exists') from None
                temporary.unlink()
            else:
                os.replace(temporary, path)
            if os.name == 'posix':
                dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        finally:
            if temporary.exists():
                temporary.unlink()

    def load(self, permit):
        self._authorized(permit)
        witness = _json(self._read(self.root / 'initialized.json'), 'migration initialization')
        value = _json(self._read(self.path), 'migration journal')
        required = {'schema', 'version', 'transaction', 'epoch', 'phase', 'candidate',
                    'candidate_sha256', 'predecessor', 'predecessor_sha256', 'failure',
                    'compensation_confirmed'}
        valid_keys = (required, required | {'mode'})
        if (type(value) is not dict or set(value) not in valid_keys
                or value['schema'] != 'zhihui.writer-migration' or type(value['version']) is not int
                or value['version'] not in (1, 2) or type(value['epoch']) is not int or value['epoch'] < 1
                or value['phase'] not in PHASES or type(value['compensation_confirmed']) is not bool
                or value['failure'] not in (None, 'effect-or-persistence-unconfirmed')
                or any(type(value[k]) is not str or not _LABEL.fullmatch(value[k])
                       for k in ('transaction', 'candidate', 'predecessor'))
                or any(type(value[k]) is not str or not _SHA.fullmatch(value[k])
                       for k in ('candidate_sha256', 'predecessor_sha256'))):
            raise Rejected('invalid migration journal contract')
        if value['version'] == 1 and 'mode' in value:
            raise Rejected('legacy migration journal has unexpected mode')
        if value['version'] == 2 and (value.get('mode') not in ('fenced', 'rolling')):
            raise Rejected('invalid migration mode')
        if witness != {'schema': 'zhihui.migration-initialized', 'transaction': value['transaction']}:
            raise Rejected('migration initialization identity mismatch')
        if self.transaction is not None and value['transaction'] != self.transaction:
            raise Rejected('migration transaction differs from directory')
        return value

    def _binding(self, record):
        return {'schema': 'zhihui.current-migration', 'transaction': record['transaction'],
                'journal': 'first' if self.transaction is None else 'named',
                'candidate': record['candidate'], 'candidate_sha256': record['candidate_sha256'],
                'mode': record.get('mode', 'fenced')}

    def _check_witness(self, permit, *, absent=False):
        self._authorized(permit)
        if absent:
            try:
                self.binding_witness.lstat()
            except FileNotFoundError:
                return
            raise Rejected('current migration binding is missing after initialization')
        if self._read(self.binding_witness) != canonical({'schema': 'zhihui.current-migration-initialized'}):
            raise Rejected('invalid current migration witness')

    def initialize_binding(self, permit, record):
        # A crash between these two durable writes requires inspection. Never
        # mistake loss of a modern pointer for an unbound legacy installation.
        self._check_witness(permit, absent=True)
        self._atomic(self.binding_witness, canonical({'schema': 'zhihui.current-migration-initialized'}),
                     create_only=True)
        self._check_witness(permit)
        self._atomic(self.current_path, canonical(self._binding(record)), create_only=True)

    def require_current(self, permit, record):
        self._authorized(permit)
        self._check_witness(permit)
        if _json(self._read(self.current_path), 'current migration') != self._binding(record):
            raise Rejected('migration has been superseded')

    def _history(self):
        """Yield initialized migration directories, including partial writes."""
        state = self.paths.floor.parent
        protected(state, self.paths, directory=True)
        first = Journal(self.paths, self.authority)
        if first.root.exists() or first.root.is_symlink():
            protected(first.root, self.paths, directory=True)
            if first.path.exists() or (first.root / 'initialized.json').exists():
                yield first
        named = state / 'transactions'
        if not named.exists() and not named.is_symlink():
            return
        protected(named, self.paths, directory=True)
        for directory in named.iterdir():
            protected(directory, self.paths, directory=True)
            if any((directory / name).exists() or (directory / name).is_symlink()
                   for name in ('active.json', 'initialized.json')):
                yield Journal(self.paths, self.authority, directory.name)

    def previous_completion(self, permit, *, preparing=False):
        """Only a completed first install or named migration can be superseded."""
        self._authorized(permit)
        try:
            self.current_path.lstat()
        except FileNotFoundError:
            self._check_witness(permit, absent=True)
            if any(not preparing or item.root != self.root for item in self._history()):
                raise Rejected('migration history requires explicit adoption')
            return None
        self._check_witness(permit)
        binding = _json(self._read(self.current_path), 'current migration')
        if type(binding) is not dict or type(binding.get('transaction')) is not str:
            raise Rejected('invalid current transaction binding')
        if binding.get('journal') not in ('first', 'named'):
            raise Rejected('current migration journal identity is missing')
        previous = Journal(self.paths, self.authority,
                           binding['transaction'] if binding['journal'] == 'named' else None)
        record = previous.load(permit)
        if (binding != previous._binding(record) or record['phase'] != 'complete'
                or record['failure'] is not None or record['compensation_confirmed']):
            raise Rejected('current migration must be recovered before preparation')
        return binding

    def check_prepare(self, permit, transaction):
        """Reserve names across both stores before gate installation or preflight."""
        self._authorized(permit)
        if (type(transaction) is not str or not _LABEL.fullmatch(transaction)
                or self.transaction is not None and self.transaction != transaction):
            raise Rejected('invalid migration transaction')
        previous = self.previous_completion(permit)
        for item in self._history():
            if item.transaction == transaction or (item.transaction is None and (
                    self.transaction is None or item.load(permit)['transaction'] == transaction)):
                raise Rejected('migration transaction name already used')
        return previous

    def create(self, permit, transaction, candidate, predecessor, *, mode='fenced'):
        previous = self.check_prepare(permit, transaction)
        protected(self.paths.floor.parent, self.paths, directory=True)
        if self.root.parent != self.paths.floor.parent:
            if not self.root.parent.exists():
                self.root.parent.mkdir(mode=0o700)
            protected(self.root.parent, self.paths, directory=True)
        if not self.root.exists():
            self.root.mkdir(mode=0o700)
        protected(self.root, self.paths, directory=True)
        if self.path.exists() or self.path.is_symlink():
            raise Rejected('active migration must be recovered or explicitly archived')
        witness = self.root / 'initialized.json'
        if witness.exists() or witness.is_symlink():
            raise Rejected('migration history missing; never silently restart')
        fd = os.open(witness, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(canonical({'schema': 'zhihui.migration-initialized', 'transaction': transaction}))
            handle.flush()
            os.fsync(handle.fileno())
        if mode not in ('fenced', 'rolling'):
            raise Rejected('invalid migration mode')
        value = {'schema': 'zhihui.writer-migration', 'version': 2, 'transaction': transaction,
                 'epoch': 1, 'phase': 'prepared', 'candidate': candidate.release_id,
                 'candidate_sha256': candidate.manifest_sha256, 'predecessor': predecessor.release_id,
                 'predecessor_sha256': predecessor.manifest_sha256,
                 'failure': None, 'compensation_confirmed': False, 'mode': mode}
        self._atomic(self.path, canonical(value))
        prepared = self.load(permit)
        if self.previous_completion(permit, preparing=True) != previous:
            raise Rejected('current migration changed during preparation')
        if previous is None:
            self.initialize_binding(permit, prepared)
        else:
            self._atomic(self.current_path, canonical(self._binding(prepared)))
        self.require_current(permit, prepared)
        return prepared

    def save(self, permit, expected, phase, **changes):
        self._authorized(permit)
        if phase not in PHASES or set(changes) - {'failure', 'compensation_confirmed'}:
            raise Rejected('invalid migration transition')
        if self.load(permit) != expected:
            raise Rejected('migration journal compare-and-swap conflict')
        value = {**expected, **changes, 'epoch': expected['epoch'] + 1, 'phase': phase}
        self._atomic(self.path, canonical(value))
        self._timing(phase)
        return self.load(permit)

    def _timing(self, phase):
        """把每次阶段切换的时间点追加到 `writer-state/phase-timing.log`。

        升级时长以前只能靠猜：事务 journal 只留最后一次快照，systemd 日志只记
        服务启停，中间十几个阶段各花多久没人知道 —— 我因此把一次 8 分钟的
        release 目录构建误判成"续接阶段变慢"。这个文件只追加、不轮转，一行一个
        时间点，专门用来回答"这次升级的时间花在哪"。
        """
        try:
            line = '%s %s %s\n' % (time.strftime('%Y-%m-%dT%H:%M:%S'),
                                   self.root.name, phase)
            with open(self.paths.floor.parent / 'phase-timing.log', 'a') as handle:
                handle.write(line)
        except OSError:
            pass  # 计时只是诊断信息，绝不能让迁移本身失败


class Controller:
    def __init__(self, guard, runtime_lock, journal, host, *, first_install=None):
        if guard.lock is not runtime_lock or guard.paths != journal.paths:
            raise Rejected('migration authorities do not match')
        self.guard, self.lock, self.journal, self.host = guard, runtime_lock, journal, host
        if first_install is not None and (first_install.guard is not guard or first_install.journal is not journal):
            raise Rejected('first installation authorities do not match')
        self.first_install = first_install

    @staticmethod
    def _effect(call, *args):
        if call(*args) is not None:
            raise Rejected('host effects must verify completion or raise')

    def _release(self, record, name):
        release = self.guard.inspect_release(self.guard.paths.releases / record[name])
        if release.manifest_sha256 != record[name + '_sha256']:
            raise Rejected('bound release identity drift')
        return release

    def check_predecessor(self, authority, transaction):
        previous = self.journal.check_prepare(authority, transaction)
        selected = self.host.current_release()
        predecessor = self.guard.inspect_release(selected)
        if previous is not None and (
                selected != self.guard.paths.releases / previous['candidate']
                or predecessor.root != selected
                or predecessor.release_id != previous['candidate']
                or predecessor.manifest_sha256 != previous['candidate_sha256']):
            raise Rejected('selected predecessor differs from completed migration')
        return predecessor

    def prepare(self, authority, transaction, candidate_root):
        predecessor = self.check_predecessor(authority, transaction)
        candidate = self.guard.inspect_release(candidate_root)
        if self.first_install is None:
            floor = self.guard.load_floor()
            if not candidate.capabilities.covers(floor.capabilities):
                raise Rejected('candidate below retained writer floor')
        self._effect(self.host.preflight, candidate, predecessor, self.first_install is None)
        if self.first_install is not None:
            self.first_install.prepare(authority, transaction, candidate, predecessor)
        mode = self.host.migration_mode() if self.first_install is None else 'fenced'
        return self.journal.create(authority, transaction, candidate, predecessor, mode=mode)

    def _run_rolling(self, authority, record, candidate):
        """Run a helper-backed handoff with the relay kept available.

        The predecessor remains on 7866 until the candidate helper is ready
        and the relay route has moved to 7865.  Only then is the predecessor
        fenced and drained.  The final primary starts on 7866, the route moves
        back, and the helper is retired.  Each externally visible step has its
        own durable phase so a crash resumes from an inspected state instead
        of blindly repeating an accepted request.
        """
        try:
            if record.get('failure') and not record['compensation_confirmed']:
                # No retirement action may run until the failed fence is restored.
                self._effect(self.host.fence, record)
                record = self.journal.save(authority, record, record['phase'],
                                           compensation_confirmed=True)
            if record['phase'] in ('prepared', 'rolling-floor-pending'):
                if record['phase'] == 'prepared':
                    record = self.journal.save(authority, record, 'rolling-floor-pending')
                # The old primary retains the shared runtime lease while its
                # code is serving.  Rolling mode only admits exact capability
                # matches, so the persisted floor is already sufficient and
                # does not need an exclusive advance here.
                with self.lock.acquire() as permit:
                    self.journal._authorized(authority)
                    candidate = self._release(record, 'candidate')
                    observed = self.guard.observe(permit)
                    floor = self.guard.load_floor()
                    self.guard.require_launch(candidate, observed, floor)
                    if candidate.capabilities != floor.capabilities:
                        raise Rejected('rolling migration requires exact writer capabilities')
                    record = self.journal.save(authority, record, 'rolling-floor-persisted')
                    record = self.journal.save(authority, record, 'rolling-pointing')
                    self._effect(self.host.point_rolling, record, candidate)
                    self.lock.validate(permit, exclusive=False)
                    record = self.journal.save(authority, record, 'rolling-pointed')

            if record['phase'] in ('rolling-floor-persisted', 'rolling-pointing'):
                if record['phase'] == 'rolling-floor-persisted':
                    record = self.journal.save(authority, record, 'rolling-pointing')
                with self.lock.acquire() as permit:
                    self._effect(self.host.point_rolling, record, candidate)
                    self.lock.validate(permit, exclusive=False)
                    record = self.journal.save(authority, record, 'rolling-pointed')

            if record['phase'] in ('rolling-pointed', 'rolling-helper-starting'):
                if record['phase'] == 'rolling-pointed':
                    record = self.journal.save(authority, record, 'rolling-helper-starting')
                self._effect(self.host.start_helper, record, candidate)
                record = self.journal.save(authority, record, 'rolling-helper-started')

            if record['phase'] in ('rolling-helper-started', 'rolling-helper-checking'):
                if record['phase'] == 'rolling-helper-started':
                    record = self.journal.save(authority, record, 'rolling-helper-checking')
                # `helper_ready` 的成功结果是候选进程身份，不是 None。把它交给
                # `_effect`（要求 call 返回 None）会在**已经确认就绪之后**抛
                # "host effects must verify completion or raise"，把一次成功的
                # 切换判成失败并触发围栏。这里直接校验返回值必须存在。
                if self.host.helper_ready(record, candidate) is None:
                    raise Rejected('helper readiness returned no process identity')
                record = self.journal.save(authority, record, 'rolling-helper-ready')

            if record['phase'] in ('rolling-helper-ready', 'rolling-routing-helper'):
                if record['phase'] == 'rolling-helper-ready':
                    record = self.journal.save(authority, record, 'rolling-routing-helper')
                self._effect(self.host.route_helper, record, candidate)
                record = self.journal.save(authority, record, 'rolling-routed-helper')

            if record['phase'] in ('rolling-routed-helper', 'rolling-fencing'):
                if record['phase'] == 'rolling-routed-helper':
                    record = self.journal.save(authority, record, 'rolling-fencing')
                self._effect(self.host.fence, record)
                record = self.journal.save(authority, record, 'rolling-fenced')

            if record['phase'] in ('rolling-fenced', 'rolling-draining'):
                if record['phase'] == 'rolling-fenced':
                    record = self.journal.save(authority, record, 'rolling-draining')
                self._effect(self.host.drain_old, record)
                record = self.journal.save(authority, record, 'rolling-drained')

            if record['phase'] in ('rolling-drained', 'rolling-stopping-primary'):
                if record['phase'] == 'rolling-drained':
                    record = self.journal.save(authority, record, 'rolling-stopping-primary')
                self._effect(self.host.stop_primary_rolling, record, candidate)
                record = self.journal.save(authority, record, 'rolling-stopped-primary')

            if record['phase'] in ('rolling-main-started', 'rolling-main-checking',
                                   'rolling-main-ready', 'rolling-routing-main'):
                # A newly constructed controller can find the previously
                # started candidate gone. Never replay an in-progress start.
                if self.host.primary_restart_required(record, candidate):
                    record = self.journal.save(authority, record, 'rolling-main-starting')

            if record['phase'] in ('rolling-stopped-primary', 'rolling-main-starting'):
                if record['phase'] == 'rolling-stopped-primary':
                    record = self.journal.save(authority, record, 'rolling-main-starting')
                self._effect(self.host.start, record, candidate)
                record = self.journal.save(authority, record, 'rolling-main-started')

            if record['phase'] in ('rolling-main-started', 'rolling-main-checking'):
                if record['phase'] == 'rolling-main-started':
                    record = self.journal.save(authority, record, 'rolling-main-checking')
                self._effect(self.host.ready, record, candidate)
                record = self.journal.save(authority, record, 'rolling-main-ready')

            if record['phase'] in ('rolling-main-ready', 'rolling-routing-main'):
                if record['phase'] == 'rolling-main-ready':
                    record = self.journal.save(authority, record, 'rolling-routing-main')
                self._effect(self.host.route_main, record, candidate)
                record = self.journal.save(authority, record, 'rolling-routed-main')

            if record['phase'] in ('rolling-routed-main', 'rolling-helper-stopping'):
                if record['phase'] == 'rolling-routed-main':
                    record = self.journal.save(authority, record, 'rolling-helper-stopping')
                self._effect(self.host.stop_helper, record, candidate)
                record = self.journal.save(authority, record, 'rolling-helper-stopped')

            if record['phase'] != 'rolling-helper-stopped':
                # A previous resume may already have dispatched reconciliation.
                # Recreating its start gate during compensation is not a receipt.
                if record['phase'] == 'resuming':
                    raise Rejected('scheduled reconciliation outcome requires inspection')
                raise Rejected('rolling helper retirement has not been confirmed')
            record = self.journal.save(authority, record, 'resuming')
            self._effect(self.host.resume, record, candidate)
            self._effect(self.host.verify_complete, record, candidate)
            return self.journal.save(authority, record, 'complete', failure=None,
                                     compensation_confirmed=False)
        except BaseException:
            confirmed = False
            try:
                self.journal._authorized(authority)
                # Fail closed at the public fence.  If the helper is already
                # the only live generation, the retained transaction records
                # that fact for an operator instead of starting old code.
                self._effect(self.host.fence, record)
                confirmed = True
            except BaseException:
                pass
            try:
                latest = self.journal.load(authority)
                # A rename may have succeeded before a directory fsync failed.
                # Resume only steps which revalidate both generations on entry.
                phase = latest['phase']
                if phase not in ('rolling-stopping-primary', 'rolling-stopped-primary',
                                 'rolling-main-starting',
                                 'rolling-main-started', 'rolling-main-checking',
                                 'rolling-main-ready', 'rolling-routing-main',
                                 'rolling-routed-main', 'rolling-helper-stopping',
                                 'rolling-helper-stopped'):
                    phase = 'failed'
                self.journal.save(authority, latest, phase,
                                  failure='effect-or-persistence-unconfirmed',
                                  compensation_confirmed=confirmed)
            except BaseException:
                pass
            raise

    def adopt_complete(self, authority, *, restore_helper=False):
        """Bind an explicitly selected, verified legacy release once under both locks."""
        journal = self.journal
        journal._authorized(authority)
        if journal.transaction is None:
            raise Rejected('explicit named transaction required')

        def check_history():
            journal._authorized(authority)
            journal._check_witness(authority, absent=True)
            if journal.current_path.exists() or journal.current_path.is_symlink():
                raise Rejected('current migration already bound')
            records = {}
            for item in journal._history():
                value = item.load(authority)
                completed = (value['phase'] == 'complete' and value['failure'] is None
                             and not value['compensation_confirmed'])
                compensated = (value['phase'] == 'failed' and value['failure'] is not None
                               and value['compensation_confirmed'])
                if not (completed or compensated):
                    raise Rejected('unfinished migration requires inspection')
                records[item.root] = value
            return records

        records = check_history()
        record = records.get(journal.root)
        if (not record or record['phase'] != 'complete' or record['failure'] is not None
                or record['compensation_confirmed']):
            raise Rejected('successful named migration required')
        if type(restore_helper) is not bool or (restore_helper and record.get('mode') != 'rolling'):
            raise Rejected('helper restoration requires explicit rolling adoption')

        def selected_release():
            release = self._release(record, 'candidate')
            if (release.release_id != record['candidate']
                    or release.root != self.guard.paths.releases / record['candidate']
                    or self.host.current_release() != release.root):
                raise Rejected('completed release is no longer selected')
            return release

        candidate = selected_release()
        if restore_helper:
            self._effect(self.host.restore_legacy_helper, record, candidate)
            if check_history() != records:
                raise Rejected('migration history changed during helper restoration')
            candidate = selected_release()
        self._effect(self.host.verify_complete, record, candidate)
        if check_history() != records:
            raise Rejected('migration history changed during adoption')
        selected_release()
        journal.initialize_binding(authority, record)
        journal.require_current(authority, record)
        return record

    def verify_complete(self, authority):
        """Check the current transaction under the publication and backup locks."""
        record = self.journal.load(authority)
        if record['phase'] != 'complete' or record['failure'] or record['compensation_confirmed']:
            raise Rejected('successful migration completion required')
        self.journal.require_current(authority, record)
        candidate = self._release(record, 'candidate')
        if self.host.current_release() != candidate.root:
            raise Rejected('completed release is no longer selected')
        self._effect(self.host.verify_complete, record, candidate)
        self.journal.require_current(authority, record)
        if self.journal.load(authority) != record or self.host.current_release() != candidate.root:
            raise Rejected('completed migration changed during verification')
        return record

    def run(self, authority):
        record = self.journal.load(authority)
        if record['phase'] == 'complete':
            return self.verify_complete(authority)
        self.journal.require_current(authority, record)
        candidate = self._release(record, 'candidate')
        if self.host.current_release() not in (
                candidate.root, self.guard.paths.releases / record['predecessor']):
            raise Rejected('release pointer changed outside migration')
        if record.get('mode', 'fenced') == 'rolling':
            return self._run_rolling(authority, record, candidate)
        try:
            if record['phase'] in ('resuming', 'failed'):
                # Legacy failures do not say whether the one-shot ran. Never
                # replay the full fenced migration on that evidence alone.
                raise Rejected('scheduled reconciliation outcome requires inspection')
            # On recovery restart from fencing, not a possibly stale persisted
            # phase. Every effect must be idempotent against its bound intent.
            for pending, done, effect in (
                    ('fencing', 'fenced', self.host.fence),
                    ('draining', 'drained', self.host.drain),
                    ('stopping', 'stopped', self.host.stop_writers)):
                record = self.journal.save(authority, record, pending)
                self._effect(effect, record)
                record = self.journal.save(authority, record, done)
            record = self.journal.save(authority, record, 'floor-pending')
            with self.lock.acquire(exclusive=True) as permit:
                self.journal._authorized(authority)
                candidate = self._release(record, 'candidate')
                observed = self.guard.observe(permit)
                if self.first_install is not None:
                    floor = self.first_install.ensure(authority, record, candidate, observed, permit)
                else:
                    floor = self.guard.advance_floor(self.guard.load_floor(), observed, candidate,
                                                      permit, record['transaction'])
                self.guard.require_launch(candidate, observed, floor)
                record = self.journal.save(authority, record, 'floor-persisted')
                record = self.journal.save(authority, record, 'pointing')
                self._effect(self.host.point, record, candidate)
                self.lock.validate(permit, exclusive=True)
                record = self.journal.save(authority, record, 'pointed')
            # Exclusive lease MUST be gone before launcher takes its shared FD.
            record = self.journal.save(authority, record, 'starting')
            self._effect(self.host.start, record, candidate)
            record = self.journal.save(authority, record, 'started')
            record = self.journal.save(authority, record, 'checking-ready')
            self._effect(self.host.ready, record, candidate)
            record = self.journal.save(authority, record, 'ready')
            record = self.journal.save(authority, record, 'resuming')
            self._effect(self.host.resume, record, candidate)
            self._effect(self.host.verify_complete, record, candidate)
            return self.journal.save(authority, record, 'complete', failure=None,
                                     compensation_confirmed=False)
        except BaseException:
            confirmed = False
            try:
                self.journal._authorized(authority)
                self._effect(self.host.fence, record)
                confirmed = True
            except BaseException:
                pass
            try:
                # Reload: a successful rename with failed directory fsync may
                # have advanced the journal even though save raised.
                latest = self.journal.load(authority)
                self.journal.save(authority, latest, 'failed',
                                  failure='effect-or-persistence-unconfirmed',
                                  compensation_confirmed=confirmed)
            except BaseException:
                pass
            raise
