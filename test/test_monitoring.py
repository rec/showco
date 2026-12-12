from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import mock

from showco.runtime import models, rehearsal
from showco.runtime.app import ShowcoApp
from showco.runtime.monitoring import PerformanceMonitor
from showco.runtime.recs_snapshot import SnapshotStatus
from showco.runtime.system import SystemMonitor


class SequenceSystemMonitor(SystemMonitor):
    def __init__(self, statuses: list[models.SystemStatus]) -> None:
        self.statuses = iter(statuses)

    def status(self) -> models.SystemStatus:
        return next(self.statuses)


class MonitoringTests(unittest.TestCase):
    def test_completed_minute_records_peaks_averages_and_disk_alerts(self) -> None:
        with TemporaryDirectory() as directory:
            system = SequenceSystemMonitor(
                [
                    system_status(cpu=20, memory=200),
                    system_status(cpu=80, memory=600),
                    system_status(cpu=40, memory=400),
                ]
            )
            snapshots = iter(
                [
                    snapshot(free=900),
                    snapshot(free=800, alert=True),
                    snapshot(free=700),
                ]
            )
            monitor = PerformanceMonitor(
                system,
                lambda: next(snapshots),
                directory=Path(directory),
            )

            monitor.sample(at(12, 0, 0))
            monitor.sample(at(12, 0, 1))
            monitor.sample(at(12, 1, 0))
            path = Path(directory) / '2026-09-07.jsonl'
            print('Monitoring minute bytes', path.stat().st_size)
            record = json.loads(path.read_text())

        self.assertEqual(record['sample_count'], 2)
        self.assertEqual(record['cpu_average_percent'], 50)
        self.assertEqual(record['cpu_peak_percent'], 80)
        self.assertEqual(record['memory_average_used_bytes'], 400)
        self.assertEqual(record['memory_peak_used_bytes'], 600)
        self.assertEqual(record['disk_minimum_free_bytes'], 800)
        self.assertTrue(record['disk_alert_occurred'])

    def test_close_writes_partial_minute_and_removes_old_days(self) -> None:
        with TemporaryDirectory() as directory:
            history = Path(directory)
            (history / '2026-08-31.jsonl').write_text('old\n')
            (history / '2026-09-01.jsonl').write_text('retained\n')
            monitor = PerformanceMonitor(
                SequenceSystemMonitor([system_status(cpu=20, memory=200)]),
                lambda: snapshot(free=900),
                directory=history,
            )

            monitor.sample(at(12, 0, 0))
            monitor.close()

            record = json.loads((history / '2026-09-07.jsonl').read_text())
            files = sorted(p.name for p in history.iterdir())

        self.assertEqual(record['sample_count'], 1)
        self.assertEqual(files, ['2026-09-01.jsonl', '2026-09-07.jsonl'])

    def test_storage_failure_does_not_replace_latest_status(self) -> None:
        with TemporaryDirectory() as directory:
            history = Path(directory) / 'not-a-directory'
            history.write_text('file')
            status = system_status(cpu=20, memory=200)
            monitor = PerformanceMonitor(
                SequenceSystemMonitor([status]),
                lambda: snapshot(free=900),
                directory=history,
            )

            monitor.sample(at(12, 0, 0))
            monitor.close()

        self.assertEqual(monitor.status(), status)

    def test_sampler_runs_without_status_requests_and_stops(self) -> None:
        sampled = Event()
        calls = []

        class SignalingSystemMonitor(SystemMonitor):
            def status(self) -> models.SystemStatus:
                calls.append(None)
                sampled.set()
                return system_status(cpu=20, memory=200)

        with TemporaryDirectory() as directory:
            monitor = PerformanceMonitor(
                SignalingSystemMonitor(),
                lambda: snapshot(free=900),
                directory=Path(directory),
                sample_seconds=0.01,
            )

            monitor.start()
            self.assertTrue(sampled.wait(1))
            monitor.close()
            count = len(calls)
            time.sleep(0.03)

        self.assertEqual(len(calls), count)

    def test_sampler_failure_stays_visible_and_does_not_stop_observer(self) -> None:
        attempts = 0

        class FailingSystemMonitor(SystemMonitor):
            def status(self) -> models.SystemStatus:
                nonlocal attempts
                attempts += 1
                raise RuntimeError('sensor failed')

        with TemporaryDirectory() as directory:
            monitor = PerformanceMonitor(
                FailingSystemMonitor(),
                lambda: snapshot(free=900),
                directory=Path(directory),
                sample_seconds=0.01,
            )
            monitor.start()
            deadline = time.monotonic() + 1
            while attempts < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(monitor.thread)
            self.assertTrue(monitor.thread.is_alive())
            self.assertEqual(
                monitor.observation_error,
                'Performance sampling failed: sensor failed',
            )
            monitor.close()

    def test_close_leaves_partial_minute_with_stalled_sampler(self) -> None:
        observing = Event()
        release = Event()

        def observe() -> None:
            observing.set()
            self.assertTrue(release.wait(5))

        with TemporaryDirectory() as directory:
            history = Path(directory)
            monitor = PerformanceMonitor(
                SequenceSystemMonitor([system_status(cpu=20, memory=200)]),
                lambda: snapshot(free=900),
                directory=history,
            )
            monitor.observe = observe
            monitor.start()
            assert monitor.thread is not None
            try:
                self.assertTrue(observing.wait(2))
                with mock.patch('showco.runtime.monitoring.CLOSE_SECONDS', 0.05):
                    monitor.close()
                self.assertTrue(monitor.thread.is_alive())
                self.assertEqual(list(history.iterdir()), [])
            finally:
                release.set()
                monitor.thread.join(timeout=2)
            self.assertFalse(monitor.thread.is_alive())
            self.assertEqual(len(list(history.glob('*.jsonl'))), 1)

    def test_unexpected_sampler_death_is_visible_and_restarts_on_status(self) -> None:
        recovered = Event()

        class UnstableSystemMonitor(SystemMonitor):
            calls = 0

            def status(self) -> models.SystemStatus:
                self.calls += 1
                if self.calls == 1:
                    raise AttributeError('broken adapter')
                recovered.set()
                return system_status(cpu=20, memory=200)

        with TemporaryDirectory() as directory:
            monitor = PerformanceMonitor(
                UnstableSystemMonitor(),
                lambda: snapshot(free=900),
                directory=Path(directory),
                sample_seconds=0.1,
            )
            with mock.patch('threading.excepthook'):
                monitor.start()
                assert monitor.thread is not None
                monitor.thread.join(timeout=1)
                self.assertFalse(monitor.thread.is_alive())
                monitor.status()
                self.assertTrue(recovered.wait(1))
                self.assertTrue(monitor.thread.is_alive())
                monitor.close()


