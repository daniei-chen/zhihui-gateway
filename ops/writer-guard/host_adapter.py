"""Actual fixed writer lifecycle effects, with explicit installed trust adapters.

Requires an installed tool-closure/unit verifier and coordinated frontend
publisher. Neither dependency may be a boolean or a self-declared release flag.
No CLI is exposed until the installer and first-floor initialization are bound.
"""
import json
import os
from pathlib import Path
import secrets
import stat
import time

from launch_guard import protected
from state_guard import Rejected, _json
from systemd_adapter import HELPER, MAIN, JOB, TIMER
from writer_inventory import process_identity


RELAY_ROUTE = Path('/opt/workbuddy-manager/data/relay-route.json')
RELAY_GID = 10001
RELAY_TARGETS = frozenset({'old', 'new'})


def _route_parent(route):
    route = Path(route)
    if not route.is_absolute() or '..' in route.parts:
        raise Rejected('relay route path is not fixed')
    parent = route.parent
    try:
        info = parent.lstat()
    except OSError:
        raise Rejected('relay route directory unavailable') from None
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or info.st_uid not in (0, 10001) or info.st_mode & 0o022):
        raise Rejected('relay route directory is unsafe')
    return route


def _read_route(route=RELAY_ROUTE):
    route = _route_parent(route)
    try:
        info = route.lstat()
        if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_size > 4096
                or info.st_uid not in (0, 10001) or info.st_mode & 0o022):
            raise Rejected('relay route file is unsafe')
        value = json.loads(route.read_text(encoding='utf-8'))
    except Rejected:
        raise
    except (OSError, ValueError):
        raise Rejected('relay route file is invalid') from None
    if (type(value) is not dict or set(value) != {'epoch', 'target'}
            or type(value['epoch']) is not int or value['epoch'] < 1
            or value['target'] not in RELAY_TARGETS):
        raise Rejected('relay route file is invalid')
    return value


