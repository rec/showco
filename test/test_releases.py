from collections.abc import Sequence
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

import pytest
from pydantic import RootModel
from reccy.configuration.settings import save, write_text_atomically

from showco.deployment import deploy, local_update, releases, update


def project(root: Path, name: str, pins: dict[str, str]) -> None:
    directory = root / name
    directory.mkdir()
    origins = {
        n: {'git': f'https://github.com/rec/{n}.git', 'branch': 'main'} for n in pins
    }
    save(
        directory / 'pyproject.toml',
        RootModel(
            {
                'project': {'name': name, 'version': '1.2.3'},
                'tool': {'uv': {'sources': origins}},
            }
        ),
    )
    write_text_atomically(
        directory / 'uv.lock',
        ''.join(
            f'[[package]]\nname = "{n}"\n'
            f'source = {{ git = "https://github.com/rec/{n}.git?branch=main#{r}" }}\n'
            for n, r in pins.items()
        ),
    )


def test_release_plan_propagates_new_and_pending_releases_in_dependency_order(
    tmp_path: Path,
) -> None:
    project(tmp_path, 'reccy', {})
    project(tmp_path, 'dvice', {'reccy': 'new-reccy-release'})
    project(
        tmp_path, 'recs', {'reccy': 'old-reccy-release', 'dvice': 'new-dvice-release'}
    )
    project(tmp_path, 'streamo', {'recs': 'old-recs-release'})
    project(tmp_path, 'showco', {'streamo': 'old-streamo-release'})

    def git(command: Sequence[str]) -> CompletedProcess[str]:
        name = Path(command[2]).name
        subject = 'Fix recent recording bug' if name == 'streamo' else 'Release v1.2.3'
        return CompletedProcess(command, 0, f'new-{name}-release\0{subject}\n', '')

    plans = releases.plan_releases(['showco'], tmp_path, git)
    assert [(p.program.name, p.next_version) for p in plans] == [
        ('reccy', None),
        ('dvice', '1.2.4'),
        ('recs', '1.2.4'),
        ('streamo', '1.3.0'),
        ('showco', '1.2.4'),
    ]


@pytest.mark.parametrize('include_optional', [False, True])
def test_suspects_preview_orders_selected_projects_and_explains_blockers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], include_optional: bool
) -> None:
    for name in [*releases.SUSPECTS, 'cntrl', 'tuney']:
        project(tmp_path, name, {})
    (tmp_path / 'safaz' / 'pyproject.toml').write_text(
        '[project]\nname = "safaz"\nversion = "0.3.0rc1"\n'
    )
    (tmp_path / 'baccy' / 'pyproject.toml').write_text(
        '[project]\nname = "baccy"\nversion = "1.2.3"\n'
        '[tool.uv.sources]\nreccy = { path = "../reccy" }\n'
        'ufor = { git = "https://github.com/rec/ufor", rev = "abc" }\n'
    )
    with (
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(
            deploy.provision, 'local_checkout_directory', return_value=tmp_path
        ),
        mock.patch.object(releases, 'git', return_value='head\0Release v1.2.3'),
        mock.patch.object(releases.dependency_update, 'require_clean_main'),
        mock.patch.object(local_update, 'prepare_local_repositories') as prepare,
        mock.patch.object(releases, 'run') as publisher,
    ):
        args = ['--suspects', '--release-dry']
        if include_optional:
            args.append('--include-optional')
        assert deploy.main(args) == 0
        output = capsys.readouterr().out
        names = [s.split(':')[0] for s in output.splitlines() if not s.startswith(' ')]
        assert len(set(names)) == len(names) == (17 if include_optional else 15)
        assert ('cntrl' in names) == include_optional
        assert ('tuney' in names) == include_optional
        assert 'slyde' not in names
        assert names.index('reccy') < names.index('baccy')
        assert names.index('ufor') < names.index('baccy')
        assert 'Dependencies: reccy v1.2.3, ufor v1.2.3' in output
        assert 'reccy uses local path ../reccy' in output
        assert 'ufor does not follow main (abc)' in output
        assert 'safaz: 0.3.0rc1 -> review required' in output
        prepare.assert_not_called()
        publisher.assert_not_called()


@pytest.mark.parametrize('args', [['--release'], [], ['--release-only', 'recs']])
def test_suspects_never_selects_a_deployment(args: list[str]) -> None:
    with pytest.raises(SystemExit, match='use --suspects'):
        deploy.main(['--suspects', *args])


@pytest.mark.parametrize('flag', ['--release-only', '--release-dry', '--update-only'])
@pytest.mark.parametrize('name', ['cntrl', 'tuney'])
def test_optional_projects_can_be_selected_by_name(flag: str, name: str) -> None:
    with (
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(deploy, 'prepare_releases', return_value=0) as prepare,
    ):
        assert deploy.main([flag, name]) == 0
    assert prepare.call_args.args[1] == [name]


def test_include_optional_requires_suspects() -> None:
    with pytest.raises(SystemExit, match='--include-optional requires --suspects'):
        deploy.main(['--release-only', '--include-optional'])


def test_release_only_with_optional_projects_selects_the_full_set() -> None:
    with (
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(deploy, 'prepare_releases', return_value=0) as prepare,
    ):
        assert deploy.main(['--release-only', '--suspects', '--include-optional']) == 0
    assert prepare.call_args.args[1] == [*releases.SUSPECTS, 'cntrl', 'tuney']


