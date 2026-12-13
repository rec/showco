from pathlib import Path
from unittest import mock

import pytest

from showco.deployment import deploy, local_update, releases


@pytest.mark.parametrize('include_optional', [False, True])
def test_update_only_uses_selected_suspects_without_provisioning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], include_optional: bool
) -> None:
    with (
        mock.patch.object(Path, 'home', return_value=tmp_path),
        mock.patch.object(deploy.machine_role, 'machine_role', return_value=''),
        mock.patch.object(
            deploy.provision, 'local_checkout_directory', return_value=tmp_path
        ),
        mock.patch.object(releases, 'plan_releases', return_value=[]) as refresh,
        mock.patch.object(local_update, 'prepare_local_repositories') as prepare,
        mock.patch.object(deploy.provision, 'resolved_config') as config,
        mock.patch.object(releases, 'execute', return_value=False) as publish,
    ):
        args = ['--update-only', '--suspects']
        expected = releases.SUSPECTS
        if include_optional:
            args.append('--include-optional')
            expected = [*expected, 'cntrl', 'tuney']
        assert deploy.main(args) == 1
        assert refresh.call_args.args[:2] == (expected, tmp_path)
        prepare.assert_not_called()
        config.assert_not_called()
        assert refresh.call_args.kwargs['update_only']
        assert publish.call_args.kwargs['update_only']
    log = tmp_path / '.local/state/showco/releases/release.log'
    assert str(log) in capsys.readouterr().out
    assert log.read_text().startswith('Dependency update for ')


@pytest.mark.parametrize(
    'flag',
    [
        '--release',
        '--release-only',
        '--release-dry',
        '--sync',
        '--push',
        '--target-machine',
        '--remote',
        '--upgrade',
        '--media-only',
        'recs',
    ],
)
def test_update_only_rejects_mixed_modes(flag: str) -> None:
    with pytest.raises(SystemExit, match='use --update-only'):
        deploy.main(['--suspects', '--update-only', flag])


def test_update_only_never_runs_on_the_target() -> None:
    with (
        mock.patch.object(deploy.machine_role, 'machine_role', return_value='target'),
        pytest.raises(SystemExit, match='provisioning machine'),
    ):
        deploy.main(['--update-only'])


def test_installed_command_finds_siblings_from_development_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = tmp_path / 'showco'
    source = checkout / 'showco' / 'provision'
    source.mkdir(parents=True)
    (source / 'provision.py').touch()
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(
        deploy.provision, 'PROVISION_DIR', tmp_path / 'site-packages/showco/provision'
    )
    assert deploy.provision.local_checkout_directory() == tmp_path