def _switch_route(target, route=RELAY_ROUTE):
    if target not in RELAY_TARGETS:
        raise Rejected('invalid relay route target')
    route = _route_parent(route)
    current = _read_route(route) if route.exists() else {'epoch': 0, 'target': 'old'}
    if current['target'] == target:
        return current
    value = {'epoch': current['epoch'] + 1, 'target': target}
    raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
    temporary = route.with_name('.relay-route-' + secrets.token_hex(16) + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(temporary, 0, RELAY_GID)
        os.chmod(temporary, 0o640)
        os.replace(temporary, route)
        directory_fd = os.open(route.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
    return value


class Host:
    def __init__(self, guard, lock, journal, authority, permit, gate, ingress, systemd,
                 inventory, identity, maintenance_host, startup, frontend, retirement):
        self.guard, self.lock, self.journal = guard, lock, journal
        self.authority, self.permit = authority, permit
        self.gate, self.ingress, self.systemd = gate, ingress, systemd
        self.inventory, self.identity, self.http = inventory, identity, maintenance_host
        self.startup, self.frontend = startup, frontend
        self.retirement = retirement
        self.intent = journal.root / 'host.json'
        self.ready_identity = None
        self.rolling = False
        self._candidate_capabilities = None

    def owned(self):
        if self.authority.validate(self.permit) is not None:
            raise Rejected('host operation lacks publication and backup ownership')

    def current_release(self):
        pointer = self.guard.paths.releases / 'current'
        protected(pointer.parent, self.guard.paths, directory=True)
        info = pointer.lstat()
        if not stat.S_ISLNK(info.st_mode) or info.st_uid != self.guard.paths.root_uid:
            raise Rejected('protected release pointer required')
        target = pointer.resolve(strict=True)
        if target.parent != self.guard.paths.releases:
            raise Rejected('current release escapes fixed release root')
        return target

    def _load(self):
        self.owned()
        value = _json(self.journal._read(self.intent), 'writer host intent')
        required = {'schema', 'version', 'original_process', 'predecessor', 'candidate',
                    'candidate_sha256', 'timer_active', 'job_previous_pid'}
        allowed = (required, required | {'mode'})
        if (type(value) is not dict or set(value) not in allowed or value['schema'] != 'zhihui.writer-host'
                or value['version'] != 1 or type(value['timer_active']) is not bool
                or type(value['job_previous_pid']) is not int or value['job_previous_pid'] < 0
                or type(value['original_process']) is not dict
                or set(value['original_process']) != {'pid', 'starttime'}
                or any(type(v) is not int or v <= 0 for v in value['original_process'].values())):
            raise Rejected('invalid host migration intent')
        if 'mode' not in value:
            value = {**value, 'mode': 'fenced'}
        if value['mode'] not in ('fenced', 'rolling'):
            raise Rejected('invalid host migration mode')
        return value

    def _bound(self, record, candidate=None):
        value = self._load()
        record_mode = record.get('mode', 'fenced')
        if record_mode not in ('fenced', 'rolling') or value.get('mode', 'fenced') != record_mode:
            raise Rejected('host migration mode differs from journal')
        self.rolling = value.get('mode') == 'rolling'
        if any(value[k] != record[k] for k in ('candidate', 'candidate_sha256', 'predecessor')):
            raise Rejected('host intent differs from migration identity')
        if candidate is not None and (candidate.release_id != value['candidate']
                                      or candidate.manifest_sha256 != value['candidate_sha256']):
            raise Rejected('host effect candidate differs from intent')
        return value

    def preflight(self, candidate, predecessor, allow_rolling=True):
        self.owned()
        self._candidate_capabilities = candidate.capabilities
        self.startup.verify_tools()
        self.retirement.preflight(self.permit)
        if not self.journal.root.parent.exists():
            protected(self.guard.paths.floor.parent, self.guard.paths, directory=True)
            self.journal.root.parent.mkdir(mode=0o700)
        protected(self.journal.root.parent, self.guard.paths, directory=True)
        if not self.journal.root.exists():
            self.journal.root.mkdir(mode=0o700)
        protected(self.journal.root, self.guard.paths, directory=True)
        self.frontend.preflight(candidate)
        state = self.systemd.show(MAIN)
        if (state['ActiveState'] != 'active' or state['SubState'] != 'running'
                or state['KillMode'] != 'control-group' or not state['MainPID'].isdigit()
                or state['ControlGroup'] != '/system.slice/' + MAIN):
            raise Rejected('verified live predecessor required')
        identity = process_identity(self.inventory.proc, int(state['MainPID']))
        if identity is None or self.current_release() != predecessor.root:
            raise Rejected('predecessor changed during preparation')
        current_cwd = os.readlink(self.inventory.proc / str(identity['pid']) / 'cwd')
        if current_cwd not in ('/opt/workbuddy-manager', str(predecessor.root)):
            raise Rejected('predecessor source binding differs')
        rows = self.inventory.processes()
        if [r['pid'] for r in rows] != [identity['pid']]:
            raise Rejected('unknown or additional writer blocks first migration')
        self.http.listeners(identity, allow_helper=self.rolling, expected_port=7866)
        self.http.upstream()
        self.rolling = allow_rolling and self._rolling_available()
        job = self.systemd.show(JOB)
        if job['MainPID'] != '0' or job['ActiveState'] not in ('inactive', 'failed'):
            raise Rejected('scheduled writer must finish before preparation')
        timer = self.systemd.show(TIMER)
        if timer['ActiveState'] not in ('active', 'inactive'):
            raise Rejected('scheduled trigger is transitioning')
        proposed = {'schema': 'zhihui.writer-host', 'version': 1, 'original_process': identity,
                    'predecessor': predecessor.release_id, 'candidate': candidate.release_id,
                    'candidate_sha256': candidate.manifest_sha256,
                    'timer_active': timer['ActiveState'] == 'active',
                    'job_previous_pid': int(job.get('ExecMainPID', '0')),
                    'mode': 'rolling' if self.rolling else 'fenced'}
        if self.intent.exists() or self.intent.is_symlink():
            if self._load() != proposed:
                raise Rejected('previous host intent conflicts; never overwrite')
        else:
            self.journal._atomic(self.intent, (json.dumps(proposed, sort_keys=True) + '\n').encode())
        self.ingress.prepare(self.permit)

    def _rolling_available(self):
        """Return whether the host can protect the relay during a Manager cutover.

        The legacy fenced migration remains the safe fallback when the helper
        unit or relay route is absent.  Capability is derived from live host
        contracts, never from a release flag.
        """
        try:
            helper = self.systemd.show(HELPER)
            if (helper.get('LoadState') != 'loaded'
                    or helper.get('ActiveState') not in ('inactive', 'failed')):
                return False
            # The writer floor is deliberately not advanced while the old
            # process still holds the shared runtime lock.  Online handoff is
            # therefore limited to patch releases with the exact same writer
            # capabilities; capability/schema changes use the fenced path.
            if self._candidate_capabilities is None:
                return False
            if self._candidate_capabilities != self.guard.load_floor().capabilities:
                return False
            route = _read_route()
            if route['target'] != 'old':
                return False
            code, _ = self.http.http(7867, '/v1/models')
            return code in (200, 401, 403)
        except Exception:
            return False

    def migration_mode(self):
        return 'rolling' if self.rolling else 'fenced'

    def _process(self, record):
        value = self._bound(record)
        state = self.systemd.show(MAIN)
        pid = int(state['MainPID'])
        if pid == 0:
            if state['ActiveState'] not in ('inactive', 'failed'):
                raise Rejected('primary is transitioning')
            return None
        actual = process_identity(self.inventory.proc, pid)
        if actual == value['original_process']:
            if self.current_release().name != value['predecessor']:
                raise Rejected('old writer remains alive after pointer change')
            return actual
        candidate = self.guard.inspect_release(self.guard.paths.releases / value['candidate'])
        if candidate.manifest_sha256 != value['candidate_sha256']:
            raise Rejected('candidate changed during process binding')
        return self.identity.verify(pid, candidate)

    def fence(self, record):
        self._bound(record)
        self.gate.block(self.permit)
        self.gate.verify_blocked(self.permit, self.systemd.conditions)
        self.ingress.apply(self.permit, 'fenced')
        self.ingress.verify(self.permit, fenced=True)

    def drain(self, record):
        self._bound(record)
        self.ingress.verify(self.permit, fenced=True)
        identity = self._process(record)
        if identity is None:
            return
        self.http.listeners(identity, allow_helper=self.rolling, expected_port=7866)
        state = self.http.drain()
        if not state['draining']:
            self.http.drain('begin')
        deadline = time.monotonic() + 120
        while True:
            self.owned()
            if self._process(record) != identity:
                raise Rejected('primary changed while draining')
            state = self.http.drain()
            if not state['draining']:
                raise Rejected('drain state was lost')
            if state['total_in_flight'] == 0:
                return
            if time.monotonic() >= deadline:
                raise Rejected('in-flight operations did not drain; never force-stop')
            time.sleep(.25)

    def stop_writers(self, record):
        self._bound(record)
        self.ingress.verify(self.permit, fenced=True)
        self.gate.verify_blocked(self.permit, self.systemd.conditions)
        identity = self._process(record)
        if identity is not None and self.http.drain()['total_in_flight']:
            raise Rejected('requests appeared after drain')
        deadline = time.monotonic() + 90
        attempt = 0
        while True:
            attempt += 1
            try:
                self.systemd.command(['stop', TIMER])
                self.systemd.command(['stop', JOB])
                self.systemd.command(['stop', MAIN])
                self.lock.quiescence.validate(None)
                # The publication lease excludes old publishers. Retire their
                # callable paths only after draining writers, before persisting
                # a stronger floor.
                self.retirement.retire(self.permit)
                self.retirement.verify(self.permit)
                break
            except Exception as exc:
                try:
                    with open('/opt/zhihui-release/writer-state/stop-writers-retry.log', 'a') as handle:
                        handle.write('%d %s %r\n' % (attempt, time.strftime('%H:%M:%S'), exc))
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

    def _activate_pointer(self, record, candidate):
        if self.current_release() not in (candidate.root, self.guard.paths.releases / record['predecessor']):
            raise Rejected('unexpected pointer before atomic activation')
        pointer = self.guard.paths.releases / 'current'
        temporary = pointer.with_name('.writer-current-' + secrets.token_hex(16))
        try:
            temporary.symlink_to(candidate.release_id, target_is_directory=True)
            os.replace(temporary, pointer)
            fd = os.open(pointer.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        if self.current_release() != candidate.root:
            raise Rejected('atomic pointer activation not confirmed')

    def point_rolling(self, record, candidate):
        """Activate the candidate while the old primary is still serving.

        The candidate is admitted under the already persisted writer floor and
        first enters through the isolated helper port.  The old process has
        loaded its immutable source already, so changing the pointer here does
        not change the bytes it is executing.
        """
        self._bound(record, candidate)
        if self._load().get('mode') != 'rolling':
            raise Rejected('rolling host intent required')
        self.retirement.verify(self.permit)
        self.startup.prepare(self.permit)
        self._activate_pointer(record, candidate)

    def point(self, record, candidate):
        self._bound(record, candidate)
        self.retirement.verify(self.permit)
        self.gate.verify_blocked(self.permit, self.systemd.conditions)
        self.startup.install(self.permit)
        self.startup.verify(MAIN)
        self.startup.verify(JOB)
        self._activate_pointer(record, candidate)

    def start_helper(self, record, candidate):
        self._bound(record, candidate)
        if self._load().get('mode') != 'rolling':
            raise Rejected('rolling host intent required')
        self.startup.verify(HELPER)
        marker = self.gate.marker(HELPER)
        if marker.exists() or marker.is_symlink():
            self.gate.release(self.permit, HELPER, self.startup)
        state = self.systemd.show(HELPER)
        if state['ActiveState'] == 'active' and state['SubState'] == 'running':
            return
        if state['ActiveState'] not in ('inactive', 'failed'):
            raise Rejected('helper is transitioning')
        # `systemctl reset-failed` 对"从未进入 failed"的 unit 会退化为
        # "Unit … not loaded"（没有 manager object），返回非零并让整次交接
        # 在 `start` 之前失败。`start` 本身不需要这条清理 —— 只有确实处于
        # failed 时才需要它把残留状态清掉再启动。
        if state['ActiveState'] == 'failed':
            self.systemd.command(['reset-failed', HELPER])
        self.systemd.command(['start', HELPER])

    def _helper_ready(self, record, candidate):
        self._bound(record, candidate)
        self.retirement.verify(self.permit)
        self.startup.verify(HELPER)
        state = self.systemd.show(HELPER)
        if (state['ActiveState'] != 'active' or state['SubState'] != 'running'
                or state['ControlGroup'] != '/system.slice/' + HELPER):
            raise Rejected('candidate helper not running in bound service')
        identity = self.identity.verify(int(state['MainPID']), candidate, helper=True)
        self.http.listeners(identity, allow_helper=True, expected_port=7865)
        code, body = self.http.http(7865, '/api/readyz')
        value = _json(body, 'helper readiness')
        if code != 200 or type(value) is not dict or value.get('ok') is not True:
            raise Rejected('candidate helper readiness not confirmed')
        with self.lock.acquire() as permit:
            observed, floor = self.guard.observe(permit), self.guard.load_floor()
            self.guard.require_launch(candidate, observed, floor)
            if observed.capabilities != candidate.capabilities:
                raise Rejected('candidate helper startup migration incomplete')
        return identity

    def helper_ready(self, record, candidate):
        # 返回值是候选进程身份：`_run_rolling` 用它判断"就绪已被确认"。
        # 丢掉它会让控制器在 helper 已就绪之后报 "returned no process identity"
        # 并围栏 —— 第一次真正的 rolling 就是这样失败的。
        return self._retry_helper_ready(record, candidate, 'helper-ready')

    def _retry_helper_ready(self, record, candidate, label):
        deadline = time.monotonic() + 90
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._helper_ready(record, candidate)
            except Exception as exc:
                try:
                    with open('/opt/zhihui-release/writer-state/resume-retry.log', 'a') as handle:
                        handle.write('%s %d %s %r\n' % (label, attempt, time.strftime('%H:%M:%S'), exc))
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

    def _probe_relay(self):
        code, _ = self.http.http(7867, '/v1/models')
        if code not in (200, 401, 403):
            raise Rejected('relay route health probe failed')

    def route_helper(self, record, candidate):
        self._bound(record, candidate)
        if _switch_route('new')['target'] != 'new':
            raise Rejected('relay helper route was not committed')
        self._probe_relay()

    def route_main(self, record, candidate):
        self._bound(record, candidate)
        self.ingress.verify(self.permit, fenced=True)
        if self.current_release() != candidate.root:
            raise Rejected('candidate pointer changed before main routing')
        route = _read_route()
        self.ready_identity = self._resume_ready(record, candidate)
        if self.current_release() != candidate.root or _read_route() != route:
            raise Rejected('candidate pointer or route changed during readiness')
        if route['target'] != 'old':
            committed = _switch_route('old')
            if committed != {'target': 'old', 'epoch': route['epoch'] + 1}:
                raise Rejected('unexpected main route generation')
            route = committed
        self._probe_relay()
        if _read_route() != route or self.current_release() != candidate.root:
            raise Rejected('relay main route was not committed')

    def drain_old(self, record):
        """Drain the predecessor after the relay has moved to the helper."""
        self._bound(record)
        self.ingress.verify(self.permit, fenced=True)
        value = self._load()
        identity = value['original_process']
        state = self.systemd.show(MAIN)
        pid = int(state['MainPID'])
        if pid == 0:
            return
        actual = process_identity(self.inventory.proc, pid)
        if actual != identity:
            raise Rejected('predecessor changed during rolling drain')
        self.http.listeners(identity, allow_helper=True, expected_port=7866)
        state = self.http.drain()
        if not state['draining']:
            self.http.drain('begin')
        deadline = time.monotonic() + 120
        while True:
            self.owned()
            state = self.systemd.show(MAIN)
            actual = process_identity(self.inventory.proc, int(state['MainPID'])) if state['MainPID'].isdigit() else None
            if actual != identity:
                raise Rejected('predecessor changed while rolling drain')
            current = self.http.drain()
            if not current['draining']:
                raise Rejected('predecessor drain state was lost')
            if current['total_in_flight'] == 0:
                return
            if time.monotonic() >= deadline:
                raise Rejected('predecessor operations did not drain; never force-stop')
            time.sleep(.25)

    def _serving_helper(self, record, candidate):
        route = _read_route()
        if route['target'] != 'new' or self.current_release() != candidate.root:
            raise Rejected('candidate helper is not the selected release')
        identity = self._helper_ready(record, candidate)
        self._probe_relay()
        self._retiring_helper(candidate, route, identity)
        if self.current_release() != candidate.root or _read_route() != route:
            raise Rejected('candidate or route changed while verifying helper')
        return route, identity

    def _predecessor_running(self, identity):
        state = self.systemd.show(MAIN)
        if state['MainPID'] == '0' and state['ActiveState'] in ('inactive', 'failed'):
            return False
        if (state['ActiveState'] != 'active' or state['SubState'] != 'running'
                or state['ControlGroup'] != '/system.slice/' + MAIN
                or state['KillMode'] != 'control-group' or state['MainPID'] != str(identity['pid'])
                or process_identity(self.inventory.proc, identity['pid']) != identity):
            raise Rejected('predecessor changed before rolling stop')
        return True

    def _verify_primary_stopped(self, identity):
        # A stopped unit may still have children or a persistent activation
        # socket. Never connect to 7866 here: a probe could start the service.
        self.gate.verify_blocked(self.permit, self.systemd.conditions)
        if process_identity(self.inventory.proc, identity['pid']) == identity:
            raise Rejected('predecessor process still alive after rolling stop')
        if self.inventory.cgroup_members('/system.slice/' + MAIN):
            raise Rejected('primary cgroup still populated after rolling stop')
        if 7866 in self.inventory.listeners():
            self.systemd.verify_primary_socket()
        if self._predecessor_running(identity):
            raise Rejected('primary reappeared after rolling stop')

    def stop_primary_rolling(self, record, candidate):
        """Stop only the old primary; the known helper remains the data plane."""
        identity = self._bound(record, candidate)['original_process']
        self.ingress.verify(self.permit, fenced=True)
        self.gate.verify_blocked(self.permit, self.systemd.conditions)
        route, helper = self._serving_helper(record, candidate)
        running = self._predecessor_running(identity)
        self.systemd.command(['stop', TIMER])
        self.systemd.command(['stop', JOB])
        if running and self._predecessor_running(identity):
            self.http.listeners(identity, allow_helper=True, expected_port=7866)
            current = self.http.drain()
            if not current['draining'] or current['total_in_flight'] != 0:
                raise Rejected('predecessor is no longer drained')
            if self._serving_helper(record, candidate) != (route, helper):
                raise Rejected('serving helper changed before rolling stop')
            if self._predecessor_running(identity):
                self.systemd.command(['stop', MAIN])
        deadline = time.monotonic() + 90
        while True:
            state = self.systemd.show(MAIN)
            if state['MainPID'] == '0' and state['ActiveState'] in ('inactive', 'failed'):
                break
            if time.monotonic() >= deadline:
                raise Rejected('predecessor primary did not stop')
            time.sleep(.25)
        if self._serving_helper(record, candidate) != (route, helper):
            raise Rejected('serving helper changed during rolling stop')
        self._verify_primary_stopped(identity)
        self.retirement.retire(self.permit)
        self.retirement.verify(self.permit)

    def _retiring_helper(self, candidate, route, expected=None):
        self.owned()
        if _read_route() != route:
            raise Rejected('relay route changed during helper drain')
        state = self.systemd.show(HELPER)
        if (state['MainPID'] == '0' and state['ActiveState'] in ('inactive', 'failed')
                and expected is None):
            return None  # The stop completed before its journal update.
        if (state['ActiveState'] != 'active' or state['SubState'] != 'running'
                or state['ControlGroup'] != '/system.slice/' + HELPER):
            raise Rejected('rolling helper is not running in its bound service')
        identity = self.identity.verify(int(state['MainPID']), candidate, helper=True,
                                        expected=expected)
        self.http.listeners(identity, allow_helper=True, expected_port=7865)
        return identity

    def stop_helper(self, record, candidate):
        """Retire the temporary writer only after its admitted streams finish."""
        self._bound(record, candidate)
        self.ingress.verify(self.permit, fenced=True)
        route = _read_route()
        if route['target'] != 'old':
            raise Rejected('cannot stop helper before main route is active')
        primary = self._resume_ready(record, candidate)
        identity = self._retiring_helper(candidate, route)
        if identity is None:
            return
        deadline = time.monotonic() + 120
        if not self.http.drain(port=7865)['draining']:
            self._retiring_helper(candidate, route, identity)
            if not self.http.drain('begin', port=7865)['draining']:
                raise Rejected('rolling helper did not enter drain')
        while True:
            self._retiring_helper(candidate, route, identity)
            current = self.http.drain(port=7865)
            if not current['draining']:
                raise Rejected('rolling helper drain state was lost')
            if current['total_in_flight'] == 0:
                break
            if time.monotonic() >= deadline:
                raise Rejected('rolling helper operations did not drain; never force-stop')
            time.sleep(.25)
        self._retry_ready(record, candidate, 'helper-stop', expected=primary)
        self._retiring_helper(candidate, route, identity)
        final = self.http.drain(port=7865)
        if not final['draining'] or final['total_in_flight']:
            raise Rejected('rolling helper is no longer drained')
        self._retiring_helper(candidate, route, identity)
        self.systemd.command(['stop', HELPER])
        deadline = time.monotonic() + 90
        while True:
            state = self.systemd.show(HELPER)
            if state['MainPID'] == '0' and state['ActiveState'] in ('inactive', 'failed'):
                return
            if time.monotonic() >= deadline:
                raise Rejected('rolling helper did not stop')
            time.sleep(.25)

    @staticmethod
    def _primary_inactive(state):
        return (state['MainPID'] == '0' and (state['ActiveState'], state['SubState'])
                in (('inactive', 'dead'), ('failed', 'failed')))

    def primary_restart_required(self, record, candidate):
        self._bound(record, candidate)
        if not self.rolling:
            raise Rejected('rolling intent required for primary recovery')
        state = self.systemd.show(MAIN)
        if not self._primary_inactive(state):
            # Includes a start in progress. The bounded readiness check can
            # observe its completion without issuing another start command.
            return False
        self.ingress.verify(self.permit, fenced=True)
        self._serving_helper(record, candidate)
        return True

    def start(self, record, candidate):
        original = self._bound(record, candidate)
        self.retirement.verify(self.permit)
        self.ingress.verify(self.permit, fenced=True)
        self.startup.verify(MAIN)
        if self.current_release() != candidate.root:
            raise Rejected('primary startup requires the bound candidate pointer')
        if self.rolling:
            if record['phase'] != 'rolling-main-starting':
                raise Rejected('missing durable primary start intent')
            route, helper = self._serving_helper(record, candidate)
            if _read_route() != route:
                raise Rejected('route changed before primary startup')
        state = self.systemd.show(MAIN)
        if state['ActiveState'] == 'active' and state['SubState'] == 'running':
            # The controller still runs the full candidate readiness check.
            return
        if not self._primary_inactive(state):
            raise Rejected('primary is transitioning before start')
        if self.rolling:
            # A previous invocation may have unlinked the gate, or the new
            # process may have exited after its start was acknowledged.
            marker = self.gate.marker(MAIN)
            if not marker.exists() and not marker.is_symlink():
                self.gate.block(self.permit)
            self._verify_primary_stopped(original['original_process'])
            if self._serving_helper(record, candidate) != (route, helper):
                raise Rejected('serving helper changed before primary release')
            state = self.systemd.show(MAIN)
            if not self._primary_inactive(state):
                raise Rejected('primary changed before release')
        if state['ActiveState'] == 'failed':
            self.systemd.command(['reset-failed', MAIN])
            if self.rolling and not self._primary_inactive(self.systemd.show(MAIN)):
                raise Rejected('primary changed during failure reset')
        self.gate.release(self.permit, MAIN, self.startup)
        if self.rolling and self._serving_helper(record, candidate) != (route, helper):
            raise Rejected('serving helper changed during primary startup')
        if self.current_release() != candidate.root:
            raise Rejected('candidate changed during primary startup')
        if self.rolling and not self._primary_inactive(self.systemd.show(MAIN)):
            raise Rejected('primary changed after gate release')
        self.systemd.command(['start', MAIN])

    def _ready(self, record, candidate):
        self._bound(record, candidate)
        self.retirement.verify(self.permit)
        self.startup.verify(MAIN)
        state = self.systemd.show(MAIN)
        if (state['ActiveState'] != 'active' or state['SubState'] != 'running'
                or state['ControlGroup'] != '/system.slice/' + MAIN):
            raise Rejected('candidate primary not running in bound service')
        identity = self.identity.verify(int(state['MainPID']), candidate)
        self.http.listeners(identity, allow_helper=self.rolling, expected_port=7866)
        code, body = self.http.http(7866, '/api/readyz')
        value = _json(body, 'readiness')
        if code != 200 or type(value) is not dict or value.get('ok') is not True:
            raise Rejected('candidate readiness not confirmed')
        with self.lock.acquire() as permit:
            observed, floor = self.guard.observe(permit), self.guard.load_floor()
            self.guard.require_launch(candidate, observed, floor)
            if observed.capabilities != candidate.capabilities:
                raise Rejected('candidate startup migration incomplete')
        # The HTTP response and capability read can outlive their process.
        # Bind the result to the same listener, including same-PID replacement.
        current = self.systemd.show(MAIN)
        if (current['ActiveState'] != 'active' or current['SubState'] != 'running'
                or current['ControlGroup'] != '/system.slice/' + MAIN
                or current['MainPID'] != str(identity['pid'])
                or self.identity.verify(identity['pid'], candidate, expected=identity) != identity):
            raise Rejected('candidate primary changed during readiness')
        self.http.listeners(identity, allow_helper=self.rolling, expected_port=7866)
        return identity

    def ready(self, record, candidate):
        self._bound(record, candidate)
        self.ingress.verify(self.permit, fenced=True)
        if self.rolling:
            serving = self._serving_helper(record, candidate)
        identity = self._retry_ready(record, candidate, 'candidate-ready')
        if self.rolling and self._serving_helper(record, candidate) != serving:
            raise Rejected('serving helper changed during primary readiness')
        self.ready_identity = identity

    def _retry_ready(self, record, candidate, label, expected=None):
        deadline = time.monotonic() + 90
        attempt = 0
        while True:
            attempt += 1
            try:
                identity = self._ready(record, candidate)
                if expected is not None and identity != expected:
                    raise Rejected('candidate changed between ready and resume')
                return identity
            except Exception as exc:
                try:
                    with open('/opt/zhihui-release/writer-state/resume-retry.log', 'a') as handle:
                        handle.write('%s %d %s %r\n' % (label, attempt, time.strftime('%H:%M:%S'), exc))
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

    def _resume_ready(self, record, candidate):
        return self._retry_ready(record, candidate, 'pre-ready', expected=self.ready_identity)

    def _require_retired_helper(self):
        if _read_route()['target'] != 'old':
            raise Rejected('rolling completion route is not on primary')
        helper = self.systemd.show(HELPER)
        if helper['MainPID'] != '0' or helper['ActiveState'] not in ('inactive', 'failed'):
            raise Rejected('rolling helper remains active after retirement')

    def resume(self, record, candidate):
        original = self._bound(record, candidate)
        # A resumed transaction may have no readiness identity in this process.
        self.ready_identity = self._resume_ready(record, candidate)
        if self.rolling:
            self._require_retired_helper()
            # Compensating a failed retirement can re-block the running
            # primary. Restore its restart permission only after revalidation.
            marker = self.gate.marker(MAIN)
            if marker.exists() or marker.is_symlink():
                self.ingress.verify(self.permit, fenced=True)
                self.gate.release(self.permit, MAIN, self.startup)
        self.gate.verify_released(self.permit, self.systemd.conditions,
                                  rolling=self.rolling, job_released=False)
        self.frontend.activate(self.permit, record, candidate)
        self.frontend.verify(candidate)
        self.startup.verify(JOB)
        self.gate.release(self.permit, JOB, self.startup)
        self.gate.verify_released(self.permit, self.systemd.conditions,
                                  rolling=self.rolling, job_released=True)
        self.systemd.command(['start', JOB])
        deadline = time.monotonic() + 90
        attempt = 0
        while True:
            attempt += 1
            try:
                job = self.systemd.show(JOB)
                if (job.get('ExecMainCode') != '1' or job.get('ExecMainStatus') != '0'
                        or int(job.get('ExecMainPID', '0')) <= 0
                        or int(job['ExecMainPID']) == original['job_previous_pid']
                        or job['ActiveState'] != 'inactive' or job['MainPID'] != '0'):
                    raise Rejected('guarded scheduled reconciliation did not complete')
                if self._ready(record, candidate) != self.ready_identity:
                    raise Rejected('candidate changed during scheduled verification')
                if self.rolling:
                    self._require_retired_helper()
                break
            except Exception as exc:
                try:
                    with open('/opt/zhihui-release/writer-state/resume-retry.log', 'a') as handle:
                        handle.write('%d %s %r\n' % (attempt, time.strftime('%H:%M:%S'), exc))
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

        # Only read-only evidence belongs in the retry loop. A timeout after
        # an accepted timer start must not repeat the ingress reload or start.
        self.gate.verify_released(self.permit, self.systemd.conditions,
                                  rolling=self.rolling, job_released=True)
        self.ingress.apply(self.permit, 'original')
        self.ingress.verify(self.permit, fenced=False)
        if original['timer_active']:
            state = self.systemd.show(TIMER)['ActiveState']
            if state == 'inactive':
                try:
                    self.systemd.command(['start', TIMER])
                except Exception:
                    if self.systemd.show(TIMER)['ActiveState'] != 'active':
                        raise
            elif state != 'active':
                raise Rejected('scheduled trigger is transitioning')

    def _legacy_helper_idle(self):
        group = '/system.slice/' + HELPER
        state = self.systemd.show(HELPER)
        if (state['Id'] != HELPER or state['LoadState'] != 'loaded'
                or state['NeedDaemonReload'] != 'no' or state['ActiveState'] != 'inactive'
                or state['SubState'] != 'dead' or state['MainPID'] != '0'
                or state['ControlGroup'] not in ('', group)
                or self.inventory.cgroup_members(group) or 7865 in self.inventory.listeners()):
            raise Rejected('legacy helper retirement is not confirmed')

    def restore_legacy_helper(self, record, candidate):
        """Reinstate a retired helper's start block during explicit legacy adoption."""
        self.owned()
        if (self.journal.transaction is None or record.get('mode') != 'rolling'
                or record['phase'] != 'complete' or record['failure'] is not None
                or record['compensation_confirmed'] or record != self.journal.load(self.permit)):
            raise Rejected('clean named rolling completion required for helper restoration')
        original = self._bound(record, candidate)
        route = _read_route()
        if route['target'] != 'old' or self.current_release() != candidate.root:
            raise Rejected('legacy primary is not selected')

        def require_unbound():
            self.owned()
            self.journal._check_witness(self.permit, absent=True)
            try:
                self.journal.current_path.lstat()
            except FileNotFoundError:
                return
            raise Rejected('cannot restore helper after transaction binding')

        require_unbound()
        self._legacy_helper_idle()
        ingress_intent = self.ingress.load(self.permit)
        primary = self._ready(record, candidate)

        def verify_environment():
            self.ingress.verify(self.permit, fenced=False)
            self.frontend.verify(candidate)
            selected = self.guard.inspect_release(candidate.root)
            if (selected.root != candidate.root or selected.release_id != record['candidate']
                    or selected.manifest_sha256 != record['candidate_sha256']
                    or selected.root != self.guard.paths.releases / record['candidate']):
                raise Rejected('legacy release identity changed')
            timer = self.systemd.show(TIMER)
            job = self.systemd.show(JOB)
            if (timer['LoadState'] != 'loaded' or timer['NeedDaemonReload'] != 'no'
                    or timer['ActiveState'] != ('active' if original['timer_active'] else 'inactive')
                    or job['ActiveState'] != 'inactive' or job['MainPID'] != '0'
                    or job['SubState'] != 'dead'):
                raise Rejected('scheduled reconciliation state differs during adoption')
            if self._ready(record, candidate) != primary:
                raise Rejected('primary changed during legacy helper restoration')
            self.http.listeners(primary, allow_helper=False, expected_port=7866)
            self._legacy_helper_idle()
            require_unbound()
            if (self.ingress.load(self.permit) != ingress_intent
                    or self.journal.load(self.permit) != record or self._bound(record, candidate) != original
                    or self.current_release() != candidate.root or _read_route() != route):
                raise Rejected('legacy completion changed during helper restoration')

        self.gate.restore_legacy_helper(self.permit, self.systemd.conditions, self.startup,
                                        before_write=verify_environment)
        verify_environment()
        self.ready_identity = primary

    def verify_complete(self, record, candidate):
        original = self._bound(record, candidate)
        self.ingress.verify(self.permit, fenced=False)
        self._retry_ready(record, candidate, 'verify-ready', expected=self.ready_identity)
        self.frontend.verify(candidate)
        if self.rolling:
            self._require_retired_helper()
        self.gate.verify_released(self.permit, self.systemd.conditions,
                                  rolling=self.rolling, job_released=True)
        self.startup.verify(JOB)
        if self.systemd.show(JOB)['ActiveState'] == 'failed':
            raise Rejected('scheduled reconciliation failed')
        timer = self.systemd.show(TIMER)
        if timer['ActiveState'] != ('active' if original['timer_active'] else 'inactive'):
            raise Rejected('original timer state not restored')
