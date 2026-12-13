from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import tyro
from pydantic import BaseModel
from reccy.protocol import rpc
from reccy.reccy import ReccyStatus
from reccy.services import controller, paths
from streamo.config import STREAMO_SERVICE

from ..deployment import machine_role
from ..runtime.models import ActionResult, ClosingStatus, ServiceStatus, StreamoStatus

AUDIO_STALE_SECONDS = 5.0
ACTIVE_STREAM_STATES = {'publishing', 'streaming', 'muted'}
LOCAL_ACTIONS = {'mute', 'unmute', 'stop'}
STREAM_API_ACTIONS = {'update_stream_info', 'chat', 'announce', 'clip', 'marker'}


class StreamoHealthOptions(BaseModel, frozen=True):
    pass


def health_main(argv: list[str] | None = None) -> int:
    machine_role.require_target_machine('showco run streamo-health')
    tyro.cli(
        StreamoHealthOptions,
        prog='showco run streamo-health',
        args=argv,
        description='Check streamO health',
    )
    status = StreamoClient().status()
    if status.service.state == 'connected':
        return 0
    print(status.service.last_error or 'streamo is not healthy', file=sys.stderr)
    return 1


class StreamoClient:
    def __init__(
        self,
        *,
        control_endpoint: Path | str | None = None,
    ) -> None:
        self.control_endpoint = (
            control_endpoint
            or paths.service_paths(
                STREAMO_SERVICE, paths.current_platform()
            ).control_endpoint
        )

    def status(self, *, include_service_status: bool = True) -> StreamoStatus:
        try:
            status = self._call('status')
        except (
            rpc.RemoteError,
            ConnectionError,
            OSError,
            TimeoutError,
            ValueError,
        ) as error:
            service_paths = paths.service_paths(
                STREAMO_SERVICE, paths.current_platform()
            )
            default_endpoint = service_paths.control_endpoint
            manager_failure = None
            if (
                include_service_status
                and sys.platform == 'linux'
                and self.control_endpoint == default_endpoint
            ):
                try:
                    service = controller.ServiceController(
                        STREAMO_SERVICE, paths.current_platform()
                    ).status()
                except (OSError, subprocess.SubprocessError, ValueError):
                    pass
                else:
                    state, _, detail = service.details.partition('\n')
                    if service.installed and service.running is False:
                        if state == 'inactive':
                            return StreamoStatus(
                                service=ServiceStatus(
                                    name='streamo', state='connected'
                                ),
                                stream_state='stopped',
                            )
                        if state == 'failed':
                            manager_failure = detail or 'streamO service failed'
            last_failure = None
            if include_service_status and self.control_endpoint == default_endpoint:
                try:
                    saved = ReccyStatus.model_validate_json(
                        service_paths.status.read_bytes()
                    )
                except (OSError, ValueError):
                    pass
                else:
                    if not saved.running and saved.errors:
                        last_failure = (
                            f'Last streamO failure: {saved.errors[-1].message}'
                        )
            return StreamoStatus(
                service=ServiceStatus(
                    name='streamo',
                    state='error' if manager_failure else 'offline',
                    last_error=(
                        last_failure
                        or manager_failure
                        or (
                            f'streamO is not responding: its control socket '
                            f'{self.control_endpoint} does not exist. The service may '
                            'not be running or may have failed during startup. '
                            'Check the streamO service log for the cause.'
                            if isinstance(error, FileNotFoundError)
                            else str(error)
                        )
                    ),
                ),
                stream_state='failed' if manager_failure else 'unknown',
            )
        if not isinstance(status, dict):
            return StreamoStatus(
                service=ServiceStatus(
                    name='streamo',
                    state='error',
                    last_error='streamo status reply is not an object',
                )
            )
        stream_state = _string(status.get('state'))
        if stream_state not in {
            'stopped',
            'starting',
            'recovering',
            'publishing',
            'streaming',
            'muted',
            'stopping',
            'failed',
        }:
            return StreamoStatus(
                service=ServiceStatus(
                    name='streamo',
                    state='error',
                    last_error='streamO status reply has invalid state',
                )
            )
        assert stream_state is not None
        last_error = _health_error(status, stream_state)
        service_state = 'error' if last_error else 'connected'
        return StreamoStatus(
            service=ServiceStatus(
                name='streamo',
                state=service_state,
                last_error=last_error,
            ),
            stream_state=stream_state,
            streaming_service=_string(status.get('service')),
            endpoint_host=_string(status.get('endpoint_host')),
            capabilities=_strings(status.get('capabilities')),
            remote_health=_dictionary(status.get('remote_health')),
            muted=bool(status.get('muted')),
            ffmpeg_alive=bool(status.get('ffmpeg_alive')),
            audio_seconds=_float(status.get('audio_seconds')),
            last_audio_at=_float(status.get('last_audio_at')),
            clipping=bool(status.get('clipping')),
            output_bitrate_kbps=_float(status.get('output_bitrate_kbps')),
            closing=_closing(status.get('closing')),
        )

    def start_closing(self, operation_id: str) -> str:
        result = self._call('close_start', operation_id=operation_id)
        if not isinstance(result, dict) or result.get('operation_id') != operation_id:
            raise ValueError('streamO sent an invalid close_start response')
        return operation_id

    def action(self, command: str, **fields: object) -> ActionResult:
        try:
            result = self._call(command, **fields)
        except (
            rpc.RemoteError,
            ConnectionError,
            OSError,
            TimeoutError,
            ValueError,
        ) as error:
            return ActionResult(
                ok=False,
                message=str(error),
            )
        if command in LOCAL_ACTIONS and result == 'ok':
            return ActionResult(ok=True, message=f'streamo {command} succeeded')
        if command in STREAM_API_ACTIONS and isinstance(result, dict):
            return ActionResult(ok=True, message=f'streamo {command} succeeded')
        return ActionResult(
            ok=False,
            message=f'streamo sent an invalid {command} response',
        )

    def _call(self, command: str, **fields: object) -> object:
        options = {'timeout': 1.0} if command in {'status', 'stop'} else {}
        return rpc.Client(self.control_endpoint, role='showco', **options).call(
            command, **fields
        )


