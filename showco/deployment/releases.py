"""Plan and run dependency updates and releases in provider order."""

import json
import re
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from functools import cache
from io import StringIO
from pathlib import Path
from shutil import which
from subprocess import run
from threading import Lock
from typing import IO, TextIO
from urllib.error import URLError
from urllib.request import urlopen

from packaging.version import Version
from pydantic import BaseModel, Field

from ..provision.config import read_toml
from . import dependency_pins, dependency_update, local_update, update
from .dependency_update import git


class RemoteRelease(BaseModel, frozen=True):
    head: str
    version: str | None


class ReleasePlan(BaseModel, frozen=True):
    program: update.Program
    head: str
    version: str
    next_version: str | None = None
    release_commit: bool = False
    review: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list)
    remote: RemoteRelease | None = None


def plan_releases(
    selected: list[str],
    root: Path,
    run_command: update.RunCommand,
    *,
    update_only: bool = False,
    synchronize: bool = False,
    online: bool = False,
) -> list[ReleasePlan]:
    plans: dict[str, ReleasePlan] = {}
    providers = {}
    source_notes: dict[str, list[str]] = {}
    inspections: dict[str, tuple[RemoteRelease | None, str]] = {}

    def inspect(program: update.Program) -> tuple[RemoteRelease | None, str]:
        try:
            head = git(program, ['rev-parse', 'HEAD'], run_command)
            remote = remote_release(program, run_command)
            dependency_update.require_clean_main(
                program,
                head,
                run_command,
                release=not update_only,
                remote_head=remote.head,
                fast_forward=synchronize and program.name in selected,
            )
        except (OSError, ValueError) as error:
            return None, str(error)
        return remote, ''

    def read_head(program: update.Program) -> tuple[str, str, bool]:
        log = git(program, ['log', '-1', '--format=%H%x00%s'], run_command)
        head, separator, subject = log.partition('\0')
        if not separator:
            raise ValueError(f'{program.name}: could not read the latest commit')
        dependency_commit = subject == dependency_update.COMMIT
        if dependency_commit and not update_only:
            subject = git(
                program,
                [
                    'log',
                    '-1',
                    '--format=%s',
                    '--invert-grep',
                    f'--grep=^{dependency_update.COMMIT}$',
                ],
                run_command,
            )
        return head, subject, dependency_commit

    def extra(directory: Path) -> list[str]:
        names = dependency_pins.providers(directory, [*SUSPECTS, *OPTIONAL_PROJECTS])
        providers[directory] = names
        return names

    with ThreadPoolExecutor(max_workers=REPOSITORY_WORKERS) as pool:
        if synchronize:
            selected_programs = [
                update.Program(name=n, directory=root / n, service_names=[])
                for n in selected
            ]
            for program, result in zip(
                selected_programs, pool.map(inspect, selected_programs), strict=True
            ):
                inspections[program.name] = result
        programs = local_update.dependency_programs(
            selected, root, review=source_notes, extra_dependencies=extra
        )
        if online or synchronize:
            remaining = [p for p in programs if p.name not in inspections]
            for program, result in zip(
                remaining, pool.map(inspect, remaining), strict=True
            ):
                inspections[program.name] = result
        heads = list(pool.map(read_head, programs))

    for program, (head, subject, dependency_commit) in zip(
        programs, heads, strict=True
    ):
        directory = program.directory
        version = project_version(directory)
        sources = local_update.github_sources(program, review={})
        deps = sorted(set(providers[directory]) | {s for s in sources.values() if s})
        release_commit = not dependency_commit and subject == f'Release v{version}'
        remote, error = inspections.get(program.name, (None, ''))
        review = [error] if error else []
        if remote is not None and head != remote.head:
            review.append('checkout changed during release planning')
        if 'rc' in version:
            review.append(
                f'release candidate {version} needs an explicit version decision'
            )
        targets = {n: plans[n].next_version or plans[n].version for n in deps}
        changes = source_notes.get(program.name, []) if not update_only else []
        if not update_only:
            for n in deps:
                if plans[n].review:
                    review.append(f'blocked by {n}')
            if not review:
                try:
                    for path in dependency_pins.manifests(directory):
                        if (
                            dependency_pins.update_manifest(path, targets)
                            != path.read_text()
                        ):
                            changes.append(str(path.relative_to(directory)))
                except ValueError as error:
                    review.append(str(error))
        proposed = None
        if not update_only and not review:
            if dependency_commit:
                changes.append('pending dependency commit')
            if subject != f'Release v{version}':
                proposed = bump(version, 'minor')
            elif changes:
                proposed = bump(version, 'patch')
        plans[program.name] = ReleasePlan(
            program=program,
            head=head,
            version=version,
            next_version=proposed,
            release_commit=release_commit,
            review=review,
            dependencies=deps,
            changes=changes,
            remote=remote,
        )
    return list(plans.values())


