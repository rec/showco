"""Main controls, show markers and exclusive ownership of the live publisher."""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable

from reccy.runtime import logging
from streamo.twitch_transport import STARTUP_SECONDS

from ..streamo.client import ACTIVE_STREAM_STATES, StreamoClient
from ..x18.cable_test import CableTester
from . import models, music, twitch
from .recs import RecsClient

LOGGER = logging.get_logger(__name__)
RETRY_DELAYS = (0.2, 1.0, 2.0)
POLL_SECONDS = 0.1


class ShowController:
    def __init__(
        self,
        recs: RecsClient,
        streamo: StreamoClient | None,
        controller: music.MusicController | None,
        recovery: twitch.TwitchRecovery,
        readiness: twitch.TwitchReadiness | None,
        launch: Callable[[int], models.ActionResult],
        streamo_stop: Callable[[], models.ActionResult],
        poweroff: Callable[[], None],
        cable_tester: CableTester | None,
    ) -> None:
        self.recs = recs
        self.streamo = streamo
        self.music = controller
        self.twitch = recovery
        self.readiness = readiness
        self.launch = launch
        self.streamo_stop = streamo_stop
        self.poweroff = poweroff
        self.cable_tester = cable_tester
        # The intent lock never waits for the hardware lock. Cancellation must
        # be visible while a fade, marker or service restart is still pending.
        self.intent = threading.Lock()
        self.outputs = threading.Lock()
        self.publisher = threading.Lock()
        self.wakeup = threading.Event()
        self.show_open = False
        self.publish_requested = False
        self.stopping = False
        self.shutting_down = False
        self.recorder_paused = False
        self.reconnecting = False
        self.status_unknown = False
        self.error: str | None = None

    def suspend(self) -> None:
        """A stream-only stop leaves the show marker open for a later restart."""
        with self.intent:
            if not self.stopping:
                self._cancel()

    def act(self, action: str) -> models.ActionResult:
        if action == 'show-start':
            return self._start()
        shutdown = action == 'show-shutdown'
        with self.intent:
            if self.shutting_down:
                return models.ActionResult(ok=True, message='Shutdown in progress')
            if self.stopping and not shutdown:
                return models.ActionResult(ok=True, message='Show is stopping')
            self.shutting_down = shutdown
            self.stopping = True
            reconnecting = self.reconnecting
            self._cancel()
            generation = self.twitch.generation
            if self.cable_tester:
                self.cable_tester.cancelled.set()
        accepted = False
        try:
            with self.outputs:
                if generation != self.twitch.generation and not shutdown:
                    return models.ActionResult(ok=True, message='Stop superseded')
                was_open = self.show_open
                self.show_open = False
                if shutdown:
                    result = self._shutdown()
                    accepted = result.ok
                    return result
                marker = (
                    self.recs.action('mark', label='Show end') if was_open else None
                )
                if generation != self.twitch.generation:
                    return models.ActionResult(ok=True, message='Stop superseded')
                return self._end(was_open, reconnecting, marker)
        finally:
            with self.intent:
                if shutdown and not accepted:
                    self.shutting_down = False
                    self.recorder_paused = False
                if not self.shutting_down:
                    self.stopping = False

    def _cancel(self) -> None:
        self.twitch.cancel()
        self.wakeup.set()
        self.publish_requested = False
        self.reconnecting = False
        self.error = None

    def _shutdown(self) -> models.ActionResult:
        if self.streamo is not None:
            self.streamo_stop()
        before = self.recs.status()
        paused = self.recs.pause_recording()
        self.recs.snapshot_client.invalidate()
        if isinstance(paused, bool):
            self.recorder_paused = True
        else:
            LOGGER.warning('Cannot confirm recording stopped: %s', paused.message)
        shutdown = (
            self.music.stop()
            if self.music is not None
            else music.request_poweroff(self.poweroff)
        )
        if shutdown.ok:
            return shutdown
        self.recs.snapshot_client.invalidate()
        current = self.recs.status()
        if current.service.state != 'connected' or not current.snapshot_available:
            detail = 'Recording status unavailable'
        elif not current.paused:
            detail = 'Recording enabled'
        elif (
            paused is True
            and not shutdown.unconfirmed
            and before.service.state == 'connected'
            and before.snapshot_available
            and before.instance_token
            and before.session_directory
            and current.instance_token == before.instance_token
            and current.session_directory == before.session_directory
        ):
            resumed = self.recs.action('resume_recording')
            self.recs.snapshot_client.invalidate()
            detail = (
                'Recording resumed'
                if resumed.ok
                else f'Resume failed: {resumed.message}'
            )
        else:
            detail = 'Recording paused'
        return models.ActionResult(ok=False, message=f'{shutdown.message}. {detail}')

    def _end(
        self, was_open: bool, reconnecting: bool, marker: models.ActionResult | None
    ) -> models.ActionResult:
        if self.music is not None:
            if not was_open and self.music.status().mode == 'closing':
                return models.ActionResult(
                    ok=True, message='Closing credits are running'
                )
            publisher = self.streamo.status() if self.streamo is not None else None
            disconnected = (
                publisher is not None
                and not publisher.closing_in_progress
                and publisher.stream_state not in ACTIVE_STREAM_STATES
            )
            stopped = (reconnecting or disconnected) and self.streamo_stop().ok
            result = self.music.teardown(broadcast_stopped=stopped)
        elif self.streamo is not None:
            result = self.streamo_stop()
        else:
            result = models.ActionResult(ok=True, message='Show stopped')
        if marker is not None and not marker.ok:
            return models.ActionResult(
                ok=False,
                message=f'{result.message}. Show end marker: {marker.message}',
            )
        return result

    def _start(self) -> models.ActionResult:
        with self.intent:
            if self.stopping or self.shutting_down or self.twitch.stop_lock.locked():
                return models.ActionResult(ok=False, message='Show is stopping')
            if self.streamo is None:
                return models.ActionResult(ok=False, message='streamO is disabled')
            if self.publish_requested:
                if self.reconnecting:
                    self.wakeup.set()
                    return models.ActionResult(
                        ok=True,
                        message='Checking Twitch status'
                        if self.status_unknown
                        else 'Retry requested',
                    )
                return models.ActionResult(ok=True, message='Show already started')
            self.publish_requested = True
            self.status_unknown = False
            self.error = None
            self.wakeup.clear()
            generation = self.twitch.generation
            if self.cable_tester:
                self.cable_tester.cancelled.set()
        started = False
        marker = None
        try:
            with self.outputs:
                if generation != self.twitch.generation:
                    return models.ActionResult(ok=False, message='Show start canceled')
                if self.music is not None and self.music.status().mode != 'record':
                    prepared = self.music.begin_show()
                    if not prepared.ok:
                        return prepared
                if generation != self.twitch.generation:
                    return models.ActionResult(ok=False, message='Show start canceled')
                if not self.show_open:
                    marker = self.recs.action('mark', label='Show start')
                    self.show_open = True
                with self.intent:
                    if generation != self.twitch.generation:
                        return models.ActionResult(
                            ok=False, message='Show start canceled'
                        )
                    try:
                        threading.Thread(
                            target=self._worker,
                            args=(generation,),
                            daemon=True,
                            name='showco-show-publisher',
                        ).start()
                    except RuntimeError as error:
                        self.error = f'Cannot start publisher: {error}'
                        return models.ActionResult(ok=False, message=self.error)
                    started = True
        finally:
            if not started:
                with self.intent:
                    if generation == self.twitch.generation:
                        self.publish_requested = False
        if marker is not None and not marker.ok:
            return models.ActionResult(
                ok=False, message=f'Starting Twitch. Marker: {marker.message}'
            )
        return models.ActionResult(ok=True, message='Starting show')

    def _worker(self, generation: int) -> None:
        failure = 'Publisher worker stopped'
        try:
            with self.publisher:
                self._publish(generation)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            failure = f'Publisher worker stopped: {error}'
            LOGGER.error('%s', failure)
        finally:
            with self.intent:
                if generation == self.twitch.generation:
                    self._cancel()
                    self.error = failure

    def _publish(self, generation: int) -> None:
        assert self.streamo is not None
        retries = 0
        due = 0.0
        starting_until = 0.0
        first = True
        while generation == self.twitch.generation:
            status = self.streamo.status()
            now = time.monotonic()
            with self.intent:
                if generation != self.twitch.generation:
                    return
                manual = self.wakeup.is_set()
                self.wakeup.clear()
                launch = False
                if self.status_unknown:
                    self.error = None
                    self.status_unknown = False
                if status.ffmpeg_alive and status.stream_state in {
                    'streaming',
                    'muted',
                }:
                    first = False
                    retries = 0
                    due = 0.0
                    starting_until = 0.0
                    self.reconnecting = False
                    self.error = None
                elif status.toggle_starts_stream or status.stream_state in {
                    'starting',
                    'publishing',
                }:
                    self.reconnecting = not first or not status.toggle_starts_stream
                    if not status.toggle_starts_stream:
                        if not starting_until:
                            starting_until = now + RETRY_DELAYS[-1]
                        launch = manual or now >= starting_until
                    else:
                        launch = manual or now >= due
                else:
                    self.reconnecting = True
                    self.status_unknown = True
                    self.error = 'Twitch status unavailable'
            if launch:
                delay = RETRY_DELAYS[min(retries, len(RETRY_DELAYS) - 1)]
                timeout = (
                    RETRY_DELAYS[0] if manual else STARTUP_SECONDS if first else delay
                )
                due = now + delay
                starting_until = now + timeout
                retries += 1
                first = False
                self._attempt(generation, timeout)
            remaining = due - time.monotonic()
            self.wakeup.wait(
                min(POLL_SECONDS, remaining) if remaining > 0 else POLL_SECONDS
            )

    def _attempt(self, generation: int, timeout: float) -> None:
        try:
            digest = self.readiness.config_digest() if self.readiness else None
            if not self.twitch.authorize(
                twitch.PublisherGrant(retry_after=0),
                generation,
                digest,
                startup_timeout=timeout,
            ):
                return
            result = self.launch(generation)
            if result.ok:
                return
            message = result.message
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            message = str(error)
        with self.intent:
            if generation == self.twitch.generation:
                self.error = message
                LOGGER.warning('Show publisher: %s', message)
