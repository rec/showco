from __future__ import annotations

import io
import random
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
import sounddevice
from reccy.configuration import settings
from reccy.protocol import ipc, rpc

from showco.runtime import closing, models, music, rehearsal, server
from showco.runtime.app import ShowcoApp
from showco.x18 import music as x18_music


def result() -> models.ActionResult:
    return models.ActionResult(ok=True, message='ok')


def request_closing(app: ShowcoApp) -> models.ActionResult:
    body = b'action=music-teardown'
    handler = object.__new__(server.ShowcoHandler)
    handler.app = app
    handler.server = mock.Mock(request_slots=threading.BoundedSemaphore(1))
    handler.path = '/actions'
    handler.client_address = ('127.0.0.1', 1234)
    handler.headers = {'Accept': 'application/json', 'Content-Length': str(len(body))}
    handler.connection = mock.Mock()
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock()

    handler.do_POST()

    handler.send_response.assert_called_once_with(200)
    return models.ActionResult.model_validate_json(handler.wfile.getvalue())


def controller(
    *,
    streamo: mock.Mock | None = None,
    path: Path | None = None,
    with_audio: bool = True,
) -> tuple[music.MusicController, mock.Mock, mock.Mock, mock.Mock]:
    recs = mock.Mock()
    recs.pause_recording.return_value = True
    recs.action.return_value = result()
    recs.status.return_value = models.RecsStatus(
        service=models.ServiceStatus(name='recs', state='connected'),
        snapshot_available=True,
    )
    player = mock.Mock()
    player.status.return_value = x18_music.MusicPlayerStatus()
    routing = mock.Mock()
    controller = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        setup=[Path('/music/setup')] if with_audio else [],
        teardown=[Path('/music/teardown')] if with_audio else [],
        streamo=streamo,
        closing_state_path=path,
    )
    return controller, recs, player, routing


def test_record_phase_survives_restart_without_restarting_recording(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'closing.json'
    value, recs, player, routing = controller(path=path)
    assert value.record().ok
    recs.reset_mock()
    restored = music.MusicController(
        recs, player, routing, music.MusicConfig(), closing_state_path=path
    )
    assert restored.status().mode == 'record'
    recs.action.assert_not_called()
    player.reset_mock()
    routing.reset_mock()
    restored.close()


def test_restart_during_transition_reports_uncertain_phase(tmp_path: Path) -> None:
    settings.write_json_model(
        tmp_path / 'music.json', music.MusicState(mode='transitioning')
    )
    value, recs, player, routing = controller()
    restored = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        closing_state_path=tmp_path / 'closing.json',
    )
    assert restored.status().mode == 'fault'
    assert 'restarted during' in str(restored.status().error)
    recs.action.assert_not_called()


def test_phase_storage_failure_prevents_transition_side_effects(tmp_path: Path) -> None:
    value, recs, player, routing = controller(path=tmp_path / 'closing.json')
    with mock.patch.object(Path, 'write_bytes', side_effect=OSError('disk full')):
        with pytest.raises(OSError, match='disk full'):
            value.record()
    recs.action.assert_not_called()
    player.stop.assert_not_called()
    routing.disable.assert_not_called()


@pytest.mark.parametrize('restart', [False, True])
def test_repeated_record_preserves_session_and_stream(
    tmp_path: Path, restart: bool
) -> None:
    stream = mock.Mock()
    restart_stream = mock.Mock(return_value=result())
    value, recs, player, routing = controller(
        path=tmp_path / 'closing.json', streamo=stream
    )
    value.streamo_restart = restart_stream
    assert value.record().ok
    if restart:
        value = music.MusicController(
            recs,
            player,
            routing,
            music.MusicConfig(),
            stream,
            restart_stream,
            closing_state_path=tmp_path / 'closing.json',
        )
    recs.reset_mock()
    player.reset_mock()
    routing.reset_mock()
    restart_stream.reset_mock()
    assert value.record().ok
    recs.action.assert_not_called()
    player.stop.assert_not_called()
    routing.disable.assert_not_called()
    restart_stream.assert_not_called()


def test_setup_pauses_recording_starts_music_and_routes_it_to_main_lr() -> None:
    value, recs, player, routing = controller()

    result_value = value.setup()

    assert result_value.ok
    recs.pause_recording.assert_called_once_with()
    player.start.assert_called_once_with([Path('/music/setup')], 2.0)
    routing.enable.assert_called_once_with()
    assert value.status().mode == 'setup'


def test_setup_stops_streamo() -> None:
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
    )
    streamo.action.return_value = result()
    value, _, _, _ = controller(streamo=streamo)

    value.setup()

    streamo.action.assert_called_once_with('stop')


def test_record_fades_music_before_starting_a_new_session() -> None:
    value, recs, player, routing = controller()

    result_value = value.record()

    assert result_value.ok
    player.stop.assert_called_once_with(2.0)
    routing.disable.assert_called_once_with()
    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]
    assert value.status().mode == 'record'


def test_record_leaves_twitch_off_until_an_explicit_start() -> None:
    restart = mock.Mock(return_value=result())
    value, recs, _, _ = controller(streamo=mock.Mock())
    value.streamo_restart = restart
    assert value.record().ok

    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]
    restart.assert_not_called()


def test_stream_does_not_start_when_usb_routing_is_unconfirmed() -> None:
    value, recs, player, routing = controller(streamo=mock.Mock())
    value.streamo_restart = mock.Mock(return_value=result())
    routing.route_main_to_usb.side_effect = ValueError('USB routing not confirmed')

    with pytest.raises(ValueError, match='USB routing not confirmed'):
        value.start_stream()

    value.streamo_restart.assert_not_called()
    recs.action.assert_not_called()
    player.stop.assert_not_called()


def test_teardown_keeps_recording_stops_playback_and_starts_music() -> None:
    value, recs, player, routing = controller()

    result_value = value.teardown()

    assert result_value.ok
    recs.pause_recording.assert_not_called()
    assert recs.action.call_args_list == [mock.call('stop_playback')]
    player.start.assert_called_once_with([Path('/music/teardown')], 2.0)
    routing.enable.assert_called_once_with()
    assert value.status().mode == 'teardown'


@pytest.mark.parametrize('mode', ['stopped', 'record'])
def test_teardown_requests_credits_without_stopping_recs(mode: str) -> None:
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(),
    )
    value, recs, _, routing = controller(streamo=streamo)
    value.mode = mode
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )

    outcome = value.teardown()

    assert outcome.ok
    streamo.start_closing.assert_called_once()
    recs.pause_recording.assert_not_called()
    assert value.closing.stop(timeout=5)


def test_teardown_with_twitch_already_stopped_starts_music_without_credits() -> None:
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='stopped',
    )
    value, recs, player, routing = controller(streamo=stream)

    assert value.teardown().ok

    stream.start_closing.assert_not_called()
    stream.action.assert_not_called()
    recs.pause_recording.assert_not_called()
    player.start.assert_called_once_with([Path('/music/teardown')], 2.0)
    routing.enable.assert_called_once_with()
    assert value.status().mode == 'teardown'


