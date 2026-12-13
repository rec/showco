"""Resolve and check a project in a private local clone before committing pins."""

import tomllib
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from . import dependency_pins, update


def refresh(
    program: update.Program,
    head: str,
    versions: dict[str, str],
    run_command: update.RunCommand,
    output: TextIO,
    *,
    remote_head: str,
    verify_packages: Callable[[Path, Path, dict[str, str]], None],
) -> bool:
    directory = program.directory
    with TemporaryDirectory() as temp:
        clone = Path(temp) / program.name
        checked(
            program,
            ['git', 'clone', '--quiet', '--shared', '--', str(directory), str(clone)],
            run_command,
        )
        candidate = program.model_copy(update={'directory': clone})
        if git(candidate, ['rev-parse', 'HEAD'], run_command) != head:
            raise ValueError('checkout changed during dependency update')
        paths = resolve(candidate, versions, run_command)
        changed = [
            p.relative_to(clone).as_posix()
            for p in paths
            if (directory / p.relative_to(clone)).read_bytes() != p.read_bytes()
        ]
        if not changed:
            return False
        verify_packages(directory / 'uv.lock', clone / 'uv.lock', versions)
        print(f'{program.name}: checking {", ".join(changed)}', file=output)
        expected = {p: (clone / p).read_bytes() for p in changed}
        check(candidate, run_command)
        git(candidate, ['diff', '--check'], run_command)
        if set(
            git(candidate, ['diff', '--name-only', 'HEAD'], run_command).splitlines()
        ) != set(changed):
            raise ValueError('checks changed unexpected files')
        if any((clone / p).read_bytes() != content for p, content in expected.items()):
            raise ValueError('checks changed generated dependency files')
        require_clean_main(
            program, head, run_command, release=False, remote_head=remote_head
        )
        git(program, ['ls-files', '--error-unmatch', '--', *changed], run_command)
        for path, content in expected.items():
            (directory / path).write_bytes(content)
        git(program, ['commit', '--only', '-m', COMMIT, '--', *changed], run_command)
        commit = git(program, ['rev-parse', 'HEAD'], run_command)
        if git(program, ['rev-parse', 'HEAD^'], run_command) != head:
            raise ValueError('unexpected parent of dependency commit, push skipped')
        committed = git(program, ['diff', '--name-only', head, commit], run_command)
        if set(committed.splitlines()) != set(changed):
            raise ValueError('unexpected paths in dependency commit, push skipped')
        git(program, ['push', 'origin', f'{commit}:refs/heads/main'], run_command)
        print(f'{program.name}: pushed {commit}', file=output)
        return True


def require_clean_main(
    program: update.Program,
    head: str,
    run_command: update.RunCommand,
    *,
    release: bool,
    remote_head: str | None = None,
    fast_forward: bool = False,
) -> None:
    if git(program, ['branch', '--show-current'], run_command) != 'main':
        raise ValueError('expected a main checkout')
    if (
        release
        and git(program, ['rev-parse', '--abbrev-ref', '@{upstream}'], run_command)
        != 'origin/main'
    ):
        raise ValueError('release.py requires origin/main as the upstream')
    status = ['--no-optional-locks', 'status', '--porcelain', '--untracked-files=no']
    if changes := git(program, status, run_command):
        raise ValueError(f'requires a clean tracked working tree\n{changes}')
    current = git(program, ['rev-parse', 'HEAD'], run_command)
    if current != head:
        raise ValueError('checkout changed during dependency update')
    remote = remote_head or git(program, ['rev-parse', 'origin/main'], run_command)
    if current == remote:
        return
    if fast_forward:
        git(program, ['fetch', '--no-tags', 'origin', 'main'], run_command)
        if git(program, ['rev-parse', 'FETCH_HEAD'], run_command) != remote:
            raise ValueError('origin/main changed during synchronization')
    ahead, behind = map(
        int,
        git(
            program,
            ['rev-list', '--left-right', '--count', f'{head}...{remote}'],
            run_command,
        ).split(),
    )
    if not ahead and fast_forward:
        git(
            program,
            ['merge', '--ff-only', '--no-autostash', '--no-overwrite-ignore', remote],
            run_command,
        )
        return
    raise ValueError(f'checkout is {ahead} ahead, {behind} behind origin/main')


