from __future__ import annotations

import math
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter
from reccy.configuration import settings
from reccy.entities import Musician
from recs.base.waveform import (
    WaveformBatchData,
    WaveformLayoutData,
    WaveformTrackData,
    WaveformTrackLayout,
)
from recs.musicians import (
    MusicianAssignments,
    SourceMusician,
    name_keyed_musicians,
    remove_assignment,
    rename_assignments,
    replace_assignment,
)

from ..streamo.client import StreamoClient
from ..x18.music import MusicPlayer, MusicPlayerStatus, X18MusicRouting
from . import models, music
from .lyte import LyteClient
from .mixer import MixersMonitor
from .recs import RecsClient
from .recs_channels import stereo_tracks, track_name
from .system import SystemMonitor
from .waveforms import WaveformBridge

REHEARSAL_INPUTS = {'X18': 18, 'Flow 8': 8}
MUSICIANS = TypeAdapter(dict[str, Musician])
OSC_VALUES = TypeAdapter(dict[str, str | int | float | bool])


class RehearsalTracks(BaseModel, frozen=True):
    x18: list[list[int]]
    assignments: MusicianAssignments = Field(default_factory=dict)
    names: dict[str, dict[str, int]] = Field(default_factory=dict)


class RehearsalRecsClient(RecsClient):
    def __init__(self, musicians_path: Path | None = None) -> None:
        super().__init__()
        self.started_at = time.time()
        self.recording_since: float | None = self.started_at
        self.recorded_seconds = 0.0
        self.recording_lock = threading.Lock()
        self.playback = models.PlaybackStatus()
        self.calibration_count = 0
        self.rehearsal_tracks = [[channel] for channel in range(1, 19)]
        self.rehearsal_track_names: dict[str, dict[str, int]] = {}
        self.channel_musicians: MusicianAssignments = {}
        self.rehearsal_musicians: dict[str, Musician] = {}
        self.musicians_path = musicians_path
        self.tracks_path = (
            musicians_path.with_name('tracks.json') if musicians_path else None
        )
        if musicians_path is not None:
            try:
                self.rehearsal_musicians = MUSICIANS.validate_python(
                    settings.read(musicians_path)
                )
            except FileNotFoundError:
                pass
        if self.tracks_path is not None:
            try:
                tracks = RehearsalTracks.model_validate(settings.read(self.tracks_path))
            except FileNotFoundError:
                pass
            else:
                self.rehearsal_tracks = tracks.x18
                self.rehearsal_track_names = tracks.names
                self.channel_musicians = tracks.assignments
        profiles, self.channel_musicians = name_keyed_musicians(
            self.rehearsal_musicians, self.channel_musicians
        )
        if profiles != self.rehearsal_musicians:
            self._save_tracks()
            self._save_musicians(profiles)
        self.rehearsal_attributes: dict[str, object] = {
            'recording.longest_file_time': 0.0,
            'recording.record_everything': False,
        }

    def status(self) -> models.RecsStatus:
        with self.recording_lock:
            now = time.time()
            started_at = self.started_at
            recording_since = self.recording_since
            recorded = self.recorded_seconds
            playback = self.playback
        if recording_since is not None:
            recorded += now - recording_since
        elapsed = now - started_at
        return models.RecsStatus(
            service=models.ServiceStatus(
                name='recs',
                state='connected',
            ),
            snapshot_available=True,
            paused=recording_since is None,
            session_started_at=started_at,
            session_directory=f'/rehearsal/recordings/{started_at}',
            instance_token='rehearsal',
            elapsed_seconds=elapsed,
            recorded_seconds=recorded,
            file_size=recorded * 9_000_000,
            file_count=sum(REHEARSAL_INPUTS.values()),
            devices=[
                models.AudioDevice(name=n, channels=c, online=True)
                for n, c in REHEARSAL_INPUTS.items()
            ],
            playback=playback,
            channel_musicians=self.channel_musicians,
            channels=[
                c.model_copy(
                    update={
                        'name': track_name(
                            self.rehearsal_track_names, c.device, c.channels[0]
                        )
                        or c.name,
                        'recorded_seconds': recorded,
                    }
                )
                for c in (
                    rehearsal_channels(elapsed, self.rehearsal_tracks)
                    + rehearsal_channels(
                        elapsed, [[1], [2], [3], [4], [5, 6], [7, 8]], 'Flow 8'
                    )
                )
            ],
            errors=[],
            disk=models.RecordingDiskStatus(
                path='/media/showco/recordings',
                used_bytes=48 * 1024**3,
                free_bytes=208 * 1024**3,
                total_bytes=256 * 1024**3,
                estimated_seconds_remaining=18 * 3600,
            ),
        )

    def calibrate(
        self, device: str = '', channels: list[int] | None = None
    ) -> models.ActionResult:
        self.calibration_count += 1
        return models.ActionResult(
            ok=True,
            message=f'rehearsal recs calibration {self.calibration_count}',
        )

    def musicians(self) -> dict[str, Musician]:
        return dict(self.rehearsal_musicians)

    def assign_musician(
        self,
        source: str,
        channels: list[int],
        name: str,
        instrument: str,
        *,
        operator: bool = False,
    ) -> models.ActionResult:
        musician = self.rehearsal_musicians.get(name)
        if musician is None:
            return models.ActionResult(ok=False, message=f'Unknown musician: {name}')
        track = next(
            (
                c
                for c in self.status().channels
                if c.device == source and c.channels == channels
            ),
            None,
        )
        if track is None and not (
            operator and source == 'X18' and channels == [17, 18]
        ):
            return models.ActionResult(
                ok=False, message='Choose a mono track or stereo pair'
            )
        label = f'{name} · {instrument}' if instrument else name
        if operator:
            label = f'{"-".join(str(c) for c in channels)} · {label}'
        result = self.set_track_name(
            source, str(channels[0]), label, track.name if track else None
        )
        if result.ok:
            replace_assignment(
                self.channel_musicians,
                source,
                SourceMusician(
                    musician=name,
                    channels=channels,
                    instrument=instrument if operator else None,
                ),
            )
            self._save_tracks()
            if operator and instrument and instrument not in musician.instruments:
                updated = musician.model_copy(
                    update={'instruments': [*musician.instruments, instrument]}
                )
                self.save_musician_profile(updated, previous_name=name)
        return result

    def unassign_musician(
        self, source: str, channels: list[int], name: str
    ) -> models.ActionResult:
        remove_assignment(self.channel_musicians, source, name, channels)
        return self.set_track_name(source, str(channels[0]), '', None)

    def save_musician_profile(
        self, musician: Musician, *, previous_name: str | None = None
    ) -> models.ActionResult:
        name = musician.name
        updated = dict(self.rehearsal_musicians)
        if previous_name is not None and previous_name != name:
            for source, assignments in self.channel_musicians.items():
                names = self.rehearsal_track_names.get(source, {})
                for assignment in assignments:
                    if assignment.musician == previous_name:
                        track = track_name(
                            self.rehearsal_track_names, source, assignment.channels[0]
                        )
                        instrument = assignment.instrument
                        suffix = f' · {instrument}' if instrument else ''
                        old_label = previous_name + suffix
                        if track == old_label or track.endswith(f' · {old_label}'):
                            new_label = track.removesuffix(old_label) + name + suffix
                            names[new_label] = names.pop(track)
            self.channel_musicians = rename_assignments(
                self.channel_musicians, {previous_name: name}
            )
            self._save_tracks()
            del updated[previous_name]
        updated[name] = musician
        self._save_musicians(updated)
        return models.ActionResult(ok=True, message=f'Rehearsal saved musician {name}')

    def _save_musicians(self, musicians: dict[str, Musician]) -> None:
        if self.musicians_path is not None:
            settings.write_text_atomically(
                self.musicians_path,
                MUSICIANS.dump_json(musicians, indent=2, exclude_defaults=True).decode()
                + '\n',
            )
        self.rehearsal_musicians = musicians

    def add_musician(
        self,
        name: str,
        other_names: list[str],
        copyright_name: str | None,
        public_keys: list[str],
        links: list[str],
    ) -> models.ActionResult:
        if name in self.rehearsal_musicians:
            return models.ActionResult(
                ok=False, message=f'Musician already exists: {name}'
            )
        return self._save_rehearsal_musician(
            name, other_names, copyright_name, public_keys, links
        )

    def edit_musician(
        self,
        name: str,
        other_names: list[str],
        public_keys: list[str] | None,
        links: list[str],
    ) -> models.ActionResult:
        musician = self.rehearsal_musicians.get(name)
        if musician is None:
            return models.ActionResult(ok=False, message=f'Unknown musician: {name}')
        return self.save_musician_profile(
            musician.model_copy(
                update={
                    'other_names': other_names,
                    'public_keys': musician.public_keys
                    if public_keys is None
                    else public_keys,
                    'links': links,
                }
            ),
            previous_name=name,
        )

    def _save_rehearsal_musician(
        self,
        name: str,
        other_names: list[str],
        copyright_name: str | None,
        public_keys: list[str],
        links: list[str],
    ) -> models.ActionResult:
        musician = Musician(
            name=name,
            other_names=other_names,
            copyright_name=copyright_name,
            public_keys=public_keys,
            links=links,
        )
        return self.save_musician_profile(musician)

    def _save_tracks(self) -> None:
        if self.tracks_path is not None:
            settings.write_json_model(
                self.tracks_path,
                RehearsalTracks(
                    x18=self.rehearsal_tracks,
                    names=self.rehearsal_track_names,
                    assignments=self.channel_musicians,
                ),
            )

    def set_track_name(
        self, device: str, channel: str, track_name: str, expected_name: str | None
    ) -> models.ActionResult:
        device = device.strip()
        channel = channel.strip()
        track_name = track_name.strip()
        if not device or not channel:
            return models.ActionResult(
                ok=False, message='rehearsal recs track name missing'
            )
        channel_number = int(channel.partition('-')[0])
        names = self.rehearsal_track_names.setdefault(device, {})
        current_name = next((n for n, i in names.items() if i == channel_number), '')
        if not current_name:
            current_name = next(
                (
                    c.name
                    for c in self.status().channels
                    if c.device == device and c.channels[:1] == [channel_number]
                ),
                '',
            )
        if expected_name != current_name:
            return models.ActionResult(
                ok=False,
                message=(
                    'Track name changed in recs; '
                    'review the current name before saving again'
                ),
            )
        for name, value in list(names.items()):
            if value == channel_number:
                del names[name]
        if track_name:
            names[track_name] = channel_number
        self._save_tracks()
        return models.ActionResult(
            ok=True, message=f'rehearsal recs track name {track_name}'
        )

    def set_stereo(self, device: str, channels: list[int]) -> models.ActionResult:
        if device != 'X18':
            return models.ActionResult(
                ok=False, message='Flow 8 stereo strips are fixed'
            )
        tracks = stereo_tracks(self.status().channels, device, channels)
        if isinstance(tracks, models.ActionResult):
            return tracks
        self.rehearsal_tracks = tracks
        self._save_tracks()
        return models.ActionResult(ok=True, message='rehearsal recs stereo updated')

    def mutable_attributes(self) -> list[models.MutableAttribute]:
        return [
            models.MutableAttribute(address=a, value=v)
            for a, v in self.rehearsal_attributes.items()
        ]

    def set_attr(self, address: str, value: object) -> models.ActionResult:
        if address not in self.rehearsal_attributes:
            return models.ActionResult(
                ok=False,
                message=f'rehearsal recs unknown attribute {address}',
            )
        self.rehearsal_attributes[address] = value
        return models.ActionResult(ok=True, message=f'rehearsal recs set {address}')

    def action(self, command: str, **fields: object) -> models.ActionResult:
        with self.recording_lock:
            now = time.time()
            match command:
                case 'pause_recording':
                    self._pause_recording(now)
                case 'resume_recording' if self.recording_since is None:
                    self.recording_since = now
                case 'new_session':
                    self.started_at = now
                    self.recorded_seconds = 0.0
                    if self.recording_since is not None:
                        self.recording_since = now
                case 'play_session' | 'continue_playback':
                    self.playback = models.PlaybackStatus(state='playing', session=-1)
                case 'pause_playback' if self.playback.state == 'playing':
                    self.playback = self.playback.model_copy(update={'state': 'paused'})
                case 'stop_playback':
                    self.playback = models.PlaybackStatus()
        if fields:
            return models.ActionResult(
                ok=True, message=f'rehearsal recs {command} {fields} succeeded'
            )
        return models.ActionResult(
            ok=True, message=f'rehearsal recs {command} succeeded'
        )

    def pause_recording(self) -> bool:
        with self.recording_lock:
            return self._pause_recording(time.time())

    def shutdown(self) -> models.ActionResult:
        return models.ActionResult(ok=True, message='rehearsal recs shutdown requested')

    def _pause_recording(self, now: float) -> bool:
        if self.recording_since is None:
            return False
        self.recorded_seconds += now - self.recording_since
        self.recording_since = None
        return True


