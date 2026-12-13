"""Use local Git remotes. Simulate package resolution and publication."""

import json
import os
import re
import subprocess
import tomllib
from collections.abc import Sequence
from io import BytesIO, StringIO
from pathlib import Path
from subprocess import CompletedProcess
from threading import Barrier
from unittest import mock

import pytest

from showco.deployment import dependency_pins, dependency_update, releases, update


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')


def git(directory: Path, *args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=directory, text=True).strip()


def repository(
    root: Path, name: str, dependency: str = '', *, git_source: bool = True
) -> Path:
    directory = root / name
    directory.mkdir()
    remote = root / (name + '.git')
    git(root, 'init', '--bare', '-b', 'main', str(remote))
    git(directory, 'init', '-b', 'main')
    git(directory, 'config', 'user.name', 'Local test')
    git(directory, 'config', 'user.email', 'test@example.org')
    git(directory, 'config', 'commit.gpgsign', 'false')
    git(directory, 'remote', 'add', 'origin', str(remote))
    manifest = f'[project]\nname = "{name}"\nversion = "1.2.3"\n'
    if dependency:
        manifest += f'dependencies = ["{dependency}>=1.0"] # keep this\n'
        if git_source:
            manifest += (
                f'[tool.uv.sources]\n{dependency} = {{ path = "../{dependency}" }}\n'
            )
    (directory / 'pyproject.toml').write_text(manifest)
    (directory / 'uv.lock').write_text('version = 1\n')
    git(directory, 'add', 'pyproject.toml', 'uv.lock')
    git(directory, 'commit', '-m', 'Release v1.2.3')
    git(directory, 'push', '-u', 'origin', 'main')
    git(directory, 'tag', 'v1.2.3')
    git(directory, 'push', 'origin', 'v1.2.3')
    return directory


class Pipeline:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.commands: list[list[str]] = []
        self.published: list[tuple[str, str]] = []
        self.package_checks: list[tuple[str, str]] = []
        self.broken = ''
        self.unavailable = ''
        self.failed_release = ''
        self.output = StringIO()
        self.log = StringIO()

    def execute(
        self, *projects: str, update_only: bool = False, synchronize: bool = False
    ) -> bool:
        with (
            mock.patch.object(releases, 'which', return_value='/fake/release.py'),
            mock.patch.object(releases, 'run', self.publish),
            mock.patch.object(releases, 'urlopen', self.package),
        ):
            plans = releases.plan_releases(
                list(projects),
                self.root,
                self.command,
                update_only=update_only,
                synchronize=synchronize,
                online=True,
            )
            return releases.execute(
                plans,
                self.command,
                self.output,
                self.log,
                update_only=update_only,
            )

    def command(self, args: Sequence[str]) -> CompletedProcess[str]:
        command = list(args)
        self.commands.append(command)
        if command[0] == 'git':
            return subprocess.run(command, text=True, capture_output=True, check=False)
        assert command[0] == 'uv'
        path = Path(command[command.index('--directory') + 1])
        if 'pytest' in command and path.name == self.broken:
            return CompletedProcess(command, 1, 'incompatible dependency', '')
        if '--upgrade' in command:
            data = tomllib.loads((path / 'pyproject.toml').read_text())
            lock = 'version = 1\n'
            for name, source in (
                data.get('tool', {}).get('uv', {}).get('sources', {}).items()
            ):
                assert 'path' not in source
                lock += (
                    f'[[package]]\nname = "{name}"\nversion = "{source["tag"][1:]}"\n'
                )
            sources = data.get('tool', {}).get('uv', {}).get('sources', {})
            for requirement in data['project'].get('dependencies', []):
                if (
                    pin := re.fullmatch(r'([\w-]+)>=(\d+\.\d+\.\d+)', requirement)
                ) and pin[1] not in sources:
                    lock += (
                        f'[[package]]\nname = "{pin[1]}"\nversion = "{pin[2]}"\n'
                        'source = { registry = "https://pypi.org/simple" }\n'
                    )
            (path / 'uv.lock').write_text(lock)
        return CompletedProcess(command, 0, '', '')

    def publish(
        self,
        args: list[str],
        *,
        cwd: Path,
        check: bool,
        capture_output: bool,
        text: bool,
    ) -> CompletedProcess[str]:
        assert args[0] == '/fake/release.py' and args[2] == '--publish'
        assert capture_output and text
        if cwd.name == self.failed_release:
            return CompletedProcess(
                args, 3, 'building distribution\n', 'upload failed\n'
            )
        old = releases.project_version(cwd)
        version = releases.bump(old, args[1])
        path = cwd / 'pyproject.toml'
        path.write_text(
            path.read_text().replace(f'version = "{old}"', f'version = "{version}"')
        )
        git(cwd, 'commit', '-am', f'Release v{version}')
        git(cwd, 'tag', f'v{version}')
        git(cwd, 'push', 'origin', 'main', f'v{version}')
        self.published.append((cwd.name, version))
        return CompletedProcess(args, 0, 'successful publisher output\n', '')

    def package(self, url: str, *, timeout: int) -> BytesIO:
        name, version = url.split('/')[-3:-1]
        self.package_checks.append((name, version))
        files = [] if name == self.unavailable else [{'yanked': False}]
        return BytesIO(
            json.dumps({'info': {'version': version}, 'urls': files}).encode()
        )


