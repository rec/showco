from __future__ import annotations

import mmap
import re
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from math import ceil, gcd, isfinite, pi
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic
from typing import Annotated, Protocol, cast

import numpy as np
import sounddevice
import tyro
from pydantic import BaseModel, Field
from reccy.device import DeviceDict
from recs.osc.codec import decode_packet, encode_message

from ..deployment import machine_role
from ..runtime import models
from ..runtime.mixer import MixerSpec, load_mixer_specs
from ..runtime.recs import RecsClient

DEFAULT_CHANNELS = '9-14'
DEFAULT_SENDS = '1-6'
TONE_FREQUENCY = 110
TONE_SECONDS = 3.0
MAX_DURATION_SECONDS = 300.0
ANALYSIS_MARGIN_SECONDS = 0.25
SIGNAL_WINDOW_SECONDS = 0.25
TONE_AMPLITUDE = 0.1
MINIMUM_SIGNAL_RMS = TONE_AMPLITUDE * 0.01
MINIMUM_SIMILARITY = 0.98
MINIMUM_LEVEL_RATIO = 0.7
MAXIMUM_LEVEL_RATIO = 1.3
OSC_TIMEOUT_SECONDS = 1.0
UNITY_FADER = 0.75
X18_CHANNELS = 18
X18_SAMPLE_FORMAT = 'S24_3LE'
AUDIO_BLOCK_FRAMES = 4096
TEMPORARY_STORAGE_RESERVE_BYTES = 512 * 1024 * 1024


class CableTestOptions(BaseModel, frozen=True):
    channels: Annotated[str, tyro.conf.Positional] = DEFAULT_CHANNELS
    sends: Annotated[str, tyro.conf.Positional] = DEFAULT_SENDS
    duration_seconds: Annotated[
        float,
        Field(
            gt=ANALYSIS_MARGIN_SECONDS * 2,
            le=MAX_DURATION_SECONDS,
            allow_inf_nan=False,
        ),
    ] = TONE_SECONDS
    mixers_config: Path = Path.home() / '.config/showco/mixers.toml'


class CableSignalGap(BaseModel, frozen=True):
    start_seconds: float
    end_seconds: float

    def description(self) -> str:
        return f'{self.start_seconds:.2f}-{self.end_seconds:.2f}s'


class CableChannelResult(BaseModel, frozen=True):
    channel: int
    passed: bool
    similarity: float
    level_ratio: float
    rms: float
    peak: float
    signal_gaps: list[CableSignalGap] = Field(default_factory=list)

    def line(self) -> str:
        if not self.passed and self.rms < MINIMUM_SIGNAL_RMS:
            return f'FAIL: channel {self.channel}: no signal'
        if self.signal_gaps:
            ranges = ', '.join(gap.description() for gap in self.signal_gaps)
            return f'FAIL: channel {self.channel}: intermittent signal at {ranges}'
        if self.passed:
            state = 'PASS'
        elif self.peak >= 0.99:
            state = 'FAIL: clipping'
        elif self.similarity < MINIMUM_SIMILARITY:
            state = 'FAIL: distorted signal'
        else:
            state = 'FAIL: incorrect level'
        return (
            f'{state}: channel {self.channel}: '
            f'{self.similarity:.1%} tone match, {self.level_ratio:.1%} level'
        )


class CableTestReport(BaseModel, frozen=True):
    results: list[CableChannelResult]

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    def message(self) -> str:
        passed = sum(r.passed for r in self.results)
        failures = [r.line() for r in self.results if not r.passed]
        return '\n'.join(
            [f'Cable test: {passed}/{len(self.results)} passed'] + failures
        )


class OscControl(Protocol):
    def query(self, path: str) -> str | int | float | bool: ...

    def set(self, path: str, value: str | int | float | bool) -> None: ...


