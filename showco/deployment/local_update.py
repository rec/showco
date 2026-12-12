from __future__ import annotations

import re
import sys
import tomllib
from collections.abc import Callable
from enum import StrEnum, auto
from pathlib import Path
from typing import TextIO, cast
from urllib.parse import urlparse

from reccy.configuration import settings
from tqdm import tqdm

from ..provision import config, provision, ssh
from . import publication, update
from .repositories import DEFAULT_AUTOSQUASH_LIMIT


class DependencyRefresh(StrEnum):
    FAILED = auto()
    UNCHANGED = auto()
    UPDATED = auto()


def update_from_provisioning_machine(
    selected: list[str],
    *,
    host: str | None = None,
    root: Path | None = None,
    local_root: Path | None = None,
    target_config: config.Config | None = None,
    run_command: update.RunCommand | None = None,
    output: TextIO = sys.stdout,
    autosquash: int = DEFAULT_AUTOSQUASH_LIMIT,
    clear_settings: bool = False,
    repositories_prepared: bool = False,
) -> int:
    run_command = run_command or update.run_command_with_timeout
    provision_config = target_config or update.provisioning_config()
    selected = update.expand_repository_selection(selected)
    local_directory = local_root or provision.local_checkout_directory()
    if not repositories_prepared and not prepare_local_repositories(
        selected,
        local_directory,
        run_command,
        output,
        autosquash=autosquash,
    ):
        return 1
    if not repositories_prepared and not refresh_local_dependencies(
        selected, local_directory, run_command, output
    ):
        return 1

    with update.progress_bar(1, output) as progress:
        target_host = host or provision_config.network.host
        ssh_target = f'{provision_config.network.user}@{target_host}'
        command = update.remote_update_command(
            selected,
            root or provision_config.paths.root,
            clear_settings=clear_settings,
        )
        progress.set_description_str(f'Updating {ssh_target}')
        target_result = update.run_remote_step(
            'target',
            'update',
            ssh.ssh_command(provision_config, ssh_target, command),
        )
        progress.update()
    if not target_result.ok:
        update.report_failure(target_result, output)
        return 1
    return 0


def prepare_local_repositories(
    selected: list[str],
    root: Path,
    run_command: update.RunCommand,
    output: TextIO,
    *,
    autosquash: int = DEFAULT_AUTOSQUASH_LIMIT,
) -> bool:
    try:
        programs = dependency_programs(selected, root)
    except ValueError as error:
        tqdm.write(f'Dependency closure: {error}', file=output)
        return False
    with tqdm(
        total=3 + bool(autosquash),
        unit='step',
        file=output,
        disable=not output.isatty(),
    ) as status:
        status.set_description_str('Checking repository branches')
        if not update.check_main_branches(programs, run_command, output):
            return False
        status.update()
        status.set_description_str('Checking repository worktrees')
        clean_results = [update.clean_worktree_step(p, run_command) for p in programs]
        if failures := [r for r in clean_results if not r.ok]:
            update.report_failures(failures, output)
            return False
        status.update()
        states = []
        for program in programs:
            status.set_description_str(f'Checking {program.name} upstream')
            state = publication.publication_state(program, run_command)
            if isinstance(state, update.StepResult):
                update.report_failure(state, output)
                return False
            states.append(state)
        status.update()
        if autosquash:
            status.set_description_str('Autosquashing repository commits')
            rewritten_states = publication.autosquash_publications(
                states, autosquash, run_command, output
            )
            if rewritten_states is None:
                return False
            states = rewritten_states
            status.update()
    with update.progress_bar(len(programs), output) as progress:
        for state in states:
            progress.set_description_str(f'Pushing {state.program.name}')
            result = publication.push_program(state, run_command, output)
            progress.update()
            if not result.ok:
                update.report_failure(result, output)
                return False
    return True


