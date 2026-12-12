import hashlib
import subprocess
import threading
import time
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, Field
from reccy.checks import Report
from reccy.configuration import settings
from reccy.protocol import rpc
from reccy.services.models import DaemonMetadata, Platform
from reccy.services.paths import service_paths
from recs.base.audio_stream import AudioClient
from recs.daemon.gui_protocol import AudioStatusResult
from streamo.config import STREAMO_SERVICE
from streamo.daemon import load_config
from streamo.managed import LaunchPermit, launch_permit_path
from streamo.preflight import check_encoders, check_media, forwarding_results
from streamo.recs_input import RecsConnection

from . import models

MAINTENANCE_RETRY_SECONDS = 5
MAX_MAINTENANCE_RETRY_SECONDS = 15
CLOCK_SYNC_MAX_AGE_SECONDS = 3600
CLOCK_SYNC_MARKER = Path('/run/systemd/timesync/synchronized')
LAUNCH_WINDOW_SECONDS = 90


class PublisherGrant(BaseModel, frozen=True):
    attempts: int = Field(default=0, ge=0)
    retry_after: float = Field(ge=0, allow_inf_nan=False)
    failure: str = ''
    launch_failed: bool = False

    def needs_recovery(self, publisher: models.StreamoStatus) -> bool:
        return publisher.toggle_starts_stream and (
            publisher.stream_state == 'failed' or self.launch_failed
        )


class TwitchRecovery:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.run: PublisherGrant | None = None
        self.error = ''
        self.lock = threading.Lock()
        self.stop_lock = threading.Lock()
        self.generation = 0
        self.permit_file: BinaryIO | None = None

    def authorize(
        self,
        run: PublisherGrant,
        generation: int,
        config_sha256: str | None,
        *,
        startup_timeout: float | None = None,
    ) -> bool:
        with self.lock:
            if generation != self.generation or self.stop_lock.locked():
                return False
            if self.path is not None:
                import fcntl

                if self.permit_file is not None:
                    self.permit_file.close()
                    self.permit_file = None
                try:
                    permit = LaunchPermit(
                        config_sha256=config_sha256 or '',
                        expires_at=time.monotonic() + LAUNCH_WINDOW_SECONDS,
                        startup_timeout=startup_timeout,
                    )
                    settings.write_json_model(self.path, permit, sync=False)
                    file = self.path.open('rb')
                    try:
                        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        file.close()
                        raise
                    self.permit_file = file
                except (OSError, ValueError) as error:
                    self.error = f'Cannot authorize managed publishing: {error}'
                    raise
            self.run = run
            self.error = ''
            return True

    def launch_failed(self, generation: int, message: str) -> None:
        with self.lock:
            if generation == self.generation and self.run is not None:
                self.run = self.run.model_copy(
                    update={'failure': message, 'launch_failed': True}
                )
                if self.permit_file is not None:
                    self.permit_file.close()
                    self.permit_file = None

    def schedule_retry(self, run: PublisherGrant, now: float) -> PublisherGrant | None:
        with self.lock:
            if self.run is not run:
                return None
            attempts = run.attempts + 1
            delay = min(
                attempts * MAINTENANCE_RETRY_SECONDS, MAX_MAINTENANCE_RETRY_SECONDS
            )
            self.run = run.model_copy(
                update={'attempts': attempts, 'retry_after': now + delay}
            )
            return self.run

    def reset_backoff(self, run: PublisherGrant) -> None:
        with self.lock:
            if self.run is run and (run.attempts or run.failure):
                self.run = PublisherGrant(retry_after=0)

    def cancel(self, *, generation: int | None = None) -> None:
        with self.lock:
            if generation is not None and generation != self.generation:
                return
            self.generation += 1
            self.run = None
            self.error = ''
            if self.permit_file is not None:
                self.permit_file.close()
                self.permit_file = None
            if self.path is not None:
                try:
                    self.path.unlink(missing_ok=True)
                except OSError:
                    # The closed lock has already revoked the grant.
                    pass

    def message(self, pending: bool, failure: str) -> str:
        run = self.run
        if self.error or run is None:
            return self.error
        if pending:
            detail = failure or run.failure
            return f'Automatic Twitch recovery scheduled. {detail}'.rstrip()
        return ''


