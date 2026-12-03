from __future__ import annotations

import os
import shlex
import subprocess
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import pytest
from provision_helpers import make_config, networks, values

from showco.provision import config, remote, script, state
from showco.provision import network as network_config


def test_split_prepare_stops_before_touching_live_services() -> None:
    source = script.REMOTE_SCRIPT.removesuffix('main "$@"\n')
    result = subprocess.run(
        [
            'bash',
            '-c',
            source
            + """
id() { return 0; }
configure_locale() { printf 'locale\\n'; }
prepare_system() { printf 'prepare\\n'; }
sudo() { printf 'Unexpected sudo: %s\\n' "$*"; return 1; }
disarm_twitch() { printf 'Unexpected disarm\\n'; return 1; }
journal_setup() { printf 'Unexpected journal setup\\n'; return 1; }
main
""",
        ],
        env={**os.environ, 'PROVISION_PHASE': 'prepare', 'SHOW_USER': 'test'},
        capture_output=True,
        text=True,
        check=True,
    )
    assert 'locale\nprepare\nPreparation completed.' in result.stdout


def test_provisioning_passes_the_requested_recs_capture_latency() -> None:
    configured = make_config(values(recs_capture_latency='100ms'))
    command = shlex.split(script.remote_command(configured, '/tmp/provision.sh'))

    assert 'RECS_CAPTURE_LATENCY=0.1s' in command
    assert 'args+=(--capture-latency "$RECS_CAPTURE_LATENCY")' in script.REMOTE_SCRIPT


def test_finishing_a_split_uses_ordinary_service_arguments(tmp_path: Path) -> None:
    movie = tmp_path / 'movie.mp4'
    movie.touch()
    before = make_config(values())
    after = before.model_copy(
        update={
            'media': config.Media(movie=movie),
            'setup': [Path("/srv/set up/performer's copy.flac")],
        }
    )
    full = shlex.split(script.remote_command(after, '/tmp/provision.sh'))
    finish = shlex.split(
        script.remote_command(after, '/tmp/provision.sh', phase='finish')
    )
    assert [a for a in full if a != 'PROVISION_PHASE=full'] == [
        a for a in finish if a != 'PROVISION_PHASE=finish'
    ]
    assert state.provisioning_fingerprint(
        before, script.REMOTE_SCRIPT, prepared=True
    ) == state.provisioning_fingerprint(after, script.REMOTE_SCRIPT, prepared=True)


@pytest.mark.parametrize('phase', ['prepare', 'finish'])
def test_split_provisioning_only_uploads_and_verifies_in_second_pass(
    phase: str,
) -> None:
    configuration = make_config(values())
    with (
        mock.patch.object(remote.ssh, 'wait_for_ssh'),
        mock.patch.object(remote.ssh, 'run_ssh') as commands,
        mock.patch.object(remote.ssh, 'run_scp'),
        mock.patch.object(remote, 'validate_remote_worktrees') as validate_worktrees,
        mock.patch.object(remote, 'preflight_network'),
        mock.patch.object(remote.media, 'synchronize') as synchronize,
        mock.patch.object(remote, 'complete_pending_reboot') as reboot,
        mock.patch.object(remote.verify, 'wait_for_provisioning_ready') as verify,
        mock.patch.object(remote.verify, 'report_verification_results'),
    ):
        remote.provision_remote(
            configuration, Path('/tmp/local.sh'), '/tmp/remote.sh', phase=phase
        )
    command = next(
        c.args[1] for c in commands.call_args_list if 'bash /tmp/remote.sh' in c.args[1]
    )
    assert f'PROVISION_PHASE={phase}' in command
    if phase == 'prepare':
        synchronize.assert_not_called()
        reboot.assert_not_called()
        verify.assert_not_called()
        validate_worktrees.assert_called_once_with(configuration)
    else:
        synchronize.assert_called_once_with(configuration, offline=True)
        reboot.assert_called_once_with(configuration)
        verify.assert_called_once()
        validate_worktrees.assert_not_called()
        assert command.index('flock -n 9') < command.index('run showco --no-media')


