from __future__ import annotations

import shutil
import socket
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar, cast
from urllib import parse

from pydantic import BaseModel
from reccy.runtime import logging

from ..deployment import bundle
from ..streamo.client import StreamoClient
from ..x18.cable_test import (
    OscControl,
    X18OscClient,
    cable_tester_from_specs,
)
from . import (
    gui_schema,
    models,
    music,
    services,
    twitch,
    views,
)
from .app import ShowcoApp
from .lyte import LyteClient
from .mixer import MixersMonitor, MixerSpec
from .monitoring import PerformanceMonitor
from .network import ExternalWifi
from .recs import RecsClient
from .system import SystemMonitor
from .waveforms import WaveformBridge

DIAGNOSTICS_LOCK = threading.Lock()

MAX_ACTION_BYTES = 65_536
MAX_CONCURRENT_REQUESTS = 8
MAX_MAIN_ACTIONS = 3
MAX_WAVEFORM_CONNECTIONS = 4
MAX_STATUS_REQUESTS = 2
CONNECTION_TIMEOUT_SECONDS = 10
ACTION_BODY_TIMEOUT_SECONDS = 2
LOGGER = logging.get_logger(__name__)


class FormError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message


class ShowcoHandler(BaseHTTPRequestHandler):
    app: ClassVar[ShowcoApp]
    rehearsal_mode: ClassVar[bool] = False

    def do_GET(self) -> None:
        if self.path in {'/waveforms', '/waveforms?history=0'}:
            self._waveforms()
            return
        server = cast(ShowcoServer, self.server)
        if self.path == '/people-status':
            slots = server.people_slots
        elif self.path in {'/status', '/main-status', '/workflow-status'}:
            slots = server.status_slots
        else:
            slots = server.request_slots
        if not slots.acquire(blocking=False):
            self.send_error(503, 'showCo is busy')
            return
        try:
            self._do_get()
        finally:
            slots.release()

    def _do_get(self) -> None:
        if self.path == '/main-status':
            status = self.app.main_status()
            self._json_bytes(
                status.model_dump_json(include=MAIN_STATUS_FIELDS).encode()
            )
            return
        if self.path == '/people-status':
            self._json(self.app.people_editor.status())
            return
        if self.path == '/status':
            if (status := self.app.http_status()) is None:
                self.send_error(503, 'Live status is unavailable; retry shortly')
            else:
                self._json(status)
            return
        if self.path == '/workflow-status':
            if self.app.action_lock.locked():
                self.send_error(503, 'A showCo action is in progress; retry shortly')
                return
            if (status := self.app.http_status()) is None:
                self.send_error(503, 'Live status is unavailable; retry shortly')
                return
            if not self.app.action_lock.acquire(blocking=False):
                self.send_error(503, 'A showCo action is in progress; retry shortly')
                return
            try:
                payload = self.app.workflow_status(status)
            except TimeoutError as error:
                self.send_error(503, str(error))
                return
            finally:
                self.app.action_lock.release()
            self._json(payload)
            return
        if self.path == '/diagnostics':
            download_diagnostics(self)
            return
        document = gui_schema.current_gui()
        path = f'/{document.default_page}' if self.path == '/' else self.path
        if path.removeprefix('/') in gui_schema.OPERATOR_PAGES:
            people = path == '/people'
            self._html(
                views.operator_page(
                    people,
                    rehearsal_mode=self.rehearsal_mode,
                    light_mode=document.light_mode,
                )
            )
            return
        page = document.page_at(path)
        if page is None:
            self.send_error(404)
            return
        self._html(
            views.configured_page(
                page,
                self.app.http_status() or self.app.unavailable_status(),
                mutable_attributes=(
                    self.app.recs.mutable_attributes()
                    if page.uses_source('recs.mutable_attributes')
                    else None
                ),
                musicians=(
                    self.app.recs.musicians()
                    if page.uses_source('recs.musicians')
                    else None
                ),
                action_log=(
                    self.app.recent_actions()
                    if page.uses_source('show.actions')
                    else None
                ),
                features={
                    feature
                    for feature, enabled in {
                        'streamo_enabled': self.app.streamo is not None,
                        'lyte_enabled': self.app.lyte is not None
                        and self.app.lyte.enabled,
                        'music_enabled': self.app.music is not None,
                    }.items()
                    if enabled
                },
            )
        )

    def _waveforms(self) -> None:
        bridge = self.app.waveforms
        if bridge is None:
            self.send_response(204)
            self.end_headers()
            return
        server = cast(ShowcoServer, self.server)
        if not server.waveform_slots.acquire(blocking=False):
            self.send_error(503, 'Too many waveform connections')
            return
        try:
            self.send_response(200)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            changed = self._waveform_snapshot(bridge)
            while not bridge.stopped.is_set():
                updated = bridge.wait_for_change(changed, 15)
                if updated == changed:
                    self.wfile.write(b': heartbeat\n\n')
                    self.wfile.flush()
                    continue
                missed, events = bridge.events_since(changed)
                if missed:
                    self._waveform_event('waveform_resync', b'{}')
                    changed = self._waveform_snapshot(bridge)
                    continue
                for _, name, event in events:
                    self._waveform_event(name, event)
                changed = events[-1][0] if events else updated
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            server.waveform_slots.release()

    def _waveform_snapshot(self, bridge: WaveformBridge) -> int:
        layouts, batches, changed = bridge.snapshot(history=self.path == '/waveforms')
        for layout in layouts:
            self._waveform_event('waveform_layout', layout.model_dump_json().encode())
        for batch in batches:
            self._waveform_event('waveform', batch[:-1] + b',"historical":true}')
        return changed

    def _waveform_event(self, name: str, data: bytes) -> None:
        self.wfile.write(b'event: %s\ndata: %s\n\n' % (name.encode(), data))
        self.wfile.flush()

    def do_POST(self) -> None:
        server = cast(ShowcoServer, self.server)
        slots = server.main_slots if self.path == '/main' else server.request_slots
        if not slots.acquire(blocking=False):
            self.send_error(503, 'showCo is busy')
            return
        try:
            self._do_post()
        finally:
            slots.release()

    def _do_post(self) -> None:
        if self.path not in {'/actions', '/main', '/musicians'}:
            self.send_error(404)
            return
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            self.send_error(403, 'cross-site actions are not allowed')
            return
        if (origin := self.headers.get('Origin')) is not None:
            try:
                parsed_origin = parse.urlsplit(origin)
            except ValueError:
                self.send_error(403, 'invalid action origin')
                return
            if parsed_origin.scheme not in {
                'http',
                'https',
            } or parsed_origin.netloc != self.headers.get('Host'):
                self.send_error(403, 'action origin does not match this server')
                return
        try:
            form = self._form()
        except FormError as error:
            self.send_error(error.status, error.message)
            return
        result = self.app.run_action(form)
        self._log_action(form.get('action', ''), result)
        if self.headers.get('Accept') == 'application/json':
            self._json_action(result)
            return
        self.send_response(303)
        self.send_header('Location', self.path)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return

    def _form(self) -> dict[str, str]:
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise FormError(413, 'invalid Content-Length') from None
        if length < 0 or length > MAX_ACTION_BYTES:
            raise FormError(413, f'action body exceeds {MAX_ACTION_BYTES} bytes')
        try:
            self.connection.settimeout(ACTION_BODY_TIMEOUT_SECONDS)
            try:
                data = self.rfile.read(length)
            finally:
                self.connection.settimeout(CONNECTION_TIMEOUT_SECONDS)
        except TimeoutError:
            raise FormError(408, 'action body timed out') from None
        if len(data) != length:
            raise FormError(400, 'action body is incomplete')
        try:
            body = data.decode()
        except UnicodeDecodeError:
            raise FormError(400, 'action body is not valid UTF-8') from None
        try:
            pairs = parse.parse_qsl(body, strict_parsing=True, keep_blank_values=True)
        except ValueError:
            raise FormError(400, 'action body is malformed') from None
        return {key: value for key, value in pairs}

    def _log_action(self, action: str, result: models.ActionResult) -> None:
        detail = result.message.replace('\n', ' ')[:240]
        log = LOGGER.info if result.ok else LOGGER.error
        log(
            'showco action source=%s action=%r ok=%s detail=%r',
            self.client_address[0],
            action,
            result.ok,
            detail,
        )

    def _html(self, body: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, value: BaseModel) -> None:
        self._json_bytes(value.model_dump_json().encode())

    def _json_bytes(self, data: bytes) -> None:
        self.send_response(200)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json_action(self, value: models.ActionResult) -> None:
        data = value.model_dump_json().encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ShowcoServer(ThreadingHTTPServer):
    app: ShowcoApp
    performance: PerformanceMonitor | None
    request_slots: threading.BoundedSemaphore
    waveform_slots: threading.BoundedSemaphore
    status_slots: threading.BoundedSemaphore

    def __init__(self, address: tuple[str, int], handler: type[ShowcoHandler]) -> None:
        super().__init__(address, handler)
        self.request_slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        self.main_slots = threading.BoundedSemaphore(MAX_MAIN_ACTIONS)
        self.waveform_slots = threading.BoundedSemaphore(MAX_WAVEFORM_CONNECTIONS)
        self.status_slots = threading.BoundedSemaphore(MAX_STATUS_REQUESTS)
        self.people_slots = threading.BoundedSemaphore(1)
        self.connection_slots = threading.BoundedSemaphore(
            MAX_CONCURRENT_REQUESTS
            + MAX_WAVEFORM_CONNECTIONS
            + MAX_STATUS_REQUESTS
            + MAX_MAIN_ACTIONS
            + 1
        )
        self.performance = None
        self.daemon_threads = True

    def process_request(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        cast(socket.socket, request).settimeout(CONNECTION_TIMEOUT_SECONDS)
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        started = False
        try:
            super().process_request(request, client_address)
            started = True
        finally:
            if not started:
                self.connection_slots.release()

    def process_request_thread(
        self,
        request: socket.socket | tuple[bytes, socket.socket],
        client_address: tuple[str, int],
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()

    def server_close(self) -> None:
        self.app.show.suspend()
        try:
            if self.performance is not None:
                self.performance.close()
        finally:
            try:
                if self.app.waveforms is not None:
                    self.app.waveforms.close()
            finally:
                try:
                    if self.app.music is not None:
                        self.app.music.close()
                finally:
                    super().server_close()


def make_server(
    host: str,
    port: int,
    *,
    recs: RecsClient | None = None,
    streamo: StreamoClient | None = None,
    system: SystemMonitor | None = None,
    mixers: MixersMonitor | None = None,
    streamo_restart: Callable[[], models.ActionResult] | None = None,
    streamo_enabled: bool = False,
    lyte_enabled: bool = False,
    lyte: LyteClient | None = None,
    performance_enabled: bool = False,
    mixer_specs: list[MixerSpec] | None = None,
    setup: list[Path] | None = None,
    teardown: list[Path] | None = None,
    external_wifi: ExternalWifi | None = None,
    streamo_stop: Callable[[], models.ActionResult] | None = None,
    poweroff: Callable[[], None] = music.poweroff_pi,
    music_controller: music.MusicController | None = None,
    recovery_restart: Callable[[str], models.ActionResult] | None = None,
    soundcheck_disk_identity: Callable[[str], str] | None = None,
    waveforms: WaveformBridge | None = None,
    rehearsal_mode: bool = False,
    people_x18: Callable[[], AbstractContextManager[OscControl]] | None = None,
) -> ThreadingHTTPServer:
    handler = type(
        'ConfiguredShowcoHandler', (ShowcoHandler,), {'rehearsal_mode': rehearsal_mode}
    )
    recs_client = recs or RecsClient()
    streamo_client = (streamo or StreamoClient()) if streamo_enabled else None
    streamo_restart_action = streamo_restart or (
        lambda: services.restart_service('streamo')
    )
    if waveforms is None and type(recs_client) is RecsClient:
        waveforms = WaveformBridge(control=recs_client.control)
    system_monitor = system or SystemMonitor()
    performance = (
        PerformanceMonitor(system_monitor, recs_client.snapshot_client.status)
        if performance_enabled
        else None
    )
    music_controller = music_controller or music.controller_from_specs(
        recs_client,
        mixer_specs or [],
        streamo_client,
        streamo_restart_action if streamo_enabled else None,
        setup=setup,
        teardown=teardown,
    )
    if music_controller is not None and streamo_enabled:
        streamo_restart_action = music_controller.start_stream
    app = ShowcoApp(
        recs_client,
        streamo_client,
        performance or system_monitor,
        mixers or MixersMonitor([]),
        streamo_restart_action if streamo_enabled else None,
        waveforms,
        lyte if lyte is not None else LyteClient(enabled=lyte_enabled),
        (
            cable_tester_from_specs(recs_client, mixer_specs)
            if mixer_specs and any(m.is_x18 for m in mixer_specs)
            else None
        ),
        music_controller,
        state_directory=Path.home() / '.local/state/showco'
        if performance_enabled
        else None,
        external_wifi=external_wifi,
        streamo_stop=streamo_stop,
        twitch_readiness=twitch.TwitchReadiness(
            Path.home() / '.config/streamo/config.toml'
        )
        if performance_enabled and streamo_enabled
        else None,
        twitch_state=twitch.runtime_state_path()
        if performance_enabled and streamo_enabled
        else None,
        mixer_specs=mixer_specs or (),
        poweroff=poweroff,
    )
    if recovery_restart is not None:
        app.recovery_restart = recovery_restart
    if soundcheck_disk_identity is not None:
        app.soundcheck.identity = soundcheck_disk_identity
    osc = next((m.osc for m in mixer_specs or () if m.is_x18), None)
    if osc is not None and people_x18 is None:
        people_x18 = partial(X18OscClient, osc.host, osc.port, timeout_seconds=0.15)
    app.people_editor.x18 = people_x18
    handler.app = app
    server = ShowcoServer((host, port), handler)
    server.app = app
    server.performance = performance
    if music_controller is not None:
        music_controller.start_usb_routing()
    if external_wifi is not None:
        external_wifi.check_startup()
    if waveforms is not None:
        waveforms.start()
    if performance is not None:
        performance.observe = app.observe_status
        performance.start()
    return server


def download_diagnostics(handler: ShowcoHandler) -> None:
    if not DIAGNOSTICS_LOCK.acquire(blocking=False):
        handler.send_error(429, 'A diagnostic download is already in progress')
        return
    try:
        _download_diagnostics(handler)
    finally:
        DIAGNOSTICS_LOCK.release()


def _download_diagnostics(handler: ShowcoHandler) -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        destination = bundle.create_bundle(root / 'bundle')
        archive = Path(
            shutil.make_archive(str(root / 'diagnostics'), 'gztar', destination)
        )
        handler.send_response(200)
        handler.send_header('Content-Type', 'application/gzip')
        handler.send_header(
            'Content-Disposition', 'attachment; filename="showco-diagnostics.tar.gz"'
        )
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Content-Length', str(archive.stat().st_size))
        handler.end_headers()
        with archive.open('rb') as source:
            shutil.copyfileobj(source, handler.wfile, length=65536)


MAIN_STATUS_FIELDS = {
    'recs': {'service': {'state'}, 'paused': True, 'snapshot_available': True},
    'streamo': {'stream_state', 'ffmpeg_alive'},
    'show_reconnecting': True,
    'show_stream_error': True,
    'shutdown_recording_confirmed': True,
    'people_devices': True,
    'recording_inputs': True,
}