def test_restart_during_credits_stops_observer_and_starts_record_mode() -> None:
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
        closing=models.ClosingStatus(),
    )
    value, recs, player, routing = controller(streamo=stream)
    value.streamo_restart = mock.Mock(return_value=result())
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    routing.capture_room.return_value = scene
    assert value.teardown().ok
    assert value.status().restart_available

    record = value.closing.status().record
    assert record is not None
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
        closing=models.ClosingStatus(operation_id=record.operation_id, state='running'),
    )
    assert not value.abandon_closing().ok
    assert not value.finish_closing().ok
    assert value.record(restart=True).ok

    assert value.closing.stop(timeout=5)
    assert value.closing.status().record is None
    assert value.status().mode == 'record'
    assert not value.status().restart_available
    recs.pause_recording.assert_not_called()
    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]
    player.stop.assert_called_once_with(2.0)
    routing.restore_room.assert_called_once_with(scene)
    value.streamo_restart.assert_not_called()
    assert mock.call('stop') in stream.action.call_args_list


def test_resume_records_even_if_publisher_stop_cannot_be_confirmed() -> None:
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='offline')
    )
    stream.action.return_value = models.ActionResult(
        ok=False, message='Socket unavailable'
    )
    value, recs, _, _ = controller(streamo=stream)

    def stop_after_recording(command: str) -> models.ActionResult:
        assert command == 'stop'
        recs.action.assert_any_call('resume_recording')
        return models.ActionResult(ok=False, message='Socket unavailable')

    stream.action.side_effect = stop_after_recording
    resumed = value.record(restart=True)

    assert not resumed.ok
    assert 'Twitch stop could not be confirmed' in resumed.message
    assert value.status().mode == 'record'
    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]


def test_end_show_skips_credits_when_failed_publisher_is_confirmed_off() -> None:
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='error'),
        stream_state='failed',
    )
    value, recs, _, _ = controller(streamo=stream)

    assert value.teardown().ok
    stream.start_closing.assert_not_called()
    stream.action.assert_not_called()
    recs.pause_recording.assert_not_called()


def test_restart_from_teardown_resumes_recording_and_stops_music() -> None:
    value, recs, player, routing = controller()
    assert value.teardown().ok
    recs.reset_mock()
    player.reset_mock()
    routing.reset_mock()

    assert value.record(restart=True).ok

    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]
    player.stop.assert_called_once_with(2.0)
    routing.disable.assert_called_once_with()
    assert value.status().mode == 'record'


def test_repeated_end_show_does_not_restart_teardown_music() -> None:
    value, recs, player, routing = controller()
    assert value.teardown().ok
    for dependency in (recs, player, routing):
        dependency.reset_mock()
    assert value.teardown().ok
    assert value.status().mode == 'teardown'
    recs.pause_recording.assert_not_called()
    player.start.assert_not_called()
    routing.enable.assert_not_called()


def test_live_broadcast_can_end_again_after_saved_teardown(tmp_path: Path) -> None:
    path = tmp_path / 'closing.json'
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    settings.write_json_model(
        path,
        closing.ClosingRecord(
            operation_id='previous-show',
            phase='teardown-music-playing',
            room_scene=scene,
        ),
    )
    _, recs, player, routing = controller()
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
    )
    value = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        streamo=stream,
        closing_state_path=path,
    )
    try:
        assert value.status().mode == 'teardown'
        assert value.teardown().ok
        saved = closing.ClosingRecord.model_validate_json(path.read_text())
        assert saved.operation_id != 'previous-show'
        assert saved.room_scene == scene
        stream.start_closing.assert_called_once_with(saved.operation_id)
        assert value.status().mode == 'closing'
        recs.pause_recording.assert_not_called()
    finally:
        value.close()


def test_restart_waits_for_closing_observer_before_changing_recording() -> None:
    entered = threading.Event()
    release = threading.Event()
    requested = threading.Event()
    stream = mock.Mock()

    def status() -> models.StreamoStatus:
        if requested.is_set():
            entered.set()
            assert release.wait(timeout=15)
        return models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected')
        )

    stream.status.side_effect = status
    stream.start_closing.side_effect = lambda operation: requested.set()
    value, recs, player, routing = controller(streamo=stream)
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    try:
        assert value.teardown().ok
        assert entered.wait(timeout=5)
        outcome = value.record(restart=True)
        assert not outcome.ok
        assert 'observer is still active' in outcome.message
        assert value.status().mode == 'closing'
        recs.action.assert_not_called()
        player.stop.assert_not_called()
        routing.disable.assert_not_called()
    finally:
        release.set()
        value.close()


def test_restart_does_not_start_twitch_when_recording_cannot_resume() -> None:
    (value, recs, _, _) = controller(streamo=mock.Mock())
    value.mode = 'teardown'
    restart_stream = mock.Mock(return_value=result())
    value.streamo_restart = restart_stream
    recs.action.side_effect = [
        result(),
        models.ActionResult(ok=False, message='disk full'),
    ]

    with pytest.raises(ValueError, match='recs recording resumed: disk full'):
        value.record(restart=True)

    restart_stream.assert_not_called()
    assert value.status().mode == 'fault'


@pytest.mark.parametrize('with_audio', [True, False])
def test_credits_keep_recs_running_through_teardown(
    tmp_path: Path, with_audio: bool
) -> None:
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(),
    )
    value, recs, player, routing = controller(
        with_audio=with_audio, streamo=streamo, path=tmp_path / 'closing.json'
    )
    value.mode = 'record'
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    routing.capture_room.return_value = scene
    assert value.teardown().ok
    assert value.closing.status().record is not None
    operation_id = value.closing.status().record.operation_id
    assert value.closing.path.is_file()
    recs.pause_recording.assert_not_called()
    player.start.assert_not_called()

    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(
            operation_id=operation_id,
            state='running',
            phase='black',
            black_started_at=time.time(),
            black_at=time.time(),
        ),
    )
    deadline = time.monotonic() + 5
    while not routing.fade_main.called and time.monotonic() < deadline:
        time.sleep(0.01)
    assert routing.fade_main.called
    recs.pause_recording.assert_not_called()
    player.start.assert_not_called()

    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(operation_id=operation_id, state='completed'),
    )
    while value.status().mode != 'teardown' and time.monotonic() < deadline:
        time.sleep(0.01)
    assert value.status().mode == 'teardown'
    recs.pause_recording.assert_not_called()
    if with_audio:
        player.start.assert_called_once_with([Path('/music/teardown')], 0)
        routing.fade_main.assert_any_call(0.7, 2.0)
    else:
        player.start.assert_not_called()
        routing.enable.assert_not_called()
        assert all(c.args[0] == 0 for c in routing.fade_main.call_args_list)
    routing.isolate_instruments.assert_called_once_with(scene)
    assert streamo.start_closing.call_count == 1
    value.close()


@pytest.mark.parametrize(
    'error',
    [
        TimeoutError('reply lost'),
        rpc.RemoteError(
            ipc.Error(
                type='error',
                message='encoder outcome unknown',
                outcome=ipc.Outcome.unknown,
            )
        ),
    ],
)
def test_uncertain_closing_request_preserves_recording_and_operation(
    tmp_path: Path,
    error: Exception,
) -> None:
    streamo = mock.Mock()
    streamo.start_closing.side_effect = error
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='offline')
    )
    value, recs, player, routing = controller(
        streamo=streamo, path=tmp_path / 'closing.json'
    )
    value.mode = 'record'
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )

    app = ShowcoApp(
        recs,
        streamo,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        music_controller=value,
    )
    try:
        outcome = request_closing(app)

        assert not outcome.ok
        assert 'uncertain' in outcome.message
        assert app.recent_actions()[0].result == outcome
        assert value.status().mode == 'closing'
        assert not request_closing(app).ok
        streamo.start_closing.assert_called_once()
        operation_id = streamo.start_closing.call_args.args[0]
        assert operation_id in (tmp_path / 'closing.json').read_text()
        assert value.closing.status().observing
        recs.pause_recording.assert_not_called()
        player.start.assert_not_called()
    finally:
        value.close()


