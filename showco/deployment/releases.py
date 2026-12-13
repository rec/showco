"""Plan and run dependency updates and releases in provider order."""

import json
import re
from pathlib import Path
from shutil import which
from subprocess import run
from typing import IO, TextIO
from urllib.error import URLError
from urllib.request import urlopen

from packaging.version import Version
from pydantic import BaseModel, Field

from ..provision.config import read_toml
from . import dependency_pins, dependency_update, local_update, update
from .dependency_update import git


class ReleasePlan(BaseModel, frozen=True):
    program: update.Program
    head: str
    version: str
    next_version: str | None = None
    release_commit: bool = False
    review: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list)


def plan_releases(
    selected: list[str],
    root: Path,
    run_command: update.RunCommand,
    *,
    update_only: bool = False,
    synchronize: bool = False,
) -> list[ReleasePlan]:
    plans: dict[str, ReleasePlan] = {}
    providers = {}
    source_notes: dict[str, list[str]] = {}
    checkout_errors: dict[str, str] = {}

    if synchronize:
        for name in selected:
            program = update.Program(name=name, directory=root / name, service_names=[])
            try:
                head = git(program, ['rev-parse', 'HEAD'], run_command)
                dependency_update.require_clean_main(
                    program,
                    head,
                    run_command,
                    release=not update_only,
                    fast_forward=True,
                )
            except (OSError, ValueError) as error:
                checkout_errors[name] = str(error)

    def extra(directory: Path) -> list[str]:
        names = dependency_pins.providers(directory, [*SUSPECTS, *ADDITIONAL_PROJECTS])
        providers[directory] = names
        return names

    for program in local_update.dependency_programs(
        selected, root, review=source_notes, extra_dependencies=extra
    ):
        directory = program.directory
        version = project_version(directory)
        sources = local_update.github_sources(program, review={})
        deps = sorted(set(providers[directory]) | {s for s in sources.values() if s})
        log = git(program, ['log', '-1', '--format=%H%x00%s'], run_command)
        head, separator, subject = log.partition('\0')
        if not separator:
            raise ValueError(f'{program.name}: could not read the latest commit')
        release_commit = subject == f'Release v{version}'
        review = (
            [checkout_errors[program.name]] if program.name in checkout_errors else []
        )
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
            if subject == dependency_update.COMMIT:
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
                item.program, item.head, run_command, release=True, offline=True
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
    errors: IO[str],
    *,
    update_only: bool = False,
) -> bool:
    script = None if update_only else which('release.py')
    if not update_only and not script:
        raise ValueError('release.py must be available on PATH')
    failed: list[str] = []
    blocked_projects: dict[str, list[str]] = {}
    available: dict[str, str] = {}
    needed = {n for p in plans for n in p.dependencies}
    for item in plans:
        program = item.program
        name = program.name
        if blocked := [
            n for n in item.dependencies if n in failed or n in blocked_projects
        ]:
            blocked_projects[name] = sorted(blocked)
            continue
        try:
            if item.review:
                raise ValueError(', '.join(item.review))
            dependency_update.require_clean_main(
                program, item.head, run_command, release=not update_only
            )
            if item.release_commit:
                confirm_release(program, item.version, run_command)
                available[name] = item.version
            versions = {n: available[n] for n in item.dependencies}
            if (
                item.release_commit
                and not update_only
                and dependency_pins.release_dependencies_current(
                    program.directory, versions
                )
            ):
                print(f'{name}: already released, dependencies unchanged', file=output)
                continue
            updated = dependency_update.refresh(
                program, item.head, versions, run_command, output
            )
            version = item.version
            proposed = item.next_version or (
                bump(version, 'patch') if updated else None
            )
            if script and proposed:
                part = 'patch' if proposed == bump(version, 'patch') else 'minor'
                print(
                    f'Releasing {name} {version} -> {proposed}', file=output, flush=True
                )
                result = run(
                    [script, part, '--publish'],
                    cwd=program.directory,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if result.returncode:
                    details = '\n'.join(
                        s.strip()
                        for s in (result.stdout, result.stderr)
                        if s and s.strip()
                    )
                    message = f'release failed (exit {result.returncode})'
                    raise ValueError(f'{message}\n{details}' if details else message)
                version = project_version(program.directory)
                if version != proposed:
                    raise ValueError(f'release.py did not set version {proposed}')
                confirm_release(program, version, run_command)
                available[name] = version
                print(f'{name}: released {version}', file=output)
            elif update_only and name in needed and name not in available:
                latest = latest_release(program, run_command)
                verify_published(name, latest)
                available[name] = latest
            if not updated and not (script and proposed):
                print(f'{name}: unchanged', file=output)
        except (OSError, ValueError) as error:
            failed.append(name)
            report_failure(name, error, log, errors)
            print(f'{name}: failed (see release errors)', file=output, flush=True)
    if blocked_projects:
        print('\nBlocked projects', file=output)
        for name, providers in blocked_projects.items():
            message = f'{name}: blocked by {", ".join(providers)}'
            print(message, file=output)
            print(message, file=log)
            print(message, file=errors)
    if failed:
        print(f'Failed projects: {", ".join(failed)}', file=output)
    return not failed


def report_failure(
    project: str, error: BaseException, log: IO[str], errors: IO[str]
) -> None:
    message = str(error)
    print(f'\n{project}: {message}', file=log, flush=True)
    first, _, details = message.partition('\n')
    print(f'\n{project}: {first}', file=errors)
    diagnostics = dict.fromkeys(
        line.strip() for line in details.splitlines() if DIAGNOSTIC.match(line.strip())
    )
    for line in list(diagnostics)[:6]:
        print(f'  {line[:500]}', file=errors)
    errors.flush()


def confirm_release(
    program: update.Program, version: str, run_command: update.RunCommand
) -> None:
    latest = latest_release(program, run_command)
    if latest != version:
        raise ValueError(f'expected tag v{version}, found v{latest}')
    verify_published(program.name, version)


def latest_release(program: update.Program, run_command: update.RunCommand) -> str:
    lines = git(program, ['ls-remote', '--tags', '--refs', 'origin'], run_command)
    versions = re.findall(r'refs/tags/v(\d+\.\d+\.\d+)$', lines, re.MULTILINE)
    if not versions:
        raise ValueError('no stable release tag')
    return max(versions, key=Version)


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
    'tuney',
    'ufor',
]

ADDITIONAL_PROJECTS = ('cntrl',)
