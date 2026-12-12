import os
import subprocess
from collections.abc import Sequence
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

import pytest

from showco.deployment import target_update, update
from showco.provision import state
from showco.runtime import gui_schema


class Target:
    def __init__(self) -> None:
        self.revisions = {n: f'old-{n}' for n in update.REPOSITORY_NAMES}
        self.environments = dict(self.revisions)
        self.commands: list[list[str]] = []
        self.running = {'recs', 'showco', 'streamo', 'lyte'}
        self.enablement = dict.fromkeys(self.running, 'enabled')
        self.failed_units: set[str] = set()
        self.failure = ''
        self.failed = False
        self.rollback_failure = False
        self.unloaded_stops = False
        self.dirty = ''
        self.branch = 'main'
        self.gui_document = gui_schema.DEFAULT_GUI_PATH.read_text()

    def run(self, command: Sequence[str]) -> CompletedProcess[str]:
        command = list(command)
        self.commands.append(command)
        operation = ''
        name = ''
        stdout = ''
        if command[0] == 'git':
            name = Path(command[2]).name
            operation = command[3]
            if operation == 'branch':
                stdout = self.branch
            elif operation == 'status':
                stdout = self.dirty
            elif operation == 'rev-parse':
                stdout = (
                    self.revisions[name] if command[-1] == 'HEAD' else f'new-{name}'
                )
            elif operation == 'show':
                stdout = self.gui_document
        elif command[:2] == ['uv', 'sync']:
            operation, name = 'sync', Path(command[-1]).name
        elif command[0] == 'systemctl':
            operation, name = command[2], command[3].removesuffix('.service')
            if operation == 'show':
                operation = 'read-service-state'
                state = (
                    'failed'
                    if name in self.failed_units
                    else 'active'
                    if name in self.running
                    else 'inactive'
                )
                stdout = f'ActiveState={state}\nUnitFileState={self.enablement[name]}\n'
                if '--property=LoadState' in command:
                    stdout = 'loaded\n'
        elif command[0] == 'sh':
            operation = (
                'manual-install'
                if 'daemon install --manual' in command[-1]
                else 'manual-check'
                if 'UnitFileState=static' in command[-1]
                else 'clear-twitch-recovery'
                if 'showco-twitch.json' in command[-1]
                else 'health'
            )
        if not self.failed and operation == self.failure:
            self.failed = True
            return CompletedProcess(command, 1, '', 'injected failure')
        if self.unloaded_stops and operation == 'stop' and self.failed:
            return CompletedProcess(command, 5, '', f'Unit {name}.service not loaded.')
        if self.rollback_failure and operation == 'sync' and self.failed:
            return CompletedProcess(command, 1, '', 'recovery unavailable')
        if operation == 'reset':
            self.revisions[name] = command[-1]
        elif operation == 'sync':
            self.environments[name] = self.revisions[name]
        elif operation == 'stop':
            self.running.discard(name)
        elif operation == 'start':
            self.running.add(name)
        elif operation == 'disable':
            self.enablement[name] = 'disabled'
            if '--now' in command:
                self.running.discard(name)
        elif operation == 'manual-install':
            self.enablement['streamo'] = 'static'
        elif operation == 'enable':
            self.enablement[name] = (
                'enabled-runtime' if '--runtime' in command else 'enabled'
            )
        return CompletedProcess(command, 0, stdout, '')


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Target:
    target = Target()
    configuration = mock.Mock(
        network=mock.Mock(user='tom', web_port=17352),
        stream=mock.Mock(enabled=True),
        lyte=mock.Mock(enabled=True),
        gui_path=Path('showco/gui.toml'),
    )
    monkeypatch.setattr(update, 'provisioning_config', lambda: configuration)
    monkeypatch.setattr(
        state,
        'configuration_lock_path',
        lambda configuration: tmp_path / 'provision.lock',
    )

    def service(
        name: str,
        step: str,
        runner: update.RunCommand,
        *,
        executable: Path | None = None,
    ) -> update.StepResult:
        return update.run_step(
            name, step, ['systemctl', '--user', step, f'{name}.service'], runner
        )

    monkeypatch.setattr(update, 'run_service_step', service)
    return target