class TwitchReadiness:
    def __init__(self, config: Path) -> None:
        self.config = config
        self.config_sha256: str | None = None

    def config_digest(self) -> str:
        return hashlib.sha256(self.config.read_bytes()).hexdigest()

    def check(self, show: models.ShowStatus) -> list[str]:
        recs = show.recs
        self.config_sha256 = None
        if (
            not recs.snapshot_available
            or recs.service.state != 'connected'
            or not recs.instance_token
            or not recs.session_directory
        ):
            return ['Fresh recs status is unavailable']
        blockers = []
        if recs.paused:
            blockers.append('Resume recs recording')
        disk = recs.disk
        if (
            disk is None
            or disk.on_system_disk is not False
            or disk.free_bytes <= 0
            or disk.alert_active
            or disk.paused_for_disk_space
        ):
            blockers.append('Mount and check the intended recording disk')
        if (routing := show.music.x18_usb_routing) is not None and not routing.ok:
            blockers.append(routing.message)
        if not clock_is_synchronized():
            blockers.append('Waiting for recent Pi clock synchronization')
        if blockers:
            return blockers
        try:
            metadata = DaemonMetadata.model_validate(
                settings.read(service_paths(STREAMO_SERVICE, Platform.linux).metadata)
            )
        except (OSError, ValueError):
            return ['Install the managed streamO service before starting Twitch']
        if metadata.argv != [
            'daemon',
            'run',
            '--config',
            str(self.config.resolve()),
            '--managed',
        ]:
            return ['Update the managed streamO service before starting Twitch']
        try:
            digest = self.config_digest()
            config = load_config(self.config, expected_sha256=digest)
        except (OSError, ValueError) as error:
            return [f'Cannot load streamO configuration ({type(error).__name__})']
        if config.recs_input is None or not config.recs_input.daemon:
            return ['Configure streamO to use audio from the recs daemon']
        connection = RecsConnection(config.recs_input)
        try:
            checks = [*check_media(config), check_encoders(config)]
            failures = [c.detail for c in checks if c.status == 'fail']
            if failures:
                return failures
            inspection = connection.inspect()
            if inspection.instance.start_token != recs.instance_token:
                return ['The recs daemon changed during the recovery check']
            if not connection.private_endpoint():
                return ['The recs control endpoint is writable by other users']
            forwarding = Report(
                results=forwarding_results(inspection),
                required=['enabled', 'idle', 'unmuted', 'unpaused'],
            )
            if not forwarding.ok:
                return ['The selected recs stereo pair is unavailable for forwarding']
            assert connection.client is not None
            audio = AudioStatusResult.model_validate(
                connection.client.call('audio_status')
            )
            recording_sources = {
                s.get('source')
                for s in audio.sources
                if isinstance(s.get('source'), str)
                and s.get('recording_enabled') is True
            }
            expected_sources = {c.device for c in recs.channels if c.device}
            if (
                not expected_sources <= recording_sources
                or inspection.source not in recording_sources
                or recs.offline_sources
            ):
                return ['recs is unable to write every required audio source']
            offer = connection.subscribe(inspection).subscription
            try:
                with AudioClient(offer, timeout=0.5) as client:
                    header, _ = client.receive()
                if header.input_status:
                    return ['The selected recs input reported a capture fault']
            finally:
                connection.cancel(offer.subscription_id, source=inspection.source)
        except (OSError, EOFError, ValueError, rpc.RemoteError) as error:
            return [
                'Cannot verify fresh samples from the selected recs pair '
                f'({type(error).__name__})'
            ]
        self.config_sha256 = digest
        return []


def clock_is_synchronized() -> bool:
    try:
        age = time.time() - CLOCK_SYNC_MARKER.stat().st_mtime
        if not 0 <= age <= CLOCK_SYNC_MAX_AGE_SECONDS:
            return False
        result = subprocess.run(
            ['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == 'yes'


def runtime_state_path() -> Path:
    return launch_permit_path()


def same_recording(current: models.RecsStatus, checked: models.RecsStatus) -> bool:
    return (
        current.service.state == 'connected'
        and current.snapshot_available
        and not current.paused
        and current.instance_token == checked.instance_token
        and current.session_directory == checked.session_directory
        and current.disk is not None
        and checked.disk is not None
        and current.disk.path == checked.disk.path
        and current.disk.on_system_disk is False
        and current.disk.free_bytes > 0
        and not current.disk.alert_active
        and not current.disk.paused_for_disk_space
        and current.offline_sources == checked.offline_sources
        and current.errors == checked.errors
    )
