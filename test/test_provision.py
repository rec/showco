from __future__ import annotations

import shlex
import subprocess
import unittest
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock

import tyro
from provision_helpers import make_config, networks, values

from showco.deployment import update
from showco.provision import config, provision, remote, ssh, state, verify
from showco.provision import network as network_config


class ProvisionTests(unittest.TestCase):
    def test_provisioning_flags_accept_repeated_media_paths(self) -> None:
        options = tyro.cli(
            provision.DeployOptions,
            args=[
                '--movie',
                '/local/movie.mp4',
                '--photos',
                '/local/photos',
                '--photos',
                '/local/more-photos',
                '--audio',
                '/mnt/audio/common',
                '--audio',
                '/mnt/audio/intro.flac',
                '--setup',
                '/mnt/audio/open',
                '--teardown',
                '/mnt/audio/close',
            ],
        )
        self.assertEqual(options.movie, Path('/local/movie.mp4'))
        self.assertEqual(
            options.photos, [Path('/local/photos'), Path('/local/more-photos')]
        )
        self.assertEqual(
            options.audio, [Path('/mnt/audio/common'), Path('/mnt/audio/intro.flac')]
        )
        self.assertEqual(options.setup, [Path('/mnt/audio/open')])
        self.assertEqual(options.teardown, [Path('/mnt/audio/close')])

    def test_deploy_options_accept_provisioning_and_update_flags(self) -> None:
        options = tyro.cli(
            provision.DeployOptions,
            args=[
                '--host',
                'bertrand.local',
                '--root',
                '/srv/show-projects',
                '--recs-repo',
                'https://github.com/rec/recs.git',
                '--lyte-enabled',
                'True',
                '--lyte-installation-config',
                'patches/test-installation.toml',
                '--upgrade',
                '--remote',
                '--autosquash',
                '0',
                'recs',
            ],
        )

        self.assertEqual(options.host, 'bertrand.local')
        self.assertEqual(options.root, Path('/srv/show-projects'))
        self.assertEqual(options.recs_repo, 'https://github.com/rec/recs.git')
        self.assertTrue(options.lyte_enabled)
        self.assertEqual(
            options.lyte_installation_config,
            Path('patches/test-installation.toml'),
        )
        self.assertTrue(options.upgrade)
        self.assertTrue(options.remote)
        self.assertEqual(options.autosquash, 0)
        self.assertEqual(options.repositories, ['recs'])

    def test_deploy_options_accept_local_update_flags(self) -> None:
        push = tyro.cli(provision.DeployOptions, args=['--push', 'recs'])
        sync = tyro.cli(provision.DeployOptions, args=['--sync', 'reccy'])

        self.assertTrue(push.push)
        self.assertEqual(push.repositories, ['recs'])
        self.assertTrue(sync.sync)
        self.assertEqual(sync.repositories, ['reccy'])

    def test_run_finishes_after_successful_provisioning(self) -> None:
        options = provision.DeployOptions(
            config_path=Path('config.toml'),
            secrets=Path('secrets.toml'),
        )

        with (
            mock.patch(
                'showco.provision.provision.config.load_values',
                return_value=values(),
            ),
            mock.patch(
                'showco.provision.provision.config.read_toml',
                return_value={},
            ),
            mock.patch(
                'showco.provision.provision.validate_config',
            ),
            mock.patch(
                'showco.deployment.local_update.prepare_local_repositories',
                return_value=True,
            ),
            mock.patch(
                'showco.deployment.local_update.refresh_local_dependencies',
                return_value=True,
            ),
            mock.patch(
                'showco.provision.remote.provision_remote',
            ) as provision_remote,
        ):
            result = provision.run(options)

        self.assertEqual(result, 0)
        self.assertFalse(provision_remote.call_args.kwargs['upgrade'])

    def test_run_prepares_local_repositories_with_update(self) -> None:
        options = provision.DeployOptions(
            config_path=Path('config.toml'), secrets=Path('secrets.toml')
        )
        with (
            mock.patch(
                'showco.provision.provision.config.load_values',
                return_value=values(),
            ),
            mock.patch(
                'showco.provision.provision.config.read_toml',
                return_value={},
            ),
            mock.patch('showco.provision.provision.validate_config'),
            mock.patch(
                'showco.deployment.local_update.prepare_local_repositories',
                return_value=True,
            ) as prepare,
            mock.patch(
                'showco.deployment.local_update.refresh_local_dependencies',
                return_value=True,
            ) as refresh,
            mock.patch('showco.provision.remote.provision_remote'),
        ):
            provision.run(options)

        self.assertEqual(prepare.call_args.args[0], update.REPOSITORY_NAMES)
        self.assertEqual(refresh.call_args.args[0], update.REPOSITORY_NAMES)

    def test_run_passes_package_upgrade_to_remote_provisioning(self) -> None:
        options = provision.DeployOptions(
            config_path=Path('config.toml'), secrets=Path('secrets.toml'), upgrade=True
        )
        with (
            mock.patch(
                'showco.provision.provision.config.load_values',
                return_value=values(),
            ),
            mock.patch(
                'showco.provision.provision.config.read_toml',
                return_value={},
            ),
            mock.patch('showco.provision.provision.validate_config'),
            mock.patch(
                'showco.deployment.local_update.prepare_local_repositories',
                return_value=True,
            ),
            mock.patch(
                'showco.deployment.local_update.refresh_local_dependencies',
                return_value=True,
            ),
            mock.patch('showco.provision.remote.provision_remote') as provision_remote,
        ):
            provision.run(options)

        self.assertTrue(provision_remote.call_args.kwargs['upgrade'])

    def test_network_preflight_rejects_ssh_interface_as_hotspot(self) -> None:
        config = make_config(
            values(networks=networks(x18=False), network={'topology': 'private'})
        )
        with (
            mock.patch(
                'showco.provision.ssh.capture_ssh',
                side_effect=[
                    'wlan0:wifi:connected\n',
                    '192.168.1.10 dev wlan0 src 192.168.1.21',
                ],
            ),
            self.assertRaisesRegex(SystemExit, 'carrying SSH'),
        ):
            remote.preflight_network(config)

    def test_network_preflight_preserves_connected_external_wifi(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with mock.patch(
            'showco.provision.ssh.capture_ssh',
            side_effect=[
                'wlan0:wifi:disconnected\nwlan1:wifi:connected\n',
                '192.168.1.10 dev wlan1 src 192.168.1.21',
            ],
        ) as capture_ssh:
            topology = remote.preflight_network(config)

        self.assertEqual(
            capture_ssh.call_args_list[0].args, (config, remote.WIFI_STATUS_COMMAND)
        )
        self.assertEqual(
            capture_ssh.call_args_list[1].args, (config, remote.SSH_ROUTE_COMMAND)
        )
        self.assertEqual(topology, network_config.NetworkTopology.MIXED)

    def test_network_preflight_reuses_existing_private_hotspot(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with mock.patch(
            'showco.provision.ssh.capture_ssh',
            side_effect=[
                'wlan0:wifi:connected:Livebox\nwlan1:wifi:connected:showco-private\n',
                '192.168.1.10 dev wlan0 src 192.168.1.21',
            ],
        ):
            topology = remote.preflight_network(config)

        self.assertEqual(topology, network_config.NetworkTopology.MIXED)

    def test_captured_ssh_output_is_returned(self) -> None:
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 0, 'target output', ''),
        ) as run:
            result = ssh.run_command(['ssh'], capture_output=True)

        self.assertEqual(result.stdout, 'target output')
        run.assert_called_once_with(
            ['ssh'],
            capture_output=True,
            check=True,
            text=True,
        )

    def test_successful_remote_command_hides_detailed_output(self) -> None:
        process = mock.Mock()
        process.stdout = BytesIO(b'==> installing services\ncompleted\n')
        process.wait.return_value = 0
        process.poll.return_value = 0
        terminal = StringIO()
        with (
            mock.patch.object(ssh, 'Popen', return_value=process),
            mock.patch('sys.stdout', terminal),
        ):
            result = ssh.run_command(['ssh'])

        self.assertEqual(result.returncode, 0)
        self.assertEqual(terminal.getvalue(), '')
        self.assertTrue(process.stdout.closed)

    def test_remote_progress_shows_step_without_detailed_output(self) -> None:
        class Terminal(StringIO):
            def isatty(self) -> bool:
                return True

        process = mock.Mock()
        process.stdout = BytesIO(b'==> installing services\nverbose details\n')
        process.wait.return_value = 0
        process.poll.return_value = 0
        terminal = Terminal()
        with (
            mock.patch.object(ssh, 'Popen', return_value=process),
            mock.patch('sys.stdout', terminal),
        ):
            self.assertEqual(ssh.run_command(['ssh']).returncode, 0)
        self.assertIn('installing services', terminal.getvalue())
        self.assertIn('\r', terminal.getvalue())
        self.assertNotIn('verbose details', terminal.getvalue())

    def test_streamed_transfer_output_preserves_updates_and_errors(self) -> None:
        process = mock.Mock()
        output = '\r50%\r100%\nrsync: transfer failed\n'
        process.stdout = BytesIO(output.encode())
        process.wait.return_value = 23
        process.poll.return_value = 23
        terminal = StringIO()
        with (
            mock.patch.object(ssh, 'Popen', return_value=process),
            mock.patch('sys.stdout', terminal),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            ssh.run_command(['rsync'], stream_output=True)

        self.assertEqual(terminal.getvalue(), output)

    def test_interrupted_ssh_keeps_partial_output_and_closes_process(self) -> None:
        for error in (KeyboardInterrupt(), subprocess.TimeoutExpired(['ssh'], 20)):
            with self.subTest(error=type(error).__name__):
                process = mock.Mock()
                process.stdout = BytesIO(b'==> configuring Wi-Fi\n')
                process.wait.side_effect = [error, 0]
                process.poll.return_value = None
                terminal = StringIO()
                with (
                    mock.patch.object(ssh, 'Popen', return_value=process),
                    mock.patch.object(ssh.os, 'killpg') as kill_group,
                    mock.patch('sys.stdout', terminal),
                    self.assertRaises(type(error)),
                ):
                    ssh.run_command(['ssh'], timeout_seconds=20)

                self.assertIn('==> configuring Wi-Fi', terminal.getvalue())
                kill_group.assert_called_once_with(process.pid, ssh.signal.SIGKILL)
                self.assertTrue(process.stdout.closed)

    def test_ssh_timeout_reports_actual_operation_deadline(self) -> None:
        configuration = make_config(values(networks=networks(x18=False)))
        error = subprocess.TimeoutExpired(['ssh', 'secret command'], 1200)
        with (
            mock.patch.object(ssh, 'run_command', side_effect=error),
            self.assertRaises(SystemExit) as failure,
        ):
            ssh.run_ssh(configuration, 'secret command', timeout_seconds=1200)

        self.assertIn('timed out after 1200 seconds', str(failure.exception))
        self.assertNotIn('secret command', str(failure.exception))

    def test_provision_checks_worktrees_before_network_preflight(self) -> None:
        calls: list[str] = []
        config = make_config(values(networks=networks(x18=False)))

        def preflight_network(config: config.Config) -> None:
            calls.append('preflight')

        def validate_remote_worktrees(config: config.Config) -> None:
            calls.append('worktrees')

        def run_scp(config: config.Config, source: Path, remote_path: str) -> None:
            calls.append('scp')

        with (
            mock.patch('showco.provision.ssh.run_ssh'),
            mock.patch(
                'showco.provision.remote.preflight_network',
                side_effect=preflight_network,
            ),
            mock.patch(
                'showco.provision.remote.validate_remote_worktrees',
                side_effect=validate_remote_worktrees,
            ),
            mock.patch('showco.provision.ssh.run_scp', side_effect=run_scp),
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch('showco.provision.ssh.wait_for_rebooted_ssh'),
            mock.patch(
                'showco.provision.ssh.provisioning_reboot_required',
                return_value=False,
            ),
            mock.patch(
                'showco.provision.verify.verify_provisioning',
                return_value=[],
            ),
            mock.patch('showco.provision.verify.report_verification_results'),
        ):
            remote.provision_remote(
                config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
            )

        self.assertEqual(calls, ['worktrees', 'preflight', 'scp'])

    def test_provision_requires_passwordless_sudo_before_remote_checks(self) -> None:
        provision_config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch('showco.provision.ssh.run_ssh') as run_ssh,
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch(
                'showco.provision.remote.preflight_network',
                return_value=network_config.NetworkTopology.PRIVATE,
            ),
            mock.patch('showco.provision.ssh.run_scp'),
            mock.patch(
                'showco.provision.ssh.provisioning_reboot_required',
                return_value=False,
            ),
            mock.patch(
                'showco.provision.verify.wait_for_provisioning_ready',
                return_value=[],
            ),
            mock.patch('showco.provision.verify.report_verification_results'),
        ):
            remote.provision_remote(
                provision_config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
            )

        self.assertEqual(
            run_ssh.call_args_list[0].args[1], remote.PASSWORDLESS_SUDO_COMMAND
        )

    def test_fingerprint_changes_with_configuration_or_script(self) -> None:
        provision_config = make_config(values())
        changed_config = make_config(values(network={'web_port': 10000}))

        fingerprint = state.provisioning_fingerprint(provision_config, 'script')

        self.assertNotEqual(
            fingerprint, state.provisioning_fingerprint(changed_config, 'script')
        )
        self.assertNotEqual(
            fingerprint, state.provisioning_fingerprint(provision_config, 'changed')
        )

    def test_missing_applied_fingerprint_is_distinct_from_ssh_failure(self) -> None:
        config = make_config(values())
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 42, '', ''),
        ):
            self.assertIsNone(remote.applied_provisioning_fingerprint(config))

        with (
            mock.patch(
                'reccy.runtime.subprocess.run',
                return_value=subprocess.CompletedProcess(
                    ['ssh'], 255, '', 'Could not resolve hostname'
                ),
            ),
            self.assertRaisesRegex(SystemExit, 'Could not resolve hostname'),
        ):
            remote.applied_provisioning_fingerprint(config)

    def test_fingerprint_check_retries_with_increasing_ssh_timeouts(self) -> None:
        config = make_config(values())
        timeouts = remote.FINGERPRINT_SSH_TIMEOUTS
        failures = [subprocess.TimeoutExpired(['ssh'], n) for n in timeouts[:-1]]
        success = subprocess.CompletedProcess(['ssh'], 0, 'a' * 64, '')
        with mock.patch(
            'reccy.runtime.subprocess.run', side_effect=[*failures, success]
        ) as run:
            fingerprint = remote.applied_provisioning_fingerprint(config)

        self.assertEqual(fingerprint, 'a' * 64)
        self.assertEqual(
            [c.kwargs['timeout'] for c in run.call_args_list],
            [n + ssh.SSH_VERIFICATION_TIMEOUT_SECONDS for n in timeouts],
        )
        for call, timeout in zip(run.call_args_list, timeouts, strict=True):
            self.assertIn(f'ConnectTimeout={timeout}', call.args[0])

    def test_fingerprint_check_displays_active_ssh_attempt(self) -> None:
        config = make_config(values())

        class TerminalOutput(StringIO):
            def isatty(self) -> bool:
                return True

        output = TerminalOutput()
        with (
            mock.patch('sys.stdout', output),
            mock.patch(
                'reccy.runtime.subprocess.run',
                return_value=subprocess.CompletedProcess(['ssh'], 42, '', ''),
            ),
        ):
            self.assertIsNone(remote.applied_provisioning_fingerprint(config))

        self.assertIn(
            f'Checking {config.ssh_target} provisioning state (SSH connect timeout 1s)',
            output.getvalue(),
        )

    def test_fingerprint_check_reports_all_timeout_attempts(self) -> None:
        config = make_config(values())
        timeouts = remote.FINGERPRINT_SSH_TIMEOUTS
        failures = [subprocess.TimeoutExpired(['ssh'], n) for n in timeouts]
        with (
            mock.patch('reccy.runtime.subprocess.run', side_effect=failures) as run,
            self.assertRaisesRegex(SystemExit, 'timed out on all five attempts'),
        ):
            remote.applied_provisioning_fingerprint(config)

        self.assertEqual(run.call_count, 5)

    def test_invalid_applied_fingerprint_stops_before_provisioning(self) -> None:
        config = make_config(values())
        with (
            mock.patch(
                'reccy.runtime.subprocess.run',
                return_value=subprocess.CompletedProcess(['ssh'], 0, 'invalid', ''),
            ),
            self.assertRaisesRegex(SystemExit, 'invalid provisioning state'),
        ):
            remote.applied_provisioning_fingerprint(config)

    def test_provision_waits_for_reboot_and_reports_verification(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        result = [verify.VerificationResult(name='showco', error='')]
        with (
            mock.patch('showco.provision.ssh.run_ssh'),
            mock.patch(
                'showco.provision.remote.preflight_network',
                return_value=network_config.NetworkTopology.PRIVATE,
            ),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch('showco.provision.ssh.run_scp'),
            mock.patch('showco.provision.ssh.wait_for_ssh') as initial_wait,
            mock.patch('showco.provision.ssh.approve_changed_host_key') as approve_host,
            mock.patch(
                'showco.provision.ssh.provisioning_reboot_required',
                return_value=True,
            ),
            mock.patch(
                'showco.provision.ssh.schedule_remote_reboot', return_value='old-boot'
            ) as schedule,
            mock.patch('showco.provision.ssh.wait_for_rebooted_ssh') as wait,
            mock.patch(
                'showco.provision.verify.verify_provisioning',
                return_value=result,
            ) as verification,
            mock.patch('showco.provision.verify.report_verification_results') as report,
        ):
            remote.provision_remote(
                config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
            )

        initial_wait.assert_called_once_with(config)
        approve_host.assert_not_called()
        wait.assert_called_once_with(config, 'old-boot')
        schedule.assert_called_once_with(config)
        verification.assert_called_once_with(
            config, network_config.NetworkTopology.PRIVATE
        )
        report.assert_called_once_with(result)

    def test_service_failure_does_not_discard_completed_provisioning(self) -> None:
        provision_config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch('showco.provision.ssh.run_ssh') as run,
            mock.patch(
                'showco.provision.remote.preflight_network',
                return_value=network_config.NetworkTopology.PRIVATE,
            ),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch('showco.provision.ssh.run_scp'),
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch(
                'showco.provision.ssh.provisioning_reboot_required',
                return_value=False,
            ),
            mock.patch(
                'showco.provision.verify.wait_for_provisioning_ready', return_value=[]
            ),
            mock.patch(
                'showco.provision.verify.report_verification_results',
                side_effect=SystemExit('streamO service failed'),
            ),
        ):
            with self.assertRaisesRegex(SystemExit, 'streamO service failed'):
                remote.provision_remote(
                    provision_config,
                    Path('/tmp/local.sh'),
                    '/tmp/remote.sh',
                    fingerprint='a' * 64,
                )

        command = run.call_args_list[2].args[1]
        self.assertIn('flock -n 9', command)
        self.assertIn('bash /tmp/remote.sh && mkdir', command)
        self.assertIn('a' * 64, command)
        self.assertIn('provisioning-fingerprint', command)

    def test_media_preparation_failure_never_stops_streamo(self) -> None:
        provision_config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch('showco.provision.remote.require_passwordless_sudo'),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch('showco.provision.remote.preflight_network'),
            mock.patch(
                'showco.provision.media.synchronize',
                side_effect=SystemExit('not enough free space'),
            ),
            mock.patch('showco.provision.ssh.run_ssh') as run,
            self.assertRaisesRegex(SystemExit, 'not enough free space'),
        ):
            remote.provision_remote(
                provision_config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
                stop_streamo=True,
            )
        run.assert_not_called()

    def test_provision_does_not_wait_for_reboot_when_not_required(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch('showco.provision.ssh.run_ssh'),
            mock.patch(
                'showco.provision.remote.preflight_network',
                return_value=network_config.NetworkTopology.PRIVATE,
            ),
            mock.patch('showco.provision.remote.validate_remote_worktrees'),
            mock.patch('showco.provision.ssh.run_scp'),
            mock.patch('showco.provision.ssh.wait_for_ssh'),
            mock.patch(
                'showco.provision.ssh.provisioning_reboot_required',
                return_value=False,
            ),
            mock.patch('showco.provision.ssh.schedule_remote_reboot') as schedule,
            mock.patch('showco.provision.ssh.wait_for_rebooted_ssh') as wait,
            mock.patch('showco.provision.verify.verify_provisioning', return_value=[]),
            mock.patch('showco.provision.verify.report_verification_results'),
        ):
            remote.provision_remote(
                config,
                Path('/tmp/local.sh'),
                '/tmp/remote.sh',
            )

        schedule.assert_not_called()
        wait.assert_not_called()

    def test_wait_for_provisioning_ready_retries_startup_checks(self) -> None:
        starting = [
            verify.VerificationResult(name='recs service is active', error='activating')
        ]
        ready = [verify.VerificationResult(name='recs service is active', error='')]
        config = make_config(values())
        with (
            mock.patch(
                'showco.provision.verify.verify_provisioning',
                side_effect=[starting, ready],
            ) as verification,
            mock.patch('showco.provision.ssh.time.sleep') as sleep,
        ):
            result = verify.wait_for_provisioning_ready(
                config,
                network_config.NetworkTopology.MIXED,
            )

        self.assertEqual(result, ready)
        self.assertEqual(verification.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_verification_retries_connection_timeouts_with_backoff(self) -> None:
        config = make_config(values())
        timed_out = subprocess.CompletedProcess(
            ['ssh'],
            255,
            '',
            'ssh: connect to host t.local port 22: Operation timed out',
        )
        ready = subprocess.CompletedProcess(['ssh'], 0, '', '')
        for recover in (True, False):
            with self.subTest(recover=recover):
                responses = [timed_out] * 4 + [ready if recover else timed_out]
                with mock.patch(
                    'reccy.runtime.subprocess.run', side_effect=responses
                ) as run:
                    result = verify.verify_remote_command(config, 'web UI', 'check')
                self.assertEqual(result.error, '' if recover else timed_out.stderr)
                self.assertEqual(run.call_count, 5)
                for call, timeout in zip(
                    run.call_args_list, (1, 2, 4, 8, 16), strict=True
                ):
                    self.assertIn(f'ConnectTimeout={timeout}', call.args[0])
                    self.assertEqual(call.kwargs['timeout'], timeout + 15)

    def test_verification_reports_command_and_authentication_failures(
        self,
    ) -> None:
        config = make_config(values())
        for status, error in ((1, 'service failed'), (255, 'Permission denied')):
            with self.subTest(status=status):
                with mock.patch(
                    'reccy.runtime.subprocess.run',
                    return_value=subprocess.CompletedProcess(
                        ['ssh'], status, '', error
                    ),
                ) as run:
                    result = verify.verify_remote_command(config, 'service', 'check')
                self.assertEqual(result.error, error)
                run.assert_called_once()

    def test_verification_does_not_repeat_a_command_that_timed_out(self) -> None:
        with mock.patch(
            'reccy.runtime.subprocess.run',
            side_effect=subprocess.TimeoutExpired(['ssh'], 16),
        ) as run:
            result = verify.verify_remote_command(
                make_config(values()), 'service', 'check'
            )
        self.assertEqual(result.error, 'command timed out after 16s')
        run.assert_called_once()

    def test_lyte_service_is_a_startup_check(self) -> None:
        self.assertIn('lyte service', verify.STARTUP_CHECK_NAMES)

    def test_disabled_lyte_verification_reports_failure_instead_of_assuming_disabled(
        self,
    ) -> None:
        for error in ('', 'lyte is still running'):
            with (
                self.subTest(error=error),
                mock.patch(
                    'showco.provision.verify.verify_remote_command',
                    return_value=verify.VerificationResult(
                        name='lyte service', error=error
                    ),
                ) as check,
            ):
                result = verify.verify_lyte_service(make_config(values()))
                self.assertEqual(result.error, error)
                self.assertEqual(result.note, '' if error else 'disabled')
                self.assertIn('masked', check.call_args.args[2])
                self.assertIn('inactive', check.call_args.args[2])

    def test_streamo_verification_checks_manual_service_without_publishing(
        self,
    ) -> None:
        provision_config = make_config(values())
        provision_config = provision_config.model_copy(
            update={
                'stream': provision_config.stream.model_copy(update={'enabled': True})
            }
        )
        with mock.patch.object(verify, 'verify_remote_command') as check:
            verify.verify_streamo_service(provision_config)

        command = check.call_args.args[2]
        self.assertIn('systemctl --user show streamo.service', command)
        self.assertIn('LoadState=loaded', command)
        self.assertIn('ActiveState=(inactive|failed)', command)
        self.assertIn('UnitFileState=static Restart=no', command)

    def test_initial_wait_for_ssh_retries_until_connected(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch(
                'showco.provision.ssh.ssh_is_reachable',
                side_effect=[False, False, True],
            ) as reachable,
            mock.patch('showco.provision.ssh.time.sleep') as sleep,
        ):
            ssh.wait_for_ssh(config)

        self.assertEqual(reachable.call_count, 3)
        sleep.assert_has_calls([mock.call(1), mock.call(1)])

    def test_changed_host_key_requires_approval_during_ssh_retry(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        changed = subprocess.CompletedProcess(
            ['ssh'], 255, '', 'WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!'
        )
        with (
            mock.patch('reccy.runtime.subprocess.run', return_value=changed),
            mock.patch('showco.provision.ssh.approve_changed_host_key') as approve,
        ):
            self.assertFalse(ssh.ssh_is_reachable(config))
            self.assertIsNone(ssh.ssh_boot_id(config))
        self.assertEqual(approve.call_count, 2)

    def test_config_uses_ssh_target_and_accepts_changed_host_keys(self) -> None:
        config = make_config(values(networks=networks(x18=False)))

        self.assertEqual(config.ssh_target, 'tom@recs-stage.local')
        self.assertTrue(config.accept_changed_host_key)

    def test_changed_host_key_requires_explicit_acceptance(self) -> None:
        config = make_config(
            values(networks=networks(x18=False), accept_changed_host_key=False)
        )
        changed_key = subprocess.CompletedProcess(
            ['ssh'], 255, '', 'WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!'
        )
        with mock.patch('reccy.runtime.subprocess.run', return_value=changed_key):
            with self.assertRaisesRegex(SystemExit, 'replacement is disabled'):
                ssh.ssh_is_reachable(config)

    def test_ssh_retry_uses_non_interactive_host_key_options(self) -> None:
        config = make_config(values(networks=networks(x18=False)))

        command = ssh.ssh_command(
            config,
            config.ssh_target,
            'true',
            connect_timeout=1,
        )

        self.assertIn('BatchMode=yes', command)
        self.assertIn('StrictHostKeyChecking=accept-new', command)
        self.assertIn('ConnectTimeout=1', command)

    def test_ssh_command_uses_short_default_connect_timeout(self) -> None:
        config = make_config(values(networks=networks(x18=False)))

        command = ssh.ssh_command(config, config.ssh_target, 'true')

        self.assertIn('ConnectTimeout=2', command)

    def test_run_scp_uses_short_connect_timeout(self) -> None:
        config = make_config(values(networks=networks(x18=False)))

        with mock.patch('showco.provision.ssh.run_command') as run:
            ssh.run_scp(config, Path('/tmp/local.sh'), '/tmp/remote.sh')

        self.assertIn('ConnectTimeout=2', run.call_args.args[0])

    def test_run_ssh_reports_connection_failure_without_traceback(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        error = subprocess.CalledProcessError(
            255,
            ['ssh'],
            stderr='ssh: connect to host failed\n',
        )

        with (
            mock.patch('showco.provision.ssh.run_command', side_effect=error),
            self.assertRaises(SystemExit) as exit_error,
        ):
            ssh.run_ssh(config, 'true')

        self.assertIn(
            'ERROR: SSH command for tom@recs-stage.local failed with exit status 255.',
            str(exit_error.exception),
        )
        self.assertNotIn('timeout', str(exit_error.exception))
        self.assertIn(
            'ssh said: ssh: connect to host failed', str(exit_error.exception)
        )

    def test_known_host_names_include_port_specific_host(self) -> None:
        config = make_config(
            values(networks=networks(x18=False)),
            port=2200,
        )

        self.assertEqual(
            ssh.known_host_names(config),
            ['[recs-stage.local]:2200'],
        )

    def test_remote_worktree_command_reports_all_tracked_changes(self) -> None:
        command = shlex.split(
            remote.remote_worktree_command(Path('/srv/show-projects'))
        )[2]

        self.assertIn('for name in showco reccy recs streamo lyte', command)
        self.assertIn('git -C "$path" status --short --untracked-files=no', command)
        self.assertNotIn("sed -E '/^.. (.*\\/)?uv\\.lock$/d'", command)
        self.assertIn('printf \'%s:\\n%s\\n\' "$name" "$status"', command)
        self.assertIn("printf '%s: not a Git checkout: %s\\n'", command)
        self.assertIn('exit 1', command)

    def test_project_status_command_reports_dirty_uv_lock(self) -> None:
        command = verify.project_status_command('recs', Path('/srv/show-projects'))

        self.assertEqual(
            command,
            'git -C /srv/show-projects/recs status --short',
        )

    def test_wait_for_rebooted_ssh_requires_new_boot_identity(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with (
            mock.patch(
                'showco.provision.ssh.ssh_boot_id',
                side_effect=['old-boot', None, 'old-boot', 'new-boot'],
            ) as boot_id,
            mock.patch('showco.provision.ssh.time.sleep'),
        ):
            ssh.wait_for_rebooted_ssh(config, 'old-boot')

        self.assertEqual(boot_id.call_count, 4)

    def test_boot_identity_is_unavailable_during_network_failure(self) -> None:
        config = make_config(values(networks=networks(x18=False)))
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 255, '', 'offline'),
        ):
            self.assertIsNone(ssh.ssh_boot_id(config))

    def test_verify_provisioning_checks_projects_and_user_services(self) -> None:
        config = make_config(values())
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 0, '', ''),
        ) as run:
            results = verify.verify_provisioning(
                config,
                network_config.NetworkTopology.MIXED,
            )

        commands = [c.args[0][-1] for c in run.call_args_list]
        self.assertFalse([r for r in results if r.error])
        self.assertIn(
            verify.project_statuses_command(Path('/srv/show-projects')),
            commands,
        )
        self.assertIn(
            'uid=$(id -u); XDG_RUNTIME_DIR=/run/user/$uid '
            'cd /srv/show-projects/showco && PATH="$HOME/.local/bin:$PATH" '
            'uv run --locked showco run service-status recs',
            commands,
        )
        self.assertIn(
            'nmcli -t -f TYPE,STATE,CONNECTION device status '
            "| grep -F -x 'wifi:connected:showco-private'",
            commands,
        )
        self.assertIn(
            'ip -4 -o address show dev br-x18 | grep -F 10.0.0.1/24',
            commands,
        )
        self.assertIn(
            'uid=$(id -u); XDG_RUNTIME_DIR=/run/user/$uid '
            'cd /srv/show-projects/showco && PATH="$HOME/.local/bin:$PATH" '
            'uv run --locked showco run service-status showco',
            commands,
        )
        self.assertTrue(
            any('status="$HOME/.local/state/recs/status.json"' in c for c in commands)
        )
        self.assertTrue(
            any('systemd-cat --identifier=showco-provisioning' in c for c in commands)
        )

    def test_verify_provisioning_checks_configured_ingress_firewall(self) -> None:
        config = make_config(values(network={'restrict_external_ingress': True}))
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 0, '', ''),
        ) as run:
            verify.verify_provisioning(config, network_config.NetworkTopology.PRIVATE)

        commands = [c.args[0][-1] for c in run.call_args_list]
        self.assertIn(
            'sudo -n systemctl is-active --quiet showco-ingress.service '
            '&& sudo -n nft list table inet showco_ingress >/dev/null',
            commands,
        )

    def test_missing_mixer_devices_are_notes_not_errors(self) -> None:
        config = make_config(values())
        with mock.patch(
            'reccy.runtime.subprocess.run',
            side_effect=[
                subprocess.CompletedProcess(['ssh'], n, '', '') for n in (1, 1, 42)
            ],
        ):
            result = verify.verify_mixer_devices(config)

        self.assertTrue(all(value.error == '' for value in result))
        self.assertEqual(result[0].name, 'X18 USB audio')
        self.assertEqual(result[0].note, 'X18 not detected')

    def test_midi_detection_uses_installed_python_and_reports_probe_failures(
        self,
    ) -> None:
        config = make_config(values())
        for code, stderr, expected_error, expected_note in [
            (0, '', '', ''),
            (42, '', '', 'FLOW 8 not detected'),
            (1, 'MIDI backend failed', 'MIDI backend failed', ''),
            (127, 'python missing', 'python missing', ''),
            (255, '', 'detection exited with status 255', ''),
        ]:
            with (
                self.subTest(code=code),
                mock.patch(
                    'reccy.runtime.subprocess.run',
                    return_value=subprocess.CompletedProcess(['ssh'], code, '', stderr),
                ) as run,
            ):
                result = verify.verify_mixer_midi_input(config, 'Flow 8', 'FLOW 8')

            command = shlex.split(run.call_args.args[0][-1])
            self.assertEqual(command[0], '/srv/show-projects/recs/.venv/bin/python')
            self.assertEqual(command[-1], 'FLOW 8')
            self.assertEqual(result.error, expected_error)
            self.assertEqual(result.note, expected_note)

    def test_mixer_audio_device_check_accepts_any_selector(self) -> None:
        config = make_config(values())
        with mock.patch(
            'reccy.runtime.subprocess.run',
            return_value=subprocess.CompletedProcess(['ssh'], 0, '', ''),
        ) as run:
            result = verify.verify_mixer_audio_inputs(
                config, 'Mixer', ['Primary', 'Alternate']
            )

        self.assertIn(
            'arecord -l | grep -Fi -e Primary -e Alternate >/dev/null',
            run.call_args.args[0],
        )
        self.assertEqual(result.name, 'Mixer USB audio')

    def test_report_verification_results_exits_with_errors(self) -> None:
        with self.assertRaises(SystemExit):
            verify.report_verification_results(
                [verify.VerificationResult(name='showco', error='inactive')]
            )

    def test_report_verification_results_allows_notes(self) -> None:
        verify.report_verification_results(
            [
                verify.VerificationResult(
                    name='X18 USB device',
                    error='',
                    note='X18 not detected',
                )
            ]
        )