@pytest.mark.parametrize('unlink_fails', [False, True])
def test_rejected_closing_can_be_retried_without_changing_recording(
    tmp_path: Path,
    unlink_fails: bool,
) -> None:
    streamo = mock.Mock()
    streamo.start_closing.side_effect = [
        rpc.RemoteError(
            ipc.Error(
                type='error', message='publisher busy', outcome=ipc.Outcome.not_started
            )
        ),
        'accepted',
    ]
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
    )
    path = tmp_path / 'closing.json'
    value, recs, player, routing = controller(streamo=streamo, path=path)
    value.mode = 'record'
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    app = ShowcoApp(
        recs,
        streamo,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        music_controller=value,
    )
    unlink = Path.unlink

    def remove(candidate: Path, missing_ok: bool = False) -> None:
        if unlink_fails and candidate == path:
            raise PermissionError('closing state cannot be removed')
        unlink(candidate, missing_ok=missing_ok)

    try:
        with mock.patch.object(Path, 'unlink', autospec=True, side_effect=remove):
            outcome = request_closing(app)

        assert not outcome.ok
        assert 'did not start: publisher busy' in outcome.message
        assert app.recent_actions()[0].result == outcome
        assert value.status().mode == 'record'
        assert path.exists() == unlink_fails
        if unlink_fails:
            assert 'cannot restore' in (value.status().closing_warning or '')
        assert request_closing(app).ok
        assert value.status().mode == 'closing'
        recs.pause_recording.assert_not_called()
        player.start.assert_not_called()
    finally:
        value.close()


def test_failed_credits_leave_recs_recording_and_room_music_off() -> None:
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(),
    )
    value, recs, player, routing = controller(streamo=streamo)
    value.mode = 'record'
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    assert value.teardown().ok
    assert value.closing.status().record is not None
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(
            operation_id=value.closing.status().record.operation_id,
            state='failed',
            error='encoder stopped',
        ),
    )
    deadline = time.monotonic() + 5
    while value.status().mode != 'fault' and time.monotonic() < deadline:
        time.sleep(0.01)
    assert value.status().mode == 'fault'
    assert 'encoder stopped' in str(value.status().error)
    recs.pause_recording.assert_not_called()
    player.start.assert_not_called()
    routing.disable.assert_called_once()
    value.close()


@pytest.mark.parametrize('phase', ['credits-requesting', 'credits-running'])
def test_showco_restart_observes_existing_closing_without_resending(
    tmp_path: Path,
    phase: str,
) -> None:
    state_path = tmp_path / 'closing.json'
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    record = closing.ClosingRecord(operation_id='show-1', phase=phase, room_scene=scene)
    settings.write_json_model(state_path, record)
    recs = mock.Mock()
    recs.pause_recording.return_value = True
    recs.action.return_value = result()
    player = mock.Mock()
    player.status.return_value = x18_music.MusicPlayerStatus()
    routing = mock.Mock()
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(
            operation_id='show-1',
            state='running',
            black_started_at=time.time(),
            black_at=time.time(),
        ),
    )
    value = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        streamo=streamo,
        closing_state_path=state_path,
    )
    deadline = time.monotonic() + 5
    while not routing.fade_main.called and time.monotonic() < deadline:
        time.sleep(0.01)
    assert routing.fade_main.called
    streamo.start_closing.assert_not_called()
    recs.pause_recording.assert_not_called()
    value.close()


def test_unconfirmed_provisional_closing_after_restart_becomes_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / 'closing.json'
    settings.write_json_model(
        path,
        closing.ClosingRecord(
            operation_id='never-confirmed',
            phase='credits-requesting',
            room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
        ),
    )
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='streaming',
    )
    monkeypatch.setattr(closing, 'RESTORED_REQUEST_WAIT_SECONDS', 0.02)
    value, recs, player, routing = controller(streamo=streamo, path=path)
    try:
        deadline = time.monotonic() + 2
        while value.status().mode != 'fault' and time.monotonic() < deadline:
            time.sleep(0.01)
        status_value = value.status()
        assert status_value.mode == 'fault'
        assert 'Use closing recovery' in (status_value.error or '')
        assert (
            closing.ClosingRecord.model_validate(settings.read(path)).phase == 'failed'
        )
        recs.pause_recording.assert_not_called()
        routing.fade_main.assert_not_called()
        player.start.assert_not_called()
        streamo.start_closing.assert_not_called()
    finally:
        value.close()


@pytest.mark.parametrize('phase', ['credits-running', 'black-interval'])
def test_restart_after_broadcast_stops_finishes_teardown_in_order(
    tmp_path: Path, phase: str
) -> None:
    state_path = tmp_path / 'closing.json'
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    settings.write_json_model(
        state_path,
        closing.ClosingRecord(
            operation_id='finished-show',
            phase=phase,
            room_scene=scene,
        ),
    )
    _, recs, player, routing = controller()
    streamo = mock.Mock()
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(operation_id='finished-show', state='completed'),
    )
    calls = mock.Mock()
    calls.attach_mock(routing.fade_main, 'fade_main')
    calls.attach_mock(recs.pause_recording, 'pause_recording')
    calls.attach_mock(player.start, 'start')
    value = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        streamo=streamo,
        teardown=[Path('/music/teardown')],
        closing_state_path=state_path,
    )
    try:
        deadline = time.monotonic() + 5
        while value.status().mode == 'closing' and time.monotonic() < deadline:
            time.sleep(0.01)
        assert value.status().mode == 'teardown'
        assert calls.mock_calls == [
            mock.call.fade_main(0.0, 0),
            mock.call.start([Path('/music/teardown')], 0),
            mock.call.fade_main(0.7, 2.0),
        ]
        streamo.start_closing.assert_not_called()
        assert (
            closing.ClosingRecord.model_validate_json(state_path.read_text()).phase
            == 'teardown-music-playing'
        )
    finally:
        value.close()


def test_failed_player_shutdown_still_mutes_music_returns() -> None:
    value, _, player, routing = controller()
    player.stop.side_effect = OSError('audio device lost')
    with pytest.raises(OSError, match='audio device lost'):
        value.close()
    routing.disable.assert_called_once_with()


def test_stop_fades_music_then_shuts_down_the_pi() -> None:
    value, _, player, routing = controller()
    poweroff = mock.Mock()
    value.poweroff = poweroff

    result_value = value.stop()

    assert result_value.ok
    player.stop.assert_called_once_with(2.0)
    routing.disable.assert_called_once_with()
    poweroff.assert_called_once_with()
    assert value.status().mode == 'stopped'


@pytest.mark.parametrize('fault', ['mixer', 'storage'])
def test_shutdown_requests_poweroff_after_cleanup_error(
    tmp_path: Path, fault: str
) -> None:
    value, _, _, routing = controller(path=tmp_path / 'closing.json')
    value.poweroff = mock.Mock()
    if fault == 'mixer':
        routing.disable.side_effect = OSError('mixer unavailable')
    with mock.patch.object(
        settings,
        'write_json_model',
        side_effect=OSError('disk full') if fault == 'storage' else None,
    ):
        outcome = value.stop()

    assert outcome.ok
    assert 'Pi shutdown requested. Show cleanup incomplete:' in outcome.message
    assert (
        'disk full' if fault == 'storage' else 'mixer unavailable'
    ) in outcome.message
    value.poweroff.assert_called_once_with()