def preview(
    plans: list[ReleasePlan], output: TextIO, run_command: update.RunCommand
) -> None:
    targets = {p.program.name: p.next_version or p.version for p in plans}
    blocked = set()
    for item in plans:
        issues = list(item.review)
        if providers := blocked.intersection(item.dependencies):
            issues.extend(f'blocked by {n}' for n in sorted(providers))
        try:
            dependency_update.require_clean_main(
                item.program, item.head, run_command, release=True
            )
        except ValueError as error:
            issues.append(str(error))
        if issues:
            blocked.add(item.program.name)
        proposed = item.next_version or (
            'review required' if item.review else 'unchanged'
        )
        print(f'{item.program.name}: {item.version} -> {proposed}', file=output)
        if item.dependencies:
            pins = ', '.join(f'{n} v{targets[n]}' for n in item.dependencies)
            print(f'  Dependencies: {pins}', file=output)
        if item.changes:
            print(f'  Update: {", ".join(item.changes)}', file=output)
        for issue in dict.fromkeys(issues):
            print(f'  Publication blocked: {issue}', file=output)
    print(
        '  External upgrades are resolved at execution and may add patch releases.',
        file=output,
    )


def execute(
    plans: list[ReleasePlan],
    run_command: update.RunCommand,
    output: TextIO,
    log: IO[str],
    *,
    update_only: bool = False,
) -> bool:
    script = None if update_only else which('release.py')
    if not update_only and not script:
        raise ValueError('release.py must be available on PATH')
    output_lock = Lock()

    def announce(message: str) -> None:
        with output_lock:
            print(message, file=output, flush=True)

    @cache
    def check_pypi(name: str, version: str) -> None:
        verify_published(name, version)

    def verify_packages(
        previous: Path, candidate: Path, versions: dict[str, str]
    ) -> None:
        adopted = dependency_pins.pypi_versions(
            candidate, versions
        ) - dependency_pins.pypi_versions(previous, versions)
        for name, version in sorted(adopted):
            check_pypi(name, version)

    failed: set[str] = set()
    blocked_projects: dict[str, list[str]] = {}
    finished: set[str] = set()
    available: dict[str, str] = {}
    pending = {p.program.name: p for p in plans}
    needed = {n for p in plans for n in p.dependencies}
    with ThreadPoolExecutor(max_workers=REPOSITORY_WORKERS) as pool:
        running: dict[Future[str | None], tuple[str, StringIO]] = {}
        while pending or running:
            for name, item in list(pending.items()):
                if not finished.issuperset(item.dependencies):
                    continue
                del pending[name]
                if blocked := [
                    n for n in item.dependencies if n in failed or n in blocked_projects
                ]:
                    blocked_projects[name] = blocked
                    finished.add(name)
                    continue
                versions = {n: available[n] for n in item.dependencies}
                progress = StringIO()
                job = pool.submit(
                    execute_project,
                    item,
                    versions,
                    run_command,
                    progress,
                    script=script,
                    needed=name in needed,
                    check_pypi=check_pypi,
                    verify_packages=verify_packages,
                    announce=announce,
                )
                running[job] = name, progress
            if not running:
                if pending:
                    raise ValueError('release plan has unresolved dependencies')
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for job in done:
                name, progress = running.pop(job)
                with output_lock:
                    output.write(progress.getvalue())
                    output.flush()
                    try:
                        if (version := job.result()) is not None:
                            available[name] = version
                    except (OSError, ValueError) as error:
                        failed.add(name)
                        report_failure(name, error, log, output)
                finished.add(name)
    if blocked_projects:
        print('\nBlocked projects', file=output)
        for name, providers in blocked_projects.items():
            message = f'{name}: blocked by {", ".join(providers)}'
            print(message, file=output)
            print(message, file=log)
    if failed:
        print(f'Failed projects: {", ".join(sorted(failed))}', file=output)
    return not failed