class X18OscClient:
    def __init__(
        self, host: str, port: int, timeout_seconds: float = OSC_TIMEOUT_SECONDS
    ) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.timeout_seconds = timeout_seconds
        self.socket.connect((host, port))
        self.socket.settimeout(timeout_seconds)

    def __enter__(self) -> X18OscClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.socket.close()

    def query(self, path: str) -> str | int | float | bool:
        try:
            return self._request(path, [])
        except TimeoutError:
            raise TimeoutError(
                f'X18 did not reply to {path} within {self.timeout_seconds}s'
            ) from None

    def set(self, path: str, value: str | int | float | bool) -> None:
        self.socket.send(encode_message(path, [value]))

    def _request(
        self, path: str, arguments: list[str | int | float | bool]
    ) -> str | int | float | bool:
        self.socket.send(encode_message(path, arguments))
        deadline = monotonic() + self.timeout_seconds
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.socket.settimeout(remaining)
            for message in decode_packet(self.socket.recv(65_535)):
                if message.get('path') != path:
                    continue
                values = message.get('args')
                if not isinstance(values, list) or not values:
                    raise ValueError(f'X18 returned no value for {path}')
                value = values[0]
                if isinstance(value, str | int | float | bool):
                    return value
                raise ValueError(f'X18 returned an invalid value for {path}')


class X18TestRouting:
    def __init__(
        self,
        osc: OscControl,
        source_channel: int,
        channels: list[int],
        sends: list[int],
    ) -> None:
        self.osc = osc
        self.source_channel = source_channel
        self.channels = channels
        self.sends = sends
        self.saved: list[tuple[str, str | int | float | bool]] = []

    def __enter__(self) -> X18TestRouting:
        try:
            self._change('/lr/mix/on', 0)
            source_pair = self.source_channel - (self.source_channel + 1) % 2
            self._change(f'/config/chlink/{source_pair}-{source_pair + 1}', 0)
            for pair in sorted({send - (send + 1) % 2 for send in self.sends}):
                self._change(f'/config/buslink/{pair}-{pair + 1}', 0)
            channel = f'/ch/{self.source_channel:02}'
            self._change(f'{channel}/config/rtnsrc', self.source_channel - 1)
            self._change(f'{channel}/preamp/rtnsw', 1)
            self._change(f'{channel}/preamp/rtntrim', 0.5)
            self._change(f'{channel}/preamp/hpon', 0)
            self._change(f'{channel}/gate/on', 0)
            self._change(f'{channel}/dyn/on', 0)
            self._change(f'{channel}/insert/on', 0)
            self._change(f'{channel}/eq/on', 0)
            self._change(f'{channel}/grp/dca', 0)
            self._change(f'{channel}/grp/mute', 0)
            self._change(f'{channel}/mix/on', 1)
            self._change(f'{channel}/mix/lr', 0)
            self._change(f'{channel}/mix/fader', UNITY_FADER)
            for input_channel in self.channels:
                if input_channel <= 16:
                    headamp = f'/headamp/{input_channel:02}'
                    self._change(f'{headamp}/phantom', 0)
                    self._change(f'{headamp}/gain', 1 / 6)
            for send in self.sends:
                self._change(f'{channel}/mix/{send:02}/level', 0.0)
                bus = f'/bus/{send}'
                self._change(f'{bus}/dyn/on', 0)
                self._change(f'{bus}/insert/on', 0)
                self._change(f'{bus}/eq/on', 0)
                self._change(f'{bus}/grp/dca', 0)
                self._change(f'{bus}/grp/mute', 0)
                self._change(f'{bus}/mix/on', 1)
                self._change(f'{bus}/mix/fader', UNITY_FADER)
        except (OSError, TimeoutError, ValueError) as error:
            try:
                self._restore()
            except (OSError, TimeoutError, ValueError) as restore_error:
                raise ValueError(
                    f'Cable test setup failed: {error}; '
                    f'mixer restore failed: {restore_error}'
                ) from error
            raise
        return self

    def __exit__(
        self, _type: object, error: BaseException | None, _traceback: object
    ) -> None:
        try:
            self._restore()
        except (OSError, TimeoutError, ValueError) as restore_error:
            if error is not None:
                raise ValueError(
                    f'Cable test failed: {error}; mixer restore failed: {restore_error}'
                ) from error
            raise

    def enable_sends(self) -> None:
        channel = f'/ch/{self.source_channel:02}/mix'
        for number in self.sends:
            self.osc.set(f'{channel}/{number:02}/level', UNITY_FADER)

    def _change(self, path: str, value: str | int | float | bool) -> None:
        self.saved.append((path, self.osc.query(path)))
        self.osc.set(path, value)

    def _restore(self) -> None:
        error: OSError | TimeoutError | ValueError | None = None
        for path, value in reversed(self.saved):
            try:
                self.osc.set(path, value)
            except (OSError, TimeoutError, ValueError) as e:
                error = error or e
        self.saved.clear()
        if error is not None:
            raise error


