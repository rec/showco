from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError
from reccy.runtime import logging

from . import models
from .recs_snapshot import SnapshotStatus
from .system import SystemMonitor

SAMPLE_SECONDS = 1.0
CLOSE_SECONDS = 2.0
RETENTION_DAYS = 7
MONITORING_DIRECTORY = Path.home() / '.local/state/showco/monitoring'
LOGGER = logging.get_logger(__name__)


class MonitoringRecord(BaseModel, frozen=True):
    started_at: datetime
    ended_at: datetime
    sample_count: int
    cpu_average_percent: float | None = None
    cpu_peak_percent: float | None = None
    memory_average_used_bytes: int | None = None
    memory_peak_used_bytes: int | None = None
    memory_total_bytes: int | None = None
    disk_path: str | None = None
    disk_minimum_free_bytes: int | None = None
    disk_total_bytes: int | None = None
    disk_estimated_seconds_remaining: float | None = None
    disk_alert_occurred: bool = False
    disk_pause_occurred: bool = False
    errors: dict[str, str] = Field(default_factory=dict)


class MonitoringMinute:
    """Retain running totals and the latest disk for the current minute."""

    def __init__(self, now: datetime) -> None:
        self.minute = now.replace(second=0, microsecond=0)
        self.start = self.end = now
        self.count = self.cpu_count = self.memory_count = 0
        self.cpu_sum = 0.0
        self.cpu_peak: float | None = None
        self.memory_sum = 0
        self.memory_peak: int | None = None
        self.memory_total: int | None = None
        self.disk: models.RecordingDiskStatus | None = None
        self.free: dict[str, int] = {}
        self.alert = self.paused = False
        self.errors: dict[str, str] = {}

    def add(
        self,
        now: datetime,
        system: models.SystemStatus,
        disk: models.RecordingDiskStatus | None,
        errors: dict[str, str],
    ) -> None:
        self.end = now
        self.count += 1
        self.errors.update(errors)
        if (cpu := system.cpu_percent) is not None:
            self.cpu_sum += cpu
            self.cpu_count += 1
            self.cpu_peak = cpu if self.cpu_peak is None else max(cpu, self.cpu_peak)
        if (memory := system.memory_used_bytes) is not None:
            self.memory_sum += memory
            self.memory_count += 1
            self.memory_peak = (
                memory if self.memory_peak is None else max(memory, self.memory_peak)
            )
        if system.memory_total_bytes is not None:
            self.memory_total = system.memory_total_bytes
        if disk is not None:
            self.disk = disk
            self.free[disk.path] = min(
                disk.free_bytes, self.free.get(disk.path, disk.free_bytes)
            )
            self.alert |= disk.alert_active
            self.paused |= disk.paused_for_disk_space

    def record(self) -> MonitoringRecord:
        disk = self.disk
        return MonitoringRecord(
            started_at=self.start,
            ended_at=self.end,
            sample_count=self.count,
            cpu_average_percent=self.cpu_sum / self.cpu_count
            if self.cpu_count
            else None,
            cpu_peak_percent=self.cpu_peak,
            memory_average_used_bytes=round(self.memory_sum / self.memory_count)
            if self.memory_count
            else None,
            memory_peak_used_bytes=self.memory_peak,
            memory_total_bytes=self.memory_total,
            disk_path=disk.path if disk else None,
            disk_minimum_free_bytes=self.free[disk.path] if disk else None,
            disk_total_bytes=disk.total_bytes if disk else None,
            disk_estimated_seconds_remaining=disk.estimated_seconds_remaining
            if disk
            else None,
            disk_alert_occurred=self.alert,
            disk_pause_occurred=self.paused,
            errors=self.errors,
        )


