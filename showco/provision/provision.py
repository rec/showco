#!/usr/bin/env python3
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from string import hexdigits
from subprocess import CalledProcessError
from typing import Annotated

import tyro
from pydantic import BaseModel, Field
from reccy.configuration import settings
from reccy.errors import ReccyError

from ..deployment.repositories import DEFAULT_AUTOSQUASH_LIMIT
from ..runtime import gui_schema
from . import config, media, movie, remote, script, state

PROVISION_DIR = Path(__file__).resolve().parent


class RenderOptions(BaseModel, frozen=True):
    config_path: Annotated[Path, tyro.conf.arg(name='config')] = (
        PROVISION_DIR / 'config.toml'
    )
    secrets: Path = PROVISION_DIR / 'secrets.toml'


class DeployOptions(BaseModel, frozen=True):
    config_path: Annotated[Path, tyro.conf.arg(name='config')] = (
        PROVISION_DIR / 'config.toml'
    )
    secrets: Path = PROVISION_DIR / 'secrets.toml'
    host: str | None = None
    user: str | None = None
    port: int | None = None
    root: Path | None = None
    reccy_repo: str | None = None
    recs_repo: str | None = None
    streamo_repo: str | None = None
    showco_repo: str | None = None
    lyte_repo: str | None = None
    lyte_enabled: bool | None = None
    lyte_installation_config: Path | None = None
    upgrade: Annotated[
        bool,
        tyro.conf.arg(help='Run apt-get upgrade during provisioning'),
    ] = False
    stop_streamo: Annotated[
        bool,
        tyro.conf.arg(help='Stop a running streamO before replacing its media'),
    ] = False
    no_media: Annotated[
        bool, tyro.conf.arg(help='Prepare the Pi without media or service restarts')
    ] = False
    media_only: Annotated[
        bool, tyro.conf.arg(help='Upload media and finish provisioning offline')
    ] = False
    release: bool = Field(
        default=False, description='Publish needed minor releases, then deploy'
    )
    release_only: bool = Field(
        default=False, description='Publish needed minor releases without deploying'
    )
    release_dry: bool = Field(
        default=False, description='Show current and proposed release versions'
    )
    update_only: bool = Field(
        default=False,
        description='Refresh and test internal uv locks without releasing or deploying',
    )
    suspects: bool = Field(
        default=False,
        description='Select the default Suspects projects for update or release',
    )
    include_optional: bool = Field(
        default=False,
        description='Include optional projects with --suspects',
    )
    repositories: Annotated[list[str] | None, tyro.conf.Positional] = None
    push: bool = False
    sync: bool = False
    remote: bool = False
    target_machine: bool = False
    clear_settings: bool = False
    autosquash: int | None = Field(
        default=None,
        ge=0,
        description=(
            f'Commits to scan for fixups (default {DEFAULT_AUTOSQUASH_LIMIT}, '
            '0 disables autosquash)'
        ),
    )
    movie: Path | None = Field(
        default=None, description='Local movie file to copy for streamO video'
    )
    photos: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list, description='Local photo directories to copy to the Pi'
    )
    audio: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list,
        description='Local audio files or directories for both music phases',
    )
    setup: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list,
        description='Local setup audio files or directories; overrides --audio',
    )
    teardown: Annotated[list[Path], tyro.conf.UseAppendAction] = Field(
        default_factory=list,
        description='Local teardown audio files or directories; overrides --audio',
    )


def render_main(arguments: list[str]) -> int:
    options = tyro.cli(
        RenderOptions,
        prog='showco render',
        args=arguments,
        description='Render and validate the movie locally',
    )
    values = config.load_values(options.config_path, options.secrets)
    if 'movie' not in values:
        sys.exit('ERROR: no movie recipe configured')
    print(
        prepare_movie(movie.Movie.model_validate(values['movie']), options.config_path)
    )
    return 0


def prepare_movie(
    recipe: movie.Movie, config_path: Path, *, offline: bool = False
) -> Path:
    try:
        return movie.cached_movie(
            recipe,
            config_path.expanduser().resolve().parent,
            local_checkout_directory() / 'streamo',
            movie.cache_directory(),
            offline=offline,
        )
    except (OSError, ValueError, CalledProcessError, ReccyError) as error:
        sys.exit(f'ERROR: cannot prepare the show movie: {error}')


def resolved_config(
    options: DeployOptions, *, render_movie: bool = True
) -> config.Config:
    env = config.load_values(options.config_path, options.secrets)
    provision_config = config.config_from_values(
        env,
        host=options.host,
        user=options.user,
        port=options.port,
        root=options.root,
        reccy_repo=options.reccy_repo,
        recs_repo=options.recs_repo,
        streamo_repo=options.streamo_repo,
        showco_repo=options.showco_repo,
        lyte_repo=options.lyte_repo,
        lyte_enabled=options.lyte_enabled,
        lyte_installation_config=options.lyte_installation_config,
    )
    validate_config(provision_config)
    gui_schema.load_gui(PROVISION_DIR.parent.parent / provision_config.gui_path)
    if options.no_media:
        return provision_config
    recipe = provision_config.movie if render_movie else None
    if recipe is not None and options.movie is not None:
        sys.exit('ERROR: --movie cannot be combined with a configured movie recipe')
    sources = media.resolve_sources(
        options.config_path,
        options,
        defaults=provision_config.media,
        use_saved_movie=provision_config.movie is None,
    )
    if recipe is not None:
        generated = prepare_movie(
            recipe, options.config_path, offline=options.media_only
        )
        sources = config.Media.model_validate(
            sources.model_dump() | {'movie': generated}
        )
    provision_config = provision_config.model_copy(update={'media': sources})
    provision_config = provision_config.model_copy(
        update={
            n: media.target_paths(provision_config, n)
            for n in ('audio', 'setup', 'teardown')
        }
    )
    return provision_config