def deploy(target: Target, output: StringIO | None = None) -> int:
    return target_update.update_target(
        ['recs'],
        root=Path('/code'),
        run_command=target.run,
        output=output if output is not None else StringIO(),
    )


def test_success_updates_only_selected_repositories_and_consumers(
    target: Target,
) -> None:
    assert deploy(target) == 0
    assert target.revisions['recs'] == 'new-recs'
    assert target.revisions['showco'] == 'new-showco'
    assert target.revisions['lyte'] == 'old-lyte'
    assert target.revisions['streamo'] == 'old-streamo'
    assert target.environments == target.revisions
    assert target.running == {'recs', 'showco', 'streamo', 'lyte'}
    commands = target.commands
    first_stop = next(i for i, c in enumerate(commands) if 'stop' in c)
    last_fetch = max(i for i, c in enumerate(commands) if 'fetch' in c)
    first_reset = next(i for i, c in enumerate(commands) if 'reset' in c)
    last_stop = max(i for i, c in enumerate(commands) if 'stop' in c)
    assert last_fetch < first_stop <= last_stop < first_reset
    starts = [c[-1] for c in commands if 'start' in c]
    assert starts == ['recs.service', 'showco.service']


def test_invalid_candidate_gui_is_rejected_before_services_stop(target: Target) -> None:
    target.gui_document = 'version = 1\n'
    output = StringIO()

    assert deploy(target, output) == 1

    assert 'invalid GUI document' in output.getvalue()
    assert not any('stop' in command for command in target.commands)


@pytest.mark.parametrize('service', ['lyte', 'streamo'])
def test_updated_enabled_service_is_checked_and_failure_rolls_back(
    target: Target, service: str
) -> None:
    target.failure = 'is-active' if service == 'lyte' else 'manual-check'
    output = StringIO()

    assert (
        target_update.update_target(
            [service], root=Path('/code'), run_command=target.run, output=output
        )
        == 1
    )

    assert target.revisions[service] == f'old-{service}'
    assert target.environments[service] == f'old-{service}'
    step = 'service health' if service == 'lyte' else 'verify manual service'
    assert f'{step}: failed' in output.getvalue()


@pytest.mark.parametrize('failure', ['reset', 'sync', 'start', 'health'])
def test_failed_deployment_restores_all_versions_and_environments(
    target: Target, failure: str
) -> None:
    target.failure = failure
    output = StringIO()
    assert deploy(target, output) == 1
    assert target.revisions == {n: f'old-{n}' for n in update.REPOSITORY_NAMES}
    assert target.environments == target.revisions
    assert target.running == {'recs', 'showco', 'streamo', 'lyte'}
    assert 'Previous versions restored and services restarted.' in output.getvalue()


def test_failed_deployment_rolls_back_unloaded_services(target: Target) -> None:
    target.failure = 'start'
    target.unloaded_stops = True
    output = StringIO()

    assert deploy(target, output) == 1

    assert target.revisions == {n: f'old-{n}' for n in update.REPOSITORY_NAMES}
    assert target.environments == target.revisions
    assert target.running == {'recs', 'showco', 'streamo', 'lyte'}
    assert 'Previous versions restored and services restarted.' in output.getvalue()


@pytest.mark.parametrize('failure', ['fetch', 'rev-parse', 'read-service-state'])
def test_preflight_failure_never_stops_services(target: Target, failure: str) -> None:
    target.failure = failure
    assert deploy(target) == 1
    assert not any('stop' in c or 'reset' in c for c in target.commands)


@pytest.mark.parametrize('dirty', [' M uv.lock', ' M module.py'])
def test_dirty_repository_does_not_interrupt_recording(
    target: Target, dirty: str
) -> None:
    target.dirty = dirty
    assert deploy(target) == 1
    assert not any(c[0] == 'systemctl' for c in target.commands)


def test_non_main_branch_does_not_interrupt_recording(target: Target) -> None:
    target.branch = 'work'
    assert deploy(target) == 1
    assert not any(c[0] == 'systemctl' for c in target.commands)