def test_release_propagates_then_reaches_a_fixed_point(tmp_path: Path) -> None:
    provider = repository(tmp_path, 'reccy')
    consumer = repository(tmp_path, 'ufor', 'reccy')
    repository(tmp_path, 'recs', 'ufor')
    git(provider, 'commit', '--allow-empty', '-m', 'New API')
    git(provider, 'push', 'origin', 'main')
    pipeline = Pipeline(tmp_path)
    assert pipeline.execute('recs'), pipeline.output.getvalue()
    assert pipeline.published == [
        ('reccy', '1.3.0'),
        ('ufor', '1.2.4'),
        ('recs', '1.2.4'),
    ]
    manifest = (consumer / 'pyproject.toml').read_text()
    assert 'reccy>=1.3.0' in manifest and '# keep this' in manifest
    assert tomllib.loads(manifest)['tool']['uv']['sources']['reccy'] == {
        'git': 'https://github.com/rec/reccy.git',
        'tag': 'v1.3.0',
    }
    pipeline.commands.clear()
    pipeline.package_checks.clear()
    assert pipeline.execute('reccy', 'recs', 'ufor', synchronize=True), (
        pipeline.output.getvalue()
    )
    assert len(pipeline.published) == 3
    assert not any('commit' in c or 'push' in c for c in pipeline.commands)
    assert not any('clone' in c or c[0] in ('uv', 'cargo') for c in pipeline.commands)
    assert (
        'recs: already released, dependencies unchanged' in pipeline.output.getvalue()
    )
    assert sorted(Path(c[2]).name for c in pipeline.commands if 'ls-remote' in c) == [
        'reccy',
        'recs',
        'ufor',
    ]
    assert all(
        c[-2:] == ['refs/heads/main', 'refs/tags/v*']
        for c in pipeline.commands
        if 'ls-remote' in c
    )
    assert not any('fetch' in c for c in pipeline.commands)
    assert not pipeline.package_checks


def test_update_only_tests_and_pushes_just_dependency_files(tmp_path: Path) -> None:
    repository(tmp_path, 'reccy')
    consumer = repository(tmp_path, 'ufor', 'reccy')
    (consumer / 'personal').write_text('mine')
    pipeline = Pipeline(tmp_path)
    assert pipeline.execute('ufor', update_only=True), pipeline.output.getvalue()
    assert pipeline.published == []
    assert git(consumer, 'status', '--porcelain') == '?? personal'
    assert git(consumer, 'rev-parse', 'HEAD') == git(
        consumer, 'rev-parse', 'origin/main'
    )
    assert set(git(consumer, 'diff', '--name-only', 'HEAD^', 'HEAD').splitlines()) == {
        'pyproject.toml',
        'uv.lock',
    }
    assert any('pytest' in c for c in pipeline.commands)
    assert any('ty' in c for c in pipeline.commands)
    assert pipeline.execute('ufor', update_only=True)
    assert git(consumer, 'rev-list', '--count', 'HEAD') == '2'