def refresh_local_dependencies(
    selected: list[str], root: Path, run_command: update.RunCommand, output: TextIO
) -> bool:
    try:
        programs = dependency_programs(selected, root)
    except ValueError as error:
        tqdm.write(f'Dependency closure: {error}', file=output)
        return False
    updated: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    test_failures: list[update.StepResult] = []
    with update.progress_bar(len(programs), output) as progress:
        for program in programs:
            progress.set_description_str(f'Checking {program.name} dependencies')
            dependencies = github_source_packages(program)
            if not dependencies:
                skipped.append(program.name)
                progress.update()
                continue
            refresh = dependency_refresh_needed(
                program, dependencies, root, run_command
            )
            if isinstance(refresh, update.StepResult):
                update.report_failure(refresh, output)
                update.report_failures(test_failures, output)
                report_partial_dependency_publication(updated, output)
                return False
            if not refresh:
                unchanged.append(program.name)
                progress.update()
                continue
            result = refresh_program_dependencies(
                program, dependencies, run_command, output, progress=progress
            )
            progress.update()
            if isinstance(result, update.StepResult):
                test_failures.append(result)
                continue
            if result == DependencyRefresh.FAILED:
                update.report_failures(test_failures, output)
                report_partial_dependency_publication(updated, output)
                return False
            (updated if result == DependencyRefresh.UPDATED else unchanged).append(
                program.name
            )
    if test_failures:
        update.report_failures(test_failures, output)
        report_partial_dependency_publication(updated, output)
        return False
    outcomes: list[str] = []
    if updated:
        outcomes.append(f'updated {", ".join(updated)}')
    if unchanged:
        outcomes.append(f'unchanged {", ".join(unchanged)}')
    if skipped:
        outcomes.append(f'no GitHub source dependencies {", ".join(skipped)}')
    tqdm.write(f'Dependency synchronization: {"; ".join(outcomes)}.', file=output)
    return True


def report_partial_dependency_publication(updated: list[str], output: TextIO) -> None:
    if updated:
        tqdm.write(
            'Dependency synchronization stopped after publishing '
            f'{", ".join(updated)}. Later repositories may not be updated. '
            'Fix the error and rerun the same showco command; matching dependency '
            'revisions will be skipped.',
            file=output,
        )


def dependency_refresh_needed(
    program: update.Program,
    dependencies: list[str],
    root: Path,
    run_command: update.RunCommand,
) -> bool | update.StepResult:
    if not program.directory.is_dir() or not (program.directory / 'uv.lock').is_file():
        return True
    locked = locked_dependency_sources(program, dependencies)
    if set(locked) != set(dependencies):
        return True
    sources = github_sources(program)
    for package in dependencies:
        if (project := sources.get(package)) is None:
            return True
        revision = locked_git_revision(locked[package])
        if revision is None:
            return True
        head = update.run_step(
            project,
            'dependency revision',
            ['git', '-C', str(root / project), 'rev-parse', 'HEAD'],
            run_command,
        )
        if not head.ok:
            return head
        if head.output.strip() != revision:
            return True
    return False