def test_shutdown_reports_unconfirmed_poweroff() -> None:
    value, _, _, _ = controller()
    value.poweroff = mock.Mock(side_effect=subprocess.TimeoutExpired('poweroff', 3))

    outcome = value.stop()

    assert not outcome.ok
    assert 'poweroff is unconfirmed' in outcome.message


def test_failed_poweroff_keeps_show_transitions_gated_until_cleanup_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value, recs, _, _ = controller(path=tmp_path / 'closing.json')
    value.poweroff = mock.Mock(side_effect=OSError('poweroff rejected'))
    writing = threading.Event()
    release = threading.Event()
    write_json = settings.write_json_model

    def write(path: Path, state: music.MusicState) -> None:
        if state.mode == 'stopped':
            writing.set()
            assert release.wait(5)
        write_json(path, state)

    with mock.patch.object(settings, 'write_json_model', side_effect=write):
        monkeypatch.setattr(music, 'SHUTDOWN_CLEANUP_SECONDS', 0.1)
        try:
            outcome = value.stop()
            assert writing.is_set()
            assert not outcome.ok
            assert 'poweroff rejected' in outcome.message
            assert value.status().mode == 'transitioning'
            with pytest.raises(ValueError, match='Shutdown cleanup is still running'):
                value.record()
            recs.action.assert_not_called()
        finally:
            release.set()
            with value.cleanup_lock:
                pass

    assert value.record().ok
    phase = music.MusicState.model_validate(settings.read(tmp_path / 'music.json'))
    assert phase.mode == 'record'


def test_failed_recording_command_mutes_returns_and_reports_completed_steps() -> None:
    value, recs, player, routing = controller()
    recs.action.return_value = models.ActionResult(ok=False, message='recs offline')

    with pytest.raises(
        ValueError, match='record failed at new recs session started: recs offline'
    ) as error:
        value.record()

    assert value.status().mode == 'fault'
    assert 'Completed: music stopped, music returns muted' in str(error.value)
    assert 'mute music returns' in str(error.value)
    assert value.status().error == str(error.value)
    routing.disable.assert_called()
    player.stop.assert_any_call(0)


def test_failed_setup_routing_mutes_music_returns() -> None:
    value, _, player, routing = controller()
    routing.enable.side_effect = TimeoutError('X18 did not reply')

    with pytest.raises(
        ValueError, match='setup failed at music returns enabled'
    ) as error:
        value.setup()

    assert 'Completed: streamO stopped, recs paused, setup music started' in str(
        error.value
    )
    routing.disable.assert_called_once_with()
    player.stop.assert_called_once_with(0)


def test_interrupted_music_transition_mutes_returns_and_reports_steps() -> None:
    value, recs, player, routing = controller()
    recs.pause_recording.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt, match='setup failed at recs paused') as error:
        value.setup()

    assert 'Completed: streamO stopped, mute music returns, stop music player' in str(
        error.value
    )
    assert value.status().mode == 'fault'
    routing.disable.assert_called_once_with()
    player.stop.assert_called_once_with(0)


class FakeOsc:
    def __init__(self) -> None:
        self.values: list[tuple[str, object]] = []
        self.applied: dict[str, object] = {}

    def __enter__(self) -> FakeOsc:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def query(self, path: str) -> object:
        return self.applied[path]

    def set(self, path: str, value: object) -> None:
        self.values.append((path, value))
        self.applied[path] = value


def test_background_usb_drift_repair_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    osc = FakeOsc()
    osc.applied.update(
        {
            '/routing/usb/17/src': 36,
            '/routing/usb/17/pos': 10,
            '/routing/usb/18/src': 37,
            '/routing/usb/18/pos': 10,
        }
    )
    value, _, _, _ = controller()
    value.routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )
    monkeypatch.setattr(music, 'USB_ROUTING_CHECK_SECONDS', 0.02)
    value.start_usb_routing()
    try:
        assert value.status().x18_usb_routing.ok
        osc.applied['/routing/usb/18/pos'] = 4
        deadline = time.monotonic() + 2
        while not caplog.messages and time.monotonic() < deadline:
            time.sleep(0.01)
        assert value.status().x18_usb_routing.ok
        assert osc.applied['/routing/usb/18/pos'] == 10
    finally:
        value.close()
    assert sum('Repaired drift in X18 USB 17–18' in m for m in caplog.messages) == 1


def test_x18_main_mix_is_sent_to_usb_without_changing_room_controls() -> None:
    osc = FakeOsc()
    osc.applied = {
        '/routing/usb/17/src': 1,
        '/routing/usb/17/pos': 2,
        '/routing/usb/18/src': 3,
        '/routing/usb/18/pos': 4,
        '/routing/usb/16/src': 5,
        '/lr/mix/fader': 0.6,
    }
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )
    routing.route_main_to_usb()
    assert osc.values == [
        ('/routing/usb/17/src', 36),
        ('/routing/usb/17/pos', 10),
        ('/routing/usb/18/src', 37),
        ('/routing/usb/18/pos', 10),
    ]
    osc.values.clear()
    routing.route_main_to_usb()
    assert osc.values == []
    osc.applied['/routing/usb/18/pos'] = 4
    routing.route_main_to_usb()
    assert osc.values == [('/routing/usb/18/pos', 10)]
    assert osc.applied['/routing/usb/16/src'] == 5
    assert osc.applied['/lr/mix/fader'] == 0.6


def test_x18_repairs_partially_applied_usb_patch_after_missing_reply() -> None:
    osc = FakeOsc()
    osc.applied = {
        '/routing/usb/17/src': 1,
        '/routing/usb/17/pos': 2,
        '/routing/usb/18/src': 3,
        '/routing/usb/18/pos': 4,
    }
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )
    with mock.patch.object(
        osc, 'query', side_effect=[1, 36, TimeoutError('mixer disconnected')]
    ):
        with pytest.raises(TimeoutError, match='mixer disconnected'):
            routing.route_main_to_usb()
    assert osc.applied['/routing/usb/17/src'] == 36
    osc.values.clear()

    routing.route_main_to_usb()

    assert osc.values == [
        ('/routing/usb/17/pos', 10),
        ('/routing/usb/18/src', 37),
        ('/routing/usb/18/pos', 10),
    ]


def test_x18_music_routing_uses_usb_returns_on_main_lr_and_mutes_them() -> None:
    osc = FakeOsc()
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )

    routing.enable()
    routing.disable()

    assert osc.values == [
        ('/rtn/aux/config/rtnsrc', 8),
        ('/rtn/aux/preamp/rtnsw', 1),
        ('/rtn/aux/mix/on', 1),
        ('/rtn/aux/mix/lr', 1),
        ('/rtn/aux/mix/fader', 0.4),
        ('/rtn/aux/preamp/rtnsw', 0),
        ('/rtn/aux/mix/lr', 0),
        ('/rtn/aux/mix/on', 0),
    ]