class RehearsalLyteClient(LyteClient):
    def __init__(self) -> None:
        super().__init__(enabled=True)
        self.animation = 'idle'

    def status(self) -> models.LyteStatus:
        return models.LyteStatus(
            service=models.ServiceStatus(name='lyte', state='connected'),
            running=True,
            animations=['idle', 'circle', 'square'],
            active_animation=self.animation,
        )

    def select_animation(self, name: str) -> models.ActionResult:
        if name not in self.status().animations:
            return models.ActionResult(
                ok=False, message=f'Unknown rehearsal look: {name}'
            )
        self.animation = name
        return models.ActionResult(ok=True, message=f'Rehearsal look selected: {name}')

    def test(self) -> models.ActionResult:
        return models.ActionResult(
            ok=True, message='Rehearsal light test; no physical output'
        )


class RehearsalStreamoClient(StreamoClient):
    def __init__(self) -> None:
        self.started_at = time.time()
        self.muted = False
        self.stopped = False
        self.closing: tuple[str, float] | None = None
        self.actions: list[tuple[str, dict[str, object]]] = []

    def status(self, *, include_service_status: bool = True) -> models.StreamoStatus:
        closing = self._closing_status()
        stopped = self.stopped or (closing is not None and closing.state == 'completed')
        return models.StreamoStatus(
            service=models.ServiceStatus(name='streamo', state='connected'),
            stream_state='stopped' if stopped else 'streaming',
            streaming_service='twitch',
            muted=self.muted,
            ffmpeg_alive=not stopped,
            audio_seconds=0.0 if stopped else time.time() - self.started_at,
            clipping=False,
            output_bitrate_kbps=0.0 if stopped else 310.0,
            closing=closing,
        )

    def start_closing(self, operation_id: str) -> str:
        self.closing = (operation_id, time.time())
        return operation_id

    def action(self, command: str, **fields: object) -> models.ActionResult:
        self.actions.append((command, fields))
        if command == 'mute':
            self.muted = True
        elif command == 'unmute':
            self.muted = False
        elif command == 'stop':
            self.stopped = True
            self.closing = None
        return models.ActionResult(
            ok=True, message=f'rehearsal streamo {command} succeeded'
        )

    def restart(self) -> models.ActionResult:
        self.closing = None
        self.stopped = False
        self.started_at = time.time()
        return models.ActionResult(
            ok=True, message='rehearsal streamo restart requested'
        )

    def _closing_status(self) -> models.ClosingStatus | None:
        if (closing := self.closing) is None:
            return None
        operation_id, started_at = closing
        elapsed = time.time() - started_at
        credits_seconds = 4.0
        duration = credits_seconds + 2.0
        complete = elapsed >= duration
        black_at = started_at + credits_seconds
        phase = 'black' if elapsed >= credits_seconds else 'credits'
        return models.ClosingStatus(
            operation_id=operation_id,
            state='completed' if complete else 'running',
            phase='completed' if complete else phase,
            page=1 if elapsed < credits_seconds else None,
            page_count=1,
            started_at=started_at,
            black_at=black_at,
            black_started_at=black_at if elapsed >= credits_seconds else None,
            elapsed_seconds=min(elapsed, duration),
            duration_seconds=duration,
        )