def refresh_program_dependencies(
    program: update.Program,
    dependencies: list[str],
    run_command: update.RunCommand,
    output: TextIO,
    *,
    progress: tqdm | None = None,
) -> DependencyRefresh | update.StepResult:
    before_sources = locked_dependency_sources(program, dependencies)
    if progress is not None:
        progress.set_description_str(f'Locking {program.name} dependencies')
    lock = update.run_step(
        program.name,
        'refresh dependencies',
        [
            'uv',
            'lock',
            '--directory',
            str(program.directory),
            *(a for n in dependencies for a in ('--upgrade-package', n)),
        ],
        run_command,
    )
    if not lock.ok:
        update.report_failure(lock, output)
        restore_generated_lockfile(program, run_command, output)
        return DependencyRefresh.FAILED
    if locked_dependency_sources(program, dependencies) == before_sources:
        if not restore_generated_lockfile(program, run_command, output):
            return DependencyRefresh.FAILED
    status, _ = lockfile_status_step(program, run_command)
    if not status.ok:
        update.report_failure(status, output)
        restore_generated_lockfile(program, run_command, output)
        return DependencyRefresh.FAILED
    verification_commands = [
        (
            'check lockfile',
            ['uv', 'lock', '--check', '--directory', str(program.directory)],
        ),
        (
            'test',
            [
                'uv',
                'run',
                '--locked',
                '--directory',
                str(program.directory),
                'pytest',
                '-q',
            ],
        ),
    ]
    for step, command in verification_commands:
        if progress is not None:
            progress.set_description_str(f'{program.name}: {step}')
        result = update.run_step(program.name, step, command, run_command)
        if not result.ok:
            if step == 'test' and restore_generated_lockfile(
                program, run_command, output
            ):
                return result
            update.report_failure(result, output)
            if step != 'test':
                restore_generated_lockfile(program, run_command, output)
            return DependencyRefresh.FAILED
    final_status, final_changed = lockfile_status_step(program, run_command)
    if not final_status.ok:
        update.report_failure(final_status, output)
        restore_generated_lockfile(program, run_command, output)
        return DependencyRefresh.FAILED
    if not final_changed:
        return DependencyRefresh.UNCHANGED
    if progress is not None:
        progress.set_description_str(f'Staging {program.name} lockfile')
    stage = update.run_step(
        program.name,
        'stage lockfile',
        ['git', '-C', str(program.directory), 'add', '--', 'uv.lock'],
        run_command,
    )
    if not stage.ok:
        update.report_failure(stage, output)
        restore_generated_lockfile(program, run_command, output)
        return DependencyRefresh.FAILED
    if progress is not None:
        progress.set_description_str(f'Committing {program.name} lockfile')
    commit = update.run_step(
        program.name,
        'commit dependencies',
        [
            'git',
            '-C',
            str(program.directory),
            'commit',
            '-m',
            'Update internal dependencies',
        ],
        run_command,
    )
    if not commit.ok:
        update.report_failure(commit, output)
        restore_generated_lockfile(program, run_command, output)
        return DependencyRefresh.FAILED
    state = publication.publication_state(program, run_command)
    if isinstance(state, update.StepResult):
        update.report_failure(state, output)
        return DependencyRefresh.FAILED
    if progress is not None:
        progress.set_description_str(f'Pushing {program.name} lockfile')
    push = publication.normal_push_step(
        program, state.remote, state.branch, run_command
    )
    if not push.ok:
        update.report_failure(push, output)
        return DependencyRefresh.FAILED
    return DependencyRefresh.UPDATED


def lockfile_status_step(
    program: update.Program, run_command: update.RunCommand
) -> tuple[update.StepResult, bool]:
    status = update.run_step(
        program.name,
        'dependency changed paths',
        ['git', '-C', str(program.directory), 'status', '--porcelain'],
        run_command,
    )
    if not status.ok:
        return status, False
    tracked = [s for s in status.output.splitlines() if not s.startswith('??')]
    invalid = [s for s in tracked if s[3:] != 'uv.lock']
    if invalid:
        return (
            update.StepResult(
                program=program.name,
                step='dependency changed paths',
                command=status.command,
                returncode=1,
                output='dependency refresh changed unexpected paths:\n'
                + '\n'.join(invalid),
            ),
            False,
        )
    return status.model_copy(update={'output': ''}), bool(tracked)


def locked_dependency_sources(
    program: update.Program, dependencies: list[str]
) -> dict[str, str]:
    data = tomllib.loads((program.directory / 'uv.lock').read_text())
    packages = data.get('package', [])
    if not isinstance(packages, list):
        return {}
    result = {}
    for package in packages:
        if not isinstance(package, dict):
            continue
        name = package.get('name')
        source = package.get('source')
        if (
            isinstance(name, str)
            and name in dependencies
            and isinstance(source, dict)
            and isinstance(git := source.get('git'), str)
        ):
            result[name] = git
    return result


def locked_git_revision(source: str) -> str | None:
    _, separator, revision = source.rpartition('#')
    return revision if separator and revision else None


def dependency_programs(
    selected: list[str],
    root: Path,
    *,
    review: dict[str, list[str]] | None = None,
    extra_dependencies: Callable[[Path], list[str]] | None = None,
) -> list[update.Program]:
    result: list[update.Program] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise ValueError(f'GitHub dependency cycle includes {name}')
        visiting.add(name)
        program = dependency_program(name, root)
        for dependency in github_sources(program, review=review).values():
            if dependency is not None:
                visit(dependency)
        if extra_dependencies:
            for provider in extra_dependencies(program.directory):
                visit(provider)
        visiting.remove(name)
        visited.add(name)
        result.append(program)

    for name in selected:
        visit(name)
    return result


