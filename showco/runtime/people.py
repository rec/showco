from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager

from pydantic import BaseModel
from reccy.entities import Musician
from recs.musicians import SourceMusician

from ..x18.cable_test import OscControl
from . import models
from .recs import RecsClient
from .recs_channels import DeviceInventory


class PeopleTrack(BaseModel, frozen=True):
    channels: list[int]
    musician: str = ''
    instrument: str = ''
    muted: bool | None = None
    stereo: bool = False
    stereo_editable: bool = False
    link_mismatch: bool = False


class PeopleDevice(BaseModel, frozen=True):
    name: str
    source: str
    online: bool
    tracks: list[PeopleTrack]


class PeopleStatus(BaseModel, frozen=True):
    devices: list[PeopleDevice]
    musicians: dict[str, Musician]
    error: str = ''


class People:
    def __init__(
        self,
        recs: RecsClient,
        devices: DeviceInventory,
        x18: Callable[[], AbstractContextManager[OscControl]] | None = None,
    ) -> None:
        self.recs = recs
        self.devices = devices
        self.x18 = x18

    def status(self) -> PeopleStatus:
        recs = self.recs.status()
        devices = self.devices.devices(recs)
        musicians = self.recs.musicians()
        result = []
        for name, device in devices.items():
            source = device.name if device else name
            online = bool(device and device.online)
            count = device.channels if device else 0
            selectors = self.devices.mixers.get(name, [source])
            x18 = 'X18' in selectors
            tracks = [c.channels for c in recs.channels if c.source_key == source]
            pairs: dict[int, bool] = {}
            mutes: dict[int, bool] = {}
            if x18 and online and self.x18 is not None:
                try:
                    with self.x18() as osc:
                        for channel in range(1, count + 1):
                            if channel <= 18:
                                mutes[channel] = not _switch(
                                    osc, f'{_strip(channel)}/mix/on'
                                )
                            if channel < count and channel in range(1, 16, 2):
                                pairs[channel] = _switch(osc, _link(channel))
                except (OSError, ValueError):
                    pass
            fixed = {17} if x18 else {5, 7} if 'FLOW 8' in selectors else set()
            groups = {t[0]: t for t in tracks if len(t) == 2 and t[-1] <= count}
            groups.update({c: [c, c + 1] for c in fixed if c < count})
            result.append(
                PeopleDevice(
                    name=name,
                    source=source,
                    online=online,
                    tracks=[
                        self._track(
                            g, recs.channel_musicians.get(source, []), mutes, pairs
                        )
                        for g in _groups(count, groups)
                    ],
                )
            )
        return PeopleStatus(
            devices=result,
            musicians=musicians if isinstance(musicians, dict) else {},
            error=musicians.message
            if isinstance(musicians, models.ActionResult)
            else '',
        )

    def act(self, form: dict[str, str]) -> models.ActionResult:
        action = form['action']
        state = self.status()
        if state.error:
            raise ValueError(state.error)
        if action == 'people-profile':
            return self._profile(form, state)
        if action not in {'people-assign', 'people-mute', 'people-stereo'}:
            raise ValueError('Unknown People action')
        device = next(
            (d for d in state.devices if d.source == form.get('source')), None
        )
        if device is None or not device.online:
            raise ValueError('Input device is offline')
        channels = [int(c) for c in form.get('channels', '').split(',')]
        track = next((t for t in device.tracks if t.channels == channels), None)
        if track is None:
            raise ValueError('Track layout changed. Review the current Channels rows.')
        if action == 'people-assign':
            return self._assign(form, state, device, track)
        if self.x18 is None or 'X18' not in self.devices.mixers.get(
            device.name, [device.source]
        ):
            raise ValueError('Mixer control unavailable')
        with self.x18() as osc:
            if action == 'people-mute':
                if track.muted is None:
                    raise ValueError('Mixer mute status unavailable')
                if form.get('muted') not in {'true', 'false'}:
                    raise ValueError('Choose a mute state')
                muted = form['muted'] == 'true'
                for channel in dict.fromkeys(_strip(c) for c in channels):
                    _set_switch(osc, f'{channel}/mix/on', not muted)
                return models.ActionResult(ok=True, message='Mute saved')
            return self._stereo(osc, device, track, form.get('on') == 'true')

    @staticmethod
    def _track(
        group: list[int],
        assignments: list[SourceMusician],
        mutes: dict[int, bool],
        pairs: dict[int, bool],
    ) -> PeopleTrack:
        assignment = next((a for a in assignments if group[0] in a.channels), None)
        return PeopleTrack(
            channels=group,
            musician=assignment.musician if assignment else '',
            instrument=(assignment.instrument or '') if assignment else '',
            muted=mutes.get(group[0]),
            stereo=len(group) == 2,
            stereo_editable=group[0] in pairs,
            link_mismatch=group[0] in pairs and pairs[group[0]] != (len(group) == 2),
        )

    def _profile(
        self, form: dict[str, str], state: PeopleStatus
    ) -> models.ActionResult:
        key = form.get('musician', '')
        previous = state.musicians.get(key)
        if previous is None:
            raise ValueError(f'Unknown musician: {key}')
        values: dict[str, object] = previous.model_dump()
        name = form.get('name', key).strip()
        if not name:
            raise ValueError('Enter a musician name')
        if any(
            m.name != key and m.name.casefold() == name.casefold()
            for m in state.musicians.values()
        ):
            raise ValueError(f'Musician already exists: {name}')
        values['name'] = name
        if 'who' in form:
            values['who'] = form['who']
        if 'instruments' in form:
            values['instruments'] = list(
                dict.fromkeys(
                    i.strip()
                    for i in re.split(r'[;,\r\n]+', form['instruments'])
                    if i.strip()
                )
            )
        musician = Musician.model_validate(values)
        result = self.recs.save_musician_profile(musician, previous_name=key)
        if result.ok and name != key:
            for device in state.devices:
                for track in device.tracks:
                    if track.musician == key:
                        result = self._label(
                            result, device, track, name, track.instrument
                        )
        return result

    def _assign(
        self,
        form: dict[str, str],
        state: PeopleStatus,
        device: PeopleDevice,
        track: PeopleTrack,
    ) -> models.ActionResult:
        name = form.get('name', '').strip()
        instrument = form.get('instrument', '').strip()
        if (
            form.get('previous_name', track.musician) != track.musician
            or form.get('previous_instrument', track.instrument) != track.instrument
        ):
            raise ValueError('Assignment changed. Review the current track.')
        if not name:
            if not track.musician:
                return models.ActionResult(ok=True, message='Track is unassigned')
            result = self.recs.unassign_musician(
                device.source, track.channels, track.musician
            )
        else:
            musician = next(
                (
                    m
                    for m in state.musicians.values()
                    if m.name.casefold() == name.casefold()
                ),
                None,
            )
            new_profile = musician is None
            if musician is None:
                musician = Musician(name=name)
                if not (created := self.recs.save_musician_profile(musician)).ok:
                    return created
            name = musician.name
            result = self.recs.assign_musician(
                device.source, track.channels, musician.name, instrument, operator=True
            )
            if new_profile and not result.ok:
                return models.ActionResult(
                    ok=False, message=f'Created {name}. Assignment: {result.message}'
                )
        if result.ok:
            return self._label(result, device, track, name, instrument)
        return result

    def _label(
        self,
        result: models.ActionResult,
        device: PeopleDevice,
        track: PeopleTrack,
        name: str,
        instrument: str,
    ) -> models.ActionResult:
        if (
            self.x18 is not None
            and 'X18' in self.devices.mixers.get(device.name, [device.source])
            and device.online
        ):
            label = ' '.join(v for v in (name, instrument) if v)[:12]
            for channel in track.channels:
                if channel > 16:
                    continue
                path = f'{_strip(channel)}/config/name'
                for attempt in range(2):
                    try:
                        with self.x18() as osc:
                            osc.set(path, label)
                            if osc.query(path) != label:
                                raise ValueError('label not confirmed')
                        break
                    except (OSError, ValueError) as error:
                        if attempt:
                            result = models.ActionResult(
                                ok=True,
                                message=(
                                    f'{result.message}. X18 label {channel}: {error}'
                                ),
                            )
        return result

    def _stereo(
        self, osc: OscControl, device: PeopleDevice, track: PeopleTrack, enabled: bool
    ) -> models.ActionResult:
        if not track.stereo_editable:
            raise ValueError('This mixer pair cannot be changed')
        first = track.channels[0]
        pair = [first, first + 1]
        recorder = self.recs.status()
        tracks = [
            c.channels for c in recorder.channels if c.source_key == device.source
        ]
        if enabled and pair not in tracks and not all([c] in tracks for c in pair):
            raise ValueError('Split the overlapping recording track first')
        existing = recorder.channel_musicians.get(device.source, [])
        assigned = {c for a in existing for c in a.channels}
        if enabled and pair[1] in assigned and first not in assigned:
            raise ValueError('Move the assignment to the first channel before joining')
        if (
            enabled
            and len(
                {
                    (a.musician, a.instrument)
                    for a in existing
                    if any(c in pair for c in a.channels)
                }
            )
            > 1
        ):
            raise ValueError('Clear one of the different assignments before joining')
        path = _link(first)
        try:
            _set_switch(osc, path, enabled)
        except (OSError, ValueError):
            if _switch(osc, path) != enabled:
                raise
        if (pair in tracks) != enabled:
            result = self.recs.set_stereo(
                device.source, pair if not enabled else [first]
            )
            if not result.ok:
                self.recs.snapshot_client.invalidate()
                fresh = self.recs.status()
                actual = [
                    c.channels for c in fresh.channels if c.source_key == device.source
                ]
                if (
                    fresh.service.state != 'connected'
                    or not fresh.snapshot_available
                    or (
                        pair not in actual
                        if enabled
                        else not all([c] in actual for c in pair)
                    )
                    or _switch(osc, path) != enabled
                ):
                    return models.ActionResult(
                        ok=False,
                        message=f'Check stereo link and recs tracks. {result.message}',
                    )
        return models.ActionResult(ok=True, message='Stereo saved')


def _groups(count: int, pairs: dict[int, list[int]]) -> list[list[int]]:
    groups = []
    channel = 1
    while channel <= count:
        group = pairs.get(channel, [channel])
        groups.append(group)
        channel = group[-1] + 1
    return groups


def _strip(channel: int) -> str:
    return f'/ch/{channel:02d}' if channel <= 16 else '/rtn/aux'


def _link(channel: int) -> str:
    return f'/config/chlink/{channel}-{channel + 1}'


def _switch(osc: OscControl, path: str) -> bool:
    value = osc.query(path)
    if value not in (0, 1):
        raise ValueError(f'Cannot read mixer switch {path}')
    return bool(value)


def _set_switch(osc: OscControl, path: str, enabled: bool) -> None:
    osc.set(path, int(enabled))
    if _switch(osc, path) != enabled:
        raise ValueError(f'Mixer did not confirm {path}')