def run(
    options: DeployOptions,
    *,
    provision_config: config.Config | None = None,
    repositories_prepared: bool = False,
) -> int:
    provision_config = provision_config or resolved_config(options)
    from ..deployment import local_update, update

    prepare_repositories = not (options.media_only or repositories_prepared)
    if prepare_repositories and not local_update.prepare_local_repositories(
        update.REPOSITORY_NAMES,
        local_checkout_directory(),
        update.run_command_with_timeout,
        sys.stdout,
        autosquash=options.autosquash
        if options.autosquash is not None
        else DEFAULT_AUTOSQUASH_LIMIT,
    ):
        sys.exit(
            'ERROR: local repositories are not ready for Raspberry Pi provisioning'
        )
    if prepare_repositories and not local_update.refresh_local_dependencies(
        update.REPOSITORY_NAMES,
        local_checkout_directory(),
        update.run_command_with_timeout,
        sys.stdout,
    ):
        sys.exit(
            'ERROR: local dependencies are not ready for Raspberry Pi provisioning'
        )
    if not options.media_only and options.host is not None:
        persist_network_host(options.config_path, options.host)
    if not options.media_only and options.root is not None:
        persist_paths_root(options.config_path, options.root)
    with tempfile.NamedTemporaryFile(
        'w', delete=False, prefix='showco-provision-pi.', suffix='.sh'
    ) as fp:
        local_script = Path(fp.name)
        fp.write(script.REMOTE_SCRIPT)
    try:
        remote.provision_remote(
            provision_config,
            local_script,
            f'/tmp/{local_script.name}',
            upgrade=options.upgrade,
            stop_streamo=options.stop_streamo,
            phase=(
                'prepare'
                if options.no_media
                else 'finish'
                if options.media_only
                else 'full'
            ),
            fingerprint=state.provisioning_fingerprint(
                provision_config, script.REMOTE_SCRIPT, prepared=options.no_media
            ),
        )
    finally:
        local_script.unlink(missing_ok=True)
    if options.no_media:
        print(
            f'Prepared {provision_config.ssh_target}. '
            'Run showco --media-only to finish.'
        )
    else:
        print(f'Provisioned {provision_config.ssh_target}.')
    return 0


def persist_network_host(config_path: Path, host: str) -> None:
    persist_config_value(config_path, 'network', 'host', host)


def persist_paths_root(config_path: Path, root: Path) -> None:
    persist_config_value(config_path, 'paths', 'root', str(root))


def persist_config_value(config_path: Path, table: str, key: str, value: str) -> None:
    path = config_path.expanduser()
    lines = path.read_text().splitlines()
    value_line = f'{key} = {toml_string(value)}'
    table_index_value = table_index(lines, f'[{table}]')
    if table_index_value is None:
        settings.write_text_atomically(
            path, f'[{table}]\n' + value_line + '\n\n' + '\n'.join(lines) + '\n'
        )
        return
    next_table = next_table_index(lines, table_index_value + 1)
    for index in range(table_index_value + 1, next_table):
        if lines[index].lstrip().startswith(key):
            lines[index] = value_line
            settings.write_text_atomically(path, '\n'.join(lines) + '\n')
            return
    lines.insert(table_index_value + 1, value_line)
    settings.write_text_atomically(path, '\n'.join(lines) + '\n')


def table_index(lines: list[str], table: str) -> int | None:
    for index, line in enumerate(lines):
        if line.strip() == table:
            return index
    return None


def next_table_index(lines: list[str], start: int) -> int:
    for index in range(start, len(lines)):
        line = lines[index].strip()
        if line.startswith('[') and line.endswith(']'):
            return index
    return len(lines)


def toml_string(value: str) -> str:
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def validate_config(provision_config: config.Config) -> None:
    errors = config_errors(provision_config)
    if errors:
        sys.exit('ERROR: invalid provisioning configuration\n' + '\n'.join(errors))


def config_errors(provision_config: config.Config) -> list[str]:
    errors = []
    external = config.networks_at(provision_config, 'external', 'wifi')
    private = config.internal_wifi(provision_config)
    for k, n in external.items():
        if not n.name or n.name == 'TODO':
            errors.append(f'- networks.external.wifi.{k}.name is required')
    if not private.password or private.password == 'TODO':
        errors.append('- networks.internal.wifi.private.password is required')
    elif not valid_wpa_password(private.password):
        errors.append(
            '- networks.internal.wifi.private.password must be 8-63 printable '
            'ASCII characters or 64 hexadecimal digits'
        )
    installation_config = lyte_installation_config_path(
        provision_config, local_checkout_directory()
    )
    if provision_config.lyte.enabled and not installation_config.is_file():
        errors.append(
            f'- lyte.installation_config does not exist: {installation_config}'
        )
    return errors


def valid_wpa_password(password: str) -> bool:
    if len(password) == 64:
        return all(c in hexdigits for c in password)
    return 8 <= len(password) <= 63 and password.isascii() and password.isprintable()


def lyte_installation_config_path(provision_config: config.Config, root: Path) -> Path:
    return root / 'lyte' / provision_config.lyte.installation_config


def local_checkout_directory() -> Path:
    if not (PROVISION_DIR.parents[1] / 'pyproject.toml').is_file():
        checkout = Path.cwd()
        if (checkout / 'showco' / 'provision' / 'provision.py').is_file():
            return checkout.parent
    return PROVISION_DIR.parents[2]
