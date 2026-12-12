from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from subprocess import CompletedProcess, SubprocessError, run
from typing import Annotated, ClassVar, Literal

import tyro
from pydantic import BaseModel, Field
from reccy import reccy
from reccy.services import controller, paths, spec
from reccy.services.models import DaemonMetadata, Platform, ServiceSpec, StatusResult
from streamo.config import STREAMO_SERVICE

from ..deployment import machine_role
from . import gui_schema, models

PROJECT_ROOT = Path(__file__).parent.parent.parent
SHOWCO_SERVICE = spec.load(PROJECT_ROOT / 'showco/service.toml')
RECS_SERVICE = spec.load(PROJECT_ROOT.parent / 'recs/recs/daemon/service.toml')
LYTE_SERVICE = spec.load(PROJECT_ROOT.parent / 'lyte/lyte/service.toml')
SERVICES = {
    'lyte': LYTE_SERVICE,
    'recs': RECS_SERVICE,
    'showco': SHOWCO_SERVICE,
    'streamo': STREAMO_SERVICE,
}


class ShowcoDaemon(reccy.Reccy):
    name: ClassVar[str] = 'showco'
    service_spec: ClassVar[ServiceSpec | None] = SHOWCO_SERVICE
    daemon_module: ClassVar[str | None] = 'showco'


class RecsDaemonStatus(BaseModel, frozen=True):
    gui_ipc_error: str | None = None


class InstallServiceOptions(BaseModel, frozen=True):
    root: Path
    host: str | None = None
    port: int = 17_352
    mixers_config: Path | None = None
    gui: Path = gui_schema.DEFAULT_GUI_PATH
    streamo_enabled: bool = False
    lyte_enabled: bool = False
    audio: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    setup: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    teardown: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list
    )
    rehearsal: bool = False


STATUS_MODELS = {'recs': RecsDaemonStatus}
STATUS_ERROR_ATTRIBUTES = {'recs': 'gui_ipc_error'}
STATUS_ERROR_LABELS = {'recs': 'GUI IPC error'}


def install_showco_service(
    root: Path,
    host: str | None = None,
    port: int = 17_352,
    mixers_config: Path | None = None,
    gui: Path = gui_schema.DEFAULT_GUI_PATH,
    streamo_enabled: bool = False,
    lyte_enabled: bool = False,
    audio: list[Path] | None = None,
    setup: list[Path] | None = None,
    teardown: list[Path] | None = None,
    rehearsal: bool = False,
) -> int:
    gui_schema.load_gui(gui)
    arguments = [
        'run',
        *showco_args(
            host or ('127.0.0.1' if rehearsal else '0.0.0.0'),
            port,
            mixers_config,
            streamo_enabled,
            lyte_enabled,
            gui,
            audio,
            setup,
            teardown,
        ),
    ]
    if rehearsal:
        arguments.append('--rehearsal')
    platform = paths.current_platform()
    daemon = ShowcoDaemon(platform=platform)
    running = daemon.service_status().running is True
    unload = running and platform == Platform.macos
    if unload:
        daemon.stop_service()
    try:
        daemon.install_service(arguments)
    except (OSError, SubprocessError, ValueError, KeyboardInterrupt) as error:
        if unload:
            try:
                daemon.start_service()
            except (OSError, SubprocessError, ValueError) as restart_error:
                error.add_note(
                    f'Cannot restart previous showCo service: {restart_error}'
                )
        raise
    if running and platform == Platform.linux:
        daemon.restart_service()
    result = daemon.service_status()
    controller.print_service_status('showco', result)
    return 0 if result.installed else 1


def showco_args(
    host: str,
    port: int,
    mixers_config: Path | None,
    streamo_enabled: bool,
    lyte_enabled: bool,
    gui: Path = gui_schema.DEFAULT_GUI_PATH,
    audio: list[Path] | None = None,
    setup: list[Path] | None = None,
    teardown: list[Path] | None = None,
) -> list[str]:
    result = ['--host', host, '--port', str(port)]
    if mixers_config is not None:
        result.extend(['--mixers-config', str(mixers_config)])
    result.extend(['--gui', str(gui)])
    if streamo_enabled:
        result.append('--streamo-enabled')
    if lyte_enabled:
        result.append('--lyte-enabled')
    for name, sources in [('audio', audio), ('setup', setup), ('teardown', teardown)]:
        for p in sources or []:
            result.extend([f'--{name}', str(p)])
    return result


def restart_service(name: str) -> models.ActionResult:
    if name not in {'recs', 'lyte', 'streamo'}:
        raise ValueError('Unsupported restart service')
    controller = service_registry().controller(name)
    controller.restart()
    result = controller.status()
    if result.running:
        return models.ActionResult(ok=True, message=f'{name} restart requested')
    return models.ActionResult(ok=False, message=f'{name} service did not start')


def stop_streamo() -> models.ActionResult:
    def run_stop_command(
        command: list[str],
        *,
        check: bool,
        text: Literal[True],
        capture_output: bool,
        timeout: float,
    ) -> CompletedProcess[str]:
        return run(
            command,
            check=check,
            text=text,
            capture_output=capture_output,
            timeout=min(timeout, 2.0),
        )

    try:
        service = service_registry(runner=run_stop_command).controller('streamo')
        service.stop()
        stopped = service.status().running is False
    except (OSError, SubprocessError) as error:
        return models.ActionResult(
            ok=False, message=f'streamO service stop could not be confirmed: {error}'
        )
    return models.ActionResult(
        ok=stopped,
        message='Twitch stopped'
        if stopped
        else 'streamO service stop could not be confirmed',
    )


def refresh_service_definition(
    name: str,
    runner: Callable[..., CompletedProcess[str]] | None = None,
    *,
    executable: Path | None = None,
) -> StatusResult:
    controller = service_registry(runner=runner).controller(name)
    metadata = DaemonMetadata.model_validate_json(controller.paths.metadata.read_text())
    if executable is not None:
        metadata = metadata.model_copy(update={'executable': executable})
    controller.install(metadata)
    return controller.status()


def service_registry(
    runner: Callable[..., CompletedProcess[str]] | None = None,
) -> controller.ServiceRegistry:
    return controller.ServiceRegistry(
        SERVICES,
        runner=runner,
        status_models=STATUS_MODELS,
        status_error_attributes=STATUS_ERROR_ATTRIBUTES,
        status_error_labels=STATUS_ERROR_LABELS,
    )


def install_main(argv: list[str] | None = None) -> int:
    options = tyro.cli(
        InstallServiceOptions,
        args=argv,
        prog='showco run install-service',
        description='Install or refresh the showCo user service',
    )
    if not options.rehearsal:
        machine_role.require_target_machine('showco run install-service')
    return install_showco_service(
        host=options.host,
        port=options.port,
        mixers_config=options.mixers_config,
        gui=options.gui,
        streamo_enabled=options.streamo_enabled,
        lyte_enabled=options.lyte_enabled,
        root=options.root,
        audio=options.audio,
        setup=options.setup,
        teardown=options.teardown,
        rehearsal=options.rehearsal,
    )


def status_main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if not arguments or arguments[:1] in (['-h'], ['--help']):
        print('Usage: showco run service-status {lyte,recs,showco,streamo} ...')
        return 0
    if arguments != ['showco']:
        machine_role.require_target_machine('showco run service-status')
    return service_registry().report_status(arguments)
