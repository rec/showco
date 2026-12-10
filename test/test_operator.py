from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest import mock

from showco.runtime import models, people, rehearsal, views
from showco.runtime.app import ShowcoApp
from showco.runtime.mixer import MixerSpec
from showco.runtime.recs_channels import DeviceInventory


def test_main_keeps_actions_available_without_status() -> None:
    html = views.operator_page(False).split('<script>', 1)[0]
    assert 'Start show</button>' in html
    assert 'Stop show</button>' in html
    assert 'Shutdown</button>' in html
    assert 'disabled' not in html.split('<form', 1)[1]
    assert 'Acknowledge' not in html
    assert 'Diagnostics' not in html
    assert 'id="levels"' in html
    assert 'id="device"' not in html
    assert 'Rehearsal' not in html


def test_rehearsal_is_labeled_on_both_operator_tabs() -> None:
    for people_tab in (False, True):
        html = views.operator_page(people_tab, rehearsal_mode=True).split(
            '<script>', 1
        )[0]
        assert '>Rehearsal</span>' in html


def test_people_lists_rehearsal_musicians_after_restart(tmp_path: Path) -> None:
    path = tmp_path / 'musicians.json'
    recs = rehearsal.RehearsalRecsClient(path)
    assert recs.add_musician('sara', [], None, [], []).ok
    assert recs.edit_musician('sara', ['S.'], None, []).ok

    restored = rehearsal.RehearsalRecsClient(path)
    assert restored.musicians()['sara'].other_names == ['S.']
    html = views.operator_page(True).split('<script>', 1)[0]
    assert 'id="musician-options"' in html
    assert 'id="levels"' not in html


def test_people_controls_and_assignments_survive_rehearsal_restart(
    tmp_path: Path,
) -> None:
    musicians_path = tmp_path / 'musicians.json'
    mixer_path = tmp_path / 'mixer.json'
    recs = rehearsal.RehearsalRecsClient(musicians_path)
    osc = rehearsal.RehearsalMixerOsc(mixer_path)
    editor = people.People(recs, DeviceInventory([], None), lambda: nullcontext(osc))
    control = {'source': 'X18', 'channels': '1', 'on': 'true'}
    assert editor.act({'action': 'people-mute', **control}).ok
    assert recs.status().paused is False
    assert editor.act({'action': 'people-stereo', **control}).ok
    assert editor.act(
        {
            'action': 'people-assign',
            'source': 'X18',
            'channels': '1,2',
            'name': 'Sara',
            'instrument': 'Synth',
        }
    ).ok
    assert editor.act(
        {
            'action': 'people-profile',
            'musician': 'Sara',
            'name': 'Sara A.',
            'who': 'Performer',
            'instruments': 'Synth; Piano, Voice\nKeys',
        }
    ).ok
    assert osc.query('/ch/01/config/name') == 'Sara A. Synt'
    restarted_recs = rehearsal.RehearsalRecsClient(musicians_path)
    restarted_osc = rehearsal.RehearsalMixerOsc(mixer_path)
    editor = people.People(
        restarted_recs, DeviceInventory([], None), lambda: nullcontext(restarted_osc)
    )
    status = editor.status()
    assert set(status.musicians) == {'Sara A.'}
    assert status.musicians['Sara A.'].who == 'Performer'
    assert status.musicians['Sara A.'].instruments == [
        'Synth',
        'Piano',
        'Voice',
        'Keys',
    ]
    first = status.devices[0].tracks[0]
    assert first.channels == [1, 2]
    assert first.muted is True
    assert first.musician == 'Sara A.'
    assert first.instrument == 'Synth'
    assert status.devices[1].tracks[4].channels == [5, 6]
    assert not status.devices[1].tracks[4].stereo_editable


def test_rehearsal_converts_saved_musician_keys_and_assignments(tmp_path: Path) -> None:
    path = tmp_path / 'musicians.json'
    path.write_text('{"new-a11ce":{"name":"new-a11ce","display_name":"Alice Lee"}}')
    (tmp_path / 'tracks.json').write_text(
        '{"x18":[[1]],"assignments":{"X18":[{"musician":"new-a11ce","channels":[1]}]}}'
    )
    rehearsal.RehearsalRecsClient(path)
    restarted = rehearsal.RehearsalRecsClient(path)
    assert set(restarted.musicians()) == {'Alice Lee'}
    assert restarted.status().channel_musicians['X18'][0].musician == 'Alice Lee'


def test_shutdown_reports_recording_stopped_after_recs_confirms() -> None:
    recs = rehearsal.RehearsalRecsClient()

    def poweroff() -> None:
        assert recs.status().paused

    app = ShowcoApp(
        recs,
        None,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        poweroff=poweroff,
    )
    status = app.http_status()
    assert status is not None
    assert not status.shutdown_recording_confirmed

    assert app.run_action({'action': 'show-shutdown'}).ok

    status = app.http_status()
    assert status is not None
    assert status.shutdown_recording_confirmed


