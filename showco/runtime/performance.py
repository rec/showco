from pathlib import Path

from pydantic import BaseModel
from reccy.configuration import settings


class PerformanceState(BaseModel, frozen=True):
    locked: bool


class PerformanceLock:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.error: str | None = None
        self.locked = False
        if path is not None:
            try:
                self.locked = PerformanceState.model_validate(
                    settings.read(path)
                ).locked
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                self.locked = True
                self.error = (
                    f'Cannot read performance lock; protected actions blocked: {error}'
                )

    def set(self, locked: bool) -> None:
        if self.path is not None:
            settings.write_json_model(self.path, PerformanceState(locked=locked))
        self.locked = locked
        self.error = None


PROTECTED_ACTIONS = {
    'people-assign',
    'people-mute',
    'people-profile',
    'people-stereo',
    'setlist-save',
    'lighting-save',
    'soundcheck-begin',
    'soundcheck-check',
    'soundcheck-start-recording',
    'soundcheck-pause-recording',
    'soundcheck-lights',
    'recovery-restart',
    'cable-test',
    'lyte-test',
    'recs-calibrate',
    'recs-shutdown',
    'recs-new-session',
    'recs-track-name',
    'recs-musician-add',
    'recs-musician-edit',
    'recs-set-stereo',
    'recs-set-attr',
    'recs-set-noise-floor',
    'recs-key-label',
    'recs-reload-profiles',
    'music-setup',
    'music-record',
    'music-teardown',
    'music-restart',
    'music-stop',
    'music-close-cancel',
    'music-close-finish',
    'streamo-start',
    'streamo-restart',
}
