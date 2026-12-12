from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest import mock

from reccy.configuration import settings

from showco.runtime.models import RecsStatus, ServiceStatus, ShowStatus
from showco.streamo.client import StreamoClient


class StreamoTests(unittest.TestCase):
    def test_missing_socket_explains_how_to_investigate_startup(self) -> None:
        client = StreamoClient(control_endpoint=Path('/missing/streamo/gui.sock'))
        with mock.patch.object(
            client,
            '_call',
            side_effect=FileNotFoundError(2, 'No such file or directory'),
        ):
            status = client.status()
        self.assertEqual(status.service.state, 'offline')
        self.assertIn('/missing/streamo/gui.sock', status.service.last_error)
        self.assertIn('failed during startup', status.service.last_error)
        self.assertIn('service log', status.service.last_error)

    def test_control_endpoint_uses_streamo_service_socket(self) -> None:
        self.assertEqual(
            StreamoClient().control_endpoint,
            Path.home() / '.local/state/streamo/gui.sock',
        )

    def test_status_maps_successful_reply(self) -> None:
        client = FakeStreamoClient(
            {
                'state': 'streaming',
                'muted': True,
                'ffmpeg_alive': True,
                'audio_seconds': 12.0,
                'last_audio_at': time.time(),
                'clipping': False,
                'output_bitrate_kbps': 312.5,
            }
        )

        status = client.status()

        self.assertEqual(status.service.state, 'connected')
        self.assertEqual(status.stream_state, 'streaming')
        self.assertTrue(status.muted)
        self.assertEqual(status.audio_seconds, 12.0)
        self.assertEqual(status.output_bitrate_kbps, 312.5)

    def test_status_reports_failed_command(self) -> None:
        client = FakeStreamoClient(ConnectionError('not running'))

        with mock.patch(
            'showco.streamo.client.controller.ServiceController'
        ) as manager:
            manager.return_value.status.return_value.installed = False
            status = client.status()

        self.assertEqual(status.service.state, 'offline')
        self.assertEqual(status.service.last_error, 'not running')

    def test_linux_status_distinguishes_stopped_from_unavailable(self) -> None:
        client = FakeStreamoClient(ConnectionError('not running'))
        with (
            mock.patch('showco.streamo.client.sys.platform', 'linux'),
            mock.patch('showco.streamo.client.controller.ServiceController') as manager,
        ):
            service = manager.return_value.status.return_value
            service.installed = True
            for running, details, expected in [
                (False, 'inactive', 'stopped'),
                (False, 'failed', 'failed'),
                (False, 'inactive\nError: capture failed', 'stopped'),
                (True, 'active', 'unknown'),
            ]:
                with self.subTest(details=details):
                    service.running = running
                    service.details = details
                    status = client.status()
                    self.assertEqual(status.stream_state, expected)
                    self.assertTrue(status.toggle_available)

    def test_control_only_status_never_waits_for_service_manager(self) -> None:
        client = FakeStreamoClient(ConnectionError('not running'))
        with (
            mock.patch('showco.streamo.client.sys.platform', 'linux'),
            mock.patch('showco.streamo.client.controller.ServiceController') as manager,
        ):
            status = client.status(include_service_status=False)
        self.assertEqual(status.stream_state, 'unknown')
        manager.assert_not_called()

    def test_publisher_stop_rpc_has_a_short_deadline(self) -> None:
        client = StreamoClient()
        with mock.patch('showco.streamo.client.rpc.Client') as rpc:
            rpc.return_value.call.return_value = 'ok'
            self.assertTrue(client.action('stop').ok)
        rpc.assert_called_once_with(client.control_endpoint, role='showco', timeout=1.0)

    def test_status_reports_stream_failure(self) -> None:
        client = FakeStreamoClient({'state': 'failed', 'last_error': 'encoder exited'})

        status = client.status()

        self.assertEqual(status.service.state, 'error')
        self.assertEqual(status.service.last_error, 'encoder exited')

    def test_status_reports_missing_encoder(self) -> None:
        client = FakeStreamoClient(
            {
                'state': 'streaming',
                'ffmpeg_alive': False,
                'last_audio_at': 100.0,
            }
        )

        status = client.status()

        self.assertEqual(status.service.state, 'error')
        self.assertEqual(status.service.last_error, 'streamO encoder is not running')

    @mock.patch('showco.streamo.client.time.time', return_value=106.0)
    def test_status_reports_stalled_audio(self, current_time: mock.Mock) -> None:
        client = FakeStreamoClient(
            {
                'state': 'streaming',
                'ffmpeg_alive': True,
                'last_audio_at': 100.0,
            }
        )

        status = client.status()

        self.assertEqual(status.service.state, 'error')
        self.assertEqual(
            status.service.last_error,
            'streamO audio has not advanced for 6.0 seconds',
        )
        current_time.assert_called_once_with()

    def test_local_action_requires_ok_reply(self) -> None:
        result = FakeStreamoClient({'queued': True}).action('mute')

        self.assertFalse(result.ok)
        self.assertEqual(result.message, 'streamo sent an invalid mute response')

    def test_stream_api_action_accepts_object_reply(self) -> None:
        result = FakeStreamoClient({'data': []}).action('clip')

        self.assertTrue(result.ok)
        self.assertEqual(result.message, 'streamo clip succeeded')

    def test_stream_api_action_rejects_string_reply(self) -> None:
        result = FakeStreamoClient('ok').action('clip')

        self.assertFalse(result.ok)
        self.assertEqual(result.message, 'streamo sent an invalid clip response')

    def test_closing_operation_is_read_from_status(self) -> None:
        client = FakeStreamoClient(
            {
                'state': 'streaming',
                'ffmpeg_alive': True,
                'last_audio_at': time.time(),
                'closing': {
                    'operation_id': 'show-1',
                    'state': 'running',
                    'phase': 'page',
                    'page': 2,
                    'page_count': 3,
                },
            }
        )

        closing = client.status().closing

        self.assertIsNotNone(closing)
        self.assertEqual(closing.operation_id, 'show-1')
        self.assertEqual(closing.page, 2)

    def test_closing_start_requires_matching_operation_id(self) -> None:
        self.assertEqual(
            FakeStreamoClient({'operation_id': 'show-1'}).start_closing('show-1'),
            'show-1',
        )
        with self.assertRaisesRegex(ValueError, 'invalid close_start response'):
            FakeStreamoClient({'operation_id': 'other'}).start_closing('show-1')