class PerformanceMonitor:
    def __init__(
        self,
        system: SystemMonitor,
        snapshot_status: Callable[[], SnapshotStatus],
        *,
        directory: Path = MONITORING_DIRECTORY,
        sample_seconds: float = SAMPLE_SECONDS,
    ) -> None:
        self.system = system
        self.snapshot_status = snapshot_status
        self.directory = directory
        self.sample_seconds = sample_seconds
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None
        self.latest = models.SystemStatus(cpu_error='sampling', memory_error='sampling')
        self.current: MonitoringMinute | None = None
        self.metric_errors: dict[str, str] = {}
        self.storage_error: str | None = None
        self.retention_day: date | None = None
        self.observe: Callable[[], object] | None = None
        self.observation_error: str | None = None

    def start(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.thread = threading.Thread(
            target=self._run,
            name='showco-performance-monitor',
            daemon=True,
        )
        self.thread.start()

    def close(self) -> None:
        self.stopped.set()
        if self.thread is None:
            self._flush()
        else:
            self.thread.join(timeout=CLOSE_SECONDS)
            if self.thread.is_alive():
                LOGGER.warning('Performance monitor did not stop before its deadline')

    def status(self) -> models.SystemStatus:
        if (
            self.thread is not None
            and not self.thread.is_alive()
            and not self.stopped.is_set()
        ):
            self.observation_error = (
                'Performance monitoring stopped unexpectedly; restarting'
            )
            LOGGER.warning('%s', self.observation_error)
            self.start()
        with self.lock:
            return self.latest

    def sample(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        system = self.system.status()
        snapshot = self.snapshot_status()
        errors = metric_errors(system, snapshot)
        with self.lock:
            self.latest = system
        self._log_metric_errors(errors)
        if self.current is None or self.current.minute != now.replace(
            second=0, microsecond=0
        ):
            self._flush()
            self.current = MonitoringMinute(now)
        self.current.add(now, system, snapshot.disk, errors)
        if self.observe is not None:
            try:
                self.observe()
            except (
                OSError,
                ConnectionError,
                TimeoutError,
                ValidationError,
                ValueError,
            ) as error:
                message = f'Service observation failed: {error}'
                if message != self.observation_error:
                    LOGGER.warning('%s', message)
                self.observation_error = message
            else:
                self.observation_error = None
        else:
            self.observation_error = None

    def _run(self) -> None:
        next_sample = time.monotonic()
        try:
            while not self.stopped.is_set():
                try:
                    self.sample()
                except (
                    OSError,
                    ConnectionError,
                    TimeoutError,
                    RuntimeError,
                    TypeError,
                    ValidationError,
                    ValueError,
                ) as error:
                    message = f'Performance sampling failed: {error}'
                    if message != self.observation_error:
                        LOGGER.warning('%s', message)
                    self.observation_error = message
                next_sample += self.sample_seconds
                self.stopped.wait(max(0.0, next_sample - time.monotonic()))
        finally:
            self._flush()

    def _flush(self) -> None:
        if self.current is not None:
            self._write(self.current.record())
            self.current = None

    def _write(self, record: MonitoringRecord) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f'{record.started_at.date().isoformat()}.jsonl'
            with path.open('a') as output:
                output.write(record.model_dump_json(exclude_defaults=True) + '\n')
            if self.retention_day != record.ended_at.date():
                self._remove_old_files(record.ended_at)
                self.retention_day = record.ended_at.date()
        except OSError as e:
            error = str(e)
            if error != self.storage_error:
                LOGGER.warning('monitoring history update failed: %s', error)
            self.storage_error = error
        else:
            if self.storage_error is not None:
                LOGGER.info('monitoring history writes recovered')
            self.storage_error = None

    def _remove_old_files(self, now: datetime) -> None:
        cutoff = now.date() - timedelta(days=RETENTION_DAYS - 1)
        for path in self.directory.glob('????-??-??.jsonl'):
            try:
                day = datetime.strptime(path.stem, '%Y-%m-%d').date()
            except ValueError:
                continue
            if day < cutoff:
                path.unlink()

    def _log_metric_errors(self, errors: dict[str, str]) -> None:
        for name in self.metric_errors.keys() | errors.keys():
            previous = self.metric_errors.get(name)
            current = errors.get(name)
            if current == previous:
                continue
            if current is None:
                LOGGER.info('%s monitoring recovered', name)
            else:
                LOGGER.warning('%s monitoring unavailable: %s', name, current)
        self.metric_errors = errors


def metric_errors(
    system: models.SystemStatus, snapshot: SnapshotStatus
) -> dict[str, str]:
    errors = {}
    if system.cpu_error and system.cpu_error != 'sampling':
        errors['cpu'] = system.cpu_error
    if system.memory_error and system.memory_error != 'sampling':
        errors['memory'] = system.memory_error
    if snapshot.error:
        errors['disk'] = snapshot.error
    return errors