def test_untracked_files_are_preserved(target: Target) -> None:
    target.dirty = '?? recording.wav'
    assert deploy(target) == 0
    assert not any('clean' in c for c in target.commands)


def test_failed_stop_does_not_change_revisions(target: Target) -> None:
    target.failure = 'stop'
    assert deploy(target) == 1
    assert not any('reset' in c for c in target.commands)
    assert target.running == {'recs', 'showco', 'streamo', 'lyte'}


def test_update_reports_failed_recorder_without_starting_or_rolling_back(
    target: Target,
) -> None:
    target.running.remove('recs')
    target.failed_units.add('recs')
    output = StringIO()

    assert deploy(target, output) == 1

    assert target.revisions['recs'] == 'new-recs'
    assert target.environments['recs'] == 'new-recs'
    assert 'recs' not in target.running
    assert 'Recording is unavailable.' in output.getvalue()
    assert 'Update installed.' in output.getvalue()
    assert ['systemctl', '--user', 'start', 'recs.service'] not in target.commands


@pytest.mark.parametrize('failure', ['', 'sync', 'manual-install', 'manual-check'])
@pytest.mark.parametrize('running', [True, False])
def test_target_update_leaves_publisher_off_even_on_rollback(
    target: Target, failure: str, running: bool
) -> None:
    if not running:
        target.running.remove('streamo')
    target.failure = failure

    outcome = target_update.update_target(
        ['recs', 'streamo'],
        root=Path('/code'),
        run_command=target.run,
        output=StringIO(),
    )

    assert outcome == int(bool(failure))
    assert target.running == {'recs', 'showco', 'lyte'}
    assert target.enablement['streamo'] in {'disabled', 'static'}
    assert [
        'systemctl',
        '--user',
        'disable',
        'streamo.service',
        '--now',
    ] in target.commands
    assert not any(
        c[:2] == ['systemctl', '--user']
        and c[2] in {'enable', 'start', 'restart'}
        and 'streamo.service' in c
        for c in target.commands
    )


def test_streamo_only_update_stops_showco_before_disabling_publisher(
    target: Target,
) -> None:
    assert (
        target_update.update_target(
            ['streamo'], root=Path('/code'), run_command=target.run, output=StringIO()
        )
        == 0
    )
    assert target.revisions['showco'] == 'old-showco'
    assert target.running == {'recs', 'lyte', 'showco'}
    assert target.commands.index(
        ['systemctl', '--user', 'stop', 'showco.service']
    ) < target.commands.index(
        ['systemctl', '--user', 'disable', 'streamo.service', '--now']
    )


def test_interrupted_service_stop_restarts_every_selected_service(
    target: Target,
) -> None:
    output = StringIO()

    def interrupted(command: Sequence[str]) -> CompletedProcess[str]:
        if list(command)[-2:] == ['stop', 'recs.service']:
            raise KeyboardInterrupt
        return target.run(command)

    result = target_update.update_target(
        ['recs'], root=Path('/code'), run_command=interrupted, output=output
    )

    assert result == 1
    assert target.running == {'recs', 'showco', 'streamo', 'lyte'}
    assert not any('reset' in c for c in target.commands)
    assert 'Service shutdown interrupted' in output.getvalue()


def test_failed_recovery_is_reported_and_does_not_start_broken_environments(
    target: Target,
) -> None:
    target.failure = 'sync'
    target.rollback_failure = True
    output = StringIO()
    assert deploy(target, output) == 1
    assert 'Rollback incomplete' in output.getvalue()
    assert target.running == {'lyte', 'streamo'}


def test_remote_command_does_not_mutate_checkouts_before_transaction() -> None:
    command = update.remote_update_command(
        ['recs'], Path('/srv/show projects'), clear_settings=False
    )
    assert command == (
        'export SHOWCO_DIAGNOSTICS_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ); '
        "cd '/srv/show projects/showco' && "
        'PATH="$HOME/.local/bin:$PATH" uv run --no-sync python - '
        "'/srv/show projects' recs"
    )