def test_explicit_cntrl_release_resolves_its_dependencies(tmp_path: Path) -> None:
    project(tmp_path, 'reccy', {})
    project(tmp_path, 'middy', {'reccy': 'release'})
    project(tmp_path, 'cntrl', {'reccy': 'release', 'middy': 'release'})
    with mock.patch.object(releases, 'git', return_value='head\0Release v1.2.3'):
        plans = releases.plan_releases(['cntrl'], tmp_path, mock.Mock())
    assert [p.program.name for p in plans] == ['reccy', 'middy', 'cntrl']


@pytest.mark.parametrize('revision', ['main', '1234567'])
def test_release_orders_git_overrides_without_changing_pins(
    tmp_path: Path, revision: str
) -> None:
    project(tmp_path, 'ufor', {})
    project(tmp_path, 'enge', {})
    manifest = tmp_path / 'enge' / 'pyproject.toml'
    original = (
        '[project]\nname = "enge"\nversion = "1.2.3"\n'
        '[tool.uv]\noverride-dependencies = ['
        f'"ufor @ git+ssh://git@github.com/rec/ufor.git@{revision}"]\n'
    )
    manifest.write_text(original)
    with mock.patch.object(releases, 'git', return_value='head\0New code'):
        plans = releases.plan_releases(['enge'], tmp_path, mock.Mock())
    assert [p.program.name for p in plans] == ['ufor', 'enge']
    assert 'pyproject.toml' in plans[1].changes
    assert manifest.read_text() == original


def test_release_only_publishes_and_stops_before_deployment(tmp_path: Path) -> None:
    operations = mock.Mock()
    with (
        mock.patch.object(Path, 'home', return_value=tmp_path),
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(deploy.provision, 'resolved_config') as resolve,
        mock.patch.object(
            local_update, 'prepare_local_repositories', return_value=True
        ) as prepare,
        mock.patch.object(releases, 'plan_releases', return_value=[]) as plan,
        mock.patch.object(releases, 'execute', return_value=True) as publish,
    ):
        operations.attach_mock(plan, 'plan')
        operations.attach_mock(publish, 'publish')
        assert deploy.main(['--release-only']) == 0
    assert [c[0] for c in operations.mock_calls] == ['plan', 'publish']
    prepare.assert_not_called()
    resolve.assert_not_called()


def test_release_dry_prints_versions_without_preparing_repos_or_pi(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log = tmp_path / '.local/state/showco/releases/release.log'
    log.parent.mkdir(parents=True)
    log.write_text('previous run')
    planned = releases.ReleasePlan(
        program=update.Program(name='reccy', directory=Path('reccy'), service_names=[]),
        head='version',
        version='1.2.3',
        next_version='1.3.0',
    )
    with (
        mock.patch.object(Path, 'home', return_value=tmp_path),
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(deploy.provision, 'resolved_config') as resolve,
        mock.patch.object(releases.dependency_update, 'require_clean_main'),
        mock.patch.object(local_update, 'prepare_local_repositories') as prepare,
        mock.patch.object(releases, 'plan_releases', return_value=[planned]),
        mock.patch.object(releases, 'execute') as publish,
    ):
        assert deploy.main(['--release-dry']) == 0
    assert 'reccy: 1.2.3 -> 1.3.0' in capsys.readouterr().out
    prepare.assert_not_called()
    publish.assert_not_called()
    resolve.assert_not_called()
    assert log.read_text() == 'previous run'


def test_release_planning_failure_overwrites_previous_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    details = 'git fetch failed\nCounting objects: 15\nfatal: remote connection refused'
    log = tmp_path / '.local/state/showco/releases/release.log'
    log.parent.mkdir(parents=True)
    log.write_text('previous run')
    with (
        mock.patch.object(Path, 'home', return_value=tmp_path),
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(releases, 'plan_releases', side_effect=ValueError(details)),
        pytest.raises(SystemExit, match='Release run failed. See') as error,
    ):
        deploy.main(['--release-only'])
    output = capsys.readouterr().out
    assert list(log.parent.iterdir()) == [log]
    assert str(log) in output
    assert str(log) in str(error.value)
    assert details in log.read_text()
    assert 'previous run' not in log.read_text()
    assert 'fatal: remote connection refused' in output
    assert 'Counting objects' not in output


def test_release_continues_to_deployment_after_publishing() -> None:
    options = deploy.provision.DeployOptions(repositories=['showco'], release=True)
    with (
        mock.patch.object(deploy.machine_role, 'require_provisioning_machine'),
        mock.patch.object(deploy, 'prepare_releases', return_value=0) as prepare,
        mock.patch.object(deploy.provision, 'resolved_config') as resolve,
        mock.patch.object(
            local_update, 'update_from_provisioning_machine', return_value=0
        ) as install,
    ):
        assert deploy.run(options) == 0
    prepare.assert_called_once_with(options, ['showco'])
    assert install.call_args.kwargs['target_config'] is resolve.return_value
    assert install.call_args.kwargs['repositories_prepared'] is True


def test_release_options_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit, match='choose one of --release'):
        deploy.main(['--release-only', '--release-dry'])
