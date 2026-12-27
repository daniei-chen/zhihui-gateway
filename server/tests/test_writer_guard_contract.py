"""The fixed host writer profile must actually expose the drain contract."""
from pathlib import Path
import asyncio
import hashlib
import runpy
import re
from contextlib import contextmanager
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest import mock


OPS = Path(__file__).resolve().parents[2] / "ops" / "writer-guard"
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

import host_adapter  # noqa: E402
import launch_guard  # noqa: E402
import migration  # noqa: E402
import service_gate  # noqa: E402
import state_guard  # noqa: E402
import systemd_adapter  # noqa: E402
from launch_guard import writer_command, writer_environment  # noqa: E402


class HelperDrainTests(unittest.TestCase):
    def setUp(self):
        self.host = host_adapter.Host.__new__(host_adapter.Host)
        self.host._bound = mock.Mock()
        self.host.owned = mock.Mock()
        self.host.ingress = mock.Mock()
        self.host.permit = object()
        self.host._resume_ready = mock.Mock(return_value={'pid': 41})
        self.host._retry_ready = mock.Mock(return_value={'pid': 41})
        self.host.identity = mock.Mock()
        self.host.identity.verify.return_value = {'pid': 42, 'start': 7}
        self.host.http = mock.Mock()
        self.host.systemd = mock.Mock()
        self.running = {'MainPID': '42', 'ActiveState': 'active', 'SubState': 'running',
                        'ControlGroup': '/system.slice/' + host_adapter.HELPER}
        self.stopped = {'MainPID': '0', 'ActiveState': 'inactive'}
        self.host.systemd.show.side_effect = lambda _: (
            self.stopped if self.host.systemd.command.called else self.running)
        self.route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value={'epoch': 9, 'target': 'old'}))
        self.sleep = self.enterContext(mock.patch.object(host_adapter.time, 'sleep'))
        self.busy = {'draining': True, 'total_in_flight': 1}
        self.idle = {'draining': True, 'total_in_flight': 0}
        self.live = {'draining': False, 'total_in_flight': 1}

    def test_finishes_admitted_stream_before_stop(self):
        self.host.http.drain.side_effect = [self.live, self.busy, self.busy, self.idle, self.idle]
        self.sleep.side_effect = lambda _: self.host.systemd.command.assert_not_called()
        self.host.stop_helper('record', 'candidate')
        self.sleep.assert_called_once()
        get = mock.call(port=7865)
        self.assertEqual(self.host.http.drain.call_args_list,
                         [get, mock.call('begin', port=7865), get, get, get])
        self.host._retry_ready.assert_called_once_with('record', 'candidate', 'helper-stop',
                                                       expected={'pid': 41})
        self.host.identity.verify.assert_called_with(42, 'candidate', helper=True,
                                                     expected={'pid': 42, 'start': 7})
        self.host.systemd.command.assert_called_once_with(['stop', host_adapter.HELPER])

    def test_stop_waits_for_blocked_asgi_final_send(self):
        from server import drain
        from server.tests.test_drain_asgi import receive, scope

        drain.reset_for_tests()
        self.addCleanup(drain.reset_for_tests)
        events = []

        async def exercise():
            blocked = asyncio.Event()
            release = asyncio.Event()

            async def app(scope, receive, send):
                await send({'type': 'http.response.start', 'status': 200,
                            'headers': [(b'content-type', b'text/event-stream')]})
                await send({'type': 'http.response.body', 'body': b'data: first\n\n', 'more_body': True})
                await send({'type': 'http.response.body', 'body': b'data: [DONE]\n\n', 'more_body': False})

            async def send(message):
                if message['type'] == 'http.response.body':
                    if not message['more_body']:
                        blocked.set()
                        await release.wait()
                    events.append(message['body'])

            def status(action=None, *, port):
                self.assertEqual(port, 7865)
                if action is not None:
                    self.assertEqual(action, 'begin')
                    drain.begin(persist=False)
                return drain.snapshot()

            loop = asyncio.get_running_loop()
            task = asyncio.create_task(drain.DrainMiddleware(app)(scope(), receive, send))
            await asyncio.wait_for(blocked.wait(), 3)
            finished = asyncio.run_coroutine_threadsafe

            async def finish():
                release.set()
                await task

            def poll(_):
                self.assertTrue(drain.is_draining())
                self.assertEqual(drain.in_flight(), {'inference_stream': 1})
                self.host.systemd.command.assert_not_called()
                finished(finish(), loop).result(timeout=3)

            self.host.http.drain.side_effect = status
            self.sleep.side_effect = poll
            self.host.systemd.command.side_effect = events.append
            try:
                await asyncio.wait_for(asyncio.to_thread(self.host.stop_helper, 'record', 'candidate'), 6)
            finally:
                release.set()
                await task

        asyncio.run(exercise())
        self.sleep.assert_called_once()
        self.assertEqual(events, [b'data: first\n\n', b'data: [DONE]\n\n', ['stop', host_adapter.HELPER]])

    def test_resume_after_stop_is_idempotent(self):
        self.host.systemd.show.side_effect = [self.stopped]
        self.host.stop_helper('record', 'candidate')
        self.host.http.drain.assert_not_called()
        self.host.systemd.command.assert_not_called()

    def test_timeout_never_forces_an_active_stream_to_stop(self):
        self.host.http.drain.return_value = self.busy
        with mock.patch.object(host_adapter.time, 'monotonic', side_effect=[0, 121]):
            with self.assertRaisesRegex(host_adapter.Rejected, 'never force-stop'):
                self.host.stop_helper('record', 'candidate')
        self.host.systemd.command.assert_not_called()

    def test_refuses_lost_drain_or_new_activity(self):
        for snapshots in ([self.live, self.live], [self.busy, self.live],
                          [self.idle, self.idle, self.busy], [self.idle, self.idle, self.live]):
            with self.subTest(snapshots=snapshots):
                self.host.http.drain.side_effect = snapshots
                with self.assertRaises(host_adapter.Rejected):
                    self.host.stop_helper('record', 'candidate')
                self.host.systemd.command.assert_not_called()

    def test_route_round_trip_during_drain_blocks_stop(self):
        self.host.http.drain.return_value = self.idle
        self.route.side_effect = [self.route.return_value] * 4 + [{'epoch': 11, 'target': 'old'}]
        with self.assertRaisesRegex(host_adapter.Rejected, 'route changed'):
            self.host.stop_helper('record', 'candidate')
        self.host.systemd.command.assert_not_called()

    def test_replaced_helper_blocks_stop(self):
        self.host.http.drain.return_value = self.busy
        self.host.identity.verify.side_effect = [{'pid': 42, 'start': 7},
                                                  host_adapter.Rejected('writer PID generation mismatch')]
        with self.assertRaisesRegex(host_adapter.Rejected, 'generation mismatch'):
            self.host.stop_helper('record', 'candidate')
        self.host.systemd.command.assert_not_called()

    def test_unhealthy_primary_blocks_stop_even_after_zero_count(self):
        self.host.http.drain.return_value = self.idle
        self.host._retry_ready.side_effect = host_adapter.Rejected('primary unavailable')
        with self.assertRaisesRegex(host_adapter.Rejected, 'primary unavailable'):
            self.host.stop_helper('record', 'candidate')
        self.host.systemd.command.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux maintenance adapter')
    def test_drain_client_restricts_ports_and_checks_totals(self):
        module = runpy.run_path(str(OPS.parent / 'container-maintenance' / 'maintenance.py'))
        client = module['Host'].__new__(module['Host'])
        client.http = mock.Mock(return_value=(200, b'{"draining":true,"total_in_flight":0,"in_flight":{}}'))
        for port in (7867, 7863, 7865.0, '7865'):
            with self.assertRaises(module['Failure']):
                client.drain(port=port)
        client.http.assert_not_called()
        client.drain()
        client.http.assert_called_once_with(7866, '/api/system/drain', 'GET', None, authenticated=True)
        client.drain('begin', port=7865)
        client.http.assert_called_with(7865, '/api/system/drain', 'POST', {'action': 'begin'},
                                       authenticated=True)
        client.http.return_value = (200, b'{"draining":true,"total_in_flight":0,"in_flight":{"read":1}}')
        with self.assertRaises(module['Failure']):
            client.drain(port=7865)