def resolve(
    program: update.Program,
    versions: dict[str, str],
    run_command: update.RunCommand,
) -> list[Path]:
    root = program.directory
    paths = dependency_pins.manifests(root)
    locks = [root / 'uv.lock']
    if len(paths) > 1:
        locks.append(root / 'Cargo.lock')
    for lock in reversed(locks):
        python = lock.name == 'uv.lock'
        original = lock.read_bytes()
        relaxed = {}
        for path in paths[:1] if python else paths[1:]:
            text = dependency_pins.update_manifest(path, versions)
            candidate = dependency_pins.refresh_exact_pins(path, text)
            if text != candidate:
                relaxed[path] = text
            path.write_text(candidate)
        command = (
            ['uv', 'lock', '--directory', str(root)]
            if python
            else ['cargo', 'update', '--manifest-path', str(root / 'Cargo.toml')]
        )
        checked(program, [*command, '--upgrade'] if python else command, run_command)
        if relaxed:
            resolved = dependency_pins.lock_versions(lock)
            for path, text in relaxed.items():
                path.write_text(
                    dependency_pins.refresh_exact_pins(path, text, resolved=resolved)
                )
            checked(program, command, run_command)
        if python:
            for name, actual in dependency_pins.lock_versions(lock).items():
                if name in versions and actual != versions[name]:
                    raise ValueError(
                        f'expected {name} {versions[name]}, locked {actual}'
                    )
            before = tomllib.loads(original.decode())
            after = tomllib.loads(lock.read_text())
            for data in (before, after):
                data.get('options', {}).pop('exclude-newer', None)
            if before == after:
                lock.write_bytes(original)
            checked(program, [*command, '--check'], run_command)
    return [*paths, *locks]


def check(program: update.Program, run_command: update.RunCommand) -> None:
    root = program.directory
    tests = 'tests' if (root / 'tests').is_dir() else 'test'
    pytest = ['pytest', '-q']
    if program.name == 'arpeg':
        pytest.append(tests)
    for args in (
        pytest,
        ['ruff', 'check', '--select', 'B,E,F,I', program.name, tests],
        ['ruff', 'format', '--check', program.name, tests],
        ['ty', 'check', program.name],
    ):
        checked(
            program,
            ['uv', 'run', '--locked', '--no-editable', '--directory', str(root), *args],
            run_command,
        )
    if (root / 'Cargo.toml').exists():
        manifest = tomllib.loads((root / 'pyproject.toml').read_text())
        if manifest.get('build-system', {}).get('build-backend') == 'maturin':
            checked(
                program,
                [
                    'uv',
                    'run',
                    '--locked',
                    '--no-editable',
                    '--directory',
                    str(root),
                    'python',
                    str(Path(__file__).with_name('maturin_checks.py').resolve()),
                ],
                run_command,
            )
            return
        for action in ('check', 'test'):
            checked(
                program,
                [
                    'cargo',
                    action,
                    '--workspace',
                    '--locked',
                    '--manifest-path',
                    str(root / 'Cargo.toml'),
                ],
                run_command,
            )


def git(
    program: update.Program, args: list[str], run_command: update.RunCommand
) -> str:
    return checked(program, ['git', '-C', str(program.directory), *args], run_command)


def checked(
    program: update.Program, command: list[str], run_command: update.RunCommand
) -> str:
    result = update.run_step(program.name, 'dependencies', command, run_command)
    if not result.ok:
        raise ValueError(
            f'{" ".join(command)} failed (exit {result.returncode})\n'
            f'{result.output.strip()}'
        )
    return result.output.strip()


COMMIT = 'Update internal dependencies'
