from __future__ import annotations

import subprocess
import time
import traceback
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from io import BytesIO
from threading import BoundedSemaphore, Event, Lock, Thread, current_thread
from unittest import mock

from reccy.checks import Outcome
from recs.daemon.gui_protocol import ConfiguredInput

from showco.runtime import gui_schema, models, music, rehearsal, server
from showco.runtime.app import ShowcoApp
from showco.runtime.lyte import LyteClient
from showco.runtime.mixer import MixerSpec
from showco.runtime.server import MAX_WAVEFORM_CONNECTIONS, ShowcoHandler, ShowcoServer
from showco.x18.music import MusicPlayerStatus


class ServerTests(unittest.TestCase):
    def test_service_readiness_and_capture_use_one_recorder_snapshot(self) -> None:
        recorder = mock.Mock()
        app = ShowcoApp(
            recorder,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            mixer_specs=[MixerSpec(name='Desk', audio_device_names=['Primary', 'Alt'])],
        )
        mic = models.ChannelLevel(
            name='Voice',
            state='present',
            device='USB',
            source_key='key',
            channels=[1],
            capture_age_seconds=0.1,
            capture_running=True,
            write_requested=False,
            recorded_seconds=0,
        )
        snapshot = models.RecsStatus(
            service=models.ServiceStatus(name='recs', state='connected'),
            snapshot_available=True,
            discovery_complete=True,
            missing_audio_inputs=['Primary', 'Alt'],
            configured_audio_inputs={
                'Primary': None,
                'Alt': None,
                'Mic': ConfiguredInput(device='USB', source_key='key', channels=[1]),
            },
            channels=[mic],
            disk=models.RecordingDiskStatus(
                path='/recordings', used_bytes=1, free_bytes=2, total_bytes=3
            ),
        )
        recorder.status.return_value = snapshot
        status = app.status()
        recorder.status.assert_called_once()
        assert status.readiness.ready
        assert status.capture_readiness
        assert [r.key for r in status.capture_readiness.failures] == ['mixer:Desk']
        assert not status.recording_coverage.ok

        alternate = mic.model_copy(update={'source_key': 'alt', 'device': 'Alt USB'})
        recorder.status.return_value = snapshot.model_copy(
            update={'channels': [mic, alternate]}
        )
        status = app.status()
        assert status.capture_readiness and status.capture_readiness.ok

        recorder.status.return_value = snapshot.model_copy(
            update={'channels': [alternate], 'discovery_complete': False}
        )
        status = app.status()
        assert status.capture_readiness
        (failure,) = status.capture_readiness.failures
        assert failure.key == 'input:Mic' and failure.outcome == Outcome.unknown
        assert not status.recording_coverage.ok

        recorder.status.return_value = snapshot.model_copy(update={'paused': True})
        assert app.status().capture_readiness is None

    def test_shutdown_attempts_every_cleanup_and_retains_errors(self) -> None:
        server = object.__new__(ShowcoServer)
        server.performance = mock.Mock()
        server.app = mock.Mock()
        server.performance.close.side_effect = OSError('monitor cleanup failed')
        server.app.waveforms.close.side_effect = ValueError('waveform cleanup failed')
        with mock.patch.object(ThreadingHTTPServer, 'server_close') as close_listener:
            with self.assertRaises(ValueError) as error:
                server.server_close()
            server.performance.close.assert_called_once_with()
            server.app.waveforms.close.assert_called_once_with()
            server.app.music.close.assert_called_once_with()
            close_listener.assert_called_once_with()
        report = ''.join(traceback.format_exception(error.exception))
        self.assertIn('monitor cleanup failed', report)
        self.assertIn('waveform cleanup failed', report)

    @mock.patch('showco.runtime.app.source_revision', return_value='revision')
    def test_status_includes_server_revision(self, source_revision: mock.Mock) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        self.assertEqual(app.status().revision, 'revision')
        source_revision.assert_called_once_with()

    def test_status_excludes_errors_from_before_the_server_started(self) -> None:
        recs = mock.Mock()
        recs.status.return_value = models.RecsStatus(
            service=models.ServiceStatus(name='recs', state='connected'),
            errors=[
                models.ErrorRecord(
                    timestamp='2026-09-03T18:00:00Z', message='old error'
                ),
                models.ErrorRecord(
                    timestamp='2026-09-03T18:10:00Z', message='new error'
                ),
                models.ErrorRecord(timestamp='', message='startup error'),
            ],
        )
        app = ShowcoApp(
            recs,
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )
        app.run_started_at = datetime(
            2026, 9, 3, 18, 5, tzinfo=timezone.utc
        ).timestamp()

        errors = app.status().recs.errors

        self.assertEqual([e.message for e in errors], ['new error', 'startup error'])

    def test_html_is_not_cacheable(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.wfile = BytesIO()

        handler._html('page')

        handler.send_header.assert_any_call('Cache-Control', 'no-store')

    def test_operator_tabs_use_the_configured_theme(self) -> None:
        config = gui_schema.DEFAULT_GUI_PATH.read_text()
        for setting, theme in (('', 'light'), ('light_mode = false', 'dark')):
            document = gui_schema.parse_gui(
                config.replace('light_mode = true', setting), 'test GUI'
            )
            for path in ('/', '/main', '/people'):
                with self.subTest(path=path, theme=theme):
                    handler = object.__new__(ShowcoHandler)
                    handler.path = path
                    handler.server = mock.Mock(request_slots=BoundedSemaphore(1))
                    handler.wfile = BytesIO()
                    handler.send_response = mock.Mock()
                    handler.send_header = mock.Mock()
                    handler.end_headers = mock.Mock()
                    with mock.patch.object(
                        gui_schema, 'current_gui', return_value=document
                    ):
                        handler.do_GET()
                    self.assertIn(
                        f'data-theme="{theme}"'.encode(), handler.wfile.getvalue()
                    )

    def test_waveform_event_uses_server_sent_event_format(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.wfile = BytesIO()

        handler._waveform_event('waveform', b'{"source":"Mixer"}')

        self.assertEqual(
            handler.wfile.getvalue(),
            b'event: waveform\ndata: {"source":"Mixer"}\n\n',
        )

    def test_waveform_connection_limit_returns_service_unavailable(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.app = mock.Mock(waveforms=object())
        handler.server = mock.Mock(
            waveform_slots=BoundedSemaphore(0),
        )
        handler.send_error = mock.Mock()

        handler._waveforms()

        handler.send_error.assert_called_once_with(503, 'Too many waveform connections')

    def test_waveform_disconnect_releases_connection_slot(self) -> None:
        bridge = mock.Mock()
        bridge.snapshot.return_value = ([], [], 0)
        bridge.stopped = Event()
        bridge.wait_for_change.return_value = 1
        bridge.events_since.return_value = (False, [(1, 'waveform', b'{}')])
        handler = object.__new__(ShowcoHandler)
        handler.path = '/waveforms'
        handler.app = mock.Mock(waveforms=bridge)
        handler.server = mock.Mock(
            waveform_slots=BoundedSemaphore(MAX_WAVEFORM_CONNECTIONS),
        )
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler._waveform_event = mock.Mock(side_effect=BrokenPipeError)

        handler._waveforms()

        self.assertTrue(handler.server.waveform_slots.acquire(blocking=False))

    def test_missed_waveform_events_resend_the_current_snapshot(self) -> None:
        layout = mock.Mock()
        layout.model_dump_json.return_value = '{"source":"Mixer"}'
        batch = b'{"source":"Mixer"}'
        bridge = mock.Mock()
        bridge.stopped = Event()
        bridge.snapshot.side_effect = [([], [], 0), ([layout], [batch], 3)]

        def wait_for_change(changed: int, timeout: float) -> int:
            bridge.stopped.set()
            return 3

        bridge.wait_for_change.side_effect = wait_for_change
        bridge.events_since.return_value = (True, [])
        handler = object.__new__(ShowcoHandler)
        handler.path = '/waveforms'
        handler.app = mock.Mock(waveforms=bridge)
        handler.server = mock.Mock(
            waveform_slots=BoundedSemaphore(MAX_WAVEFORM_CONNECTIONS),
        )
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler._waveform_event = mock.Mock()

        handler._waveforms()

        self.assertEqual(
            handler._waveform_event.call_args_list,
            [
                mock.call('waveform_resync', b'{}'),
                mock.call('waveform_layout', b'{"source":"Mixer"}'),
                mock.call('waveform', b'{"source":"Mixer","historical":true}'),
            ],
        )

    def test_main_actions_reach_controller_while_other_slots_are_busy(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.server = mock.Mock(
            request_slots=BoundedSemaphore(0),
            waveform_slots=BoundedSemaphore(0),
            people_slots=BoundedSemaphore(0),
            status_slots=BoundedSemaphore(0),
            main_slots=BoundedSemaphore(1),
        )
        handler.path = '/main'
        handler.connection = mock.Mock()
        handler.app = mock.Mock()
        handler._log_action = mock.Mock()
        handler._json_action = mock.Mock()
        for action in ('show-stop', 'show-shutdown'):
            data = f'action={action}'.encode()
            handler.headers = {
                'Content-Length': str(len(data)),
                'Accept': 'application/json',
            }
            handler.rfile = BytesIO(data)
            handler.do_POST()
            handler.app.run_action.assert_called_with({'action': action})

    def test_show_route_opens_maintenance_page(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.path = '/show'
        handler.server = mock.Mock(request_slots=BoundedSemaphore(1))
        handler.app = mock.Mock()
        handler._html = mock.Mock()
        with mock.patch.object(server.views, 'configured_page') as render:
            handler.do_GET()
        self.assertEqual(render.call_args.args[0].name, 'show')

    def test_form_rejects_large_request(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.headers = {'Content-Length': str(65_537)}

        with self.assertRaisesRegex(ValueError, 'exceeds'):
            handler._form()

    def test_invalid_utf8_action_request_returns_bad_request(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.path = '/actions'
        handler.headers = {'Content-Length': '1'}
        handler.rfile = BytesIO(b'\xff')
        handler.connection = mock.Mock()
        handler.send_error = mock.Mock()

        handler._do_post()

        handler.send_error.assert_called_once_with(
            400, 'action body is not valid UTF-8'
        )

    def test_malformed_action_request_returns_bad_request(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.path = '/actions'
        handler.headers = {'Content-Length': '6'}
        handler.rfile = BytesIO(b'action')
        handler.connection = mock.Mock()
        handler.send_error = mock.Mock()

        handler._do_post()

        handler.send_error.assert_called_once_with(400, 'action body is malformed')

    def test_invalid_content_length_returns_payload_too_large(self) -> None:
        handler = object.__new__(ShowcoHandler)
        handler.path = '/actions'
        handler.headers = {'Content-Length': 'unknown'}
        handler.rfile = BytesIO()
        handler.send_error = mock.Mock()

        handler._do_post()

        handler.send_error.assert_called_once_with(413, 'invalid Content-Length')

    def test_channel_calibration_passes_device_and_channels(self) -> None:
        recs = mock.Mock()
        recs.calibrate.return_value = models.ActionResult(ok=True, message='calibrated')
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {'action': 'recs-calibrate', 'device': 'Mic', 'channels': '1,2'}
        )

        self.assertTrue(result.ok)
        recs.calibrate.assert_called_once_with('Mic', [1, 2])

    def test_disabled_streamo_does_not_request_status(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        status = app.status()

        self.assertEqual(status.streamo.service.state, 'disabled')

    def test_disabled_streamo_rejects_actions(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action({'action': 'streamo-mute'})

        self.assertFalse(result.ok)
        self.assertEqual(result.message, 'streamo is disabled')

    def test_twitch_start_does_not_restart_an_active_or_unknown_publisher(self) -> None:
        recs = mock.Mock()
        stream = mock.Mock()
        stream.status.return_value = models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            stream_state='stopped',
        )
        restart = mock.Mock(
            return_value=models.ActionResult(ok=True, message='started')
        )
        app = ShowcoApp(
            recs,
            stream,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            streamo_restart=restart,
        )

        for connection, state, expected in [
            ('connected', 'stopped', True),
            ('connected', 'failed', True),
            ('error', 'streaming', False),
            ('offline', 'unknown', False),
            ('offline', 'stopped', False),
        ]:
            with self.subTest(connection=connection, state=state):
                stream.status.return_value = models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state=connection),
                    stream_state=state,
                )
                restart.reset_mock()
                self.assertEqual(
                    app.run_action({'action': 'streamo-start'}).ok, expected
                )
                self.assertEqual(restart.call_count, int(expected))
        stream.action.assert_not_called()
        self.assertEqual(recs.mock_calls, [])

    def test_stream_start_actions_confirm_usb_routing_before_restart(self) -> None:
        recs = mock.Mock()
        stream = mock.Mock()
        stream.status.return_value = models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            stream_state='stopped',
        )
        restart = mock.Mock(
            return_value=models.ActionResult(ok=True, message='started')
        )
        routing = mock.Mock()
        player = mock.Mock()
        player.status.return_value = MusicPlayerStatus()
        controller = music.MusicController(
            recs,
            player,
            routing,
            music.MusicConfig(),
            streamo=stream,
            streamo_restart=restart,
        )
        self.addCleanup(controller.close)
        calls = mock.Mock()
        calls.attach_mock(routing.route_main_to_usb, 'route')
        calls.attach_mock(restart, 'start')
        with (
            mock.patch.object(
                server.music, 'controller_from_specs', return_value=controller
            ),
            mock.patch.object(server, 'ShowcoServer'),
        ):
            configured = server.make_server(
                '127.0.0.1',
                0,
                recs=recs,
                streamo=stream,
                system=rehearsal.RehearsalSystemMonitor(),
                mixers=rehearsal.RehearsalMixersMonitor(),
                streamo_enabled=True,
                streamo_restart=restart,
            )
        self.assertEqual(calls.mock_calls, [mock.call.route()])
        calls.reset_mock()
        outcome = configured.app.run_action({'action': 'streamo-start'})
        self.assertTrue(outcome.ok, outcome.message)
        self.assertEqual(calls.mock_calls, [mock.call.route(), mock.call.start()])
        self.assertEqual(recs.mock_calls, [])

    def test_startup_routes_main_usb_without_streaming_and_recovers_late_mixer(
        self,
    ) -> None:
        recs = rehearsal.RehearsalRecsClient()
        player = mock.Mock()
        player.status.return_value = MusicPlayerStatus()
        routing = mock.Mock()
        online = Event()
        calls: list[Thread] = []

        def route() -> None:
            calls.append(current_thread())
            if not online.is_set():
                raise TimeoutError('offline')

        routing.route_main_to_usb.side_effect = route
        controller = music.MusicController(recs, player, routing, music.MusicConfig())
        self.addCleanup(controller.close)
        mixers = mock.Mock()
        mixers.status.return_value = []
        with (
            mock.patch.object(
                server.music, 'controller_from_specs', return_value=controller
            ),
            mock.patch.object(server, 'ShowcoServer'),
            mock.patch.object(music, 'USB_ROUTING_CHECK_SECONDS', 0.02),
        ):
            configured = server.make_server(
                '127.0.0.1',
                0,
                recs=recs,
                system=rehearsal.RehearsalSystemMonitor(),
                mixers=mixers,
            )
            status = configured.app.status()
            self.assertIn('Cannot route X18 Main L/R', status.music.error)
            self.assertTrue(
                any(f.name == 'X18 USB routing' for f in status.active_faults)
            )
            mixers.status.return_value = [models.MixerStatus(name='X18', latency_ms=1)]
            configured.app.status()
            online.set()
            deadline = time.monotonic() + 2
            while controller.status().error and time.monotonic() < deadline:
                time.sleep(0.01)
            recovered = configured.app.status()
        self.assertIsNone(recovered.music.error)
        self.assertEqual(recovered.streamo.service.state, 'disabled')
        self.assertTrue(recovered.music.x18_usb_routing.ok)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls.count(current_thread()), 1)

    def test_twitch_stop_reaches_service_under_lock_and_uncertain_health(self) -> None:
        stream = mock.Mock()
        recs = mock.Mock()
        restart = mock.Mock()
        app = ShowcoApp(
            recs,
            stream,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            streamo_restart=restart,
        )
        app.performance_lock.set(True)
        with mock.patch('showco.runtime.services.service_registry') as registry:
            service = registry.return_value.controller.return_value
            service.status.return_value.running = False
            for connection, state in (
                ('error', 'streaming'),
                ('error', 'muted'),
                ('offline', 'unknown'),
                ('connected', 'stopped'),
            ):
                with self.subTest(connection=connection, state=state):
                    stream.status.return_value = models.StreamoStatus(
                        service=models.ServiceStatus(name='streamo', state=connection),
                        stream_state=state,
                    )
                    service.stop.reset_mock()
                    self.assertTrue(app.run_action({'action': 'streamo-stop'}).ok)
                    service.stop.assert_called_once_with()

        stream.action.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(recs.mock_calls, [])

    def test_twitch_stop_falls_back_to_publisher_when_service_stop_times_out(
        self,
    ) -> None:
        recs = mock.Mock()
        stream = mock.Mock()
        app = ShowcoApp(
            recs,
            stream,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )
        app.performance_lock.set(True)
        publishing = models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            stream_state='publishing',
            ffmpeg_alive=True,
        )
        with mock.patch('showco.runtime.services.service_registry') as registry:
            service = registry.return_value.controller.return_value
            service.stop.side_effect = subprocess.TimeoutExpired(
                ['systemctl', '--user', 'stop'], 2
            )
            for after, accepted, expected in (
                ('stopped', True, 'Twitch publisher stopped'),
                ('publishing', True, 'Broadcast stop is unconfirmed'),
                ('publishing', False, 'Publisher stop failed or is unconfirmed'),
            ):
                with self.subTest(after=after, accepted=accepted):
                    stream.reset_mock()
                    stream.status.side_effect = [
                        publishing,
                        publishing.model_copy(
                            update={
                                'stream_state': after,
                                'ffmpeg_alive': after != 'stopped',
                            }
                        ),
                    ]
                    stream.action.return_value = models.ActionResult(
                        ok=accepted, message='stop reply'
                    )
                    outcome = app.run_action({'action': 'streamo-stop'})
                    self.assertFalse(outcome.ok)
                    self.assertIn(expected, outcome.message)
                    self.assertIn(
                        'service stop could not be confirmed', outcome.message
                    )
                    stream.action.assert_called_once_with('stop')
                    self.assertEqual(
                        stream.status.call_args_list,
                        [mock.call(include_service_status=False)]
                        * (2 if accepted else 1),
                    )
        self.assertEqual(recs.mock_calls, [])

    def test_twitch_controls_respect_closing_and_start_transition(self) -> None:
        stream = mock.Mock()
        restart = mock.Mock()
        stop = mock.Mock()
        app = ShowcoApp(
            mock.Mock(),
            stream,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            streamo_restart=restart,
            streamo_stop=stop,
        )
        for connection, state, closing in [
            ('connected', 'starting', None),
            ('connected', 'stopping', None),
            ('disabled', 'stopped', None),
            ('connected', 'unknown', None),
            ('error', 'starting', None),
            ('offline', 'unknown', models.ClosingStatus(state='running')),
            ('connected', 'streaming', models.ClosingStatus(state='running')),
        ]:
            with self.subTest(connection=connection, state=state, closing=closing):
                stream.status.return_value = models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state=connection),
                    stream_state=state,
                    closing=closing,
                )
                self.assertFalse(app.run_action({'action': 'streamo-start'}).ok)
                if closing:
                    outcome = app.run_action({'action': 'streamo-stop'})
                    self.assertFalse(outcome.ok)
                    self.assertIn('closing recovery controls', outcome.message)
        stream.action.assert_not_called()
        restart.assert_not_called()
        stop.assert_not_called()

    def test_twitch_start_after_teardown_requires_explicit_resume(self) -> None:
        stream = mock.Mock()
        restart = mock.Mock()
        controller = mock.Mock()
        controller.status.return_value = models.MusicStatus(mode='teardown')
        app = ShowcoApp(
            mock.Mock(),
            stream,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            streamo_restart=restart,
            music_controller=controller,
        )
        for connection, state in [
            ('connected', 'stopped'),
            ('connected', 'failed'),
            ('offline', 'unknown'),
        ]:
            with self.subTest(connection=connection, state=state):
                stream.status.return_value = models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state=connection),
                    stream_state=state,
                )
                outcome = app.run_action({'action': 'streamo-start'})
                self.assertFalse(outcome.ok)
                self.assertIn('Resume show', outcome.message)
        restart.assert_not_called()
        stream.action.assert_not_called()
        controller.record.assert_not_called()

    def test_resume_show_uses_record_transition_only_after_teardown(self) -> None:
        controller = mock.Mock()
        controller.status.return_value = models.MusicStatus(mode='teardown')
        controller.record.return_value = models.ActionResult(
            ok=True, message='recording'
        )
        app = ShowcoApp(
            mock.Mock(),
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            music_controller=controller,
        )

        self.assertTrue(app.run_action({'action': 'music-restart'}).ok)
        controller.record.assert_called_once_with(restart=True)
        controller.record.reset_mock()
        controller.status.return_value = models.MusicStatus(mode='record')
        self.assertFalse(app.run_action({'action': 'music-restart'}).ok)
        controller.record.assert_not_called()

    def test_playback_actions_send_typed_recs_parameters(self) -> None:
        recs = mock.Mock()
        recs.action.return_value = models.ActionResult(ok=True, message='jumped')
        app = ShowcoApp(
            recs,
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action({'action': 'recs-playback-jump', 'seconds': '-10'})

        self.assertTrue(result.ok)
        recs.action.assert_called_once_with('jump_playback', seconds=-10.0)

    def test_cable_test_action_reports_each_pair(self) -> None:
        tester = mock.Mock()
        tester.run.return_value = mock.Mock(
            passed=False,
            message=mock.Mock(return_value='Cable test: 1/2 passed'),
        )
        app = ShowcoApp(
            mock.Mock(),
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            cable_tester=tester,
        )

        result = app.run_action(
            {
                'action': 'cable-test',
                'channels': '9-10',
                'sends': '1-2',
                'duration-seconds': '5',
            }
        )

        self.assertTrue(result.ok)
        deadline = time.monotonic() + 1
        while (
            app.cable_test_status().state == 'running' and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertEqual(app.cable_test_status().state, 'failed')
        self.assertEqual(app.cable_test_status().message, 'Cable test: 1/2 passed')
        tester.run.assert_called_once_with([9, 10], [1, 2], duration_seconds=5.0)

    def test_running_cable_test_reports_progress_and_does_not_hold_action_lock(
        self,
    ) -> None:
        started = Event()
        finish = Event()
        tester = mock.Mock()

        def run(
            channels: list[int], sends: list[int], duration_seconds: float
        ) -> mock.Mock:
            started.set()
            finish.wait(timeout=1)
            return mock.Mock(passed=True, message=lambda: 'Cable test: 1/1 passed')

        tester.run.side_effect = run
        recs = mock.Mock()
        recs.action.return_value = models.ActionResult(ok=True, message='paused')
        app = ShowcoApp(
            recs,
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            cable_tester=tester,
        )
        form = {
            'action': 'cable-test',
            'channels': '9',
            'sends': '1',
            'duration-seconds': '5',
        }

        try:
            self.assertTrue(app.run_action(form).ok)
            self.assertTrue(started.wait(1))
            self.assertEqual(app.cable_test_status().state, 'running')
            self.assertFalse(app.run_action(form).ok)
            app.music = mock.Mock()
            for action in [
                'music-setup',
                'music-record',
                'music-teardown',
                'music-stop',
                'music-close-finish',
                'music-close-cancel',
                'recs-new-session',
                'recs-shutdown',
                'recs-calibrate',
                'soundcheck-start-recording',
                'soundcheck-pause-recording',
                'recovery-restart',
                'recs-resume-recording',
                'recs-playback-play',
            ]:
                with self.subTest(action=action):
                    response = app.run_action(
                        {'action': action, 'confirmation': 'output'}
                    )
                    self.assertFalse(response.ok)
                    self.assertIn('cable test owns', response.message)
            recs.action.assert_not_called()
            self.assertEqual(app.music.mock_calls, [])
            self.assertIn(
                'cable test owns the recs pause',
                app.run_action({'action': 'recs-pause-recording'}).message,
            )
        finally:
            finish.set()
        deadline = time.monotonic() + 1
        while (
            app.cable_test_status().state == 'running' and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        self.assertEqual(app.cable_test_status().state, 'passed')

    def test_cable_test_does_not_start_during_music_or_closing(self) -> None:
        for mode, state in [
            ('setup', 'playing'),
            ('closing', 'stopped'),
            ('fault', 'stopped'),
        ]:
            with self.subTest(mode=mode):
                music = mock.Mock()
                music.status.return_value = models.MusicStatus(mode=mode, state=state)
                tester = mock.Mock()
                app = ShowcoApp(
                    mock.Mock(),
                    None,
                    rehearsal.RehearsalSystemMonitor(),
                    rehearsal.RehearsalMixersMonitor(),
                    cable_tester=tester,
                    music_controller=music,
                )
                response = app.run_action({'action': 'cable-test'})
                self.assertFalse(response.ok)
                self.assertIn('before testing cables', response.message)
                tester.run.assert_not_called()
                self.assertEqual(app.cable_test_status().state, 'idle')

    def test_recording_pause_rejects_busy_action_without_waiting(self) -> None:
        recs = mock.Mock()
        recs.action.return_value = models.ActionResult(ok=True, message='paused')
        app = ShowcoApp(
            recs,
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )
        finished = Event()
        results: list[models.ActionResult] = []

        def pause() -> None:
            results.append(app.run_action({'action': 'recs-pause-recording'}))
            finished.set()

        app.action_lock.acquire()
        worker = Thread(target=pause)
        try:
            worker.start()
            self.assertTrue(finished.wait(1))
        finally:
            app.action_lock.release()
            worker.join(timeout=1)
        recs.action.assert_not_called()
        self.assertFalse(results[0].ok)
        self.assertIn('Another action is in progress', results[0].message)

    def test_lyte_light_test_uses_lyte_client(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )
        lyte = mock.Mock(spec=LyteClient)
        expected = models.ActionResult(ok=True, message='lyte light test queued')
        lyte.test.return_value = expected
        app.lyte = lyte

        result = app.run_action({'action': 'lyte-test'})

        self.assertEqual(result, expected)
        lyte.test.assert_called_once_with()

    def test_lyte_reconnection_does_not_trigger_light_tests(self) -> None:
        lyte = mock.Mock(spec=LyteClient)
        offline = models.LyteStatus(
            service=models.ServiceStatus(name='lyte', state='offline')
        )
        online = models.LyteStatus(
            service=models.ServiceStatus(name='lyte', state='connected')
        )
        lyte.status.side_effect = [offline, online, online, offline, online]
        lyte.test.return_value = models.ActionResult(
            ok=True, message='lyte light test queued'
        )
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            lyte=lyte,
        )

        for _ in range(5):
            app.status()

        lyte.test.assert_not_called()

    def test_legacy_restart_action_cannot_start_a_broadcast(self) -> None:
        restart = mock.Mock(
            return_value=models.ActionResult(
                ok=True,
                message='streamo restart requested',
            )
        )
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            restart,
        )

        result = app.run_action({'action': 'streamo-restart'})

        self.assertFalse(result.ok)
        self.assertIn('Use Start Twitch', result.message)
        restart.assert_not_called()

    def test_track_name_action_uses_recs_client(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {
                'action': 'recs-track-name',
                'device': 'X18',
                'channel': '1',
                'track_name': 'Lead Vocal',
                'expected_name': '1',
            }
        )

        self.assertTrue(result.ok)
        self.assertEqual(recs.rehearsal_track_names, {'X18': {'Lead Vocal': 1}})

    def test_set_attr_action_uses_recs_client(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {
                'action': 'recs-set-attr',
                'address': 'recording.record_everything',
                'value': 'true',
            }
        )

        self.assertTrue(result.ok)
        self.assertTrue(recs.rehearsal_attributes['recording.record_everything'])

    def test_set_stereo_action_uses_recs_client(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {'action': 'recs-set-stereo', 'device': 'X18', 'channels': '1'}
        )

        self.assertTrue(result.ok)
        self.assertIn([1, 2], recs.rehearsal_tracks)

    def test_recs_action_uses_recs_client(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {
                'action': 'recs-set-noise-floor',
                'source': 'Mic',
                'channel': '1',
                'noise_floor': '42.5',
            }
        )

        self.assertTrue(result.ok)
        self.assertIn('set_noise_floor', result.message)

    def test_recs_action_reports_invalid_noise_floor(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action(
            {
                'action': 'recs-set-noise-floor',
                'source': 'Mic',
                'channel': '1',
                'noise_floor': 'loud',
            }
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.message, 'noise_floor must be a number')

    def test_shutdown_action_defaults_to_cancel(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action({'action': 'recs-shutdown'})

        self.assertTrue(result.ok)
        self.assertEqual(result.message, 'recs shutdown canceled')

    def test_pi_shutdown_requires_explicit_choice(self) -> None:
        music = mock.Mock()
        music.stop.return_value = models.ActionResult(
            ok=True, message='Pi is shutting down'
        )
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            None,
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
            music_controller=music,
        )

        canceled = app.run_action({'action': 'music-stop'})
        self.assertEqual(canceled.message, 'Pi shutdown canceled')
        music.stop.assert_not_called()

        confirmed = app.run_action({'action': 'music-stop', 'confirmation': 'shutdown'})
        self.assertTrue(confirmed.ok)
        music.stop.assert_called_once_with()

    def test_action_log_keeps_ten_most_recent_results(self) -> None:
        app = ShowcoApp(
            rehearsal.RehearsalRecsClient(),
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        for i in range(12):
            app.run_action({'action': f'unknown-{i}'})

        messages = [entry.result.message for entry in app.recent_actions()]
        self.assertEqual(len(messages), 10)
        self.assertEqual(messages[0], 'unknown action unknown-11')
        self.assertEqual(messages[-1], 'unknown action unknown-2')

    def test_action_transport_error_is_recorded_as_a_failure(self) -> None:
        recs = mock.Mock()
        recs.calibrate.side_effect = OSError('recs socket unavailable')
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        result = app.run_action({'action': 'recs-calibrate'})

        self.assertFalse(result.ok)
        self.assertEqual(result.message, 'recs socket unavailable')
        entry = app.recent_actions()[0]
        self.assertEqual(entry.service, 'recs')
        self.assertEqual(entry.command, 'calibrate')
        self.assertEqual(entry.result, result)

    def test_actions_do_not_overlap(self) -> None:
        calls = 0
        calls_lock = Lock()
        entered = Event()
        release = Event()
        second_complete = Event()

        def calibrate() -> models.ActionResult:
            nonlocal calls
            with calls_lock:
                calls += 1
            entered.set()
            release.wait(1)
            return models.ActionResult(ok=True, message='calibrated')

        recs = mock.Mock()
        recs.calibrate.side_effect = calibrate
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        second_results: list[models.ActionResult] = []

        def run_second_action() -> None:
            second_results.append(app.run_action({'action': 'recs-calibrate'}))
            second_complete.set()

        first = Thread(target=app.run_action, args=({'action': 'recs-calibrate'},))
        second = Thread(target=run_second_action)

        first.start()
        self.assertTrue(entered.wait(1))
        second.start()
        try:
            self.assertTrue(second_complete.wait(0.5))
            self.assertFalse(second_results[0].ok)
            self.assertIn('Another action is in progress', second_results[0].message)
            self.assertEqual(calls, 1)
        finally:
            release.set()
        first.join(1)
        second.join(1)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(calls, 1)
        self.assertTrue(app.run_action({'action': 'recs-calibrate'}).ok)
        self.assertEqual(calls, 2)

    def test_failed_action_result_logs_error(self) -> None:
        handler = ShowcoHandler.__new__(ShowcoHandler)
        handler.client_address = ('127.0.0.1', 12345)

        with self.assertLogs('showco.runtime.server', level='ERROR') as logs:
            handler._log_action(
                'recs-calibrate',
                models.ActionResult(ok=False, message='I/O operation on closed file.'),
            )

        self.assertIn("action='recs-calibrate'", logs.output[0])
        self.assertIn('ok=False', logs.output[0])
        self.assertIn('I/O operation on closed file.', logs.output[0])

    def test_musician_actions_use_entity_fields(self) -> None:
        recs = rehearsal.RehearsalRecsClient()
        app = ShowcoApp(
            recs,
            rehearsal.RehearsalStreamoClient(),
            rehearsal.RehearsalSystemMonitor(),
            rehearsal.RehearsalMixersMonitor(),
        )

        added = app.run_action(
            {
                'action': 'recs-musician-add',
                'name': 'mike',
                'other_names': 'Michael\n',
                'copyright_name': 'Michael Jones',
                'links': 'insta:mike',
            }
        )
        edited = app.run_action(
            {
                'action': 'recs-musician-edit',
                'name': 'mike',
                'public_keys': 'ssh-ed25519 AAA',
            }
        )

        self.assertTrue(added.ok)
        self.assertTrue(edited.ok)
        self.assertEqual(recs.musicians()['mike'].other_names, [])
        self.assertEqual(recs.musicians()['mike'].copyright_name, 'Michael Jones')
        self.assertEqual(recs.musicians()['mike'].public_keys, ['ssh-ed25519 AAA'])


if __name__ == '__main__':
    unittest.main()


def test_malformed_calibration_selection_never_runs_global_calibration() -> None:
    recs = mock.Mock()
    app = ShowcoApp(
        recs,
        None,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
    )
    for value in ['bad', '1,bad', '1,,2', '1,']:
        outcome = app.run_action({'action': 'recs-calibrate', 'channels': value})
        assert not outcome.ok
        assert 'comma-separated list of integers' in outcome.message
    recs.calibrate.assert_not_called()
    recs.calibrate.return_value = models.ActionResult(ok=True, message='ok')
    assert app.run_action({'action': 'recs-calibrate'}).ok
    recs.calibrate.assert_called_once_with()


def test_waveform_cursor_includes_events_arriving_during_snapshot_read() -> None:
    bridge = mock.Mock()
    bridge.snapshot.return_value = ([], [], 0)
    bridge.stopped = Event()
    cursors: list[int] = []

    def wait(changed: int, timeout: float) -> int:
        cursors.append(changed)
        if len(cursors) == 2:
            bridge.stopped.set()
            return changed
        return 1

    bridge.wait_for_change.side_effect = wait
    bridge.events_since.return_value = (
        False,
        [(1, 'waveform', b'{"sequence":1}'), (2, 'waveform', b'{"sequence":2}')],
    )
    handler = object.__new__(ShowcoHandler)
    handler.path = '/waveforms'
    handler.app = mock.Mock(waveforms=bridge)
    handler.server = mock.Mock(waveform_slots=BoundedSemaphore(1))
    handler.wfile = BytesIO()
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock()
    handler.do_GET()
    assert cursors == [0, 2]
    assert handler.wfile.getvalue().count(b'event: waveform\n') == 2
