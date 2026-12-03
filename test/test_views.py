from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path

from showco.runtime import gui_schema, models
from showco.runtime.views import (
    configured_page,
)


def channels_page(status: models.ShowStatus) -> str:
    return configured_page(gui_schema.current_gui().page('channels'), status)


def errors_page(errors: list[models.ErrorRecord]) -> str:
    status = models.ShowStatus(
        recs=models.RecsStatus(
            service=models.ServiceStatus(name='recs', state='connected'),
            errors=errors,
        ),
        streamo=models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='disabled')
        ),
    )
    return configured_page(gui_schema.current_gui().page('errors'), status)


def actions_page(
    action_log: list[models.ActionLogEntry], *, features: set[str] | None = None
) -> str:
    return configured_page(
        gui_schema.current_gui().page('actions'),
        models.ShowStatus(
            recs=models.RecsStatus(
                service=models.ServiceStatus(name='recs', state='connected')
            ),
            streamo=models.StreamoStatus(
                service=models.ServiceStatus(name='streamo', state='disabled')
            ),
            music=models.MusicStatus(
                mode='setup', track=Path('/music/setup/intro.mp3')
            ),
        ),
        action_log=action_log,
        features=features or {'streamo_enabled', 'lyte_enabled', 'music_enabled'},
    )