def test_x18_music_can_use_a_pair_of_regular_channels() -> None:
    osc = FakeOsc()
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [15, 16], osc_factory=lambda host, port: osc
    )
    routing.enable()
    routing.disable()
    assert osc.applied['/config/chlink/15-16'] == 0
    for channel in (15, 16):
        assert osc.applied[f'/ch/{channel}/config/rtnsrc'] == channel - 1
        assert osc.applied[f'/ch/{channel}/mix/fader'] == 0.4
        assert osc.applied[f'/ch/{channel}/preamp/rtnsw'] == 0
        assert osc.applied[f'/ch/{channel}/mix/on'] == 0
        assert osc.applied[f'/ch/{channel}/mix/lr'] == 0


@pytest.mark.parametrize('target', [0.4, 0.75, 0.8])
def test_x18_accepts_fader_readback_at_the_mixers_resolution(target: float) -> None:
    osc = FakeOsc()
    osc.applied['/lr/mix/fader'] = 0.0
    apply = osc.set

    def quantized_set(path: str, value: object) -> None:
        if path.endswith('/fader'):
            value = round(float(value) * 1023) / 1023
        apply(path, value)

    osc.set = quantized_set
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )
    routing.enable()
    routing.fade_main(target, 0)
    assert osc.applied['/rtn/aux/mix/fader'] == pytest.approx(409 / 1023)
    assert osc.applied['/lr/mix/fader'] == round(target * 1023) / 1023


@pytest.mark.parametrize('music_channels', [[17, 18], [15, 16]])
def test_x18_room_scene_isolates_instruments_and_restores_main(
    music_channels: list[int],
) -> None:
    osc = FakeOsc()
    osc.applied['/lr/mix/fader'] = 0.8
    for channel in range(1, 17):
        osc.applied[f'/ch/{channel:02}/mix/lr'] = int(channel % 2 == 0)
    osc.applied['/rtn/aux/mix/lr'] = 1
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, music_channels, osc_factory=lambda host, port: osc
    )

    scene = routing.capture_room()
    with mock.patch('showco.x18.music.time.sleep'):
        routing.fade_main(0, 2)
    routing.isolate_instruments(scene)
    for channel in range(1, 17):
        assert osc.applied[f'/ch/{channel:02}/mix/lr'] == (
            scene.input_lr[channel - 1] if channel in music_channels else 0
        )
    assert osc.applied['/rtn/aux/mix/lr'] == int(17 in music_channels)
    routing.restore_room(scene)

    assert scene.master_fader == 0.8
    assert scene.input_lr == [int(channel % 2 == 0) for channel in range(1, 17)] + [
        1,
        1,
    ]
    assert osc.applied['/lr/mix/fader'] == 0.8
    assert [
        osc.applied[f'/ch/{channel:02}/mix/lr'] for channel in range(1, 17)
    ] == scene.input_lr[:16]
    assert osc.applied['/rtn/aux/mix/lr'] == 1


def test_x18_music_routing_checks_readback_and_mutes_every_return() -> None:
    osc = FakeOsc()
    routing = x18_music.X18MusicRouting(
        '10.0.0.18', 10_024, [17, 18], osc_factory=lambda host, port: osc
    )
    observed = osc.query

    def stale_readback(path: str) -> object:
        if path == '/rtn/aux/preamp/rtnsw':
            return 1
        return observed(path)

    osc.query = stale_readback

    with pytest.raises(ValueError, match='could not be confirmed muted'):
        routing.disable()

    assert ('/rtn/aux/mix/on', 0) in osc.values
    assert len(osc.values) == 3


@pytest.mark.parametrize('repeats', [1, 2])
def test_music_skips_non_audio_files_and_reports_failed_decoder(
    tmp_path: Path,
    repeats: int,
) -> None:
    (tmp_path / 'notes.txt').write_text('set list')
    track = tmp_path / 'broken.flac'
    track.write_bytes(b'invalid audio')
    process = mock.Mock()
    process.stdout = io.BytesIO()
    process.poll.return_value = 1
    process.wait.return_value = 1
    stream = mock.Mock()
    factory = mock.Mock(return_value=process)
    player = x18_music.MusicPlayer(
        [17, 18],
        ['X18'],
        query_devices=lambda: [],
        stream_factory=lambda **kwargs: stream,
        process_factory=factory,
    )

    with mock.patch('showco.x18.music.find_audio_device', return_value=(0, 'X18')):
        player.start([tmp_path] * repeats, 0)
    assert player.thread is not None
    player.thread.join(timeout=1)

    assert player.status().state == 'failed'
    assert 'Skipped broken.flac: ffmpeg exited with status 1' in (
        player.status().error or ''
    )
    assert factory.call_args.kwargs['stderr'] == subprocess.DEVNULL
    player.stop(0)


@pytest.mark.parametrize('duration', [float('inf'), float('-inf'), float('nan'), 0, -1])
def test_music_rejects_invalid_fade_duration(duration: float) -> None:
    with pytest.raises(ValueError):
        music.MusicConfig(fade_seconds=duration)


def test_record_resumes_paused_session_and_refuses_unavailable_recorder() -> None:
    value, recs, player, routing = controller()
    assert value.record().ok
    recs.reset_mock()
    recs.status.return_value = models.RecsStatus(
        service=models.ServiceStatus(name='recs', state='connected'),
        snapshot_available=True,
        paused=True,
    )
    assert value.record().ok
    recs.action.assert_called_once_with('resume_recording')
    recs.reset_mock()
    recs.status.return_value = models.RecsStatus(
        service=models.ServiceStatus(name='recs', state='offline')
    )
    assert not value.record().ok
    recs.action.assert_not_called()


@pytest.mark.parametrize('failure', ['stream', 'thread', 'empty'])
def test_music_cleans_up_failed_start_and_rejects_empty_audio(
    tmp_path: Path,
    failure: str,
) -> None:
    track = tmp_path / 'empty.flac'
    track.touch()
    stream = mock.Mock()
    process = mock.Mock()
    process.stdout = io.BytesIO()
    process.poll.return_value = 0
    process.wait.return_value = 0
    factory = mock.Mock(return_value=process)
    player = x18_music.MusicPlayer(
        [17, 18],
        ['X18'],
        query_devices=lambda: [],
        stream_factory=lambda **kwargs: stream,
        process_factory=factory,
    )
    original_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if failure == 'thread' and thread.name == 'showco music':
            raise RuntimeError('no thread available')
        original_start(thread)

    if failure == 'stream':
        stream.start.side_effect = sounddevice.PortAudioError('cannot start')
    with (
        mock.patch('showco.x18.music.find_audio_device', return_value=(0, 'X18')),
        mock.patch.object(threading.Thread, 'start', start),
    ):
        if failure == 'empty':
            player.start([track], 0)
            assert player.thread is not None
            player.thread.join(timeout=1)
            assert player.status().state == 'failed'
            assert 'no audio samples' in str(player.status().error)
            assert factory.call_count == 1
            player.stop(0)
        else:
            with pytest.raises((OSError, sounddevice.PortAudioError)):
                player.start([track], 0)
    stream.close.assert_called_once()
    player.stop(0)


def test_stalled_audio_close_is_bounded_and_does_not_hold_player_lock() -> None:
    entered = threading.Event()
    release = threading.Event()
    stream = mock.Mock()

    def close() -> None:
        entered.set()
        release.wait(timeout=10)

    stream.close.side_effect = close
    player = x18_music.MusicPlayer([17, 18], ['X18'])
    player.stream = stream
    original_join = threading.Thread.join

    def join(thread: threading.Thread, timeout: float | None = None) -> None:
        original_join(thread, timeout=0.05)

    try:
        with mock.patch.object(threading.Thread, 'join', join):
            with pytest.raises(TimeoutError, match='Audio device did not close'):
                player.stop(0)
            assert entered.is_set()
            assert player.lock.acquire(blocking=False)
            player.lock.release()
            with pytest.raises(TimeoutError):
                player.stop(0)
            stream.close.assert_called_once()
    finally:
        release.set()
        player.stop(0)