def system_status(*, cpu: float, memory: int) -> models.SystemStatus:
    return models.SystemStatus(
        temperature_c=50,
        cpu_percent=cpu,
        memory_used_bytes=memory,
        memory_total_bytes=1000,
    )


def snapshot(*, free: int, alert: bool = False) -> SnapshotStatus:
    return SnapshotStatus(
        disk=models.RecordingDiskStatus(
            path='/recordings',
            used_bytes=1000 - free,
            free_bytes=free,
            total_bytes=1000,
            estimated_seconds_remaining=3600,
            alert_active=alert,
        )
    )


def at(hour: int, minute: int, second: int) -> datetime:
    return datetime(2026, 9, 7, hour, minute, second, tzinfo=timezone.utc)


if __name__ == '__main__':
    unittest.main()


def test_history_failure_is_reported_and_clears_after_writes_recover(
    tmp_path: Path,
) -> None:
    history = tmp_path / 'history'
    history.write_text('not a directory')
    recs = rehearsal.RehearsalRecsClient()
    monitor = PerformanceMonitor(
        rehearsal.RehearsalSystemMonitor(),
        lambda: snapshot(free=900),
        directory=history,
    )
    app = ShowcoApp(recs, None, monitor, rehearsal.RehearsalMixersMonitor())
    monitor.sample(at(12, 0, 0))
    monitor.sample(at(12, 1, 0))
    assert monitor.storage_error
    assert monitor.storage_error in str(app.status().monitoring_error)
    assert app.status().system.cpu_percent is not None
    monitor.directory = tmp_path / 'recovered'
    monitor.sample(at(12, 2, 0))
    assert monitor.storage_error is None
    assert app.status().monitoring_error is None