class ViewsTests(unittest.TestCase):
    def test_status_pages_have_five_page_navigation(self) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected')
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='offline')
                ),
            )
        )

        self.assertIn('href="/channels"', html)
        self.assertIn('href="/track-names"', html)
        self.assertNotIn('href="/health"', html)
        self.assertIn('href="/attributes"', html)
        self.assertIn('href="/actions"', html)
        self.assertIn('href="/errors"', html)
        self.assertNotIn('href="/home"', html)

    def test_actions_page_shows_music_modes_when_x18_music_is_configured(self) -> None:
        html = actions_page([])

        self.assertIn('Music mode', html)
        self.assertIn('Mode: setup. /music/setup/intro.mp3', html)
        self.assertIn('value="music-setup"', html)
        self.assertIn('value="music-record"', html)
        self.assertIn('value="music-teardown"', html)
        self.assertIn('data-disabled-when="" data-confirm="true"', html)
        self.assertIn('value="music-stop"', html)
        self.assertIn('Stops the broadcast, pauses recs, starts setup music', html)
        self.assertIn('starts a new recs session. Start Twitch separately.', html)
        self.assertIn('starts closing credits while recs', html)

    def test_channels_page_has_live_status_elements(self) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected')
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='disabled')
                ),
            )
        )

        self.assertIn('id="channels"', html)
        self.assertIn('new EventSource("/waveforms")', html)
        self.assertIn('function serviceDetail(service)', html)
        self.assertIn('function saveTrackName(form)', html)
        self.assertIn('review the current names before saving again', html)
        self.assertIn('  const WAVEFORM_SECONDS = 8', html)
        self.assertIn(
            '.levels {\n  grid-template-columns: repeat(3, minmax(0, 1fr));', html
        )
        self.assertIn('id="connection-status"', html)

    def test_errors_page_shows_recs_errors_without_controls(self) -> None:
        limit = gui_schema.current_gui().page('errors').sections[0].elements[0].limit
        html = errors_page(
            [
                models.ErrorRecord(
                    timestamp='2026-08-13T12:34:56.789Z',
                    message='disk almost full',
                )
            ]
        )

        self.assertIn('disk almost full', html)
        self.assertIn(f'data-limit="{limit}"', html)
        self.assertNotIn('Show all errors', html)
        self.assertNotIn('type="checkbox" role="switch"', html)

    def test_errors_page_shows_empty_recs_errors(self) -> None:
        html = errors_page([])

        self.assertIn('No errors', html)

    def test_errors_page_limits_previous_errors(self) -> None:
        limit = gui_schema.current_gui().page('errors').sections[0].elements[0].limit
        html = errors_page(
            [
                models.ErrorRecord(
                    timestamp=f'2026-08-13T12:34:{i:02}Z', message=str(i)
                )
                for i in range(limit + 1)
            ]
        )

        self.assertNotIn('>0</span>', html)
        self.assertIn(f'>{limit}</span>', html)

    def test_channels_page_has_track_name_editor_for_recs_channels(self) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    channels=[
                        models.ChannelLevel(
                            name='1',
                            state='healthy',
                            device='Mic',
                            channels=[1],
                            on=True,
                        ),
                        models.ChannelLevel(
                            name='2', state='healthy', device='Mic', channels=[2]
                        ),
                    ],
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='connected')
                ),
            )
        )

        self.assertIn('name="track_name" value="1"', html)
        self.assertIn('data-saved-track-name="1"', html)
        self.assertIn('class="channel-state indicator-red"', html)
        self.assertIn('aria-label="recording"', html)
        self.assertIn(
            '<canvas class="waveform" aria-label="Live waveform" '
            'data-element="waveform"></canvas>',
            html,
        )
        self.assertIn('<b>1</b>', html)
        self.assertNotIn('Channel 1', html)
        self.assertIn('>•</span>', html)
        self.assertEqual(html.count('id="save-track-names"'), 1)
        self.assertEqual(html.count('id="revert-track-names"'), 1)
        self.assertEqual(html.count('>Save</button>'), 1)
        self.assertEqual(html.count('>Revert</button>'), 1)
        self.assertNotIn('>healthy</span>', html)
        self.assertIn(
            '<label class="stereo" data-element="stereo"><input type="checkbox" '
            'data-action="recs-set-stereo">Stereo</label>',
            html,
        )
        self.assertIn(
            '<button class="calibrate-channel" type="button" '
            'data-action="recs-calibrate" data-element="calibrate">Calibrate</button>',
            html,
        )

    def test_channels_page_disables_mono_stereo_control_without_right_channel(
        self,
    ) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    channels=[
                        models.ChannelLevel(
                            name='2', state='healthy', device='Mic', channels=[2]
                        )
                    ],
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='connected')
                ),
            )
        )

        self.assertIn(
            '<label class="stereo" data-element="stereo"><input type="checkbox" '
            'data-action="recs-set-stereo" disabled>Stereo</label>',
            html,
        )

    def test_channels_page_checks_stereo_control(self) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    channels=[
                        models.ChannelLevel(
                            name='1-2',
                            state='healthy',
                            device='Mic',
                            channels=[1, 2],
                        )
                    ],
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='connected')
                ),
            )
        )

        self.assertIn(
            '<label class="stereo" data-element="stereo"><input type="checkbox" '
            'data-action="recs-set-stereo" checked>Stereo</label>',
            html,
        )

    def test_channels_page_shows_not_recording_channel_light(self) -> None:
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    channels=[
                        models.ChannelLevel(name='1', state='healthy', device='Mic'),
                    ],
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='connected')
                ),
            )
        )

        self.assertIn('class="channel-state indicator-green"', html)
        self.assertIn('aria-label="not recording"', html)

    def test_channels_page_escapes_track_names(self) -> None:
        name = '<img src=x onerror=alert(1)>'
        html = channels_page(
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    channels=[models.ChannelLevel(name=name, state='healthy')],
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='disabled')
                ),
            )
        )

        self.assertNotIn(name, html)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', html)

    def test_attributes_page_has_mutable_recs_attributes(self) -> None:
        status = models.ShowStatus(
            recs=models.RecsStatus(
                service=models.ServiceStatus(name='recs', state='connected')
            ),
            streamo=models.StreamoStatus(
                service=models.ServiceStatus(name='streamo', state='disabled')
            ),
        )
        html = configured_page(
            gui_schema.current_gui().page('attributes'),
            status,
            mutable_attributes=[
                models.MutableAttribute(
                    address='recording.noise_floor',
                    value=70.0,
                ),
                models.MutableAttribute(
                    address='recording.record_everything',
                    value=False,
                ),
            ],
        )

        self.assertIn('recs attributes', html)
        self.assertIn('id="mutable-attributes"', html)
        self.assertIn('data-address="recording.noise_floor"', html)
        self.assertIn('type="number" data-value-type="number" value="70.0"', html)
        self.assertIn('type="checkbox" data-value-type="boolean"', html)
        self.assertIn('saveMutableAttribute', html)

    def test_actions_page_cannot_start_twitch(self) -> None:
        html = actions_page([])

        self.assertNotIn('value="streamo-restart"', html)

    def test_actions_page_hides_stream_controls_when_disabled(self) -> None:
        html = actions_page([], features={'lyte_enabled', 'music_enabled'})

        self.assertNotIn('Restart Stream', html)
        self.assertNotIn('value="streamo-mute"', html)

    def test_actions_page_has_recs_protocol_controls(self) -> None:
        html = actions_page([])

        self.assertIn('value="recs-disk-status"', html)

    def test_playback_page_has_transport_controls(self) -> None:
        html = configured_page(
            gui_schema.current_gui().page('playback'),
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected')
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='disabled')
                ),
            ),
        )

        self.assertIn('href="/playback"', html)
        self.assertIn('value="recs-playback-play"', html)
        self.assertIn('value="recs-playback-stop"', html)
        self.assertIn('value="recs-playback-pause"', html)
        self.assertIn('name="seconds" value="-10"', html)
        self.assertIn('name="seconds" value="10"', html)
        self.assertIn('name="offset" value="-1"', html)
        self.assertIn('name="offset" value="1"', html)
        self.assertIn('script', html)

    def test_playback_page_shows_selected_session(self) -> None:
        html = configured_page(
            gui_schema.current_gui().page('playback'),
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected'),
                    playback=models.PlaybackStatus(
                        state='paused',
                        session=4,
                        source='X18',
                        channel='1',
                        output_channel='2',
                        position_seconds=65,
                        duration_seconds=130,
                    ),
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='disabled')
                ),
            ),
        )

        self.assertIn('Session 4: X18 channel 1 to output 2', html)
        self.assertIn('1:05 / 2:10', html)

    def test_actions_page_has_show_markers(self) -> None:
        html = actions_page([])

        for label in ['Show start', 'Song start', 'Interval', 'Show end']:
            self.assertIn(f'name="label" value="{label}"', html)
        self.assertIn('value="recs-list-devices"', html)
        self.assertIn('value="recs-new-session"', html)
        self.assertIn('value="recs-pause-recording"', html)
        self.assertIn('value="recs-resume-recording"', html)
        self.assertNotIn('value="recs-stop-recording"', html)
        self.assertNotIn('value="recs-start-recording"', html)
        self.assertIn('value="recs-marker"', html)
        self.assertIn('value="recs-set-noise-floor"', html)
        self.assertIn('value="recs-shutdown"', html)
        self.assertIn('<option value="cancel" selected>Cancel</option>', html)

    def test_actions_page_has_lyte_light_test(self) -> None:
        html = actions_page([])

        self.assertIn('value="lyte-test"', html)
        self.assertIn('>Test lights</button>', html)
        self.assertIn('button.setAttribute("aria-busy", "true")', html)
        self.assertIn('button:active, button[aria-busy="true"]', html)

    def test_actions_page_has_cable_test_defaults(self) -> None:
        html = actions_page([])

        self.assertIn('value="cable-test"', html)
        self.assertIn('name="channels" value="9-14"', html)
        self.assertIn('name="sends" value="1-6"', html)
        self.assertIn('name="duration-seconds"', html)
        self.assertIn('value="3"', html)

    def test_actions_page_shows_action_history_details(self) -> None:
        html = actions_page(
            [
                models.ActionLogEntry(
                    service='recs',
                    command='calibrate',
                    timestamp=datetime(2026, 9, 4, 12, 34, 56, tzinfo=timezone.utc),
                    result=models.ActionResult(ok=False, message='socket unavailable'),
                )
            ]
        )

        self.assertIn('12:34:56', html)
        self.assertIn('recs calibrate: socket unavailable', html)
        self.assertIn('class="failed"', html)

    def test_musicians_page_lists_add_and_edit_forms(self) -> None:
        from reccy.entities import Musician

        html = configured_page(
            gui_schema.current_gui().page('musicians'),
            models.ShowStatus(
                recs=models.RecsStatus(
                    service=models.ServiceStatus(name='recs', state='connected')
                ),
                streamo=models.StreamoStatus(
                    service=models.ServiceStatus(name='streamo', state='disabled')
                ),
            ),
            musicians={
                'mike': Musician(
                    name='mike',
                    other_names=['Michael'],
                    public_keys=['ssh-ed25519 AAA'],
                    links=['insta:mike'],
                )
            },
        )

        self.assertIn('href="/musicians"', html)
        self.assertIn('value="recs-musician-add"', html)
        self.assertIn('value="recs-musician-edit"', html)
        self.assertIn('name="name"', html)
        self.assertIn('insta:mike', html)
        self.assertNotIn('name="copyright_name"', html)
        self.assertNotIn('name="public_keys"', html)
