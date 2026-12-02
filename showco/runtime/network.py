"""Observe the Pi's Wi-Fi uplink without changing NetworkManager state."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable

from reccy.runtime import logging

from ..provision.network import split_nmcli_terse_fields
from .models import NetworkStatus

LOGGER = logging.get_logger(__name__)
STATUS_SECONDS = 5.0
COMMAND_SECONDS = 3.0


class ExternalWifi:
    def __init__(
        self,
        run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.run_command = run_command
        self.clock = clock
        self.current: NetworkStatus | None = None
        self.checked_at = float('-inf')
        self.lock = threading.Lock()

    def check_startup(self) -> None:
        if (status := self.status()) is not None and not status.connected:
            LOGGER.warning('%s', status.message)

    def status(self) -> NetworkStatus | None:
        with self.lock:
            if self.clock() - self.checked_at < STATUS_SECONDS:
                return self.current
            deadline = self.clock() + COMMAND_SECONDS
            try:
                self.current = self._observe(deadline)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                self.current = NetworkStatus(
                    message=f'External Wi-Fi check failed: {error}'
                )
            self.checked_at = self.clock()
            return self.current

    def _observe(self, deadline: float) -> NetworkStatus | None:
        active = self._command(
            ['-t', '-f', 'UUID,TYPE,DEVICE,STATE', 'connection', 'show', '--active'],
            deadline,
        )
        hotspots = set()
        for line in active.splitlines():
            fields = split_nmcli_terse_fields(line)
            if len(fields) != 4 or fields[1] not in {'wifi', '802-11-wireless'}:
                continue
            uuid, _, device, state = fields
            if not device:
                continue
            mode = self._command(
                ['-g', '802-11-wireless.mode', 'connection', 'show', 'uuid', uuid],
                deadline,
            ).strip()
            if mode == 'ap':
                hotspots.add(device)
            elif mode == 'infrastructure' and state == 'activated':
                return NetworkStatus(
                    connected=True, message=f'External Wi-Fi connected on {device}'
                )
        devices = self._command(
            ['-t', '-f', 'DEVICE,TYPE', 'device', 'status'], deadline
        )
        if any(
            fields[1:] == ['wifi'] and fields[0] not in hotspots
            for line in devices.splitlines()
            if (fields := split_nmcli_terse_fields(line))
        ):
            return NetworkStatus(message='External Wi-Fi is disconnected')
        return None

    def _command(self, arguments: list[str], deadline: float) -> str:
        command = ['nmcli', *arguments]
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, COMMAND_SECONDS)
        result = self.run_command(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=remaining,
            env={**os.environ, 'LC_ALL': 'C'},
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or 'NetworkManager command failed')
        return result.stdout