class RollingRecoveryTests(unittest.TestCase):
    """Run fresh controllers against the same serialized journal across faults."""

    def setUp(self):
        self.permit = object()
        self.paths = SimpleNamespace(floor=Path('state/floor'), releases=Path('releases'))
        self.candidate = SimpleNamespace(root=self.paths.releases / 'next', manifest_sha256='a' * 64)
        self.guard = SimpleNamespace(paths=self.paths, lock=object(),
                                     inspect_release=lambda _: self.candidate)
        self.authority = SimpleNamespace(validate=lambda permit: self.assertIs(permit, self.permit))
        self.record = {'schema': 'zhihui.writer-migration', 'version': 2, 'mode': 'rolling',
                       'transaction': 'test', 'epoch': 9, 'phase': 'rolling-routed-main',
                       'predecessor': 'old', 'predecessor_sha256': 'b' * 64,
                       'candidate': 'next', 'candidate_sha256': self.candidate.manifest_sha256,
                       'failure': None, 'compensation_confirmed': False}
        self.events = []
        self.route = self.enterContext(mock.patch.object(
            host_adapter, '_read_route', return_value={'epoch': 9, 'target': 'old'}))
        self.marker = mock.Mock()
        self.marker.exists.return_value = True
        self.marker.is_symlink.return_value = False

    def controller(self):
        journal = migration.Journal(self.paths, self.authority, 'test')
        witness = {'schema': 'zhihui.migration-initialized', 'transaction': 'test'}
        binding = journal._binding(self.record)
        files = {journal.path: self.record, journal.root / 'initialized.json': witness,
                 journal.binding_witness: {'schema': 'zhihui.current-migration-initialized'},
                 journal.current_path: binding}
        journal._read = lambda path: migration.canonical(files[path])
        journal._atomic = lambda path, raw: self.record.update(migration._json(raw, 'test'))
        journal._timing = self.events.append
        host = host_adapter.Host.__new__(host_adapter.Host)
        host.permit = self.permit
        host.rolling = True
        host.ready_identity = None
        host._bound = mock.Mock(return_value={'mode': 'rolling', 'job_previous_pid': 9,
                                              'timer_active': True})
        host.current_release = lambda: self.candidate.root
        host.owned = mock.Mock()
        host._ready = mock.Mock(return_value={'pid': 41, 'starttime': 7})
        host.identity, host.http, host.ingress = mock.Mock(), mock.Mock(), mock.Mock()
        host.gate, host.startup, host.frontend = mock.Mock(), mock.Mock(), mock.Mock()
        host.gate.marker.return_value = self.marker
        host.gate.release.side_effect = lambda _, unit, startup: self.events.append(('release', unit))
        host.ingress.apply.side_effect = lambda _, variant: self.events.append(variant)
        host.systemd = mock.Mock()
        host.systemd.command.side_effect = self.events.append
        self.main = {'MainPID': '41', 'ActiveState': 'active', 'SubState': 'running',
                     'ControlGroup': '/system.slice/' + host_adapter.MAIN}
        host.systemd.show.side_effect = lambda unit: {
            host_adapter.MAIN: self.main,
            host_adapter.HELPER: self.helper,
            host_adapter.JOB: {'ExecMainCode': '1', 'ExecMainStatus': '0', 'ExecMainPID': '10',
                               'ActiveState': 'inactive', 'MainPID': '0'},
            host_adapter.TIMER: {'ActiveState': 'active'},
        }[unit]
        return migration.Controller(self.guard, self.guard.lock, journal, host)

    def primary_controller(self):
        self.helper = {'MainPID': '42', 'ActiveState': 'active', 'SubState': 'running',
                       'ControlGroup': '/system.slice/' + host_adapter.HELPER}
        controller = self.controller()
        effects = mock.Mock(spec=host_adapter.Host)
        for name in ('stop_primary_rolling', 'start', 'ready', 'route_main', 'stop_helper',
                     'resume', 'verify_complete'):
            effect = getattr(effects, name)
            effect.return_value = None
            setattr(controller.host, name, effect)
        return controller, effects

    def assert_primary_pending(self, phase, *, confirmed=True):
        self.assertEqual(self.record['phase'], phase)
        self.assertEqual(self.record['failure'], 'effect-or-persistence-unconfirmed')
        self.assertIs(self.record['compensation_confirmed'], confirmed)
        self.assertNotIn('original', self.events)

    def assert_primary_recovered(self, *, retry_start=False):
        retry, effects = self.primary_controller()

        def start(record, candidate):
            self.assertIn('fenced', self.events)
            self.assertTrue(self.record['compensation_confirmed'])
            self.assertEqual(record, self.record)

        if retry_start:
            effects.start.side_effect = start
        result = retry.run(self.permit)
        self.assertEqual(result['phase'], 'complete')
        self.assertIsNone(result['failure'])
        self.assertFalse(result['compensation_confirmed'])
        expected = ['ready', 'route_main', 'stop_helper', 'resume', 'verify_complete']
        if retry_start:
            expected.insert(0, 'start')
        self.assertEqual([call[0] for call in effects.mock_calls], expected)

    def test_primary_start_retries_only_after_confirmed_fence_without_replaying_stop(self):
        self.record['phase'] = 'rolling-drained'
        first, effects = self.primary_controller()
        effects.start.side_effect = host_adapter.Rejected('start interrupted')
        first.host.fence = mock.Mock(side_effect=host_adapter.Rejected('fence unavailable'))
        with self.assertRaisesRegex(host_adapter.Rejected, 'start interrupted'):
            first.run(self.permit)
        self.assertEqual([call[0] for call in effects.mock_calls], ['stop_primary_rolling', 'start'])
        first.host.fence.assert_called_once()
        self.assert_primary_pending('rolling-main-starting', confirmed=False)

        blocked, effects = self.primary_controller()
        blocked.host.fence = mock.Mock(side_effect=host_adapter.Rejected('fence unavailable'))
        with self.assertRaisesRegex(host_adapter.Rejected, 'fence unavailable'):
            blocked.run(self.permit)
        self.assertEqual(effects.mock_calls, [])
        self.assert_primary_pending('rolling-main-starting', confirmed=False)
        self.assert_primary_recovered(retry_start=True)

    def test_primary_started_checkpoint_survives_error_after_atomic_write(self):
        self.record['phase'] = 'rolling-stopped-primary'
        first, effects = self.primary_controller()
        atomic = first.journal._atomic

        def persist_then_fail(path, raw):
            atomic(path, raw)
            if self.record['phase'] == 'rolling-main-started' and not self.record['failure']:
                raise OSError('post-rename failure')

        first.journal._atomic = persist_then_fail
        with self.assertRaisesRegex(OSError, 'post-rename failure'):
            first.run(self.permit)
        self.assertEqual([call[0] for call in effects.mock_calls], ['start'])
        self.assert_primary_pending('rolling-main-started')
        self.assert_primary_recovered()

    def test_primary_ready_retries_keep_helper_serving_until_success(self):
        self.record['phase'] = 'rolling-main-started'
        for _ in range(2):
            controller, effects = self.primary_controller()
            effects.ready.side_effect = host_adapter.Rejected('not ready')
            with self.assertRaisesRegex(host_adapter.Rejected, 'not ready'):
                controller.run(self.permit)
            self.assertEqual([call[0] for call in effects.mock_calls], ['ready'])
            self.assert_primary_pending('rolling-main-checking')
        self.assert_primary_recovered()

    def recovering_controller(self):
        controller, effects = self.primary_controller()
        host = controller.host
        self.candidate.release_id = 'next'
        host.rolling = False  # a new migration_entry process
        del host.start, host.ready, host._bound
        host._load = mock.Mock(return_value=dict(self.record, original_process={'pid': 11, 'starttime': 1}))
        host.retirement = mock.Mock()
        host._verify_primary_stopped = mock.Mock()
        host._serving_helper = mock.Mock(return_value=(self.route.return_value, {'pid': 42, 'starttime': 2}))
        self.main.update(ActiveState='inactive', SubState='dead', MainPID='0')

        def command(argv):
            self.events.append(argv)
            if argv == ['start', host_adapter.MAIN]:
                self.assertEqual(self.record['phase'], 'rolling-main-starting')
                self.assertEqual(self.route.return_value['target'], 'new')
                self.main.update(ActiveState='active', SubState='running', MainPID='41')

        host.systemd.command.side_effect = command
        return controller, effects

    def test_exited_candidate_is_started_once_before_cutback_on_fresh_controller(self):
        for phase in ('rolling-main-started', 'rolling-main-checking', 'rolling-main-ready',
                      'rolling-routing-main'):
            with self.subTest(phase=phase):
                self.record.update(phase=phase, failure=None, compensation_confirmed=False)
                self.route.return_value = {'epoch': 10, 'target': 'new'}
                self.events.clear()
                controller, effects = self.recovering_controller()
                self.assertEqual(controller.run(self.permit)['phase'], 'complete')
                self.assertEqual(self.events.count(['start', host_adapter.MAIN]), 1)
                controller.host._verify_primary_stopped.assert_called()
                controller.host._serving_helper.assert_called()
                effects.stop_primary_rolling.assert_not_called()
                effects.route_main.assert_called_once()
                self.assertLess(self.events.index('rolling-main-starting'),
                                self.events.index(['start', host_adapter.MAIN]))

    def test_activating_candidate_only_rechecks_readiness_with_helper(self):
        self.record.update(phase='rolling-main-checking')
        self.route.return_value = {'epoch': 10, 'target': 'new'}
        controller, effects = self.recovering_controller()
        self.main.update(ActiveState='activating', SubState='start')
        self.assertEqual(controller.run(self.permit)['phase'], 'complete')
        controller.host._serving_helper.assert_called()
        controller.host._ready.assert_called()
        controller.host.systemd.command.assert_not_called()
        effects.stop_primary_rolling.assert_not_called()

    def test_crash_after_unblock_reinstalls_real_gate_before_restart(self):
        self.record.update(phase='rolling-main-started')
        self.route.return_value = {'epoch': 10, 'target': 'new'}
        controller, effects = self.recovering_controller()
        host = controller.host
        root = self.enterContext(tempfile.TemporaryDirectory(prefix='writer-guard-test-'))
        paths = state_guard.Paths.synthetic_tree(root)
        paths.floor.parent.mkdir(parents=True)
        (paths.root / 'etc/systemd/system').mkdir(parents=True)
        gate = host.gate = service_gate.ServiceGate(paths, self.authority, self.events.append)
        gate.install(self.permit)
        gate.block(self.permit)
        host.startup.verify.return_value = None
        gate.release(self.permit, host_adapter.MAIN, host.startup)
        self.events.clear()
        del host._verify_primary_stopped
        host.inventory = mock.Mock()
        host.inventory.proc = paths.root / 'proc'
        host.inventory.cgroup_members.return_value = []
        host.inventory.listeners.return_value = [7865]
        host.systemd.conditions.side_effect = lambda unit: ['ConditionPathExists=!' + str(gate.marker(unit))]
        self.assertEqual(controller.run(self.permit)['phase'], 'complete')
        self.assertEqual(self.events.count(['daemon-reload']), 1)
        self.assertLess(self.events.index(['daemon-reload']), self.events.index(['start', host_adapter.MAIN]))
        self.assertFalse(gate.marker(host_adapter.MAIN).exists())
        self.assertTrue(gate.marker(host_adapter.JOB).exists())
        effects.stop_primary_rolling.assert_not_called()

    def test_interrupted_primary_stop_keeps_the_checkpoint_for_inspection(self):
        self.record.update(phase='rolling-drained')
        first, effects = self.primary_controller()
        effects.stop_primary_rolling.side_effect = OSError('stop acknowledgement lost')
        with self.assertRaisesRegex(OSError, 'acknowledgement lost'):
            first.run(self.permit)
        self.assert_primary_pending('rolling-stopping-primary')
        retry, effects = self.primary_controller()
        self.assertEqual(retry.run(self.permit)['phase'], 'complete')
        effects.stop_primary_rolling.assert_called_once()
        effects.start.assert_called_once()

    def test_interrupted_resume_cannot_replay_a_possibly_accepted_job(self):
        self.helper = {'MainPID': '0', 'ActiveState': 'inactive'}
        for mode in ('rolling', 'fenced'):
            with self.subTest(mode=mode):
                self.record.update(mode=mode, phase='resuming', failure=None, compensation_confirmed=False)
                for _ in range(2):
                    controller = self.controller()
                    controller.host.drain = mock.Mock()
                    with self.assertRaises(host_adapter.Rejected):
                        controller.run(self.permit)
                    controller.host.drain.assert_not_called()
                self.assertNotIn(['start', host_adapter.JOB], self.events)
                self.assertNotIn('original', self.events)

    def test_timer_acknowledgement_loss_never_reapplies_ingress_or_job(self):
        self.helper = {'MainPID': '0', 'ActiveState': 'inactive'}
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                self.record.update(phase='rolling-helper-stopped', failure=None, compensation_confirmed=False)
                self.events.clear()
                controller = self.controller()
                systemd = controller.host.systemd
                show = systemd.show.side_effect
                timer = {'ActiveState': 'inactive'}
                systemd.show.side_effect = lambda unit: timer if unit == host_adapter.TIMER else show(unit)

                def lose_ack(command):
                    self.events.append(command)
                    if command == ['start', host_adapter.TIMER]:
                        if accepted:
                            timer['ActiveState'] = 'active'
                        raise TimeoutError('timer acknowledgement lost')

                systemd.command.side_effect = lose_ack
                with mock.patch.object(host_adapter.time, 'monotonic', side_effect=range(0, 2000, 100)), \
                        mock.patch('builtins.open', mock.mock_open()):
                    if accepted:
                        self.assertEqual(controller.run(self.permit)['phase'], 'complete')
                    else:
                        with self.assertRaisesRegex(TimeoutError, 'acknowledgement lost'):
                            controller.run(self.permit)
                        with self.assertRaises(host_adapter.Rejected):
                            self.controller().run(self.permit)
                self.assertEqual(self.events.count(['start', host_adapter.JOB]), 1)
                self.assertEqual(self.events.count('original'), 1)
                self.assertEqual(self.events.count(['start', host_adapter.TIMER]), 1)

    def test_exited_candidate_with_unconfirmed_helper_cannot_restart(self):
        self.record.update(phase='rolling-main-checking')
        controller, effects = self.recovering_controller()
        controller.host._serving_helper.side_effect = host_adapter.Rejected('helper unavailable')
        with self.assertRaisesRegex(host_adapter.Rejected, 'helper unavailable'):
            controller.run(self.permit)
        controller.host.systemd.command.assert_not_called()
        controller.host.gate.release.assert_not_called()
        effects.route_main.assert_not_called()
        effects.stop_helper.assert_not_called()
        self.assert_primary_pending('rolling-main-checking')

    def test_drain_and_stop_timeouts_must_retry_retirement_before_reopening(self):
        self.helper = {'MainPID': '42', 'ActiveState': 'active', 'SubState': 'running',
                       'ControlGroup': '/system.slice/' + host_adapter.HELPER}
        for total, problem in ((1, 'never force-stop'), (0, 'helper did not stop')):
            controller = self.controller()
            controller.host.http.drain.return_value = {'draining': True, 'total_in_flight': total}
            with mock.patch.object(host_adapter.time, 'monotonic', side_effect=[0, 0, 121] if total
                                   else [0, 0, 0, 0, 91]), self.assertRaisesRegex(host_adapter.Rejected, problem):
                controller.run(self.permit)
            self.assertEqual(self.record['phase'], 'rolling-helper-stopping')
            self.assertEqual(self.record['failure'], 'effect-or-persistence-unconfirmed')
            self.assertTrue(self.record['compensation_confirmed'])
            self.assertNotIn('original', self.events)
            self.assertNotIn(['start', host_adapter.JOB], self.events)
            self.assertEqual(self.events.count(['stop', host_adapter.HELPER]), int(not total))
        self.helper = {'MainPID': '0', 'ActiveState': 'inactive'}
        result = self.controller().run(self.permit)
        self.assertEqual(result['phase'], 'complete')
        self.assertIsNone(result['failure'])
        self.assertFalse(result['compensation_confirmed'])
        self.assertEqual(self.events.count(['stop', host_adapter.HELPER]), 1)
        self.assertNotIn(('release', host_adapter.HELPER), self.events)
        self.assertLess(self.events.index('rolling-helper-stopped'),
                        self.events.index(('release', host_adapter.MAIN)))
        self.assertLess(self.events.index(('release', host_adapter.MAIN)), self.events.index('original'))

    def test_failed_compensation_must_be_confirmed_before_retry(self):
        self.helper = {'MainPID': '0', 'ActiveState': 'inactive'}
        controller = self.controller()
        controller.host.stop_helper = mock.Mock(side_effect=host_adapter.Rejected('retirement failed'))
        controller.host.fence = mock.Mock(side_effect=host_adapter.Rejected('fence unavailable'))
        with self.assertRaisesRegex(host_adapter.Rejected, 'retirement failed'):
            controller.run(self.permit)
        self.assertFalse(self.record['compensation_confirmed'])
        self.assertEqual(self.record['phase'], 'rolling-helper-stopping')
        retry = self.controller()
        retry.host.fence = mock.Mock(side_effect=host_adapter.Rejected('fence unavailable'))
        retry.host.stop_helper = mock.Mock(return_value=None)
        with self.assertRaisesRegex(host_adapter.Rejected, 'fence unavailable'):
            retry.run(self.permit)
        retry.host.stop_helper.assert_not_called()
        retry.host.gate.release.assert_not_called()
        self.assertNotIn('original', self.events)
        recovered = self.controller().run(self.permit)
        self.assertEqual(recovered['phase'], 'complete')
        self.assertLess(self.events.index('fenced'), self.events.index('rolling-helper-stopped'))
        self.assertLess(self.events.index('rolling-helper-stopped'), self.events.index('original'))

    def test_host_and_journal_modes_must_match_including_legacy_intent(self):
        host = host_adapter.Host.__new__(host_adapter.Host)
        legacy = {k: self.record[k] for k in ('candidate', 'candidate_sha256', 'predecessor')}
        host._load = mock.Mock(return_value=legacy)
        host._bound(legacy)
        self.assertFalse(host.rolling)
        with self.assertRaisesRegex(host_adapter.Rejected, 'mode differs'):
            host._bound(self.record)
        host._load.return_value = dict(legacy, mode='rolling')
        with self.assertRaisesRegex(host_adapter.Rejected, 'mode differs'):
            host._bound(legacy)
        host._bound(self.record)
        self.assertTrue(host.rolling)

    def test_first_install_prepares_a_fenced_host_intent_even_with_a_relay(self):
        controller = self.controller()
        controller.first_install = mock.Mock()
        controller.journal.check_prepare = mock.Mock(return_value=None)
        controller.host.preflight = mock.Mock(return_value=None)
        controller.journal.create = mock.Mock()
        controller.prepare(self.permit, 'bootstrap', self.candidate.root)
        controller.journal.check_prepare.assert_called_once_with(self.permit, 'bootstrap')
        controller.host.preflight.assert_called_once_with(self.candidate, self.candidate, False)
        controller.journal.create.assert_called_once_with(
            self.permit, 'bootstrap', self.candidate, self.candidate, mode='fenced')

    def test_unknown_failure_cannot_skip_retirement(self):
        self.helper = {'MainPID': '0', 'ActiveState': 'inactive'}
        for phase in ('failed', 'ready'):
            with self.subTest(phase=phase):
                self.record['phase'] = phase
                with self.assertRaises(host_adapter.Rejected):
                    self.controller().run(self.permit)
                self.assertNotIn('resuming', self.events)
                self.assertNotIn('original', self.events)

    def test_recheck_retirement_before_publishing_or_releasing_gates(self):
        for target, pid in (('new', '0'), ('old', '42')):
            with self.subTest(target=target, pid=pid):
                self.record['phase'] = 'rolling-helper-stopped'
                self.route.return_value = {'epoch': 10, 'target': target}
                self.helper = {'MainPID': pid, 'ActiveState': 'active' if pid != '0' else 'inactive'}
                controller = self.controller()
                with self.assertRaises(host_adapter.Rejected):
                    controller.run(self.permit)
                controller.host.frontend.activate.assert_not_called()
                controller.host.gate.release.assert_not_called()
                self.assertNotIn('original', self.events)


