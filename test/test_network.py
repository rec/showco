import subprocess
from unittest.mock import Mock, patch

import pytest

from showco.runtime import gui_schema, models, rehearsal, server, views
from showco.runtime.app import ShowcoApp
from showco.runtime.network import ExternalWifi


class NetworkManager:
    def __init__(self) -> None:
        self.active = 'private:wifi:wlan1:activated\n'
        self.devices = 'wlan0:wifi\nwlan1:wifi\nbr-x18:bridge\n'
        self.now = 0.0

    def run(
        self, command: list[str], **options: object
    ) -> subprocess.CompletedProcess[str]:
        if command[-1] == '--active':
            output = self.active
        elif command[2] == '802-11-wireless.mode':
            output = 'ap\n' if command[-1] == 'private' else 'infrastructure\n'
        elif command[-2:] == ['device', 'status']:
            output = self.devices
        else:
            raise AssertionError(f'Unexpected NetworkManager command: {command}')
        return subprocess.CompletedProcess(command, 0, output, '')

    def clock(self) -> float:
        return self.now


def test_existing_uplink_is_detected_without_managed_profiles() -> None:
    nm = NetworkManager()
    wifi = ExternalWifi(nm.run, nm.clock)
    wifi.check_startup()
    assert wifi.status() == models.NetworkStatus(
        message='External Wi-Fi is disconnected'
    )
    nm.active += 'imager-profile:wifi:wlan0:activating\n'
    nm.now += 6
    assert not wifi.status().connected
    nm.active = nm.active.replace(':activating', ':activated')
    nm.now += 6
    assert wifi.status() == models.NetworkStatus(
        connected=True, message='External Wi-Fi connected on wlan0'
    )
    nm.active = 'private:wifi:wlan1:activated\n'
    nm.now += 6
    assert not wifi.status().connected


def test_hotspot_only_installation_has_no_external_wifi_status() -> None:
    nm = NetworkManager()
    nm.devices = 'wlan1:wifi\nbr-x18:bridge\n'
    assert ExternalWifi(nm.run, nm.clock).status() is None


def test_disconnected_external_wifi_is_visible_in_faults_and_health() -> None:
    nm = NetworkManager()
    app = ShowcoApp(
        rehearsal.RehearsalRecsClient(),
        None,
        rehearsal.RehearsalSystemMonitor(),
        rehearsal.RehearsalMixersMonitor(),
        external_wifi=ExternalWifi(nm.run, nm.clock),
    )
    status = app.status()
    fault = next(f for f in status.active_faults if f.name == 'External Wi-Fi')
    assert 'disconnected' in fault.message
    assert not status.readiness.ready
    html = views.configured_page(gui_schema.current_gui().page('health'), status)
    assert 'External Wi-Fi is disconnected' in html


@pytest.mark.parametrize(
    'failure',
    [FileNotFoundError('nmcli missing'), subprocess.TimeoutExpired(['nmcli'], 3)],
)
def test_network_manager_failure_is_reported(failure: Exception) -> None:
    wifi = ExternalWifi(Mock(side_effect=failure))
    assert not wifi.status().connected
    assert 'External Wi-Fi check failed' in wifi.status().message


def test_server_checks_startup_network_without_blocking_on_failure() -> None:
    wifi = Mock(spec=ExternalWifi)
    wifi.status.return_value = models.NetworkStatus(message='venue unavailable')
    with patch.object(server, 'ShowcoServer'):
        result = server.make_server(
            'localhost',
            0,
            recs=rehearsal.RehearsalRecsClient(),
            system=rehearsal.RehearsalSystemMonitor(),
            external_wifi=wifi,
        )
    wifi.check_startup.assert_called_once_with()
    assert result.app.status().network.message == 'venue unavailable'