def execute_project(
    item: ReleasePlan,
    versions: dict[str, str],
    run_command: update.RunCommand,
    output: TextIO,
    *,
    script: str | None,
    needed: bool,
    check_pypi: Callable[[str, str], None],
    verify_packages: Callable[[Path, Path, dict[str, str]], None],
    announce: Callable[[str], None],
) -> str | None:
    program = item.program
    name = program.name
    if item.review:
        raise ValueError(', '.join(item.review))
    remote = item.remote
    if remote is None:
        raise ValueError('release execution requires a remote checkout check')
    dependency_update.require_clean_main(
        program,
        item.head,
        run_command,
        release=script is not None,
        remote_head=remote.head,
    )
    version = item.version
    if item.release_commit:
        require_release_tag(version, remote.version)
        if script and dependency_pins.release_dependencies_current(
            program.directory, versions
        ):
            print(f'{name}: already released, dependencies unchanged', file=output)
            return version

    updated = dependency_update.refresh(
        program,
        item.head,
        versions,
        run_command,
        output,
        remote_head=remote.head,
        verify_packages=verify_packages,
    )
    proposed = item.next_version or (bump(version, 'patch') if updated else None)
    if script and proposed:
        part = 'patch' if proposed == bump(version, 'patch') else 'minor'
        announce(f'Releasing {name} {version} -> {proposed}')
        result = run(
            [script, part, '--publish'],
            cwd=program.directory,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            details = '\n'.join(
                s.strip() for s in (result.stdout, result.stderr) if s and s.strip()
            )
            message = f'release failed (exit {result.returncode})'
            raise ValueError(f'{message}\n{details}' if details else message)
        version = project_version(program.directory)
        if version != proposed:
            raise ValueError(f'release.py did not set version {proposed}')
        require_release_tag(version, remote_release(program, run_command).version)
        check_pypi(name, version)
        print(f'{name}: released {version}', file=output)
        return version
    if not updated:
        print(f'{name}: unchanged', file=output)
    if item.release_commit:
        return version
    if needed and not script:
        if remote.version is None:
            raise ValueError('no stable release tag')
        return remote.version
    return None


def report_failure(
    project: str, error: BaseException, log: IO[str], output: TextIO
) -> None:
    message = str(error)
    print(f'\n{project}: {message}', file=log, flush=True)
    first, _, details = message.partition('\n')
    print(f'{project}: {first}', file=output)
    diagnostics = dict.fromkeys(
        line.strip() for line in details.splitlines() if DIAGNOSTIC.match(line.strip())
    )
    for line in list(diagnostics)[:6]:
        print(f'  {line[:500]}', file=output)
    output.flush()


def remote_release(
    program: update.Program, run_command: update.RunCommand
) -> RemoteRelease:
    lines = git(
        program,
        ['ls-remote', '--refs', 'origin', 'refs/heads/main', 'refs/tags/v*'],
        run_command,
    )
    branch = re.search(r'^([0-9a-f]+)\s+refs/heads/main$', lines, re.MULTILINE)
    if branch is None:
        raise ValueError('origin has no main branch')
    versions = re.findall(r'refs/tags/v(\d+\.\d+\.\d+)$', lines, re.MULTILINE)
    return RemoteRelease(
        head=branch[1], version=max(versions, key=Version) if versions else None
    )


def require_release_tag(version: str, latest: str | None) -> None:
    if latest is None:
        raise ValueError('no stable release tag')
    if latest != version:
        raise ValueError(f'expected tag v{version}, found v{latest}')


def verify_published(name: str, version: str) -> None:
    url = f'https://pypi.org/pypi/{name}/{version}/json'
    try:
        with urlopen(url, timeout=20) as response:
            data = json.load(response)
    except URLError as error:
        raise ValueError(f'cannot confirm {name} {version} on PyPI: {error}') from error
    if data.get('info', {}).get('version') != version or not any(
        not f.get('yanked') for f in data.get('urls', [])
    ):
        raise ValueError(f'incomplete release of {name} {version} on PyPI')


def bump(version: str, part: str) -> str:
    major, minor, patch = map(int, version.split('.'))
    return (
        f'{major}.{minor}.{patch + 1}' if part == 'patch' else f'{major}.{minor + 1}.0'
    )


def project_version(directory: Path) -> str:
    project = read_toml(directory / 'pyproject.toml').get('project')
    if not isinstance(project, dict):
        raise ValueError(f'{directory}: pyproject.toml is missing its project table')
    version = project.get('version')
    if 'version' in project.get('dynamic', []):
        cargo = read_toml(directory / 'Cargo.toml').get('package')
        version = cargo.get('version') if isinstance(cargo, dict) else None
    if not isinstance(version, str) or not re.fullmatch(
        r'\d+\.\d+\.\d+(?:rc\d+)?', version
    ):
        raise ValueError(f'{directory}: expected a major.minor.patch project version')
    return version


REPOSITORY_WORKERS = 8
DIAGNOSTIC = re.compile(
    r'^(?:(?:\d+\s+)?(?:error(?:\[[^\]]+\])?|fatal|[\w.]+(?:Error|Exception))\s*:'
    r'|FAILED\s|E\s{2,}|thread .* panicked at |.* failed \(exit \d+\)$)',
    re.IGNORECASE,
)

SUSPECTS = [
    'arpeg',
    'baccy',
    'dvice',
    'enge',
    'envelfo',
    'lyte',
    'middy',
    'nmr',
    'reccy',
    'recs',
    'safaz',
    'showco',
    'streamo',
    'tinkly',
    'ufor',
]

OPTIONAL_PROJECTS = ('cntrl', 'tuney')