class CableTester:
    def __init__(
        self,
        recs: RecsClient,
        mixer: MixerSpec,
        *,
        osc_factory: Callable[
            [str, int], AbstractContextManager[OscControl]
        ] = X18OscClient,
        query_devices: Callable[[], Sequence[DeviceDict]] | None = None,
        round_trip: Callable[
            [str, int, int, np.ndarray],
            AbstractContextManager[Callable[[int], np.ndarray]],
        ]
        | None = None,
    ) -> None:
        self.recs = recs
        self.mixer = mixer
        self.osc_factory = osc_factory
        self.query_devices = query_devices or audio_devices
        self.cancelled = threading.Event()
        self.round_trip = round_trip or partial(
            audio_round_trip, cancelled=self.cancelled
        )

    def run(
        self,
        channels: list[int],
        sends: list[int],
        progress: Callable[[CableChannelResult], None] | None = None,
        duration_seconds: float = TONE_SECONDS,
    ) -> CableTestReport:
        validate_channels(channels)
        validate_sends(sends)
        validate_duration(duration_seconds)
        if self.mixer.osc is None:
            raise ValueError('X18 OSC control is not configured')
        if self.cancelled.is_set():
            raise InterruptedError('Cable test canceled by Main')
        resume = self.recs.pause_recording()
        if isinstance(resume, models.ActionResult):
            require_action(resume, 'pause recording')
        try:
            source_channel = next(i for i in range(1, 17) if i not in channels)
            device, sample_rate = find_audio_device(
                self.query_devices(),
                self.mixer.audio_device_names,
                source_channel,
            )
            results = self._test_channels(
                channels,
                sends,
                source_channel,
                device,
                sample_rate,
                progress,
                duration_seconds,
            )
        finally:
            if resume:
                original_error = sys.exception()
                try:
                    require_action(
                        self.recs.action('resume_recording'), 'resume recording'
                    )
                except (
                    ConnectionError,
                    OSError,
                    TimeoutError,
                    ValueError,
                ) as resume_error:
                    if original_error is not None:
                        raise ValueError(
                            f'Cable test failed: {original_error}; '
                            f'recs resume failed: {resume_error}'
                        ) from original_error
                    raise
        return CableTestReport(results=results)

    def _test_channels(
        self,
        channels: list[int],
        sends: list[int],
        source_channel: int,
        device: str,
        sample_rate: int,
        progress: Callable[[CableChannelResult], None] | None,
        duration_seconds: float,
    ) -> list[CableChannelResult]:
        if self.mixer.osc is None:
            raise ValueError('X18 OSC control is not configured')
        tone = sine_wave(sample_rate, duration_seconds)
        results = []
        with self.osc_factory(self.mixer.osc.host, self.mixer.osc.port) as osc:
            with X18TestRouting(osc, source_channel, channels, sends) as routing:
                if self.cancelled.is_set():
                    raise InterruptedError('Cable test canceled by Main')
                routing.enable_sends()
                with self.round_trip(
                    device, source_channel, sample_rate, tone
                ) as read_channel:
                    for channel in channels:
                        if self.cancelled.is_set():
                            raise InterruptedError('Cable test canceled by Main')
                        result = analyze(
                            channel, tone, read_channel(channel), sample_rate
                        )
                        results.append(result)
                        if not result.passed and progress is not None:
                            progress(result)
        return results