class RehearsalMusicPlayer(MusicPlayer):
    def start(self, paths: list[Path], fade_seconds: float) -> None:
        self.status_value = MusicPlayerStatus(state='playing', track=paths[0])

    def stop(self, fade_seconds: float) -> None:
        self.status_value = MusicPlayerStatus()


class RehearsalMixerOsc:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.values: dict[str, str | int | float | bool] = {'/lr/mix/fader': 0.75}
        if path is not None:
            try:
                self.values.update(OSC_VALUES.validate_python(settings.read(path)))
            except FileNotFoundError:
                pass

    def query(self, path: str) -> str | int | float | bool:
        return self.values.get(path, int(path.endswith(('/mix/lr', '/mix/on'))))

    def set(self, path: str, value: str | int | float | bool) -> None:
        with self.lock:
            updated = self.values | {path: value}
            if self.path is not None and updated != self.values:
                settings.write_text_atomically(
                    self.path, OSC_VALUES.dump_json(updated).decode() + '\n'
                )
            self.values = updated


def music_controller(
    recs: RehearsalRecsClient,
    streamo: RehearsalStreamoClient,
    setup: list[Path],
    teardown: list[Path],
    osc: RehearsalMixerOsc | None = None,
) -> music.MusicController:
    config = music.MusicConfig(fade_seconds=0.1)
    osc = osc or RehearsalMixerOsc()
    return music.MusicController(
        recs,
        RehearsalMusicPlayer(config.source_channels, []),
        X18MusicRouting(
            'rehearsal',
            0,
            config.source_channels,
            osc_factory=lambda host, port: nullcontext(osc),
        ),
        config,
        poweroff=lambda: None,
        streamo=streamo,
        streamo_restart=streamo.restart,
        setup=setup or [Path('Rehearsal setup music')],
        teardown=teardown or [Path('Rehearsal teardown music')],
    )