def test_unrelated_update_failure_does_not_dump_recs_logs(tmp_path: Path) -> None:
    checkout = tmp_path / 'showco'
    checkout.mkdir()
    commands = tmp_path / 'bin'
    commands.mkdir()
    for name, script in {
        'uv': 'echo "updater failed: configuration error" >&2; exit 7',
        'journalctl': 'echo "unrelated recs history"',
        'systemctl': 'echo "unrelated recs status"',
    }.items():
        path = commands / name
        path.write_text('#!/bin/sh\n' + script + '\n')
        path.chmod(0o700)
    result = subprocess.run(
        ['sh', '-c', update.remote_update_command(['showco'], tmp_path)],
        env={
            **os.environ,
            'HOME': str(tmp_path),
            'PATH': str(commands) + os.pathsep + os.environ['PATH'],
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 7
    assert result.stderr == 'updater failed: configuration error\n'
    assert result.stdout == ''


def test_explicit_settings_clear_is_restored_after_failed_update(
    target: Target, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configuration = update.provisioning_config()
    configuration.network.user = str(tmp_path)
    path = tmp_path / '.config/recs/settings.json'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"tracks": "operator settings"}\n')
    original = b'{"tracks":"final settings on stop"}'
    run = target.run

    def save_on_stop(command: Sequence[str]) -> CompletedProcess[str]:
        if list(command)[-2:] == ['stop', 'recs.service'] and 'recs' in target.running:
            path.write_bytes(original)
        return run(command)

    monkeypatch.setattr(target, 'run', save_on_stop)
    target.failure = 'sync'

    def clear(user: str, runner: update.RunCommand) -> update.StepResult:
        assert not {'recs', 'showco'} & target.running
        path.unlink()
        return update.StepResult(
            program='recs', step='clear', command=[], returncode=0, output=''
        )

    monkeypatch.setattr(update, 'clear_recs_settings_step', clear)
    assert (
        target_update.update_target(
            ['recs'],
            root=Path('/code'),
            run_command=target.run,
            output=StringIO(),
            clear_settings=True,
        )
        == 1
    )
    assert path.read_bytes() == original
    assert {'recs', 'showco'} <= target.running


def test_failed_settings_restore_never_leaves_partial_final_file(
    target: Target, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    update.provisioning_config().network.user = str(tmp_path)
    path = tmp_path / '.config/recs/settings.json'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"tracks": "operator settings"}\n')
    target.failure = 'sync'

    def clear(user: str, runner: update.RunCommand) -> update.StepResult:
        path.unlink()
        return update.StepResult(
            program='recs', step='clear', command=[], returncode=0, output=''
        )

    monkeypatch.setattr(update, 'clear_recs_settings_step', clear)
    output = StringIO()
    with mock.patch.object(Path, 'replace', side_effect=OSError('disk full')):
        result = target_update.update_target(
            ['recs'],
            root=Path('/code'),
            run_command=target.run,
            output=output,
            clear_settings=True,
        )

    assert result == 1
    assert not path.exists()
    assert list(path.parent.glob('.settings-*')) == []
    assert 'Rollback incomplete: cannot restore recs settings: disk full' in (
        output.getvalue()
    )


def test_unrelated_update_does_not_clear_recs_settings(target: Target) -> None:
    with mock.patch.object(update, 'clear_recs_settings_step') as clear:
        assert (
            target_update.update_target(
                ['lyte'],
                root=Path('/code'),
                run_command=target.run,
                output=StringIO(),
                clear_settings=True,
            )
            == 0
        )
    clear.assert_not_called()
    assert all('/code/recs' not in c for c in target.commands)


def test_reccy_update_refreshes_enabled_services_after_sync(target: Target) -> None:
    with mock.patch.object(
        update,
        'start_or_refresh_service_step',
        side_effect=lambda name, refresh, root, configuration, runner: (
            update.run_service_step(name, 'start', runner)
        ),
    ) as restart:
        assert (
            target_update.update_target(
                ['reccy'], root=Path('/code'), run_command=target.run, output=StringIO()
            )
            == 0
        )
    assert {c.args[0] for c in restart.call_args_list} == {
        'recs',
        'lyte',
        'showco',
    }
    assert all(c.args[1] for c in restart.call_args_list)
    assert target.environments == {n: f'new-{n}' for n in update.REPOSITORY_NAMES}


@pytest.mark.parametrize('enablement', ['disabled', 'enabled-runtime'])
def test_target_refresh_keeps_active_service_enablement(
    target: Target, enablement: str
) -> None:
    target.enablement['recs'] = enablement

    def install(
        name: str,
        refresh: bool,
        root: Path,
        configuration: object,
        runner: update.RunCommand,
    ) -> update.StepResult:
        if refresh:
            target.enablement[name] = 'enabled'
        return update.run_service_step(name, 'start', runner)

    with mock.patch.object(
        update, 'start_or_refresh_service_step', side_effect=install
    ):
        outcome = target_update.update_target(
            ['reccy'], root=Path('/code'), run_command=target.run, output=StringIO()
        )

    assert outcome == 0
    assert target.enablement['recs'] == enablement
    assert 'recs' in target.running


@pytest.mark.parametrize('case', ['ahead', 'diverged', 'collision', 'unrelated'])
def test_target_preflight_protects_local_commits_and_files(
    target: Target, tmp_path: Path, case: str
) -> None:
    directory = tmp_path / 'recs'
    directory.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            [
                'git',
                '-C',
                str(directory),
                '-c',
                'user.name=Test',
                '-c',
                'user.email=test@example.org',
                *args,
            ],
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()

    git('init', '-b', 'main')
    git('commit', '--allow-empty', '-m', 'base')
    base = git('rev-parse', 'HEAD')
    if case in {'diverged', 'ahead'}:
        git('commit', '--allow-empty', '-m', 'target work')
    old = git('rev-parse', 'HEAD')
    incoming = directory / 'incoming'
    incoming.write_text('new content')
    git('add', 'incoming')
    tree = git('write-tree')
    new = (
        base
        if case == 'ahead'
        else git('commit-tree', tree, '-p', base, '-m', 'published')
    )
    git('restore', '--staged', 'incoming')
    if case != 'collision':
        incoming.rename(directory / 'unrelated')
    else:
        incoming.write_text('operator data')
    target.revisions['recs'] = old

    def run(command: Sequence[str]) -> CompletedProcess[str]:
        if command[0] == 'git' and command[2] == str(directory):
            if command[-1] == '@{upstream}':
                return CompletedProcess(command, 0, new, '')
            if command[3] in {'read-tree', 'merge-base', 'reset', 'status'}:
                return subprocess.run(command, text=True, capture_output=True)
        return target.run(command)

    result = target_update.update_target(
        ['recs'], root=tmp_path, run_command=run, output=StringIO()
    )
    if case == 'unrelated':
        assert result == 0
        assert git('rev-parse', 'HEAD') == new
        assert (directory / 'unrelated').read_text() == 'new content'
    else:
        assert result == 1
        assert not any('stop' in c for c in target.commands)
        assert git('rev-parse', 'HEAD') == old
        if case == 'collision':
            assert incoming.read_text() == 'operator data'


def test_concurrent_update_cannot_enter_while_services_are_down(target: Target) -> None:
    competing = Target()

    def run(command: Sequence[str]) -> CompletedProcess[str]:
        if command[0] == 'git' and command[3] == 'reset':
            assert 'recs' not in target.running
            assert deploy(competing) == 1
            assert competing.commands == []
        return target.run(command)

    assert (
        target_update.update_target(['recs'], root=Path('/code'), run_command=run) == 0
    )


def test_publisher_unit_is_reinstalled_from_previous_revision_on_rollback(
    target: Target,
) -> None:
    installs = []
    target.failure = 'manual-check'

    def run(command: Sequence[str]) -> CompletedProcess[str]:
        if 'daemon install --manual' in command[-1]:
            installs.append(target.revisions['streamo'])
        return target.run(command)

    assert (
        target_update.update_target(['streamo'], root=Path('/code'), run_command=run)
        == 1
    )
    assert installs == ['new-streamo', 'old-streamo']
    assert 'streamo' not in target.running