def test_music_stop_keeps_stream_owned_by_live_worker() -> None:
    stream = mock.Mock()
    thread = mock.Mock()
    thread.is_alive.return_value = True
    player = x18_music.MusicPlayer([17, 18], ['X18'])
    player.thread = thread
    player.stream = stream

    with pytest.raises(TimeoutError, match='did not stop'):
        player.stop(0)

    assert player.thread is thread
    assert player.stream is stream
    stream.close.assert_not_called()


def test_music_skips_unreadable_track_and_continues_playing(tmp_path: Path) -> None:
    for name in ('bad.wav', 'good.wav'):
        (tmp_path / name).write_bytes(b'audio')
    reading = threading.Event()
    release = threading.Event()

    class WaitingOutput:
        def read(self, size: int) -> bytes:
            reading.set()
            release.wait(timeout=2)
            return b''

    bad = mock.Mock(stdout=io.BytesIO())
    bad.poll.return_value = 1
    bad.wait.return_value = 1
    good = mock.Mock(stdout=WaitingOutput())
    good.poll.return_value = 0
    good.wait.return_value = 0
    factory = mock.Mock(side_effect=[bad, good])
    player = x18_music.MusicPlayer(
        [17, 18],
        ['X18'],
        query_devices=lambda: [],
        stream_factory=lambda **kwargs: mock.Mock(),
        process_factory=factory,
    )

    with mock.patch('showco.x18.music.find_audio_device', return_value=(0, 'X18')):
        player.start([tmp_path], 0)
    assert reading.wait(timeout=1)
    assert player.status().state == 'playing'
    assert player.status().track == tmp_path / 'good.wav'
    assert 'Skipped bad.wav' in (player.status().error or '')
    stopper = threading.Thread(target=player.stop, args=(0,))
    stopper.start()
    assert player.stop_requested.wait(timeout=1)
    release.set()
    stopper.join(timeout=1)
    assert not stopper.is_alive()


def test_music_configuration_overrides_fade_and_return_channels(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / 'music.toml'
    config_path.write_text('fade_seconds = 3.5\nsource_channels = [15, 16]\n')

    config = music.load_config(config_path)

    assert config == music.MusicConfig(
        fade_seconds=3.5,
        source_channels=[15, 16],
    )


@pytest.mark.parametrize('phase', ['setup', 'teardown'])
def test_unconfigured_segment_stays_silent(phase: str) -> None:
    value, recs, player, routing = controller(with_audio=False)

    outcome = value.setup() if phase == 'setup' else value.teardown()

    assert outcome.ok
    assert recs.pause_recording.called == (phase == 'setup')
    player.start.assert_not_called()
    routing.enable.assert_not_called()
    routing.disable.assert_called_once()


def test_audio_paths_use_score_order_then_alphabetic_directory_order(
    tmp_path: Path,
) -> None:
    scored = tmp_path / 'scored'
    plain = tmp_path / 'plain'
    scored.mkdir()
    plain.mkdir()
    for p in [scored / 'a.flac', scored / 'b.flac', plain / 'b.mp3', plain / 'a.wav']:
        p.touch()
    (plain / 'notes.txt').touch()
    (scored / 'score.toml').write_text('files = ["b.flac", "a.flac"]\nshuffle = []\n')
    single = tmp_path / 'single.wav'
    single.touch()

    scores = x18_music.audio_files([scored, single, plain])

    assert [x18_music.ordered_tracks(s) for s in scores] == [
        [scored / 'b.flac', scored / 'a.flac'],
        [single],
        [plain / 'a.wav', plain / 'b.mp3'],
    ]


def test_weighted_shuffle_repeats_weights_and_plays_every_file_once() -> None:
    paths = [Path(f'{i}.wav') for i in range(4)]
    score = x18_music.Files(files=paths, shuffle=[1, 0])

    for _ in range(10):
        order = x18_music.ordered_tracks(score)
        assert set(order[:2]) == {paths[0], paths[2]}
        assert set(order[2:]) == {paths[1], paths[3]}


def test_uniform_shuffle_preserves_all_listed_files() -> None:
    paths = [Path(f'{i}.wav') for i in range(6)]
    score = x18_music.Files(files=paths, shuffle=True)
    with mock.patch(
        'showco.x18.music.random.SystemRandom', return_value=random.Random(1)
    ):
        orders = [x18_music.ordered_tracks(score) for _ in range(10)]
    assert all(sorted(o) == paths for o in orders)
    assert any(o != paths for o in orders)


def test_large_finite_weights_do_not_overflow() -> None:
    paths = [Path('a.wav'), Path('b.wav')]
    assert (
        sorted(x18_music.ordered_tracks(x18_music.Files(files=paths, shuffle=[1e308])))
        == paths
    )


@pytest.mark.parametrize('weights', [[-1], [float('nan')], [float('inf')]])
def test_invalid_shuffle_weights_are_rejected(weights: list[float]) -> None:
    with pytest.raises(ValueError, match='finite and nonnegative'):
        x18_music.Files(files=[Path('a.wav')], shuffle=weights)


@pytest.mark.parametrize('resume_ok', [True, False])
def test_abandon_closing_restarts_show_only_after_recording_resumes(
    tmp_path: Path, resume_ok: bool
) -> None:
    value, recs, player, routing = controller()
    path = tmp_path / 'closing.json'
    scene = x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18)
    settings.write_json_model(
        path,
        closing.ClosingRecord(
            operation_id='failed-show',
            phase='failed',
            room_scene=scene,
            error='Finalization failed after pausing recs',
        ),
    )
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='stopped',
    )
    restart = mock.Mock(return_value=result())
    restored = music.MusicController(
        recs,
        player,
        routing,
        music.MusicConfig(),
        streamo=stream,
        streamo_restart=restart,
        closing_state_path=path,
    )
    recs.action.side_effect = lambda command: (
        models.ActionResult(ok=False, message='cannot resume')
        if command == 'resume_recording' and not resume_ok
        else result()
    )

    if resume_ok:
        assert restored.abandon_closing().ok
        assert restored.status().mode == 'record'
        assert restored.closing.status().record is None
        assert not path.exists()
        restart.assert_not_called()
        assert (
            music.MusicState.model_validate_json(
                (tmp_path / 'music.json').read_text()
            ).mode
            == 'record'
        )
    else:
        with pytest.raises(ValueError, match='cannot resume'):
            restored.abandon_closing()
        assert restored.status().mode == 'fault'
        assert restored.closing.status().record is not None
        assert path.exists()
        restart.assert_not_called()
    routing.restore_room.assert_called_once_with(scene)
    assert recs.action.call_args_list == [
        mock.call('new_session'),
        mock.call('resume_recording'),
    ]


