from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from reccy.services.models import Platform, ServicePaths, StatusResult

from showco.runtime import services


class ServicesTests(unittest.TestCase):
    def test_registry_includes_managed_services(self) -> None:
        self.assertEqual(services.SERVICES['lyte'], services.LYTE_SERVICE)
        self.assertEqual(services.SERVICES['streamo'].name, 'streamo')

    def test_showco_args_include_optional_services(self) -> None:
        self.assertEqual(
            services.showco_args(
                '0.0.0.0',
                17352,
                Path('/home/tom/.config/showco/mixers.toml'),
                True,
                True,
            ),
            [
                '--host',
                '0.0.0.0',
                '--port',
                '17352',
                '--mixers-config',
                '/home/tom/.config/showco/mixers.toml',
                '--gui',
                str(services.gui_schema.DEFAULT_GUI_PATH),
                '--streamo-enabled',
                '--lyte-enabled',
            ],
        )

    def test_service_arguments_preserve_repeated_audio_sources(self) -> None:
        arguments = services.showco_args(
            '0.0.0.0',
            17352,
            None,
            False,
            False,
            audio=[Path('/media/common'), Path('/media/intro.flac')],
            setup=[Path('/media/open')],
            teardown=[Path('/media/close')],
        )
        self.assertEqual(
            arguments[-8:],
            [
                '--audio',
                '/media/common',
                '--audio',
                '/media/intro.flac',
                '--setup',
                '/media/open',
                '--teardown',
                '/media/close',
            ],
        )

    def test_install_showco_service_uses_reccy_controller(self) -> None:
        with TemporaryDirectory() as directory:
            paths = ServicePaths(
                metadata=Path(directory) / 'daemon.json',
                service=Path(directory) / 'showco.service',
                status=Path(directory) / 'status.json',
                log=Path(directory) / 'showco.log',
                control_endpoint=Path(directory) / 'gui.sock',
            )
            controller = mock.Mock()
            controller.status.return_value = StatusResult(installed=True, running=True)
            with (
                mock.patch(
                    'showco.runtime.services.paths.current_platform',
                    return_value=Platform.linux,
                ),
                mock.patch(
                    'showco.runtime.services.controller.service_paths',
                    return_value=paths,
                ),
                mock.patch(
                    'showco.runtime.services.controller.ServiceController',
                    return_value=controller,
                ),
            ):
                result = services.install_showco_service(
                    root=Path('/srv/show-projects'),
                    host='0.0.0.0',
                    port=17352,
                )

        self.assertEqual(result, 0)
        metadata = controller.install.call_args.args[0]
        self.assertEqual(
            metadata.argv[:5], ['run', '--host', '0.0.0.0', '--port', '17352']
        )

    def test_install_showco_service_allows_an_inactive_new_unit(self) -> None:
        controller = mock.Mock()
        controller.status.return_value = StatusResult(installed=True, running=None)
        with (
            mock.patch(
                'showco.runtime.services.paths.current_platform',
                return_value=Platform.linux,
            ),
            mock.patch(
                'showco.runtime.services.controller.ServiceController',
                return_value=controller,
            ),
        ):
            result = services.install_showco_service(root=Path('/srv/show-projects'))

        self.assertEqual(result, 0)

    def test_rehearsal_installs_the_usual_showco_service_on_mac_and_linux(self) -> None:
        for platform in (Platform.macos, Platform.linux):
            with self.subTest(platform=platform):
                controller = mock.Mock()
                controller.status.return_value = StatusResult(
                    installed=True, running=True
                )
                with (
                    mock.patch.object(
                        services.paths, 'current_platform', return_value=platform
                    ),
                    mock.patch.object(
                        services.controller,
                        'ServiceController',
                        return_value=controller,
                    ) as make_controller,
                    mock.patch.object(
                        services.machine_role, 'require_target_machine'
                    ) as guard,
                ):
                    result = services.install_main(
                        [
                            '--root',
                            '/srv/show-projects',
                            '--rehearsal',
                            '--setup',
                            '/music/one',
                            '--setup',
                            '/music/two',
                        ]
                    )

                self.assertEqual(result, 0)
                self.assertEqual(make_controller.call_args.args[0].name, 'showco')
                guard.assert_not_called()
                self.assertEqual(
                    controller.install.call_args.args[0].argv,
                    [
                        'run',
                        '--host',
                        '127.0.0.1',
                        '--port',
                        '17352',
                        '--gui',
                        str(services.gui_schema.DEFAULT_GUI_PATH),
                        '--setup',
                        '/music/one',
                        '--setup',
                        '/music/two',
                        '--rehearsal',
                    ],
                )
                action = (
                    mock.call.stop()
                    if platform == Platform.macos
                    else mock.call.restart()
                )
                calls = controller.mock_calls
                install = next(c for c in calls if c[0] == 'install')
                expected = (
                    [action, install]
                    if platform == Platform.macos
                    else [install, action]
                )
                controller.assert_has_calls(expected)

    def test_invalid_gui_does_not_install_service(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'gui.toml'
            path.write_text('version = 1\n')
            with mock.patch.object(services.ShowcoDaemon, 'install_service') as install:
                with self.assertRaisesRegex(ValueError, 'invalid GUI document'):
                    services.install_showco_service(root=Path(directory), gui=path)
                install.assert_not_called()

    def test_showco_daemon_uses_reccy_service_lifecycle(self) -> None:
        daemon = services.ShowcoDaemon(platform=Platform.linux)

        self.assertEqual(daemon.name, 'showco')

    def test_refreshes_current_recs_service_metadata(self) -> None:
        controller = mock.Mock()
        controller.paths.metadata.read_text.return_value = json.dumps(
            {
                'argv': ['--silent', '--include', 'Mic'],
                'module': 'recs',
                'platform': 'linux',
                'control_endpoint': '/tmp/recs-gui.sock',
            }
        )
        controller.status.return_value = StatusResult(installed=True, running=True)
        registry = mock.Mock()
        registry.controller.return_value = controller
        with mock.patch(
            'showco.runtime.services.service_registry', return_value=registry
        ):
            result = services.refresh_service_definition(
                'recs', executable=Path('/srv/recs/.venv/bin/python')
            )

        self.assertTrue(result.running)
        self.assertEqual(
            controller.install.call_args.args[0].model_dump(),
            {
                'version': 1,
                'argv': ['--silent', '--include', 'Mic'],
                'module': 'recs',
                'platform': 'linux',
                'control_endpoint': '/tmp/recs-gui.sock',
                'event_endpoint': None,
                'executable': Path('/srv/recs/.venv/bin/python'),
            },
        )

    def test_showco_args_omit_streamo_when_disabled(self) -> None:
        arguments = services.showco_args(
            '0.0.0.0',
            17_352,
            None,
            False,
            False,
        )

        self.assertNotIn('--streamo-enabled', arguments)
        self.assertNotIn('--lyte-enabled', arguments)

    def test_showco_args_select_configured_gui(self) -> None:
        arguments = services.showco_args(
            '0.0.0.0',
            17352,
            None,
            False,
            False,
            Path('/home/tom/code/showco/showco/gui-minimal.toml'),
        )

        self.assertEqual(
            arguments[-2:],
            ['--gui', '/home/tom/code/showco/showco/gui-minimal.toml'],
        )

    def test_restart_streamo_service_uses_service_registry(self) -> None:
        registry = mock.Mock()
        registry.controller.return_value.status.return_value = StatusResult(
            installed=True,
            running=True,
        )
        with mock.patch(
            'showco.runtime.services.service_registry', return_value=registry
        ):
            result = services.restart_service('streamo')

        self.assertTrue(result.ok)
        self.assertEqual(result.message, 'streamo restart requested')
        registry.controller.assert_called_once_with('streamo')

    def test_report_service_status_fails_inactive_service(self) -> None:
        registry = mock.Mock()
        registry.report_status.return_value = 1
        with (
            mock.patch(
                'showco.runtime.services.service_registry', return_value=registry
            ),
            mock.patch('showco.runtime.services.machine_role.require_target_machine'),
        ):
            self.assertEqual(services.status_main(['showco']), 1)

        registry.report_status.assert_called_once_with(['showco'])

    def test_recs_service_controller_uses_gui_ipc_error_status(self) -> None:
        with mock.patch(
            'showco.runtime.services.paths.current_platform',
            return_value=Platform.linux,
        ):
            controller = services.service_registry().controller('recs')

        self.assertIs(controller.status_model, services.RecsDaemonStatus)
        self.assertEqual(controller.status_error_attribute, 'gui_ipc_error')


if __name__ == '__main__':
    unittest.main()