class ProvisionScriptTests(unittest.TestCase):
    def test_remote_command_quotes_repeated_target_audio_paths(self) -> None:
        source = Path("/mnt/audio/performer's tracks/$intro.flac")
        parsed = make_config(values()).model_copy(
            update={
                'audio': [Path('/mnt/audio/common'), source],
                'setup': [Path('/mnt/audio/open')],
            }
        )
        command = script.remote_command(parsed, '/tmp/provision.sh')
        assignment = next(
            a for a in shlex.split(command) if a.startswith('SHOWCO_AUDIO_ARGS=')
        )
        self.assertEqual(
            shlex.split(assignment.partition('=')[2]),
            [
                '--audio',
                '/mnt/audio/common',
                '--audio',
                str(source),
                '--setup',
                '/mnt/audio/open',
            ],
        )

    def test_remote_script_is_removed_after_remote_failure(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        original_error = subprocess.CalledProcessError(1, ['ssh', 'provision'])
        cleanup_error = subprocess.CalledProcessError(1, ['ssh', 'cleanup'])
        with (
            mock.patch(
                'showco.provision.ssh.run_ssh',
                side_effect=[None, None, original_error, cleanup_error],
            ) as run_ssh,
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch(
                'showco.provision.remote.preflight_network',
                return_value=network_config.NetworkTopology.PRIVATE,
            ),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch('showco.provision.ssh.run_scp'),
            self.assertRaises(subprocess.CalledProcessError) as error,
        ):
            remote.provision_remote(
                config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
            )

        self.assertIs(error.exception, original_error)
        self.assertEqual(run_ssh.call_args_list[-1].args[1], 'rm -f /tmp/remote.sh')

    def test_generated_remote_script_has_valid_shell_syntax(self) -> None:
        subprocess.run(
            ['bash', '-n'], input=script.REMOTE_SCRIPT, text=True, check=True
        )

    def test_remote_script_installs_shared_python(self) -> None:
        self.assertIn('phase "installing Python 3.13"', script.REMOTE_SCRIPT)
        self.assertIn('bash -lc "uv python install 3.13"', script.REMOTE_SCRIPT)
        self.assertIn('\n    python3-dev\n', script.REMOTE_SCRIPT)
        main = script.REMOTE_SCRIPT.index('prepare_system() {')
        self.assertLess(
            script.REMOTE_SCRIPT.index('install_base_packages "${packages[@]}"', main),
            script.REMOTE_SCRIPT.index('phase "syncing repositories"', main),
        )
        self.assertNotIn('\n    python3\n', script.REMOTE_SCRIPT)
        self.assertNotIn('\n    python3-venv\n', script.REMOTE_SCRIPT)

    def test_remote_script_installs_argon_one_software(self) -> None:
        self.assertIn('install_argon_one()', script.REMOTE_SCRIPT)
        self.assertIn('if [[ "$ARGON_ONE" == true ]]; then', script.REMOTE_SCRIPT)
        self.assertIn('phase "installing Argon ONE software"', script.REMOTE_SCRIPT)
        self.assertIn('https://download.argon40.com/argon1.sh', script.REMOTE_SCRIPT)
        self.assertIn('Argon ONE software is already installed.', script.REMOTE_SCRIPT)

    def test_remote_script_configures_external_storage_mounts(self) -> None:
        self.assertIn('exfatprogs', script.REMOTE_SCRIPT)
        self.assertIn('phase "configuring storage mounts"', script.REMOTE_SCRIPT)
        self.assertIn('lsblk -f', script.REMOTE_SCRIPT)
        self.assertIn('UUID=%s %s %s %s 0 2', script.REMOTE_SCRIPT)
        self.assertIn('fstab_mountpoint_for_uuid()', script.REMOTE_SCRIPT)
        self.assertIn('mount_target_for_disk()', script.REMOTE_SCRIPT)
        self.assertIn('target="/mnt/$name-$suffix"', script.REMOTE_SCRIPT)
        self.assertIn(
            '\n  configure_storage_mounts\n  configure_storage_hotplug\n',
            script.REMOTE_SCRIPT,
        )

    def test_storage_hotplug_only_targets_provisioned_mounts(self) -> None:
        template = (script.SCRIPT_DIR / 'templates/system.sh').read_text()
        fstab = (
            'UUID=1111-2222 /mnt/recordings-2 ext4 '
            'defaults,nofail,x-systemd.device-timeout=10 0 2\n'
            'UUID=3333-4444 / ext4 defaults 0 1\n'
            'UUID=5555-6666 /mnt/manual ext4 defaults 0 2\n'
            'UUID=7777-8888 /mnt/offline ext4 '
            'defaults,nofail,x-systemd.device-timeout=10,noauto 0 2\n'
        )
        result = subprocess.run(
            [
                'bash',
                '-c',
                template
                + r"""
systemd-escape() {
  [[ "$*" == '--path --suffix=mount /mnt/recordings-2' ]] || return 1
  printf '%s\n' 'mnt-recordings\x2d2.mount'
}
storage_hotplug_rules /dev/stdin
""",
            ],
            input=fstab,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            result.stdout.strip(),
            'SUBSYSTEM=="block", ENV{ID_FS_UUID}=="1111-2222", TAG+="systemd", '
            r'ENV{SYSTEMD_WANTS}+=e"mnt-recordings\\x2d2.mount"',
        )

    def test_remote_script_preserves_broken_checkouts_for_reruns(self) -> None:
        self.assertIn('prepare_checkout_path()', script.REMOTE_SCRIPT)
        self.assertIn('Moving non-git checkout aside', script.REMOTE_SCRIPT)
        self.assertIn('sudo mv "$path" "$backup"', script.REMOTE_SCRIPT)

    def test_remote_script_resets_target_checkout_to_main(self) -> None:
        fetch = script.REMOTE_SCRIPT.index('git -C "$path" fetch origin')
        checkout = script.REMOTE_SCRIPT.index('git -C "$path" checkout --force main')
        reset = script.REMOTE_SCRIPT.index('git -C "$path" reset --hard origin/main')

        self.assertLess(fetch, checkout)
        self.assertLess(checkout, reset)
        self.assertIn(
            '"+refs/heads/main:refs/remotes/origin/main"',
            script.REMOTE_SCRIPT,
        )
        self.assertIn(
            'git -C "$path" remote set-url origin "$url"', script.REMOTE_SCRIPT
        )
        self.assertNotIn('git -C "$path" pull --ff-only', script.REMOTE_SCRIPT)

    def test_remote_script_checks_out_configured_refname(self) -> None:
        self.assertIn('git -C "$path" fetch origin "$refname"', script.REMOTE_SCRIPT)
        self.assertIn(
            'git -C "$path" checkout --detach FETCH_HEAD', script.REMOTE_SCRIPT
        )
        self.assertIn(
            'sync_repo reccy "$RECCY_REPO" "$RECCY_REFNAME"', script.REMOTE_SCRIPT
        )
        self.assertIn(
            'sync_repo recs "$RECS_REPO" "$RECS_REFNAME"', script.REMOTE_SCRIPT
        )
        self.assertIn(
            'sync_repo lyte "$LYTE_REPO" "$LYTE_REFNAME"', script.REMOTE_SCRIPT
        )

    def test_remote_script_reinstalls_broken_uv(self) -> None:
        self.assertIn('uv --version', script.REMOTE_SCRIPT)

    def test_remote_script_checks_before_syncing_unchanged_environments(self) -> None:
        self.assertIn('uv sync --locked', script.REMOTE_SCRIPT)
        self.assertIn('uv sync --locked --check', script.REMOTE_SCRIPT)

    def test_remote_script_configures_github_urls_before_syncing(self) -> None:
        github_urls = script.REMOTE_SCRIPT.index(
            'git config --global url."https://github.com/".insteadOf'
        )
        syncing = script.REMOTE_SCRIPT.index('phase "syncing repositories"')

        self.assertLess(github_urls, syncing)

    def test_remote_script_skips_unchanged_system_and_services(self) -> None:
        self.assertIn('install_base_packages()', script.REMOTE_SCRIPT)
        self.assertIn('Base packages are already installed.', script.REMOTE_SCRIPT)
        self.assertIn('service_is_current()', script.REMOTE_SCRIPT)
        self.assertIn('record_service_state()', script.REMOTE_SCRIPT)
        self.assertIn('completed in %ss', script.REMOTE_SCRIPT)

    def test_remote_script_uses_locked_uv_run(self) -> None:
        self.assertIn("--ssh-peer '${SSH_CLIENT%% *}'", script.REMOTE_SCRIPT)
        for command in (
            'showco run network-config',
            'recs daemon install',
            'lyte installation install',
            'showco run install-service',
        ):
            self.assertIn(
                f'uv run --locked $PROVISION_UV_FLAGS {command}', script.REMOTE_SCRIPT
            )
        self.assertIn(
            'uv run --locked ${PROVISION_UV_FLAGS:-} streamo daemon install',
            script.REMOTE_SCRIPT,
        )

    def test_remote_script_writes_provisioning_report(self) -> None:
        self.assertIn('phase "writing provisioning report"', script.REMOTE_SCRIPT)
        self.assertIn('Disks discovered:', script.REMOTE_SCRIPT)
        self.assertIn('Wi-Fi interfaces discovered:', script.REMOTE_SCRIPT)
        self.assertIn('nmcli device status', script.REMOTE_SCRIPT)
        self.assertIn('iw dev', script.REMOTE_SCRIPT)
        self.assertIn('lyte:', script.REMOTE_SCRIPT)
        self.assertIn('lyte service:', script.REMOTE_SCRIPT)
        self.assertIn('streamO:', script.REMOTE_SCRIPT)
        self.assertIn('streamo service:', script.REMOTE_SCRIPT)
        self.assertIn('PROVISIONING-REPORT.txt', script.REMOTE_SCRIPT)

    def test_remote_script_marks_target_machine(self) -> None:
        self.assertIn(
            '"/home/$SHOW_USER/.config/showco/machine-role"',
            script.REMOTE_SCRIPT,
        )
        self.assertIn("printf 'target\\n'", script.REMOTE_SCRIPT)

    def test_remote_script_configures_network(self) -> None:
        self.assertIn('phase "configuring network"', script.REMOTE_SCRIPT)
        self.assertIn('configure_network()', script.REMOTE_SCRIPT)
        self.assertIn('write_toml_string host "$SHOWCO_HOST"', script.REMOTE_SCRIPT)
        self.assertIn("printf '\\n[git.reccy]\\n'", script.REMOTE_SCRIPT)
        self.assertIn("printf '\\n[git.lyte]\\n'", script.REMOTE_SCRIPT)
        self.assertIn('Skipping network configuration', script.REMOTE_SCRIPT)

    def test_remote_script_limits_external_ingress_to_ssh_and_mdns(self) -> None:
        self.assertIn('nftables', script.REMOTE_SCRIPT)
        self.assertIn('phase "restricting inbound connections"', script.REMOTE_SCRIPT)
        self.assertIn('iifname "$private_interface" accept', script.REMOTE_SCRIPT)
        self.assertIn('ct state established,related accept', script.REMOTE_SCRIPT)
        self.assertIn('tcp dport $SHOWCO_SSH_PORT accept', script.REMOTE_SCRIPT)
        self.assertIn('udp dport 5353 accept', script.REMOTE_SCRIPT)
        self.assertIn('policy drop;', script.REMOTE_SCRIPT)
        self.assertIn('WantedBy=multi-user.target', script.REMOTE_SCRIPT)

    def test_remote_script_installs_showco_service_through_showco(self) -> None:
        self.assertIn(
            'uv run --locked $PROVISION_UV_FLAGS showco run install-service',
            script.REMOTE_SCRIPT,
        )
        self.assertNotIn('tee "$service_file"', script.REMOTE_SCRIPT)
        self.assertNotIn('ExecStart=$command', script.REMOTE_SCRIPT)

    def test_remote_script_restarts_changed_services(self) -> None:
        self.assertIn('user_systemctl restart recs.service', script.REMOTE_SCRIPT)
        self.assertIn('user_systemctl restart showco.service', script.REMOTE_SCRIPT)
        self.assertIn('streamo daemon install --manual', script.REMOTE_SCRIPT)
        self.assertNotIn('user_systemctl restart streamo.service', script.REMOTE_SCRIPT)
        self.assertIn('user_systemctl restart lyte.service', script.REMOTE_SCRIPT)

    def test_remote_script_reboots_only_when_the_system_requires_it(self) -> None:
        network = script.REMOTE_SCRIPT.index('phase "configuring network"')
        reboot = script.REMOTE_SCRIPT.index('phase "rebooting"')

        self.assertIn(
            'sudo touch /run/showco-provision-reboot-required',
            script.REMOTE_SCRIPT,
        )
        self.assertNotIn(
            'sudo systemd-run --on-active=2s /usr/bin/systemctl reboot',
            script.REMOTE_SCRIPT,
        )
        self.assertNotIn('NETWORK_CHANGED', script.REMOTE_SCRIPT)
        self.assertIn(
            'if [[ -f /var/run/reboot-required ]]; then', script.REMOTE_SCRIPT
        )
        self.assertLess(
            script.REMOTE_SCRIPT.index(
                'sudo rm -f /run/showco-provision-reboot-required'
            ),
            network,
        )
        self.assertLess(network, reboot)

    def test_remote_script_configures_locale_before_package_updates(self) -> None:
        main = script.REMOTE_SCRIPT.rindex('main() {')
        locale = script.REMOTE_SCRIPT.index('phase "configuring locale"', main)
        prepare = script.REMOTE_SCRIPT.index('prepare_system\n', main)
        journal = script.REMOTE_SCRIPT.index(
            'journal_setup\n', script.REMOTE_SCRIPT.index('prepare_system() {')
        )
        install = script.REMOTE_SCRIPT.index('install_base_packages "${packages[@]}"')

        self.assertLess(locale, prepare)
        self.assertIn('sudo apt-get update', script.REMOTE_SCRIPT)
        self.assertIn('sudo apt-get upgrade -y', script.REMOTE_SCRIPT)
        self.assertIn(
            'if [[ "$UPGRADE_PACKAGES" == true ]]; then', script.REMOTE_SCRIPT
        )
        self.assertNotIn('|| -z "$installed_hash"', script.REMOTE_SCRIPT)
        self.assertLess(journal, install)

    def test_remote_script_configures_persistent_journal(self) -> None:
        self.assertIn('Storage=persistent', script.REMOTE_SCRIPT)
        self.assertIn('/var/log/journal', script.REMOTE_SCRIPT)
        self.assertIn('systemctl restart systemd-journald', script.REMOTE_SCRIPT)

    def test_provision_disarms_twitch_before_changing_live_services(self) -> None:
        main = script.REMOTE_SCRIPT.rindex('main() {')
        disarm = script.REMOTE_SCRIPT.index('disarm_twitch\n', main)

        for step in (
            'prepare_system\n',
            'install_recs_service',
            'configure_streamo_media',
        ):
            self.assertLess(disarm, script.REMOTE_SCRIPT.index(step, main))

    def test_remote_script_exports_locale_before_package_updates(self) -> None:
        main = script.REMOTE_SCRIPT.rindex('main() {')
        locale = script.REMOTE_SCRIPT.index('configure_locale', main)
        install = script.REMOTE_SCRIPT.index('prepare_system\n', main)
        self.assertIn('unset LC_ALL', script.REMOTE_SCRIPT)
        self.assertLess(locale, install)

    def test_remote_command_passes_network_config(self) -> None:
        config = make_config(
            values(
                networks=networks(
                    x18=False,
                    internal_wifi={'password': 'private password'},
                    external_wifi={
                        'name': 'Venue',
                        'password': 'venue password',
                    },
                ),
            ),
        )

        command = script.remote_command(config, '/tmp/provision.sh')

        self.assertIn('SHOWCO_HOST=recs-stage.local', command)
        self.assertIn('ROOT=/srv/show-projects', command)
        self.assertIn("RECCY_REFNAME=''", command)
        self.assertIn('name = "Venue"', command)
        self.assertIn('password = "venue password"', command)
        self.assertIn("PRIVATE_WIFI_PASSWORD='private password'", command)
        self.assertIn('X18=false', command)
        self.assertIn("RECS_REFNAME=''", command)
        self.assertIn('SHOWCO_SSH_PORT=22', command)
        self.assertIn('SHOWCO_GUI_PATH=showco/gui.toml', command)
        self.assertIn('RESTRICT_EXTERNAL_INGRESS=false', command)

    def test_remote_command_passes_package_upgrade_request(self) -> None:
        default = script.remote_command(
            make_config(values(networks=networks(x18=False))),
            '/tmp/provision.sh',
        )
        command = script.remote_command(
            make_config(values(networks=networks(x18=False))),
            '/tmp/provision.sh',
            upgrade=True,
        )

        self.assertIn('UPGRADE_PACKAGES=false', default)
        self.assertIn('UPGRADE_PACKAGES=true', command)

    def test_remote_command_passes_argon_one_configuration(self) -> None:
        enabled = script.remote_command(make_config(values()), '/tmp/provision.sh')
        disabled = script.remote_command(
            make_config(values(argon_one=False)), '/tmp/provision.sh'
        )

        self.assertIn('ARGON_ONE=true', enabled)
        self.assertIn('ARGON_ONE=false', disabled)

    def test_remote_command_quotes_root_with_spaces(self) -> None:
        parsed = make_config(values(paths={'root': '/srv/show projects'}))

        command = script.remote_command(parsed, '/tmp/provision.sh')

        self.assertIn("ROOT='/srv/show projects'", command)

    def test_remote_command_passes_git_refname(self) -> None:
        config = make_config(
            values(
                networks=networks(x18=False),
                git={'recs': {'refname': 'my-branch'}},
            ),
        )

        command = script.remote_command(config, '/tmp/provision.sh')

        self.assertIn('RECS_REFNAME=my-branch', command)

    def test_remote_command_passes_enabled_from_stream_table(self) -> None:
        config = make_config(
            values(
                networks=networks(x18=False),
                stream={'enabled': True},
            ),
        )

        command = script.remote_command(config, '/tmp/provision.sh')

        self.assertIn('STREAMO_ENABLED=true', command)

    def test_remote_script_includes_mixer_selectors(self) -> None:
        self.assertIn(
            'done <<<"$RECS_AUDIO_DEVICE_NAMES"',
            script.REMOTE_SCRIPT,
        )
        self.assertIn('args+=(--include "$device_name")', script.REMOTE_SCRIPT)

    def test_mixer_configuration_renders_osc_and_deduplicates_selectors(self) -> None:
        mixers = make_config(values()).mixers

        rendered = script.mixers_toml(mixers)
        osc = script.osc_nodes_toml(mixers)

        self.assertEqual(
            script.unique_selectors(['X18', 'FLOW 8', 'X18']), ['X18', 'FLOW 8']
        )
        self.assertEqual(len(tomllib.loads(rendered)['mixers']), 2)
        self.assertIn("subscription_path = '/xremote'", rendered)
        self.assertEqual(osc.count('[[nodes]]'), 1)


@pytest.mark.parametrize('x18', [True, False])
@pytest.mark.parametrize('hotspot_offset', [None, 7])
def test_generated_network_files_are_readable_and_preserve_addresses(
    tmp_path: Path, x18: bool, hotspot_offset: int | None
) -> None:
    network_values = networks(
        x18=x18,
        internal_wifi={
            'name': 'show "box"',
            'ip_address': hotspot_offset,
            'password': 'test-private-password',
        },
        external_wifi={'name': 'venue Wi-Fi', 'password': 'test-external-password'},
    )
    network_values['external']['wifi']['venue'] = {
        'name': 'Venue "guest" Wi-Fi',
        'password': "second ' password\\with slash",
    }
    network_values['external']['wifi']['guest'] = {'name': 'Guest', 'open': True}
    network_values['internal']['subnet'] = '192.168.70.0/24'
    original = make_config(
        values(
            networks=network_values,
            network={'topology': 'mixed', 'restrict_external_ingress': True},
        )
    )
    assignments = shlex.split(script.remote_command(original, '/tmp/provision.sh'))[:-2]
    environment = dict(os.environ)
    environment.update(a.split('=', 1) for a in assignments)
    public_file = tmp_path / 'network.toml'
    secrets_file = tmp_path / 'secrets.toml'
    (tmp_path / 'showco').mkdir()
    environment.update(
        ROOT=str(tmp_path),
        TMPDIR=str(tmp_path),
        TEST_NETWORK_CONFIG=str(public_file),
        TEST_NETWORK_SECRETS=str(secrets_file),
    )
    # Capture the actual CLI inputs without changing the host's network.
    writer = (script.SCRIPT_DIR / 'templates/network.sh').read_text()
    subprocess.run(
        [
            'bash',
            '-c',
            writer
            + """
sudo() {
  if [[ "$1" == -H && "$4" == env ]]; then
    bash -c "${!#}"
  fi
}
sha256sum() { cat >/dev/null; printf 'test-hash\n'; }
uv() {
  shift 5
  [[ "$1" == --config && "$2" == *.toml && "$3" == --secrets && "$4" == *.toml ]] ||
    return 1
  cp "$2" "$TEST_NETWORK_CONFIG" && cp "$4" "$TEST_NETWORK_SECRETS"
}
export -f uv
configure_network
""",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )

    restored = config.config_from_values(config.load_values(public_file, secrets_file))

    assert restored.network == original.network
    assert restored.networks == original.networks
    assert config.x18(restored) == config.x18(original)
    assert 'test-private-password' not in public_file.read_text()
    assert 'test-external-password' not in public_file.read_text()
    assert 'second' not in public_file.read_text()
    assert list(restored.networks['external']['wifi']) == ['home', 'venue', 'guest']


@pytest.mark.parametrize('previous', ['missing', 'installed', 'masked'])
@pytest.mark.parametrize('service', ['lyte', 'streamo'])
def test_disabling_optional_service_stops_and_persistently_masks_it(
    tmp_path: Path, previous: str, service: str
) -> None:
    unit = tmp_path / f'{service}.service'
    if previous == 'installed':
        unit.write_text(f'[Service]\nExecStart={service}\n')
    elif previous == 'masked':
        unit.symlink_to('/dev/null')
    commands = tmp_path / 'commands'
    source = (
        (script.SCRIPT_DIR / 'templates/services.sh')
        .read_text()
        .replace(
            'local unit_directory="/home/$SHOW_USER/.config/systemd/user"',
            'local unit_directory="$TEST_UNIT_DIRECTORY"',
        )
    )
    subprocess.run(
        [
            'bash',
            '-eu',
            '-c',
            source
            + """
sudo() { shift 3; command "$@"; }
user_systemctl() {
  printf '%s\n' "$*" >> "$TEST_COMMANDS"
  if [[ "$1" == show ]]; then
    if [[ -L "$TEST_UNIT_DIRECTORY/$TEST_SERVICE.service" ]]; then
      printf 'masked\n'
    elif [[ -f "$TEST_UNIT_DIRECTORY/$TEST_SERVICE.service" ]]; then
      printf 'loaded\n'
    else
      printf 'not-found\n'
    fi
  fi
}
"install_${TEST_SERVICE}_service"
"install_${TEST_SERVICE}_service"
""",
        ],
        env={
            **os.environ,
            'SHOW_USER': 'test',
            'LYTE_ENABLED': 'false',
            'STREAMO_ENABLED': 'false',
            'TEST_SERVICE': service,
            'TEST_UNIT_DIRECTORY': str(tmp_path),
            'TEST_COMMANDS': str(commands),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert unit.is_symlink()
    assert unit.readlink() == Path('/dev/null')
    recorded = commands.read_text().splitlines()
    assert (f'disable --now {service}.service' in recorded) == (previous == 'installed')
    assert f'stop {service}.service' in recorded
    assert recorded.count('daemon-reload') == 2
    assert not any(c.startswith(('start ', 'restart ')) for c in recorded)


@pytest.mark.parametrize(
    ('validation_status', 'expected'),
    [
        (
            0,
            [
                'validate',
                'systemctl unmask streamo.service',
                'manual install',
            ],
        ),
        (1, ['validate']),
    ],
)
def test_streamo_provision_validates_and_installs_without_starting(
    tmp_path: Path,
    validation_status: int,
    expected: list[str],
) -> None:
    config_path = tmp_path / 'config.toml'
    config_path.write_text('')
    source = (
        (script.SCRIPT_DIR / 'templates/services.sh')
        .read_text()
        .replace(
            'config_path="/home/$SHOW_USER/.config/streamo/config.toml"',
            'config_path="$TEST_CONFIG"',
        )
    )
    completed = subprocess.run(
        [
            'bash',
            '-eu',
            '-c',
            source
            + """
user_systemctl() { printf 'systemctl %s\n' "$*"; }
sudo() {
  if [[ "$*" == *'daemon validate'* ]]; then
    printf 'validate\n'
    if [[ "$TEST_VALIDATION_STATUS" != 0 ]]; then
      printf 'Movie is 640x360 at 24 fps. Expected 1280x720 at 30 fps.\n' >&2
      return "$TEST_VALIDATION_STATUS"
    fi
  elif [[ "$*" == *'daemon install --manual'* ]]; then
    printf 'manual install\n'
  else
    return 99
  fi
}
id() { printf '1000\n'; }
install_streamo_service
""",
        ],
        env={
            **os.environ,
            'SHOW_USER': 'test',
            'ROOT': str(tmp_path),
            'STREAMO_ENABLED': 'true',
            'TEST_CONFIG': str(config_path),
            'TEST_VALIDATION_STATUS': str(validation_status),
        },
        capture_output=True,
        text=True,
    )
    assert completed.returncode == validation_status
    assert completed.stdout.splitlines() == expected
    if validation_status:
        assert '640x360 at 24 fps. Expected 1280x720 at 30 fps.' in completed.stderr