def dependency_program(name: str, root: Path) -> update.Program:
    if name in update.REPOSITORY_NAMES:
        return update.programs_for_repositories([name], root)[0]
    directory = root / name
    if not (directory / 'pyproject.toml').is_file():
        raise ValueError(f'GitHub dependency {name} has no checkout at {directory}')
    return update.Program(name=name, directory=directory, service_names=[])


def github_source_packages(program: update.Program) -> list[str]:
    return list(github_sources(program))


def github_sources(
    program: update.Program, *, review: dict[str, list[str]] | None = None
) -> dict[str, str | None]:
    path = program.directory / 'pyproject.toml'
    if not path.is_file():
        return {}
    data = cast(dict[str, object], settings.read(path))
    tool = data.get('tool')
    uv = tool.get('uv') if isinstance(tool, dict) else None
    if not isinstance(uv, dict):
        return {}
    sources = uv.get('sources', {})
    if not isinstance(sources, dict):
        raise ValueError(f'{path} has invalid tool.uv.sources')
    sources = sources.copy()
    for requirement in uv.get('override-dependencies', []):
        name, _, url = requirement.partition('@')
        name = name.strip()
        if not url.strip().startswith('git+'):
            continue
        git, _, revision = url.strip().removeprefix('git+').rpartition('@')
        if not git or '/' in revision:
            raise ValueError(f'{path}: {name} needs an explicit Git revision')
        kind = 'branch' if revision == 'main' else 'rev'
        if re.fullmatch(r'v\d+\.\d+\.\d+', revision):
            kind = 'tag'
        override = {'git': git, kind: revision}
        if name in sources and sources[name] != override:
            raise ValueError(f'{path}: conflicting Git sources for {name}')
        sources[name] = override
    result = {}
    for package, source in sources.items():
        if not isinstance(package, str) or not isinstance(source, dict):
            raise ValueError(f'{path} has an invalid source entry')
        git = source.get('git')
        if review is not None and isinstance(local := source.get('path'), str):
            if Path(local).parts == ('..', package) and package != '..':
                review.setdefault(program.name, []).append(
                    f'{package} uses local path {local}'
                )
                result[package] = package
                continue
        if not isinstance(git, str):
            raise ValueError(
                f'{path}: {package} must use a GitHub git source, not a local source'
            )
        owner, repository = github_repository(git, path, package)
        if owner == 'rec':
            if package != repository:
                raise ValueError(
                    f'{path}: source package {package} does not match GitHub project '
                    f'{repository}'
                )
            if re.fullmatch(r'v\d+\.\d+\.\d+', str(source.get('tag'))):
                if review is not None:
                    result[package] = repository
                continue
            if source.get('branch') != 'main' or 'rev' in source or 'tag' in source:
                if review is None:
                    raise ValueError(f'{path}: {package} must follow GitHub main')
                pin = source.get('rev') or source.get('tag') or source.get('branch')
                review.setdefault(program.name, []).append(
                    f'{package} does not follow main ({pin})'
                )
            result[package] = repository
        else:
            result[package] = None
    return result


def github_repository(git: str, path: Path, package: str) -> tuple[str, str]:
    parsed = urlparse(git)
    parts = parsed.path.strip('/').split('/')
    if (parsed.scheme, parsed.netloc) not in {
        ('https', 'github.com'),
        ('ssh', 'git@github.com'),
    } or len(parts) != 2:
        raise ValueError(
            f'{path}: {package} must use a GitHub repository via HTTPS or SSH'
        )
    owner, repository = parts
    if not owner or repository.removesuffix('.git') in {'', '.', '..'}:
        raise ValueError(f'{path}: {package} has an invalid GitHub repository')
    return owner, repository.removesuffix('.git')


def restore_generated_lockfile(
    program: update.Program, run_command: update.RunCommand, output: TextIO
) -> bool:
    result = update.run_step(
        program.name,
        'restore generated lockfile',
        [
            'git',
            '-C',
            str(program.directory),
            'restore',
            '--staged',
            '--worktree',
            '--',
            'uv.lock',
        ],
        run_command,
    )
    if not result.ok:
        update.report_failure(result, output)
    return result.ok
