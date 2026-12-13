from __future__ import annotations

import os
import signal
import sys
import traceback
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import TextIOBase
from logging import StreamHandler, getLogger
from pathlib import Path
from threading import Lock
from types import FrameType
from typing import Annotated, TextIO

import tyro
from pydantic import BaseModel, Field
from reccy import cli
from reccy.runtime import logging

from .deployment import bundle, card, deploy, logs, machine_role, panel, python, report
from .provision import network, provision
from .runtime import gui_schema, rehearsal, services
from .runtime.mixer import MixersMonitor, load_mixer_specs
from .runtime.network import ExternalWifi
from .runtime.server import make_server
from .streamo import auth, client, config
from .x18 import cable_test

ERROR_LOG_PATH = Path(__file__).resolve().parents[1] / 'showco-errors.txt'
MAX_DIAGNOSTIC_BYTES = 2 * 1024 * 1024


class DiagnosticCapture(TextIOBase):
    def __init__(self) -> None:
        super().__init__()
        self.buffer = bytearray()
        self.truncated = False
        self.lock = Lock()

    def write(self, value: str) -> int:
        data = value.encode()
        with self.lock:
            self.truncated |= len(self.buffer) + len(data) > MAX_DIAGNOSTIC_BYTES
            self.buffer.extend(data[-MAX_DIAGNOSTIC_BYTES:])
            if len(self.buffer) > MAX_DIAGNOSTIC_BYTES:
                del self.buffer[:-MAX_DIAGNOSTIC_BYTES]
        return len(value)

    def getvalue(self) -> str:
        with self.lock:
            prefix = (
                '[Earlier output truncated; retaining the last 2 MiB]\n'
                if self.truncated
                else ''
            )
            return prefix + self.buffer.decode(errors='replace')


class WebUiOptions(BaseModel, frozen=True):
    host: str = '127.0.0.1'
    port: int = 17_352
    mixers_config: Path = Path()
    streamo_enabled: bool = False
    lyte_enabled: bool = False
    gui: Path = gui_schema.DEFAULT_GUI_PATH
    audio: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    setup: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    teardown: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    rehearsal_mode: Annotated[
        bool,
        tyro.conf.arg(
            name='rehearsal',
            help='run the full show UI with simulated equipment and services',
        ),
    ] = False