@pytest.mark.parametrize('finalizing', [False, True])
def test_closing_fault_is_reported_when_failure_record_cannot_be_saved(
    tmp_path: Path, finalizing: bool
) -> None:
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
    )
    value, recs, _, routing = controller(path=tmp_path / 'closing.json', streamo=stream)
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    assert value.teardown().ok
    assert value.closing.status().record is not None
    operation = value.closing.status().record.operation_id
    original_write = Path.write_bytes

    def write(path: Path, data: bytes) -> int:
        record = closing.ClosingRecord.model_validate_json(data)
        if record.phase == 'failed':
            raise OSError('disk full')
        return original_write(path, data)

    routing.isolate_instruments.side_effect = ValueError('routing failed')
    with mock.patch.object(Path, 'write_bytes', autospec=True, side_effect=write):
        stream.status.return_value = models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            closing=models.ClosingStatus(
                operation_id=operation,
                state='completed' if finalizing else 'failed',
                error=None if finalizing else 'encoder failed',
            ),
        )
        deadline = time.monotonic() + 5
        while value.status().mode != 'fault' and time.monotonic() < deadline:
            time.sleep(0.01)
        assert value.closing.stop(timeout=5)

    status = value.status()
    assert status.mode == 'fault'
    assert status.closing is not None
    assert status.closing.state == ('completed' if finalizing else 'failed')
    assert status.closing.operation_id == operation
    assert 'could not be saved: disk full' in str(status.error)
    assert ('routing failed' if finalizing else 'encoder failed') in str(status.error)
    assert value.closing.status().record is not None
    assert value.closing.status().record.phase == 'failed'
    assert value.closing.status().record.error == status.error
    recs.pause_recording.assert_not_called()
    value.close()


def test_shutdown_waits_for_finalization_before_muting_returns() -> None:
    paused = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    def stop_playback(command: str) -> models.ActionResult:
        assert command == 'stop_playback'
        paused.set()
        assert release.wait(timeout=15)
        return models.ActionResult(ok=True, message='Playback stopped')

    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
    )
    value, recs, player, routing = controller(streamo=stream)

    def close() -> None:
        value.close()
        closed.set()

    recs.action.side_effect = stop_playback
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    assert value.teardown().ok
    assert value.closing.status().record is not None
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(
            operation_id=value.closing.status().record.operation_id, state='completed'
        ),
    )
    assert paused.wait(timeout=5)
    status = value.status()
    assert status.mode == 'closing'
    assert status.closing is not None and status.closing.state == 'completed'
    shutdown = threading.Thread(target=close)
    shutdown.start()
    try:
        assert not closed.wait(timeout=0.1)
        player.stop.assert_not_called()
        routing.disable.assert_not_called()
        player.start.assert_not_called()
    finally:
        release.set()
        shutdown.join(timeout=5)
    assert closed.is_set()
    player.start.assert_called_once()
    player.stop.assert_called_once_with(0.0)
    routing.disable.assert_called_once_with()
    assert value.closing.stop(timeout=5)


def test_shutdown_requests_poweroff_while_closing_status_is_stalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observing = threading.Event()
    release = threading.Event()

    def stalled_status() -> models.StreamoStatus:
        if not stream.start_closing.called:
            return models.StreamoStatus(
                service=models.ServiceStatus(name='streamo', state='connected'),
                stream_state='streaming',
            )
        observing.set()
        assert release.wait(timeout=5)
        return models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            closing=models.ClosingStatus(
                operation_id=stream.start_closing.call_args.args[0], state='completed'
            ),
        )

    stream = mock.Mock()
    stream.status.side_effect = stalled_status
    value, recs, player, routing = controller(streamo=stream)
    value.poweroff = mock.Mock()
    value.mode = 'record'
    routing.capture_room.return_value = x18_music.RoomScene(
        master_fader=0.7, input_lr=[1] * 18
    )
    monkeypatch.setattr(music, 'SHUTDOWN_CLEANUP_SECONDS', 0.05)
    assert value.teardown().ok
    try:
        assert observing.wait(timeout=2)
        outcome = value.stop()

        assert outcome.ok
        assert 'Timed out waiting for music cleanup' in outcome.message
        value.poweroff.assert_called_once_with()
        routing.disable.assert_not_called()
        player.stop.assert_not_called()
    finally:
        release.set()
        assert value.closing.stop(timeout=2)
    recs.pause_recording.assert_not_called()
    player.start.assert_not_called()


def test_restarted_finalization_fault_survives_unwritable_storage(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'closing.json'
    record = closing.ClosingRecord(
        operation_id='interrupted-finalization',
        phase='finalizing',
        room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
    )
    settings.write_json_model(path, record)
    with mock.patch.object(Path, 'write_bytes', side_effect=OSError('disk full')):
        value, recs, player, routing = controller(path=path)
    status = value.status()
    assert status.mode == 'fault'
    assert status.restart_available
    assert 'restarted during finalization' in str(status.error)
    assert 'could not be saved: disk full' in str(status.error)
    assert status.closing is not None
    assert status.closing.operation_id == record.operation_id
    assert status.closing.state == 'unknown'
    local = value.closing.status()
    assert local.record is not None and local.record.phase == 'failed'
    assert local.remote is None
    recs.action.assert_not_called()
    player.start.assert_not_called()
    routing.disable.assert_not_called()
    value.close()


def test_manual_finish_preserves_remote_result_and_clears_local_fault(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'closing.json'
    record = closing.ClosingRecord(
        operation_id='locally-failed',
        phase='failed',
        error='routing failed',
        room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
    )
    settings.write_json_model(path, record)
    stream = mock.Mock()
    remote = models.ClosingStatus(operation_id=record.operation_id, state='completed')
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='stopped',
        closing=remote,
    )
    value, recs, player, routing = controller(path=path, streamo=stream)
    assert value.finish_closing().ok
    assert value.status().mode == 'teardown'
    assert value.status().error is None
    assert value.status().closing == remote
    saved = closing.ClosingRecord.model_validate_json(path.read_text())
    assert saved.phase == 'teardown-music-playing'
    assert saved.error is None
    assert (
        music.MusicState.model_validate_json((tmp_path / 'music.json').read_text()).mode
        == 'teardown'
    )
    stream.start_closing.assert_not_called()
    recs.pause_recording.assert_not_called()
    value.close()
    restored, _, _, _ = controller(path=path, streamo=stream)
    assert restored.status().mode == 'teardown'
    assert restored.status().error is None
    restored.close()


def test_resumed_observer_keeps_output_ownership_after_interrupted_resume(
    tmp_path: Path,
) -> None:
    settings.write_json_model(
        tmp_path / 'music.json', music.MusicState(mode='transitioning')
    )
    path = tmp_path / 'closing.json'
    record = closing.ClosingRecord(
        operation_id='interrupted-resume',
        phase='credits-running',
        room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
    )
    settings.write_json_model(path, record)
    entered = threading.Event()
    release = threading.Event()
    stream = mock.Mock()

    def status() -> models.StreamoStatus:
        entered.set()
        assert release.wait(timeout=5)
        return models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            closing=models.ClosingStatus(
                operation_id=record.operation_id, state='running'
            ),
        )

    stream.status.side_effect = status
    value, recs, player, routing = controller(path=path, streamo=stream)
    try:
        assert entered.wait(timeout=2)
        snapshot = value.status()
        assert snapshot.mode == 'closing'
        assert 'restarted during a show transition' in str(snapshot.error)
        assert value.closing.status().observing
        with pytest.raises(ValueError, match='Resolve the closing operation'):
            value.record()
        recs.action.assert_not_called()
        player.stop.assert_not_called()
        routing.disable.assert_not_called()
        stream.start_closing.assert_not_called()
    finally:
        release.set()
        value.close()