def restart_service(name: str) -> models.ActionResult:
    return models.ActionResult(ok=True, message=f'Rehearsal {name} restart requested')


class RehearsalSystemMonitor(SystemMonitor):
    def status(self) -> models.SystemStatus:
        return models.SystemStatus(
            temperature_c=48.5,
            cpu_percent=18,
            memory_used_bytes=2 * 1024**3,
            memory_total_bytes=8 * 1024**3,
        )


class RehearsalWaveformBridge(WaveformBridge):
    def close(self) -> None:
        self._stop()

    def _run(self) -> None:
        sample_rate = 48_000
        bucket_frames = 4_800
        for source, count in REHEARSAL_INPUTS.items():
            self._layout(
                WaveformLayoutData(
                    source=source,
                    generation=1,
                    sample_rate=sample_rate,
                    bucket_frames=bucket_frames,
                    tracks=[
                        WaveformTrackLayout(channels=[c]) for c in range(1, count + 1)
                    ],
                )
            )
        started = time.monotonic()
        sequence = 0
        while not self.stopped.is_set():
            elapsed = time.monotonic() - started
            for source, count in REHEARSAL_INPUTS.items():
                offset = 0 if source == 'X18' else REHEARSAL_INPUTS['X18']
                tracks = []
                for channel in range(1, count + 1):
                    peak = channel_signal(offset + channel - 1, elapsed)
                    tracks.append(
                        WaveformTrackData(
                            channels=[channel], minimum=[[-peak]], maximum=[[peak]]
                        )
                    )
                self._batch(
                    WaveformBatchData(
                        source=source,
                        generation=1,
                        sequence=sequence,
                        sample_rate=sample_rate,
                        bucket_frames=bucket_frames,
                        start_frame=sequence * bucket_frames,
                        start_timestamp=time.time(),
                        present=[True],
                        tracks=tracks,
                    )
                )
            sequence += 1
            self.stopped.wait(bucket_frames / sample_rate)


