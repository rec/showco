from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from unittest import mock

import pytest

from showco.runtime import models, rehearsal, show
from showco.runtime.app import ShowcoApp
from showco.runtime.music import ShutdownResult

START = {'action': 'show-start'}
STOP = {'action': 'show-stop'}
SHUTDOWN = {'action': 'show-shutdown'}
CABLE = {'action': 'cable-test', 'channels': '9', 'sends': '1'}
OK = models.ActionResult(ok=True, message='ok')


def application(
    stream: rehearsal.RehearsalStreamoClient,
    *,
    tester: mock.Mock | None = None,
    music: mock.Mock | None = None,
) -> ShowcoApp:
    recs = rehearsal.RehearsalRecsClient()
    return ShowcoApp(
        recs,
        stream,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        streamo_restart=stream.restart,
        streamo_stop=lambda: stream.action('stop'),
        cable_tester=tester,
        music_controller=music,
        poweroff=lambda: None,
    )


def test_stream_only_stop_allows_republishing_with_one_marker_pair() -> None:
    stream = rehearsal.RehearsalStreamoClient()
    started = Event()
    original = stream.restart

    def restart() -> models.ActionResult:
        result = original()
        started.set()
        return result

    with mock.patch.object(stream, 'restart', side_effect=restart):
        app = application(stream)
        with mock.patch.object(app.recs, 'action', wraps=app.recs.action) as recorder:
            try:
                assert app.run_action(START).ok
                assert app.run_action({'action': 'streamo-stop'}).ok
                assert app.run_action(START).ok
                assert started.wait(2)
            finally:
                app.run_action(STOP)
            assert recorder.call_args_list == [
                mock.call('mark', label='Show start'),
                mock.call('mark', label='Show end'),
            ]


def test_main_waits_for_a_canceled_maintenance_launch_before_restarting() -> None:
    stream = rehearsal.RehearsalStreamoClient()
    stream.stopped = True
    app = application(stream)
    entered, release, restarted = Event(), Event(), Event()

    def launch() -> models.ActionResult:
        if not entered.is_set():
            entered.set()
            assert release.wait(3)
        else:
            restarted.set()
        return stream.restart()

    with (
        ThreadPoolExecutor(1) as pool,
        mock.patch.object(app, 'streamo_restart', side_effect=launch) as start,
    ):
        old = pool.submit(app.run_action, {'action': 'streamo-start'})
        try:
            assert entered.wait(1)
            assert app.run_action(STOP).ok
            assert app.run_action(START).ok
            release.set()
            assert not old.result(2).ok
            assert restarted.wait(2)
            assert app.run_action(START).message == 'Show already started'
            assert start.call_count == 2
        finally:
            release.set()
            app.run_action(STOP)


def test_worker_failures_leave_start_available() -> None:
    stream = rehearsal.RehearsalStreamoClient()
    app = application(stream)
    with mock.patch.object(Thread, 'start', side_effect=RuntimeError('out of threads')):
        assert not app.run_action(START).ok
    with mock.patch.object(stream, 'status', side_effect=RuntimeError('probe failed')):
        with mock.patch.object(Thread, 'start', autospec=True) as scheduled:
            assert app.run_action(START).ok
        scheduled.call_args.args[0].run()
    assert 'probe failed' in (app.show.error or '')
    try:
        assert app.run_action(START).message == 'Starting show'
    finally:
        app.run_action(STOP)


def test_shutdown_supersedes_stop_during_end_marker() -> None:
    stream = rehearsal.RehearsalStreamoClient()
    music = mock.Mock()
    music.status.return_value = models.MusicStatus(mode='record')
    music.stop.return_value = ShutdownResult(ok=False, message='rejected')
    app = application(stream, music=music)
    entered, release, cancelled = Event(), Event(), Event()
    assert app.run_action(START).ok
    original = app.recs.action

    def marker(command: str, **fields: object) -> models.ActionResult:
        if fields.get('label') == 'Show end':
            entered.set()
            assert release.wait(3)
        return original(command, **fields)

    with (
        ThreadPoolExecutor(2) as pool,
        mock.patch.object(app.recs, 'action', side_effect=marker),
    ):
        end = pool.submit(app.run_action, STOP)
        assert entered.wait(1)
        with mock.patch.object(app.show.wakeup, 'set', side_effect=cancelled.set):
            off = pool.submit(app.run_action, SHUTDOWN)
            assert cancelled.wait(1)
            release.set()
            assert not off.result(2).ok
            assert end.result(2).ok
    music.teardown.assert_not_called()
    music.stop.assert_called_once()
    assert not app.recs.status().paused