def main(argv: list[str] | None = None) -> int:
    machine_role.require_target_machine('showco cable-test')
    options = tyro.cli(
        CableTestOptions,
        prog='showco cable-test',
        args=argv,
        description='Test X18 analog cables between AUX sends and inputs',
    )
    try:
        channels = parse_range(options.channels, 1, 18, 'channels')
        sends = parse_range(options.sends, 1, 6, 'sends')
        tester = cable_tester_from_specs(
            RecsClient(), load_mixer_specs(options.mixers_config)
        )
        report = tester.run(
            channels,
            sends,
            lambda r: print(r.line(), flush=True),
            options.duration_seconds,
        )
    except (ConnectionError, OSError, TimeoutError, ValueError) as e:
        print(f'ERROR: {e}')
        return 1
    passed = sum(r.passed for r in report.results)
    print(f'Cable test complete: {passed}/{len(report.results)} passed')
    return 0 if report.passed else 1


def cable_tester_from_specs(recs: RecsClient, specs: list[MixerSpec]) -> CableTester:
    mixer = next((m for m in specs if m.is_x18), None)
    if mixer is None:
        raise ValueError('X18 mixer is not configured')
    return CableTester(recs, mixer)


def parse_range(value: str, minimum: int, maximum: int, name: str) -> list[int]:
    parts = value.split('-')
    if len(parts) not in {1, 2}:
        raise ValueError(f'{name} must be N or N-M')
    try:
        first = int(parts[0])
        last = int(parts[-1])
    except ValueError:
        raise ValueError(f'{name} must be N or N-M') from None
    if first > last:
        raise ValueError(f'{name} range must be ascending')
    if first < minimum or last > maximum:
        raise ValueError(f'{name} must be within {minimum}-{maximum}')
    return list(range(first, last + 1))


def validate_channels(channels: list[int]) -> None:
    if not channels:
        raise ValueError('channels must not be empty')
    if min(channels) < 1 or max(channels) > 18:
        raise ValueError('channels must be within 1-18')
    if all(i in channels for i in range(1, 17)):
        raise ValueError(
            'leave at least one input channel in 1-16 unused for the test source'
        )


def validate_sends(sends: list[int]) -> None:
    if not sends:
        raise ValueError('sends must not be empty')
    if min(sends) < 1 or max(sends) > 6:
        raise ValueError('sends must be within 1-6')


def validate_duration(seconds: float) -> None:
    if not isfinite(seconds) or seconds <= ANALYSIS_MARGIN_SECONDS * 2:
        raise ValueError(
            f'duration must be greater than {ANALYSIS_MARGIN_SECONDS * 2:g} seconds'
        )
    if seconds > MAX_DURATION_SECONDS:
        raise ValueError(f'duration must be at most {MAX_DURATION_SECONDS:g} seconds')


def audio_devices() -> Sequence[DeviceDict]:
    return cast(Sequence[DeviceDict], sounddevice.query_devices())


def find_audio_device(
    devices: Sequence[DeviceDict], names: list[str], output_channels: int
) -> tuple[str, int]:
    matches = []
    for device in devices:
        name = str(device.get('name', ''))
        outputs = int(device.get('max_output_channels', 0))
        if not any(name.startswith(prefix) for prefix in names):
            continue
        if outputs >= output_channels:
            if match := re.search(r'\((hw:\d+,\d+)\)$', name):
                sample_rate = int(float(device.get('default_samplerate', 48_000)))
                return match.group(1), sample_rate
            matches.append(f'{name} (no ALSA hardware address)')
        else:
            matches.append(f'{name} ({outputs} output)')
    if matches:
        raise ValueError(
            f'X18 USB audio device needs at least {output_channels} output '
            f'channels; found {", ".join(matches)}'
        )
    raise ValueError('X18 USB audio device not found')