class FakeStreamoClient(StreamoClient):
    def __init__(self, reply: str | dict[str, object] | ConnectionError) -> None:
        super().__init__()
        self.reply = reply

    def _call(self, command: str, **fields: object) -> str | dict[str, object]:
        if isinstance(self.reply, ConnectionError):
            raise self.reply
        return self.reply


if __name__ == '__main__':
    unittest.main()


def test_retry_retains_the_failure_and_stop_control() -> None:
    status = FakeStreamoClient(
        {'state': 'recovering', 'last_error': 'Connection dropped'}
    ).status()
    assert status.stream_state == 'recovering'
    assert status.service.last_error == 'Connection dropped'
    assert not status.toggle_starts_stream


def test_synthetic_audio_does_not_hide_loss_or_encoder_stalls() -> None:
    data = {
        'state': 'streaming',
        'ffmpeg_alive': True,
        'last_audio_at': time.time(),
        'audio_input': {'connected': False, 'intentional_pause': False},
        'audio_error': 'Waiting for recs audio',
    }
    status = FakeStreamoClient(data).status()
    assert status.service.last_error == 'Waiting for recs audio'
    data['audio_input'] = {'connected': False, 'intentional_pause': True}
    assert FakeStreamoClient(data).status().service.state == 'connected'
    data['warnings'] = ['output_stalled']
    status = FakeStreamoClient(data).status()
    assert status.service.last_error == 'streamO encoder output has stalled'


def test_invalid_stream_states_are_not_healthy() -> None:
    client = StreamoClient()
    for payload in [{}, {'state': None}, {'state': 'unknown'}]:
        with mock.patch.object(client, '_call', return_value=payload):
            status = client.status()
        assert status.service.state == 'error'
        assert 'invalid state' in str(status.service.last_error)


def test_unconfirmed_twitch_is_visible_as_a_fault_and_can_still_be_stopped() -> None:
    client = FakeStreamoClient(
        {
            'state': 'publishing',
            'service': 'twitch',
            'ffmpeg_alive': True,
            'last_audio_at': time.time(),
            'remote_health': {
                'state': 'offline',
                'detail': 'Twitch reports the channel offline',
            },
        }
    )
    status = client.status()
    assert status.service.state == 'error'
    assert status.service.last_error == 'Twitch reports the channel offline'
    assert status.toggle_available
    assert not status.toggle_starts_stream
    assert status.toggle_label == 'Stop Twitch attempt'
    recs = RecsStatus(service=ServiceStatus(name='recs', state='connected'))
    show = ShowStatus(recs=recs, streamo=status)
    assert show.twitch_message == 'Twitch live status is unverified'
    assert show.twitch_action == 'streamo-stop'


def test_twitch_confirmation_errors_and_staleness_are_not_healthy() -> None:
    for extra, expected in [
        (
            {'remote_health_error': 'Provider health unavailable'},
            'Provider health unavailable',
        ),
        (
            {
                'remote_health': {'state': 'live'},
                'remote_health_updated_at': time.time() - 91,
            },
            'Twitch live confirmation is stale',
        ),
        ({}, 'Twitch broadcast has not been confirmed live'),
    ]:
        status = FakeStreamoClient(
            {
                'state': 'streaming',
                'service': 'twitch',
                'ffmpeg_alive': True,
                'last_audio_at': time.time(),
                **extra,
            }
        ).status()
        assert status.service.state == 'error'
        assert status.service.last_error == expected


def test_fresh_twitch_live_confirmation_is_healthy() -> None:
    status = FakeStreamoClient(
        {
            'state': 'streaming',
            'service': 'twitch',
            'ffmpeg_alive': True,
            'last_audio_at': time.time(),
            'remote_health': {'state': 'live'},
            'remote_health_updated_at': time.time(),
        }
    ).status()
    assert status.service.state == 'connected'


def test_stopped_process_reports_its_saved_startup_failure(tmp_path: Path) -> None:
    from reccy.reccy import ErrorRecord, ReccyStatus
    from reccy.services import paths
    from streamo.config import STREAMO_SERVICE

    service_paths = paths.service_paths(STREAMO_SERVICE, paths.current_platform())
    status_path = tmp_path / 'status.json'
    settings.write_json_model(
        status_path,
        ReccyStatus(
            running=False,
            errors=[ErrorRecord(message='No internet connectivity detected')],
        ),
    )
    service_paths = service_paths.model_copy(update={'status': status_path})
    client = StreamoClient(control_endpoint=service_paths.control_endpoint)
    with (
        mock.patch(
            'showco.streamo.client.paths.service_paths', return_value=service_paths
        ),
        mock.patch('showco.streamo.client.sys.platform', 'darwin'),
        mock.patch.object(client, '_call', side_effect=ConnectionError('not running')),
    ):
        status = client.status()
    assert status.service.state == 'offline'
    assert (
        status.service.last_error
        == 'Last streamO failure: No internet connectivity detected'
    )