@pytest.mark.parametrize('save_ok', [True, False])
def test_recording_controls_wait_for_final_phase_save_and_failure_cleanup(
    tmp_path: Path, save_ok: bool
) -> None:
    from showco.runtime.app import ShowcoApp

    path = tmp_path / 'closing.json'
    settings.write_json_model(
        path,
        closing.ClosingRecord(
            operation_id='pending-phase-save',
            phase='credits-running',
            room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
        ),
    )
    entered = threading.Event()
    release = threading.Event()
    cleaning = threading.Event()
    finish_cleanup = threading.Event()
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(
            operation_id='pending-phase-save', state='completed'
        ),
    )
    original_write = Path.write_bytes

    def write(p: Path, text: bytes) -> int:
        if p.name.startswith('.music-'):
            entered.set()
            assert release.wait(timeout=5)
            if not save_ok:
                raise OSError('phase save failed')
        return original_write(p, text)

    def cleanup(seconds: float) -> None:
        cleaning.set()
        assert finish_cleanup.wait(timeout=5)

    with mock.patch.object(Path, 'write_bytes', autospec=True, side_effect=write):
        value, recs, player, routing = controller(path=path, streamo=stream)
        player.stop.side_effect = cleanup
        try:
            assert entered.wait(timeout=2)
            app = ShowcoApp(
                recs, stream, mock.Mock(), mock.Mock(), music_controller=value
            )
            for action in ['recs-pause-recording', 'recs-resume-recording']:
                assert not app.run_action({'action': action}).ok
            assert value.status().mode == 'closing'
            recs.action.assert_called_once_with('stop_playback')
            release.set()
            if not save_ok:
                assert cleaning.wait(timeout=2)
                assert value.status().mode == 'closing'
                assert not app.run_action({'action': 'recs-resume-recording'}).ok
            finish_cleanup.set()
            assert value.closing.stop(timeout=5)
            assert value.status().mode == ('teardown' if save_ok else 'fault')
        finally:
            release.set()
            finish_cleanup.set()
            value.close()


@pytest.mark.parametrize('phase', ['failed', 'teardown-music-playing'])
def test_resume_preserves_record_mode_when_old_evidence_cannot_be_deleted(
    tmp_path: Path, phase: str
) -> None:
    from showco.runtime.app import ShowcoApp

    path = tmp_path / 'closing.json'
    evidence = closing.ClosingRecord(
        operation_id='previous-closing',
        phase=phase,
        error='old closing failure' if phase == 'failed' else None,
        room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
    )
    settings.write_json_model(path, evidence)
    stream = mock.Mock()
    value, recs, player, routing = controller(path=path, streamo=stream)
    restart = mock.Mock(return_value=result())
    value.streamo_restart = restart
    original_unlink = Path.unlink

    def unlink(p: Path, missing_ok: bool = False) -> None:
        if p == path:
            raise PermissionError('cannot remove old closing evidence')
        original_unlink(p, missing_ok=missing_ok)

    try:
        app = ShowcoApp(recs, stream, mock.Mock(), mock.Mock(), music_controller=value)
        with mock.patch.object(Path, 'unlink', autospec=True, side_effect=unlink):
            outcome = app.run_action({'action': 'music-restart'})
        assert not outcome.ok
        assert 'cannot remove old closing evidence' in outcome.message
        assert closing.ClosingRecord.model_validate_json(path.read_text()) == evidence
        snapshot = value.status()
        assert snapshot.mode == 'record'
        assert snapshot.closing is None
        assert snapshot.error is None
        assert (
            music.MusicState.model_validate_json(
                (tmp_path / 'music.json').read_text()
            ).mode
            == 'record'
        )
        assert app.run_action({'action': 'music-record'}).ok
        assert recs.action.call_args_list == [
            mock.call('new_session'),
            mock.call('resume_recording'),
        ]
        restart.assert_not_called()
        routing.restore_room.assert_called_once_with(evidence.room_scene)
    finally:
        value.close()


@pytest.mark.parametrize('fault_saved', [True, False])
def test_closing_failure_remains_visible_after_interrupted_resume(
    tmp_path: Path, fault_saved: bool
) -> None:
    from showco.runtime.incidents import fault_details

    settings.write_json_model(
        tmp_path / 'music.json', music.MusicState(mode='transitioning')
    )
    path = tmp_path / 'closing.json'
    settings.write_json_model(
        path,
        closing.ClosingRecord(
            operation_id='resumed-closing',
            phase='credits-running',
            room_scene=x18_music.RoomScene(master_fader=0.7, input_lr=[1] * 18),
        ),
    )
    stream = mock.Mock()
    stream.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        closing=models.ClosingStatus(operation_id='resumed-closing', state='completed'),
    )
    original_write = Path.write_bytes

    def write(p: Path, text: bytes) -> int:
        if (
            not fault_saved
            and closing.ClosingRecord.model_validate_json(text).phase == 'failed'
        ):
            raise OSError('closing fault storage full')
        return original_write(p, text)

    _, recs, player, routing = controller()
    routing.isolate_instruments.side_effect = ValueError('closing routing failed')
    with mock.patch.object(Path, 'write_bytes', autospec=True, side_effect=write):
        value = music.MusicController(
            recs,
            player,
            routing,
            music.MusicConfig(),
            streamo=stream,
            closing_state_path=path,
        )
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                record = value.closing.status().record
                if record is not None and record.phase == 'failed':
                    break
                time.sleep(0.01)
            assert value.closing.stop(timeout=2)
            status = value.status()
            assert status.mode == 'fault'
            assert 'restarted during a show transition' in str(status.error)
            assert 'closing routing failed' in str(status.error)
            if not fault_saved:
                assert 'closing fault storage full' in str(status.error)
            assert status.closing is not None
            assert status.closing.state == 'completed'
            show = models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected')
                ),
                streamo=stream.status.return_value,
                music=status,
            )
            assert (
                next(m for n, m, _ in fault_details(show) if n == 'Music')
                == status.error
            )
        finally:
            value.close()


@pytest.mark.parametrize('stalled', [False, True])
def test_music_handles_truncated_or_stalled_decoder(
    tmp_path: Path, stalled: bool
) -> None:
    track = tmp_path / 'test.flac'
    track.touch()
    child = mock.Mock()
    reading = threading.Event()
    killed = threading.Event()

    def read(size: int) -> bytes:
        reading.set()
        if stalled:
            assert killed.wait(3)
            return b''
        return b'partial'

    child.stdout.read.side_effect = read
    child.kill.side_effect = killed.set
    child.poll.return_value = None
    child.wait.return_value = 0
    output = mock.Mock()
    player = x18_music.MusicPlayer(
        [17, 18],
        ['X18'],
        query_devices=lambda: [],
        stream_factory=lambda **kwargs: output,
        process_factory=mock.Mock(return_value=child),
    )
    with mock.patch('showco.x18.music.find_audio_device', return_value=(0, 'X18')):
        player.start([track], 0)
    assert reading.wait(1)
    if not stalled:
        assert player.thread is not None
        player.thread.join(1)
        assert player.status().state == 'failed'
        assert 'incomplete stereo frame' in (player.status().error or '')
    player.stop(0)
    assert killed.is_set() == stalled
    child.wait.assert_called_once()
    output.write.assert_not_called()
    output.close.assert_called_once()