def terminate_web_ui(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(0)


def run_web_ui(options: WebUiOptions) -> int:
    gui_schema.configure_gui(options.gui)
    if not options.rehearsal_mode:
        machine_role.require_target_machine('showco run')
    if not options.rehearsal_mode and not (
        options.audio or (options.setup and options.teardown)
    ):
        warning = 'Incidental audio is not configured for both Setup and Tear down'
        getLogger(__name__).warning(warning)
        try:
            descriptor = os.open(
                ERROR_LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
            )
            with os.fdopen(descriptor, 'a') as output:
                output.write(f'WARNING: {warning}\n')
        except OSError as error:
            getLogger(__name__).warning(
                'Could not save audio configuration warning: %s', error
            )
    if options.rehearsal_mode:
        rehearsal_path = ERROR_LOG_PATH.parent / '.showco-rehearsal'
        recs = rehearsal.RehearsalRecsClient(rehearsal_path / 'musicians.json')
        osc = rehearsal.RehearsalMixerOsc(rehearsal_path / 'mixer.json')
        streamo = rehearsal.RehearsalStreamoClient()
        streamo.action('stop')
        server = make_server(
            options.host,
            options.port,
            recs=recs,
            streamo=streamo,
            system=rehearsal.RehearsalSystemMonitor(),
            mixers=rehearsal.RehearsalMixersMonitor(),
            streamo_restart=streamo.restart,
            streamo_stop=lambda: streamo.action('stop'),
            poweroff=lambda: None,
            lyte=rehearsal.RehearsalLyteClient(),
            streamo_enabled=True,
            music_controller=rehearsal.music_controller(
                recs,
                streamo,
                options.setup or options.audio,
                options.teardown or options.audio,
                osc,
            ),
            recovery_restart=rehearsal.restart_service,
            soundcheck_disk_identity=lambda path: path,
            waveforms=rehearsal.RehearsalWaveformBridge(),
            rehearsal_mode=True,
            people_x18=lambda: nullcontext(osc),
        )
        print(f'showco rehearsal listening on http://{options.host}:{options.port}')
    else:
        mixer_specs = load_mixer_specs(options.mixers_config)
        server = make_server(
            options.host,
            options.port,
            mixers=MixersMonitor(mixer_specs),
            mixer_specs=mixer_specs,
            streamo_enabled=options.streamo_enabled,
            lyte_enabled=options.lyte_enabled,
            performance_enabled=True,
            external_wifi=ExternalWifi(),
            setup=options.setup or options.audio,
            teardown=options.teardown or options.audio,
        )
        print(f'showco listening on http://{options.host}:{options.port}')
    previous_handler = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, terminate_web_ui)
        server.serve_forever()
    finally:
        try:
            server.server_close()
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    error_log_path = (
        ERROR_LOG_PATH.with_name('showco-rehearsal-errors.txt')
        if arguments[:1] == ['run'] and '--rehearsal' in arguments
        else ERROR_LOG_PATH
    )
    error_log_path.unlink(missing_ok=True)
    logging.configure()
    with DiagnosticCapture() as record:
        with (
            redirect_stdout(_Tee(sys.stdout, record)),
            redirect_stderr(_Tee(sys.stderr, record)),
        ):
            handler = StreamHandler(record)
            getLogger().addHandler(handler)
            status = 0
            try:
                top_level_help = bool(arguments and arguments[0] in {'-h', '--help'})
                if not arguments or (
                    arguments[0].startswith('-') and not top_level_help
                ):
                    status = deploy.main(arguments)
                else:
                    status = cli.route_command(
                        {
                            'run': run_command,
                            'bundle': bundle.main,
                            'cable-test': cable_test.main,
                            'prepare-card': card.main,
                            'deploy': deploy.main,
                            'render': provision.render_main,
                            'logs': logs.main,
                            'clear-logs': logs.clear_main,
                            'report': report.main,
                            'panel': panel.main,
                            'python': python.main,
                            'streamo': streamo_command,
                        },
                        arguments,
                        prog='showco',
                    )
                    if top_level_help:
                        print('\nBare showco defaults to showco deploy.')
                        print('Use showco deploy -h for deployment flags.')
            except KeyboardInterrupt:
                print('Interrupted', file=sys.stderr)
                status = 130
            finally:
                getLogger().removeHandler(handler)
                handler.close()
                error = sys.exception()
                if isinstance(error, SystemExit) and error.code in (None, 0):
                    error_log_path.unlink(missing_ok=True)
                elif status != 0 or error is not None:
                    _append_error_report(error_log_path, record, status, error)
                else:
                    error_log_path.unlink(missing_ok=True)
            return status


def run_command(arguments: list[str]) -> int:
    if arguments[:1] == ['network-config']:
        return network.main(arguments[1:])
    if arguments[:1] == ['install-service']:
        return services.install_main(arguments[1:])
    if arguments[:1] == ['service-status']:
        return services.status_main(arguments[1:])
    if arguments[:1] == ['streamo-health']:
        return client.health_main(arguments[1:])
    if arguments[:1] == ['streamo-config']:
        return config.main(arguments[1:])
    options = tyro.cli(
        WebUiOptions,
        prog='showco run',
        args=arguments,
        description='Run the showCo web UI',
    )
    return run_web_ui(options)


def streamo_command(arguments: list[str]) -> int:
    machine_role.require_target_machine('showco streamo')
    return auth.main(arguments)


class _Tee:
    def __init__(self, original: TextIO, record: DiagnosticCapture) -> None:
        self.original = original
        self.record = record

    @property
    def encoding(self) -> str:
        return self.original.encoding

    def writable(self) -> bool:
        return True

    def write(self, value: str) -> int:
        written = self.original.write(value)
        self.record.write(value)
        return written

    def flush(self) -> None:
        self.original.flush()
        self.record.flush()

    def isatty(self) -> bool:
        return self.original.isatty()


def _append_error_report(
    path: Path,
    record: DiagnosticCapture,
    status: int | None,
    error: BaseException | None,
) -> None:
    if isinstance(error, SystemExit) and error.code in (None, 0):
        return
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, 'a', newline='') as output:
            output.write(f'\n--- showCo failure {datetime.now(UTC).isoformat()} ---\n')
            output.write(record.getvalue())
            if isinstance(error, SystemExit):
                output.write(f'{error}\n')
            elif error is not None:
                output.writelines(traceback.format_exception(error))
            elif status is not None:
                output.write(f'showCo exited with status {status}\n')
    except OSError as failure:
        print(
            f'Could not save showCo diagnostics to {path}: {failure}',
            file=sys.stderr,
        )
