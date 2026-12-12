"""Use pytest -n 0 -s test/test_resources.py to see local measurements."""

import json
import tracemalloc
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from time import process_time
from unittest import mock

from reccy.protocol import rpc
from test_monitoring import at, snapshot
from test_recs import waveform_batch, waveform_layout

from showco.runtime import models, rehearsal
from showco.runtime.monitoring import MonitoringRecord, PerformanceMonitor
from showco.runtime.recs_snapshot import SnapshotStatus
from showco.runtime.server import ShowcoHandler
from showco.runtime.waveforms import WaveformBridge


def handler_for(path: str) -> ShowcoHandler:
    handler = object.__new__(ShowcoHandler)
    handler.path = path
    handler.app = mock.Mock()
    handler.server = mock.Mock(
        waveform_slots=BoundedSemaphore(1), status_slots=BoundedSemaphore(1)
    )
    handler.wfile = BytesIO()
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock()
    return handler


def test_main_poll_reports_live_controls_and_every_device() -> None:
    recs = rehearsal.RehearsalRecsClient().status()
    status = models.ShowStatus(
        recs=recs,
        streamo=rehearsal.RehearsalStreamoClient().status(),
        people_devices={d.name: d for d in recs.devices},
        recording_inputs=[
            models.InputRecording(name='Vocals', message='Writes disabled', fault=True)
        ],
        show_reconnecting=True,
        show_stream_error='Waiting',
    )
    handler = handler_for('/main-status')
    handler.app.main_status.return_value = status
    handler.do_GET()
    data = handler.wfile.getvalue()
    print('Main poll bytes', len(data))
    value = json.loads(data)
    assert 'incidents' not in value and 'channels' not in value['recs']
    assert value['show_reconnecting'] and value['show_stream_error'] == 'Waiting'
    assert not value['shutdown_recording_confirmed']
    assert value['recs']['service']['state'] == 'connected'
    assert value['recs']['snapshot_available'] and not value['recs']['paused']
    assert (
        value['streamo']['ffmpeg_alive']
        and value['streamo']['stream_state'] == 'streaming'
    )
    assert value['recording_inputs'][0]['fault']
    assert value['recording_inputs'][0]['message'] == 'Writes disabled'
    assert value['people_devices'] == status.model_dump(mode='json')['people_devices']


def test_minute_preserves_the_latest_disk_and_earlier_alerts(tmp_path: Path) -> None:
    def observe_disk() -> SnapshotStatus:
        sample = snapshot(free=900 - second, alert=second == 1)
        if second == 10:
            assert sample.disk is not None
            return SnapshotStatus(
                disk=sample.disk.model_copy(
                    update={
                        'path': '/other',
                        'free_bytes': 5,
                        'paused_for_disk_space': True,
                    }
                )
            )
        return sample

    monitor = PerformanceMonitor(
        rehearsal.RehearsalSystemMonitor(), observe_disk, directory=tmp_path
    )
    tracemalloc.start()
    try:
        for second in range(60):
            monitor.sample(at(12, 0, second))
        print('Retained bytes after 60 samples', tracemalloc.get_traced_memory()[0])
    finally:
        tracemalloc.stop()
    monitor.close()
    line = (tmp_path / '2026-09-07.jsonl').read_bytes()
    record = MonitoringRecord.model_validate_json(line)
    assert record.sample_count == 60
    assert record.disk_minimum_free_bytes == 841
    assert record.disk_alert_occurred and record.disk_pause_occurred
    assert record.disk_path == '/recordings'


def test_waveform_delivery_across_full_event_window() -> None:
    bridge = WaveformBridge()
    layout = waveform_layout().model_dump()
    layout['tracks'] = [{'channels': [c]} for c in range(1, 19)]
    bridge.receive(rpc.Event(name='waveform_layout', data=layout))
    data = waveform_batch().model_dump()
    data['tracks'] = [
        {'channels': [c], 'minimum': [[-c / 19] * 5], 'maximum': [[c / 19] * 5]}
        for c in range(1, 19)
    ]
    data['present'] = [True] * 5
    handler = handler_for('/waveforms')
    handler.app.waveforms = bridge

    def deliver(cursor: int, timeout: float) -> int:
        if cursor == 401:
            bridge.stopped.set()
            return cursor
        data['sequence'] = cursor
        data['start_frame'] = (cursor - 1) * 4800
        bridge.receive(rpc.Event(name='waveform', data=data))
        return cursor + 1

    with mock.patch.object(bridge, 'wait_for_change', new=deliver):
        started = process_time()
        handler.do_GET()
        print('400 live batches CPU ms', round((process_time() - started) * 1000, 2))
    output = handler.wfile.getvalue()
    assert output.count(b'event: waveform\n') == 400
    sequences = [
        json.loads(b.removeprefix(b'data: '))['sequence']
        for b in output.splitlines()
        if b.startswith(b'data: ') and b'"sequence"' in b
    ]
    assert sequences == list(range(1, 401))
    handler.wfile = BytesIO()
    handler.do_GET()
    replay = handler.wfile.getvalue()
    print('Channels replay bytes', len(replay))
    assert replay.count(b'"historical":true') == 80
    handler.path = '/waveforms?history=0'
    handler.wfile = BytesIO()
    handler.do_GET()
    live = handler.wfile.getvalue()
    print('Meter initial bytes', len(live))
    assert b'event: waveform_layout' in live
    assert b'event: waveform\n' not in live

    tracemalloc.start()
    try:
        for i in range(400):
            data['sequence'] = 401 + i
            bridge.receive(rpc.Event(name='waveform', data=data))
        print(
            'Retained bytes for 400 replacement batches',
            tracemalloc.get_traced_memory()[0],
        )
    finally:
        tracemalloc.stop()