def test_new_pypi_dependency_is_verified_before_consumer_commit(tmp_path: Path) -> None:
    repository(tmp_path, 'reccy')
    consumer = repository(tmp_path, 'ufor', 'reccy', git_source=False)
    manifest = consumer / 'pyproject.toml'
    original = manifest.read_bytes()
    pipeline = Pipeline(tmp_path)
    pipeline.unavailable = 'reccy'
    assert not pipeline.execute('ufor')
    assert pipeline.package_checks == [('reccy', '1.2.3')]
    assert (
        'ufor: incomplete release of reccy 1.2.3 on PyPI' in pipeline.output.getvalue()
    )
    assert manifest.read_bytes() == original
    assert not pipeline.published

    pipeline.unavailable = ''
    pipeline.package_checks.clear()
    assert pipeline.execute('ufor')
    assert pipeline.package_checks == [('reccy', '1.2.3'), ('ufor', '1.2.4')]


def test_independent_remote_checks_overlap(tmp_path: Path) -> None:
    for name in ('reccy', 'ufor'):
        repository(tmp_path, name)
    pipeline = Pipeline(tmp_path)
    both_remote_checks = Barrier(2, timeout=5)

    def command(args: Sequence[str]) -> CompletedProcess[str]:
        if 'ls-remote' in args:
            both_remote_checks.wait()
        return pipeline.command(args)

    plans = releases.plan_releases(
        ['reccy', 'ufor'], tmp_path, command, synchronize=True
    )
    assert all(p.remote and not p.review for p in plans)
    assert not any('fetch' in c for c in pipeline.commands)


def test_independent_releases_run_concurrently(tmp_path: Path) -> None:
    for name in ('reccy', 'ufor'):
        directory = repository(tmp_path, name)
        git(directory, 'commit', '--allow-empty', '-m', 'New API')
        git(directory, 'push', 'origin', 'main')
    pipeline = Pipeline(tmp_path)
    both_publishers = Barrier(2, timeout=5)
    publish = pipeline.publish

    def publish_together(args: list[str], **kwargs: object) -> CompletedProcess[str]:
        both_publishers.wait()
        return publish(args, **kwargs)

    with mock.patch.object(pipeline, 'publish', side_effect=publish_together):
        assert pipeline.execute('reccy', 'ufor')
    assert sorted(pipeline.published) == [('reccy', '1.3.0'), ('ufor', '1.3.0')]
    assert sorted(pipeline.package_checks) == sorted(pipeline.published)


def test_released_input_check_detects_stale_python_and_rust_locks(
    tmp_path: Path,
) -> None:
    (tmp_path / 'pyproject.toml').write_text(
        '[project]\nname = "arpeg"\ndependencies = ["middy>=1.2.3"]\n'
    )
    (tmp_path / 'Cargo.toml').write_text(
        '[dependencies]\nmiddy-pitch = { git = "https://github.com/rec/middy", '
        'tag = "v1.2.3" }\n'
    )
    python_lock = tmp_path / 'uv.lock'
    python_lock.write_text('[[package]]\nname = "middy"\nversion = "1.2.2"\n')
    cargo_lock = tmp_path / 'Cargo.lock'
    cargo_lock.write_text(
        '[[package]]\nname = "arpeg-core"\nversion = "0.1.0"\n'
        '[[package]]\nname = "middy-pitch"\nversion = "0.1.0"\n'
        'source = "git+https://github.com/rec/middy?tag=v1.2.2#abc"\n'
    )
    versions = {'middy': '1.2.3'}
    assert not dependency_pins.release_dependencies_current(tmp_path, versions)
    python_lock.write_text(python_lock.read_text().replace('1.2.2', '1.2.3'))
    assert not dependency_pins.release_dependencies_current(tmp_path, versions)
    cargo_lock.write_text(cargo_lock.read_text().replace('v1.2.2', 'v1.2.3'))
    assert dependency_pins.release_dependencies_current(tmp_path, versions)


@pytest.mark.parametrize('local_commit', [False, True])
def test_synchronize_before_planning(tmp_path: Path, local_commit: bool) -> None:
    directory = repository(tmp_path, 'ufor')
    upstream = tmp_path / 'upstream'
    git(tmp_path, 'clone', str(tmp_path / 'ufor.git'), str(upstream))
    manifest = upstream / 'pyproject.toml'
    manifest.write_text(manifest.read_text().replace('1.2.3', '1.2.4'))
    git(
        upstream,
        '-c',
        'user.name=Local test',
        '-c',
        'user.email=test@example.org',
        'commit',
        '-am',
        'Release v1.2.4',
    )
    git(upstream, 'push', 'origin', 'main')
    if local_commit:
        git(directory, 'commit', '--allow-empty', '-m', 'Unpublished work')
    local_media = directory / 'local-media'
    local_media.write_text('personal media')
    head = git(directory, 'rev-parse', 'HEAD')
    pipeline = Pipeline(tmp_path)

    [plan] = releases.plan_releases(
        ['ufor'], tmp_path, pipeline.command, synchronize=True
    )

    if local_commit:
        assert plan.review == ['checkout is 1 ahead, 1 behind origin/main']
        assert plan.head == git(directory, 'rev-parse', 'HEAD') == head
    else:
        assert plan.review == []
        assert plan.head == git(upstream, 'rev-parse', 'HEAD')
        assert plan.version == '1.2.4'
        assert plan.release_commit
    assert local_media.read_text() == 'personal media'
    assert sum('ls-remote' in c for c in pipeline.commands) == 1
    assert sum('fetch' in c for c in pipeline.commands) == 1