class RehearsalMixersMonitor(MixersMonitor):
    def __init__(self) -> None:
        super().__init__([])

    def status(
        self, audio_devices: set[str], midi: dict[str, str]
    ) -> list[models.MixerStatus]:
        return [
            models.MixerStatus(name='X18', state='connected', latency_ms=4.2),
            models.MixerStatus(name='Flow 8', state='connected'),
        ]


def rehearsal_channels(
    elapsed: float, tracks: list[list[int]], device: str = 'X18'
) -> list[models.ChannelLevel]:
    channels = []
    for track in tracks:
        index = track[0] - 1
        signal = channel_signal(index, elapsed)
        channels.append(
            models.ChannelLevel(
                name='-'.join(str(channel) for channel in track),
                state=channel_state(signal),
                device=device,
                source_key=device,
                channels=track,
                signal=signal,
                on=True,
            )
        )
    return channels


def channel_signal(index: int, elapsed: float) -> float:
    if index == 17:
        return 0.95 if int(elapsed) % 9 == 0 else 0.62
    if index % 6 == 0:
        return 0.0
    return 0.18 + 0.58 * ((math.sin(elapsed + index) + 1) / 2)


def channel_state(signal: float) -> str:
    if signal < 0.001:
        return 'silent'
    if signal < 1 / 3:
        return 'present'
    if signal < 0.9:
        return 'healthy'
    return 'clipping'