def test_stop_cancels_preparation_before_any_marker_or_launch() -> None:
    stream = rehearsal.RehearsalStreamoClient()
    music = mock.Mock()
    music.status.return_value = models.MusicStatus(mode='setup')
    entered, cancelled = Event(), Event()

    def prepare() -> models.ActionResult:
        entered.set()
        assert cancelled.wait(2)
        return OK

    music.begin_show.side_effect = prepare
    music.teardown.return_value = OK
    app = application(stream, music=music)
    with (
        ThreadPoolExecutor(1) as pool,
        mock.patch.object(app.recs, 'action') as recorder,
        mock.patch.object(app.show.wakeup, 'set', side_effect=cancelled.set),
    ):
        start = pool.submit(app.run_action, START)
        assert entered.wait(1)
        assert app.run_action(STOP).ok
        assert not start.result(1).ok
        recorder.assert_not_called()


def test_cable_test_refuses_an_independently_started_stream() -> None:
    tester = mock.Mock()
    app = application(rehearsal.RehearsalStreamoClient(), tester=tester)
    assert not app.run_action(CABLE).ok
    tester.run.assert_not_called()


@pytest.mark.parametrize('action', [START, SHUTDOWN])
def test_main_waits_for_cable_restoration_before_changing_outputs(
    action: dict[str, str],
) -> None:
    stream = rehearsal.RehearsalStreamoClient()
    stream.stopped = True
    entered, restored = Event(), Event()
    tester = mock.Mock(cancelled=Event())

    def test(*args: object, **kwargs: object) -> None:
        entered.set()
        assert tester.cancelled.wait(2)
        restored.set()
        raise InterruptedError('cancelled')

    tester.run.side_effect = test
    app = application(stream, tester=tester)
    assert app.run_action(CABLE).ok
    assert entered.wait(1)
    assert 'cable test' in app.run_action({'action': 'streamo-start'}).message
    assert app.run_action(action).ok
    assert restored.is_set()
    try:
        assert not app.run_action(CABLE).ok
        tester.run.assert_called_once()
    finally:
        app.run_action(STOP)


@pytest.mark.parametrize('stop_after', [1, 2, 3, 4, 5])
def test_reconnect_deadlines_and_unknown_delivery(
    monkeypatch: pytest.MonkeyPatch,
    stop_after: int,
) -> None:
    stream = rehearsal.RehearsalStreamoClient()
    live = stream.status()
    unknown = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='offline')
    )
    starting = live.model_copy(update={'stream_state': 'starting'})
    failed = live.model_copy(update={'stream_state': 'failed', 'ffmpeg_alive': False})
    timer = mock.Mock()
    timer.monotonic.return_value = 0.0
    monkeypatch.setattr(show, 'time', timer)
    attempts = []
    done = Event()

    def restart() -> models.ActionResult:
        attempts.append(timer.monotonic())
        return OK

    def wait(seconds: float) -> None:
        timer.monotonic.return_value += seconds
        if len(attempts) == stop_after:
            assert app.run_action(STOP).ok
            done.set()

    def status() -> models.StreamoStatus:
        if not timer.monotonic():
            return live
        if timer.monotonic() < 0.3:
            return unknown
        return starting if attempts else failed

    with (
        mock.patch.object(stream, 'restart', side_effect=restart),
        mock.patch.object(stream, 'status', side_effect=status),
    ):
        app = application(stream)
        with mock.patch.object(app.show.wakeup, 'wait', side_effect=wait):
            try:
                assert app.run_action(START).ok
                assert done.wait(2)
            finally:
                app.show.suspend()
    assert attempts == pytest.approx([0.3, 0.5, 1.5, 3.5, 5.5][:stop_after])