def test_people_rehearsal_assigns_the_instrument_to_the_selected_track() -> None:
    recs = rehearsal.RehearsalRecsClient()
    assert recs.add_musician('sara', [], None, [], []).ok
    assert recs.assign_musician('X18', [2], 'sara', 'guitar').ok
    track = next(c for c in recs.status().channels if c.channels == [2])
    assert track.name == 'sara · guitar'


def test_device_channel_count_survives_restart_and_tracks_live_count(
    tmp_path: Path,
) -> None:
    mixers = [MixerSpec(name='X18', audio_device_names=['X18'])]
    path = tmp_path / 'channels.json'
    recs = models.RecsStatus(
        service=models.ServiceStatus(name='recs', state='connected')
    )
    inventory = DeviceInventory(mixers, path)
    assert inventory.devices(recs) == {'X18': None}

    x18 = models.AudioDevice(
        name='persistent-id:x18',
        display_name='X18: USB Audio',
        channels=18,
        online=True,
    )
    inventory.remember(inventory.devices(recs.model_copy(update={'devices': [x18]})))

    restored = DeviceInventory(mixers, path)
    assert restored.devices(recs) == {
        'X18': models.AudioDevice(name='X18', channels=18, online=False)
    }
    changed = recs.model_copy(
        update={'devices': [x18.model_copy(update={'channels': 16})]}
    )
    restored.remember(restored.devices(changed))
    after_restart = DeviceInventory(mixers, path)
    assert after_restart.devices(recs) == {
        'X18': models.AudioDevice(name='X18', channels=16, online=False)
    }


def test_stop_marks_once_and_disconnects_a_late_publisher() -> None:
    launching = Event()
    release = Event()
    late_stop = Event()
    recs = mock.Mock(spec=rehearsal.RehearsalRecsClient)
    recs.action.return_value = models.ActionResult(ok=True, message='Marked')
    streamo = mock.Mock(spec=rehearsal.RehearsalStreamoClient)
    streamo.status.return_value = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='stopped',
    )

    def launch() -> models.ActionResult:
        launching.set()
        assert release.wait(5)
        return models.ActionResult(ok=True, message='Publishing')

    stop = mock.Mock()

    def disconnect() -> models.ActionResult:
        if release.is_set():
            late_stop.set()
        return models.ActionResult(ok=True, message='Stopped')

    stop.side_effect = disconnect
    app = ShowcoApp(
        recs,
        streamo,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        streamo_restart=launch,
        streamo_stop=stop,
    )
    app.performance_lock.set(True)
    assert app.run_action({'action': 'show-start'}).ok
    assert launching.wait(5)
    try:
        assert app.run_action({'action': 'show-start'}).ok
        assert app.run_action({'action': 'show-stop'}).ok
        assert stop.call_count == 1
    finally:
        release.set()
    assert late_stop.wait(5)
    assert recs.action.call_args_list == [
        mock.call('mark', label='Show start'),
        mock.call('mark', label='Show end'),
    ]


def test_manual_reconnect_replaces_pending_attempt_without_another_marker() -> None:
    connected = Event()
    retrying = Event()
    manual = Event()
    recs = mock.Mock(spec=rehearsal.RehearsalRecsClient)
    recs.action.return_value = models.ActionResult(ok=True, message='Marked')
    streamo = mock.Mock(spec=rehearsal.RehearsalStreamoClient)
    stopped = models.StreamoStatus(
        service=models.ServiceStatus(name='streamo', state='connected'),
        stream_state='stopped',
    )
    live = stopped.model_copy(
        update={'stream_state': 'streaming', 'ffmpeg_alive': True}
    )
    streamo.status.return_value = stopped

    def observe() -> models.StreamoStatus:
        status = streamo.status.return_value
        if status is live:
            connected.set()
        return status

    launch_count = 0

    def launch() -> models.ActionResult:
        nonlocal launch_count
        launch_count += 1
        if launch_count == 2:
            streamo.status.return_value = stopped.model_copy(
                update={'stream_state': 'starting', 'ffmpeg_alive': True}
            )
            retrying.set()
        else:
            streamo.status.return_value = live
            if launch_count == 3:
                manual.set()
        return models.ActionResult(ok=True, message='Publisher started')

    streamo.status.side_effect = observe
    app = ShowcoApp(
        recs,
        streamo,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        streamo_restart=launch,
        streamo_stop=lambda: models.ActionResult(ok=True, message='Stopped'),
    )
    with mock.patch.object(
        app.twitch, 'authorize', wraps=app.twitch.authorize
    ) as permit:
        try:
            assert app.run_action({'action': 'show-start'}).ok
            assert connected.wait(5)
            streamo.status.return_value = stopped
            assert retrying.wait(5)
            assert app.run_action({'action': 'show-start'}).message == 'Retry requested'
            assert manual.wait(5)
            assert permit.call_args.kwargs['startup_timeout'] == 0.2
            recs.action.assert_called_once_with('mark', label='Show start')
        finally:
            app.run_action({'action': 'show-stop'})