def _string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _float(value: object) -> float | None:
    if isinstance(value, int | float):
        return float(value)
    return None


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _dictionary(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        return None
    return value


def _closing(value: object) -> ClosingStatus | None:
    if not isinstance(value, dict):
        return None
    try:
        return ClosingStatus.model_validate(value)
    except ValueError:
        return None


def _health_error(status: dict[str, object], stream_state: str) -> str | None:
    if error := _string(status.get('last_error')):
        return error
    if stream_state == 'recovering':
        return _string(status.get('publish_error')) or 'streamO is retrying publication'
    audio = _dictionary(status.get('audio_input')) or {}
    paused = audio.get('intentional_pause') is True
    if stream_state in ACTIVE_STREAM_STATES or stream_state == 'starting':
        if 'output_stalled' in _strings(status.get('warnings')):
            return 'streamO encoder output has stalled'
        if not paused:
            if error := _string(status.get('audio_error')):
                return error
            if audio.get('connected') is False:
                return 'streamO has lost its audio input'
    if stream_state in ACTIVE_STREAM_STATES and status.get('service') == 'twitch':
        if error := _string(status.get('remote_health_error')):
            return error
        health = _dictionary(status.get('remote_health'))
        if health is None or health.get('state') != 'live':
            return (
                _string(health.get('detail')) if health is not None else None
            ) or 'Twitch broadcast has not been confirmed live'
        checked_at = _float(status.get('remote_health_updated_at'))
        if checked_at is None or time.time() - checked_at >= 90:
            return 'Twitch live confirmation is stale'
    if stream_state == 'failed':
        return 'streamO stream failed'
    if stream_state not in ACTIVE_STREAM_STATES:
        return None
    if not bool(status.get('ffmpeg_alive')):
        return 'streamO encoder is not running'
    if paused:
        return None
    if (last_audio_at := _float(status.get('last_audio_at'))) is None:
        return 'streamO has not received audio'
    if (stalled_seconds := time.time() - last_audio_at) > AUDIO_STALE_SECONDS:
        return f'streamO audio has not advanced for {stalled_seconds:.1f} seconds'
    return None