@pytest.mark.parametrize('failure', ['tests', 'pypi', 'dirty', 'ahead', 'release'])
def test_failure_leaves_consumer_alone_and_continues_elsewhere(
    tmp_path: Path, failure: str
) -> None:
    repository(tmp_path, 'reccy')
    provider = repository(tmp_path, 'ufor', 'reccy')
    consumer = repository(tmp_path, 'recs', 'ufor')
    repository(tmp_path, 'dvice', 'reccy')
    pipeline = Pipeline(tmp_path)
    if failure == 'tests':
        pipeline.broken = 'ufor'
    elif failure == 'pypi':
        pipeline.unavailable = 'ufor'
    elif failure == 'release':
        pipeline.failed_release = 'ufor'
    elif failure == 'dirty':
        (provider / 'uv.lock').write_text('local edit')
    else:
        git(provider, 'commit', '--allow-empty', '-m', 'Unpublished work')
    before = (provider / 'uv.lock').read_bytes()
    assert not pipeline.execute('recs', 'dvice'), pipeline.output.getvalue()
    progress = pipeline.output.getvalue()
    failures = pipeline.log.getvalue().split('\nrecs: blocked by ufor')[0].strip()
    assert 'recs: blocked by ufor' in progress
    assert 'dvice: released 1.2.4' in progress
    assert 'successful publisher output' not in progress
    assert failures.splitlines()[0] in progress
    assert 'Failed projects: ufor' in progress
    assert 'upload failed' not in progress
    assert 'incompatible dependency' not in progress
    assert 'building distribution' not in progress
    assert 'recs:' not in failures
    assert failures.startswith('ufor: ')
    assert ('dvice', '1.2.4') in pipeline.published
    assert git(consumer, 'rev-list', '--count', 'HEAD') == '1'
    if failure == 'release':
        assert failures == (
            'ufor: release failed (exit 3)\nbuilding distribution\nupload failed'
        )
        pipeline.failed_release = ''
        assert pipeline.execute('recs'), pipeline.output.getvalue()
        assert ('ufor', '1.2.4') in pipeline.published
    elif failure != 'pypi':
        if failure == 'tests':
            assert failures.endswith('incompatible dependency')
        assert (provider / 'uv.lock').read_bytes() == before
        assert git(provider, 'rev-list', '--count', 'origin/main') == '1'
    else:
        assert pipeline.execute('recs')
        assert pipeline.published.count(('ufor', '1.2.4')) == 1


def test_release_output_shows_diagnostics_without_build_progress() -> None:
    log = StringIO()
    output = StringIO()
    progress = '18 INFO: Processing module hook\n' * 1000
    diagnostics = (
        'error[E0432]: unresolved import\n'
        'FAILED test/test_cli.py::test_help\n'
        'ValueError: Missing resource\n'
    )
    detail = progress + diagnostics + diagnostics
    releases.report_failure(
        'recs', ValueError(f'Build failed (exit 1)\n{detail}'), log, output
    )
    assert detail in log.getvalue()
    assert output.getvalue().strip().splitlines() == [
        'recs: Build failed (exit 1)',
        '  error[E0432]: unresolved import',
        '  FAILED test/test_cli.py::test_help',
        '  ValueError: Missing resource',
    ]


