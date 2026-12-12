from pathlib import Path
from typing import TYPE_CHECKING

from showco.provision.config import Config
from showco.runtime.music import MusicConfig

if TYPE_CHECKING:
    from reccy.pytest_plugin import SampleConfigRegression

SAMPLES = Path(__file__).with_suffix('')


def test_sample_config(sample_config_regression: 'SampleConfigRegression') -> None:
    sample_config_regression(Config, path=SAMPLES / 'sample-config.toml')


def test_sample_music_config(
    sample_config_regression: 'SampleConfigRegression',
) -> None:
    sample_config_regression(MusicConfig, path=SAMPLES / 'sample-music-config.toml')