class WriterGuardContractTests(unittest.TestCase):
    def test_socket_activation_survives_the_guarded_exec_environment(self):
        release = SimpleNamespace(root=Path('/opt/workbuddy-manager/releases/candidate'))
        activation = {'LISTEN_FDS': '1', 'LISTEN_PID': '123', 'LISTEN_FDNAMES': 'workbuddy-web'}
        environment = writer_environment({**activation, 'LISTEN_UNRELATED': 'discard'}, release)
        self.assertEqual({name: environment[name] for name in activation}, activation)
        self.assertNotIn('LISTEN_UNRELATED', environment)

    def test_writer_uses_managed_drain_launcher_and_shared_admission(self):
        release = SimpleNamespace(root=Path("/opt/workbuddy-manager/releases/candidate"))
        command = writer_command()
        self.assertEqual(command[command.index("-m") + 1], "server.serve")
        self.assertIn("--timeout-graceful-shutdown", command)
        environment = writer_environment({}, release)
        self.assertEqual(environment["WB_SHARED_ADMISSION"], "1")

    @unittest.skipUnless(hasattr(launch_guard.os, 'chown'), 'POSIX ownership contract only')
    def test_service_data_contract_normalizes_private_handoff_files(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            users = root / 'users.json'
            password = root / 'initial-admin-password.txt'
            users.write_text('{}', encoding='utf-8')
            password.write_text('secret', encoding='utf-8')
            users.chmod(0o644)
            password.chmod(0o644)
            root.chmod(0o755)
            launch_guard.normalize_service_data(
                root, uid=launch_guard.os.getuid(), gid=launch_guard.os.getgid())
            self.assertEqual(launch_guard.stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(launch_guard.stat.S_IMODE(users.stat().st_mode), 0o600)
            self.assertEqual(launch_guard.stat.S_IMODE(password.stat().st_mode), 0o600)


    def test_helper_keeps_shared_admission_but_disables_background_jobs(self):
        release = SimpleNamespace(root=Path("/opt/workbuddy-manager/releases/candidate"))
        command = writer_command(helper=True)
        self.assertEqual(command[command.index("--port") + 1], "7865")
        environment = writer_environment({}, release, helper=True)
        self.assertEqual(environment["WB_SHARED_ADMISSION"], "1")
        self.assertEqual(environment["WB_BACKGROUND_JOBS"], "0")

    def test_helper_is_a_real_guarded_systemd_profile(self):
        self.assertEqual(systemd_adapter.entry_command(systemd_adapter.HELPER)[-1], 'helper')
        self.assertIn('workbuddy-web-helper.service', service_gate.UNITS)
        self.assertIn('writer_entry.py helper',
                      systemd_adapter.launch_dropin(systemd_adapter.HELPER).decode())
        helper_unit = (Path(__file__).parents[2] / 'deploy' /
                       'workbuddy-web-helper.service').read_text(encoding='utf-8')
        self.assertNotIn('Requires=workbuddy-web.service', helper_unit)
        self.assertIn('ConditionPathExists=!/opt/zhihui-release/writer-state/'
                      'workbuddy-web-helper.service.start-blocked', helper_unit)

    def test_persistent_helper_gate_is_released_through_the_trusted_verifier(self):
        host = host_adapter.Host.__new__(host_adapter.Host)
        host._bound = mock.Mock()
        host._load = lambda: {'mode': 'rolling'}
        host.permit = object()
        host.startup = mock.Mock()
        host.gate = mock.Mock()
        host.gate.marker.return_value.exists.return_value = True
        host.systemd = mock.Mock()
        host.systemd.show.return_value = {'ActiveState': 'inactive', 'SubState': 'dead'}
        host.start_helper('record', 'candidate')
        host.startup.verify.assert_called_once_with(systemd_adapter.HELPER)
        host.gate.release.assert_called_once_with(host.permit, systemd_adapter.HELPER, host.startup)
        host.systemd.command.assert_called_once_with(['start', systemd_adapter.HELPER])

    def test_changed_helper_gate_never_launches_a_service(self):
        host = host_adapter.Host.__new__(host_adapter.Host)
        host._bound = mock.Mock()
        host._load = lambda: {'mode': 'rolling'}
        host.permit = object()
        host.startup = mock.Mock()
        host.gate = mock.Mock()
        host.gate.marker.return_value.exists.return_value = True
        host.gate.release.side_effect = host_adapter.Rejected('gate bytes changed')
        host.systemd = mock.Mock()
        with self.assertRaises(host_adapter.Rejected):
            host.start_helper('record', 'candidate')
        host.systemd.command.assert_not_called()

    def test_systemd_loads_an_inactive_helper_before_property_reads(self):
        calls = []

        def runner(command, **_kwargs):
            calls.append(command)
            return SimpleNamespace(
                returncode=0,
                stdout=(b'{"type":"o","data":['
                        b'"/org/freedesktop/systemd1/unit/'
                        b'workbuddy_2dweb_2dhelper_2eservice"]}'),
            )

        adapter = systemd_adapter.Systemd(runner=runner)
        path = adapter.object_path(systemd_adapter.HELPER)
        self.assertEqual(path, '/org/freedesktop/systemd1/unit/workbuddy_2dweb_2dhelper_2eservice')
        self.assertIn('LoadUnit', calls[0])
        self.assertNotIn('GetUnit', calls[0])

    def test_maintenance_fence_leaves_exact_relay_roots_available(self):
        maintenance_source = (Path(__file__).parents[2] / 'ops' /
                              'container-maintenance' / 'maintenance.py').read_text(encoding='utf-8')
        rule = next(line.split('=', 1)[1].strip() for line in maintenance_source.splitlines()
                    if line.startswith('PUBLIC_RULE = '))
        self.assertNotIn('|v1|', rule)
        self.assertIn('(api|qoder|trae', rule)
        self.assertIn('workbuddy', rule)

    def test_migration_entry_binds_the_installed_maintenance_bytes(self):
        entry = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                 'migration_entry.py').read_text(encoding='utf-8')
        match = re.search(r"MAINTENANCE_SHA = '([0-9a-f]{64})'", entry)
        self.assertIsNotNone(match)
        maintenance = (Path(__file__).parents[2] / 'ops' /
                       'container-maintenance' / 'maintenance.py').read_bytes()
        normalized = maintenance.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        self.assertEqual(match.group(1), hashlib.sha256(normalized).hexdigest())

    def test_rolling_controller_routes_before_drain_and_retires_helper_last(self):
        class Journal:
            def __init__(self):
                self.record = {'phase': 'prepared', 'mode': 'rolling', 'epoch': 1}

            def save(self, _authority, expected, phase, **_changes):
                self.assert_same(expected)
                self.record = {**expected, 'phase': phase, 'epoch': expected['epoch'] + 1}
                return self.record

            def assert_same(self, value):
                if value is not self.record:
                    raise AssertionError('controller lost journal CAS identity')

            def _authorized(self, _authority):
                return None

            def load(self, _authority):
                return self.record

        class Lock:
            @contextmanager
            def acquire(self, **_kwargs):
                yield object()

            def validate(self, _permit, **_kwargs):
                return None

        class Guard:
            def __init__(self, capability):
                self.capability = capability

            def observe(self, _permit):
                return object()

            def load_floor(self):
                return SimpleNamespace(capabilities=self.capability)

            def require_launch(self, *_args):
                return None

        class Host:
            def __init__(self):
                self.events = []

            def __getattr__(self, name):
                if name in {'point_rolling', 'start_helper', 'helper_ready',
                            'route_helper', 'fence', 'drain_old',
                            'stop_primary_rolling', 'start', 'ready',
                            'route_main', 'stop_helper', 'resume',
                            'verify_complete'}:
                    def effect(*_args):
                        self.events.append(name)
                        # 真实的 `helper_ready` 返回候选进程身份（非 None），其余
                        # effect 返回 None —— 夹具必须与这条合同一致，否则测不出
                        # "把返回身份误当失败" 的回归。
                        return {'pid': 4242} if name == 'helper_ready' else None
                    return effect
                raise AttributeError(name)

        capability = object()
        journal = Journal()
        host = Host()
        controller = migration.Controller.__new__(migration.Controller)
        controller.journal = journal
        controller.lock = Lock()
        controller.guard = Guard(capability)
        controller.host = host
        controller.first_install = None
        controller._release = lambda _record, _name: SimpleNamespace(capabilities=capability)

        result = controller._run_rolling(object(), journal.record, object())
        self.assertEqual(result['phase'], 'complete')
        self.assertEqual(host.events, [
            'point_rolling', 'start_helper', 'helper_ready', 'route_helper',
            'fence', 'drain_old', 'stop_primary_rolling', 'start', 'ready',
            'route_main', 'stop_helper', 'resume', 'verify_complete',
        ])


    def test_resumed_controller_binds_the_rechecked_primary_before_reopening(self):
        primary = {'pid': 41, 'start': 7}
        replacement = {'pid': 41, 'start': 8}
        for observed in (primary, replacement):
            with self.subTest(observed=observed):
                host = host_adapter.Host.__new__(host_adapter.Host)
                host.rolling = False
                host.ready_identity = None  # A new controller has no in-memory readiness result.
                host._bound = mock.Mock(return_value={'job_previous_pid': 10, 'timer_active': False})
                host._ready = mock.Mock(side_effect=[primary, observed])
                host.permit = object()
                host.frontend, host.startup, host.gate = mock.Mock(), mock.Mock(), mock.Mock()
                host.systemd, host.ingress = mock.Mock(), mock.Mock()
                host.systemd.show.return_value = {
                    'ExecMainCode': '1', 'ExecMainStatus': '0', 'ExecMainPID': '11',
                    'ActiveState': 'inactive', 'MainPID': '0',
                }
                with mock.patch.object(host_adapter.time, 'monotonic', side_effect=[0, 0, 91]), \
                        mock.patch('builtins.open', mock.mock_open()):
                    if observed == primary:
                        host.resume('record', 'candidate')
                        host.ingress.apply.assert_called_once_with(host.permit, 'original')
                    else:
                        with self.assertRaisesRegex(host_adapter.Rejected, 'candidate changed'):
                            host.resume('record', 'candidate')
                        host.ingress.apply.assert_not_called()
                self.assertEqual(host.ready_identity, primary)

    def test_resume_ready_retries_transient_protected_state_change(self):
        host = host_adapter.Host.__new__(host_adapter.Host)
        expected = object()
        attempts = []
        host.ready_identity = expected

        def flaky_ready(record, candidate):
            attempts.append((record, candidate))
            if len(attempts) == 1:
                raise host_adapter.Rejected("unsafe protected file")
            return expected

        host._ready = flaky_ready
        with mock.patch.object(host_adapter.time, "monotonic", side_effect=[0.0, 0.0]), \
                mock.patch.object(host_adapter.time, "sleep"):
            host._resume_ready("record", "candidate")

        self.assertEqual(len(attempts), 2)

    def test_final_verification_ready_uses_the_same_retry_contract(self):
        host = host_adapter.Host.__new__(host_adapter.Host)
        expected = object()
        attempts = []

        def flaky_ready(record, candidate):
            attempts.append((record, candidate))
            if len(attempts) == 1:
                raise host_adapter.Rejected("observed state changed during inspection")
            return expected

        host._ready = flaky_ready
        with mock.patch.object(host_adapter.time, "monotonic", side_effect=[0.0, 0.0]), \
                mock.patch.object(host_adapter.time, "sleep"):
            self.assertIs(host._retry_ready("record", "candidate", "verify-ready"), expected)

        self.assertEqual(len(attempts), 2)

    def test_every_phase_transition_records_a_timestamp(self):
        """升级时长必须能从日志答出来。

        事务 journal 只留最后一次快照，systemd 只记服务启停，中间十几个阶段各花
        多久没有记录 —— 这正是把一次 8 分钟的 release 构建误判成"续接阶段变慢"
        的原因。计时是诊断信息，写失败不许影响迁移。
        """
        source = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                  'migration.py').read_text(encoding='utf-8')
        self.assertIn('def _timing(self, phase):', source)
        self.assertIn("self.paths.floor.parent / 'phase-timing.log'", source)
        self.assertIn('self._timing(phase)', source)
        self.assertIn('except OSError:\n            pass  # 计时只是诊断信息', source)

    def test_read_only_sqlite_sessions_do_not_block_a_migration(self):
        """只读会话既不写库也不持写锁，不该被当成并发写者。

        判据必须是"以可写方式打开/映射"，而不是"打开过"。`-shm` 是 WAL 的协调段，
        只读连接也会打开它，所以单独排除；`-wal` 里有未合并的页，必须算写者。
        """
        source = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                  'writer_inventory.py').read_text(encoding='utf-8')
        self.assertIn('def _writable_fd(', source)
        self.assertIn("return bool(int(line.split()[1], 8) & 0o3)", source)
        self.assertIn('def _wal_coordination_only(', source)
        self.assertIn("return target.endswith('-shm')", source)
        self.assertIn("if 'w' not in perms:", source)
        # 打开判定必须走可写性检查，且 -shm 必须在判定前被跳过
        self.assertIn('if _writable_fd(path, fd.name):', source)
        self.assertIn('if _wal_coordination_only(target):', source)
        self.assertIn('if _writable_map(line):', source)

    def test_writer_scan_excludes_the_whole_call_chain(self):
        """迁移不能把"谁在调用我"当成并发写者。

        `sudo` / `bash -c` 的 cwd 可能正落在 `releases/` 下（在同一 shell 里先
        `cd` 到发布目录再跑迁移就是常见操作）。只排除自己的 PID 会让那次迁移
        自锁 —— 实测表现为 `prepare` 第一次必然失败、原样重试才成功。
        """
        source = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                  'writer_inventory.py').read_text(encoding='utf-8')
        self.assertIn('own_chain = set()', source)
        self.assertIn('_shares_process_tree(self.proc, int(path.name), own_chain)', source)
        self.assertIn('def _shares_process_tree(', source)
        # 旧写法（只排除自己）必须已经不存在
        self.assertNotIn('int(path.name) == os.getpid()', source)

    def test_identical_console_build_may_be_reused_by_a_backend_only_release(self):
        """纯后端发版不该被迫重建前端：同名同内容放行，同名不同内容才拒绝。"""
        source = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                  'frontend_adapter.py').read_text(encoding='utf-8')
        self.assertIn('if build == current.name:', source)
        guard = "if self.auth.tree(candidate.root / 'web/out') != self.auth.tree(current):"
        self.assertIn(guard, source)
        # 守卫必须紧跟在同名分支里，且仍然保留原来的拒绝信息
        block = source[source.index(guard):]
        self.assertIn("raise Rejected('new console build must not overwrite existing build')",
                      block[:400])

    def test_rolling_helper_readiness_is_not_treated_as_a_none_effect(self):
        """`helper_ready` 的成功结果是候选进程身份，不是 None。

        把它交给 `_effect`（"call 必须返回 None 才算完成"）会在 helper 已经
        确认就绪之后抛出 `host effects must verify completion or raise`，把一次
        成功的切换判成失败并立刻围栏。这条合同锁住"直接校验返回值"的写法。
        """
        source = (Path(__file__).parents[2] / 'ops' / 'writer-guard' /
                  'migration.py').read_text(encoding='utf-8')
        self.assertNotIn('_effect(self.host.helper_ready', source)
        self.assertIn('if self.host.helper_ready(record, candidate) is None:', source)
        self.assertIn('helper readiness returned no process identity', source)