def sine_wave(sample_rate: int, duration_seconds: float = TONE_SECONDS) -> np.ndarray:
    validate_duration(duration_seconds)
    frames = round(duration_seconds * sample_rate)
    tone = np.arange(frames, dtype=np.float32)
    tone /= sample_rate
    tone *= 2 * pi * TONE_FREQUENCY
    np.sin(tone, out=tone)
    tone *= TONE_AMPLITUDE
    fade_frames = min(round(0.05 * sample_rate), frames // 2)
    fade = np.linspace(0.0, 1.0, fade_frames, dtype=np.float32)
    tone[:fade_frames] *= fade
    tone[-fade_frames:] *= fade[::-1]
    return tone


@contextmanager
def audio_round_trip(
    device: str,
    source_channel: int,
    sample_rate: int,
    tone: np.ndarray,
    *,
    cancelled: threading.Event | None = None,
) -> Generator[Callable[[int], np.ndarray]]:
    seconds = ceil(tone.size / sample_rate)
    required = (
        tone.size + seconds * sample_rate
    ) * X18_CHANNELS * 3 + TEMPORARY_STORAGE_RESERVE_BYTES
    temporary_root = Path(gettempdir())
    free = shutil.disk_usage(temporary_root).free
    if free < required:
        raise OSError(
            f'X18 cable test needs {required / (1024**3):.1f} GiB free '
            f'in {temporary_root}; found {free / (1024**3):.1f} GiB'
        )
    with TemporaryDirectory() as directory:
        path = Path(directory)
        output_path = path / 'output.raw'
        recorded_path = path / 'recorded.raw'
        with output_path.open('wb') as output:
            for start in range(0, tone.size, AUDIO_BLOCK_FRAMES):
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError('Cable test canceled by Main')
                block = tone[start : start + AUDIO_BLOCK_FRAMES]
                samples = np.zeros((block.size, X18_CHANNELS), dtype=np.int32)
                samples[:, source_channel - 1] = np.rint(
                    block * ((1 << 23) - 1)
                ).astype(np.int32)
                output.write(encode_s24le(samples))
        recorder = subprocess.Popen(
            [
                'arecord',
                '-D',
                device,
                '-t',
                'raw',
                '-f',
                X18_SAMPLE_FORMAT,
                '-c',
                str(X18_CHANNELS),
                '-r',
                str(sample_rate),
                '-d',
                str(seconds),
                str(recorded_path),
            ],
            stderr=subprocess.PIPE,
            text=True,
        )
        playback = None
        try:
            playback = subprocess.Popen(
                [
                    'aplay',
                    '-D',
                    device,
                    '-t',
                    'raw',
                    '-f',
                    X18_SAMPLE_FORMAT,
                    '-c',
                    str(X18_CHANNELS),
                    '-r',
                    str(sample_rate),
                    str(output_path),
                ],
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = monotonic() + tone.size / sample_rate + 5
            playback_error = _audio_result(playback, deadline, cancelled)
            recording_error = _audio_result(recorder, deadline, cancelled)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError('X18 audio playback or recording timed out') from error
        finally:
            original_error = sys.exception()
            for process in (playback, recorder):
                try:
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.communicate(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as error:
                    if original_error is None:
                        raise
                    print(f'X18 audio cleanup failed: {error}', file=sys.stderr)
        if playback.returncode:
            raise ValueError(f'X18 playback failed: {playback_error.strip()}')
        if recorder.returncode:
            raise ValueError(f'X18 recording failed: {recording_error.strip()}')
        expected_bytes = tone.size * X18_CHANNELS * 3
        if recorded_path.stat().st_size < expected_bytes:
            raise ValueError('X18 recorded fewer frames than requested')
        # Keep the interleaved recording packed. Decode just the input being
        # analyzed, in bounded blocks so Main can interrupt a long test.
        with (
            recorded_path.open('rb') as recording,
            mmap.mmap(
                recording.fileno(), expected_bytes, access=mmap.ACCESS_READ
            ) as raw,
        ):

            def read_channel(channel: int) -> np.ndarray:
                decoded = np.empty(tone.size, dtype=np.float32)
                frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, X18_CHANNELS, 3)
                try:
                    for start in range(0, tone.size, AUDIO_BLOCK_FRAMES):
                        if cancelled is not None and cancelled.is_set():
                            raise InterruptedError('Cable test canceled by Main')
                        block = slice(start, start + AUDIO_BLOCK_FRAMES)
                        decoded[block] = decode_s24le(frames[block, channel - 1])
                finally:
                    # A cancellation traceback must not keep the mapping open.
                    del frames
                return decoded

            yield read_channel


def _audio_result(
    process: subprocess.Popen[str], deadline: float, cancelled: threading.Event | None
) -> str:
    while True:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('Cable test canceled by Main')
        remaining = max(0, deadline - monotonic())
        try:
            _, error = process.communicate(
                timeout=min(remaining, 0.1) if cancelled is not None else remaining
            )
            return error
        except subprocess.TimeoutExpired:
            if cancelled is None or monotonic() >= deadline:
                raise


def encode_s24le(samples: np.ndarray) -> bytes:
    values = samples.reshape(-1)
    encoded = np.empty(values.size * 3, dtype=np.uint8)
    encoded[0::3] = values & 0xFF
    encoded[1::3] = values >> 8 & 0xFF
    encoded[2::3] = values >> 16 & 0xFF
    return encoded.tobytes()


def decode_s24le(encoded: np.ndarray) -> np.ndarray:
    # Sign-extend the high byte before shifting.
    values = (
        encoded[..., 0]
        | encoded[..., 1].astype(np.int32) << 8
        | encoded[..., 2].view(np.int8).astype(np.int32) << 16
    )
    return values.astype(np.float32) / (1 << 23)


def analyze(
    channel: int,
    sent: np.ndarray,
    recorded: np.ndarray,
    sample_rate: int,
) -> CableChannelResult:
    if recorded.shape != sent.shape:
        raise ValueError('X18 recorded an unexpected number of frames')
    margin = round(ANALYSIS_MARGIN_SECONDS * sample_rate)
    signal = recorded[margin:-margin]
    peak = float(max(abs(signal.min()), abs(signal.max())))
    # Sum equal phases before projecting onto one repeating reference block.
    period = sample_rate // gcd(TONE_FREQUENCY, sample_rate)
    whole, tail = divmod(signal.size, period)
    end = whole * period
    folded = signal[:end].reshape(whole, period).sum(axis=0, dtype=np.float64)
    mean = signal.mean(dtype=np.float64)
    folded -= whole * mean
    folded[:tail] += signal[end:] - mean
    angles = np.arange(period) * (2 * pi * TONE_FREQUENCY / sample_rate)
    sine_amplitude = 2 * float(np.dot(folded, np.sin(angles))) / signal.size
    cosine_amplitude = 2 * float(np.dot(folded, np.cos(angles))) / signal.size
    tone_rms = float(np.hypot(sine_amplitude, cosine_amplitude) / np.sqrt(2))
    rms = float(np.std(signal, dtype=np.float64, mean=mean))
    reference = sent[margin:-margin]
    sent_rms = float(np.sqrt(np.dot(reference, reference) / reference.size))
    similarity = min(1.0, tone_rms / rms) if rms else 0.0
    level_ratio = tone_rms / sent_rms if sent_rms else 0.0
    signal_gaps = find_signal_gaps(recorded, sample_rate)
    passed = (
        similarity >= MINIMUM_SIMILARITY
        and MINIMUM_LEVEL_RATIO <= level_ratio <= MAXIMUM_LEVEL_RATIO
        and peak < 0.99
        and not signal_gaps
    )
    return CableChannelResult(
        channel=channel,
        passed=passed,
        similarity=similarity,
        level_ratio=level_ratio,
        rms=rms,
        peak=peak,
        signal_gaps=signal_gaps,
    )


def find_signal_gaps(recorded: np.ndarray, sample_rate: int) -> list[CableSignalGap]:
    margin = round(ANALYSIS_MARGIN_SECONDS * sample_rate)
    signal = recorded[margin:-margin]
    window_frames = round(SIGNAL_WINDOW_SECONDS * sample_rate)
    start: int | None = None
    gaps: list[CableSignalGap] = []
    for index in range(0, signal.size, window_frames):
        window = signal[index : index + window_frames].astype(np.float64)
        window -= np.mean(window)
        rms = float(np.sqrt(np.mean(np.square(window))))
        if rms < MINIMUM_SIGNAL_RMS:
            start = index if start is None else start
        elif start is not None:
            gaps.append(signal_gap(start, index, margin, sample_rate))
            start = None
    if start is not None:
        gaps.append(signal_gap(start, signal.size, margin, sample_rate))
    return gaps


def signal_gap(start: int, end: int, margin: int, sample_rate: int) -> CableSignalGap:
    return CableSignalGap(
        start_seconds=(margin + start) / sample_rate,
        end_seconds=(margin + end) / sample_rate,
    )


def require_action(result: models.ActionResult, description: str) -> None:
    if not result.ok:
        raise ConnectionError(f'could not {description}: {result.message}')