def test_maturin_rust_checks_use_the_candidate_python_environment(
    tmp_path: Path,
) -> None:
    (tmp_path / 'Cargo.toml').touch()
    (tmp_path / 'pyproject.toml').write_text(
        '[build-system]\nbuild-backend = "maturin"\n'
    )
    program = update.Program(name='middy', directory=tmp_path, service_names=[])
    runner = mock.Mock(return_value=CompletedProcess([], 0, '', ''))
    dependency_update.check(program, runner)
    [command] = runner.call_args.args
    assert command[:7] == [
        'uv',
        'run',
        '--locked',
        '--no-editable',
        '--directory',
        str(tmp_path),
        'python',
    ]
    assert Path(command[7]).name == 'maturin_checks.py'


def test_nested_crate_and_python_overrides_share_release(tmp_path: Path) -> None:
    source = 'https://github.com/rec/middy.git'
    manifest = tmp_path / 'pyproject.toml'
    manifest.write_text(
        '[project]\nname="arpeg"\nversion="1.0.0"\n'
        '[dependency-groups]\ndev=["middy>=0.1,<2"]\n'
        f'[tool.uv]\noverride-dependencies=["middy @ git+{source}@old"]\n'
        f'[tool.uv.sources]\nmiddy={{git="{source}",rev="old"}}\n'
    )
    (tmp_path / 'Cargo.toml').write_text('[workspace]\nmembers=["crates/*"]\n')
    crate = tmp_path / 'crates/midi/Cargo.toml'
    crate.parent.mkdir(parents=True)
    crate.write_text(
        f'[dependencies]\nmiddy-pitch={{git="{source}",branch="main", optional=true}}\n'
    )
    assert dependency_pins.providers(tmp_path, releases.SUSPECTS) == ['middy']
    versions = {'middy': '1.4.0'}
    for path in dependency_pins.manifests(tmp_path):
        updated = dependency_pins.update_manifest(path, versions)
        path.write_text(updated)
        assert dependency_pins.update_manifest(path, versions) == updated
    data = tomllib.loads(manifest.read_text())
    assert 'dependencies' not in data['project']
    assert '>=1.4.0' in data['dependency-groups']['dev'][0]
    assert data['tool']['uv']['override-dependencies'][0].endswith('@v1.4.0')
    assert data['tool']['uv']['sources']['middy'] == {'git': source, 'tag': 'v1.4.0'}
    assert tomllib.loads(crate.read_text())['dependencies']['middy-pitch'] == {
        'git': source,
        'tag': 'v1.4.0',
        'optional': True,
    }


def test_exact_pins_are_updated_in_both_manifest_formats() -> None:
    python = Path('pyproject.toml')
    cargo = Path('Cargo.toml')
    manifest = '[project]\nname="app"\ndependencies=["lib==1.0"]\n'
    rust = '[dependencies]\nsound="=1.2.3"\n'
    for path, text, name, new in [
        (python, manifest, 'lib', '1.6'),
        (cargo, rust, 'sound', '1.9.2'),
    ]:
        assert '>=' in dependency_pins.refresh_exact_pins(path, text)
        result = dependency_pins.refresh_exact_pins(path, text, resolved={name: new})
        assert '=' + new in result and '>=' not in result
        with pytest.raises(ValueError, match='no unique'):
            dependency_pins.refresh_exact_pins(path, text, resolved={})


def test_real_offline_uv_lock_is_stable(tmp_path: Path) -> None:
    program = update.Program(name='sample', directory=tmp_path, service_names=[])
    (tmp_path / 'pyproject.toml').write_text(
        '[project]\nname="sample"\nversion="1.0.0"\nrequires-python=">=3.13"\n'
    )

    def offline(command: Sequence[str]) -> CompletedProcess[str]:
        assert command[0] == 'uv'
        return subprocess.run(
            [*command, '--offline'], capture_output=True, check=False, text=True
        )

    created = offline(['uv', 'lock', '--directory', str(tmp_path)])
    assert created.returncode == 0, created.stderr
    lock = tmp_path / 'uv.lock'
    original = lock.read_bytes()
    dependency_update.resolve(program, {}, offline)
    assert lock.read_bytes() == original


def test_offline_preview_ignores_untracked_files(
    tmp_path: Path,
) -> None:
    provider = repository(tmp_path, 'reccy')
    repository(tmp_path, 'ufor', 'reccy')
    (provider / 'work').touch()
    pipeline = Pipeline(tmp_path)
    plans = releases.plan_releases(['ufor'], tmp_path, pipeline.command)
    releases.preview(plans, pipeline.output, pipeline.command)
    assert 'Publication blocked' not in pipeline.output.getvalue()
    assert not any('fetch' in c or 'push' in c for c in pipeline.commands)