class IngressCompatTests(unittest.TestCase):
    def test_wb_inference_alias_is_exempt_and_legacy_bytes_remain_compatible(self):
        import importlib.util
        repo = Path(__file__).resolve().parents[2]
        wg = repo / 'ops/writer-guard'
        sys.path.insert(0, str(wg))
        try:
            spec = importlib.util.spec_from_file_location('ingress_under_test', wg / 'ingress.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            import types
            fcntl_stub = None
            if 'fcntl' not in sys.modules:
                fcntl_stub = types.ModuleType('fcntl')
                sys.modules['fcntl'] = fcntl_stub
            try:
                mspec = importlib.util.spec_from_file_location('maint_under_test', repo / 'ops/container-maintenance/maintenance.py')
                maint = importlib.util.module_from_spec(mspec)
                mspec.loader.exec_module(maint)
            finally:
                if fcntl_stub is not None:
                    sys.modules.pop('fcntl', None)
        finally:
            sys.path.remove(str(wg))
        ing = module.Ingress.__new__(module.Ingress)
        ing.m = maint
        rule = maint.PUBLIC_RULE
        raw = (b'server {\n    listen 443;\n}\n'
               b'server {\n    listen 80;\n'
               b'    location ~ ^/wb/(v1/chat/completions|v2/chat/completions|v1/responses|v1/messages|v1/messages/count_tokens|v1/models|responses)$ { rewrite ^/wb(/.*)$ $1 break; }\n}\n')
        compat = ing._fenced_bytes(raw, rule, 2)
        legacy = maint.fenced_bytes(raw, rule, 2)
        expected_rule = (b'if ($uri ~ ^/(api|qoder|trae|wb(?!/(?:v1/chat/completions|v2/chat/completions|'
                         b'v1/responses|v1/messages|v1/messages/count_tokens|v1/models|responses)$)'
                         b'|workbuddy|zpush)(/|$)) { return 503; }')
        self.assertEqual(compat.count(b'\n    ' + expected_rule + b'\n'), 2)
        self.assertEqual(legacy.count(b'\n    ' + rule + b'\n'), 2)
        self.assertEqual(compat.replace(b'\n    ' + expected_rule + b'\n', b'\n    ' + rule + b'\n'), legacy)
