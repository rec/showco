from __future__ import annotations

import json
import os
import shlex
import subprocess
import tomllib
from pathlib import Path
from shutil import which
from unittest import mock

import pytest
from provision_helpers import make_config, values

from showco.deployment.update import install_recs_service
from showco.provision import config, media, provision, script


def test_provisioning_transfers_only_streamo_publish_credentials() -> None:
    configuration = make_config(
        values(
            stream={
                'enabled': True,
                'stream_key': 'test-key',
                'client_id': 'test-client',
                'access_token': 'test-token',
                'client_secret': 'keep-local',
            }
        )
    )
    assignments = shlex.split(script.remote_command(configuration, '/tmp/provision.sh'))
    payload = next(
        a.split('=', 1)[1]
        for a in assignments
        if a.startswith('SHOWCO_STREAM_SETTINGS=')
    )
    assert json.loads(payload) == {
        'stream_key': 'test-key',
        'client_id': 'test-client',
        'access_token': 'test-token',
    }
    with mock.patch('showco.provision.media.ssh.run_ssh') as run:
        media.configure_stream_media(configuration, expected_fingerprint='a' * 64)
    command = run.call_args.args[1]
    assert 'SHOWCO_STREAM_SETTINGS=' in command
    assert 'test-token' in command
    assert 'keep-local' not in command
    assert command.index('flock -n 9') < command.index('provisioning state changed')
    assert command.index('provisioning state changed') < command.index(
        'SHOWCO_STREAM_SETTINGS='
    )


def test_target_media_configuration_applies_publish_credentials(tmp_path: Path) -> None:
    target = tmp_path / 'config.toml'
    settings = {
        'stream_key': 'test-key',
        'client_id': 'test-client',
        'access_token': 'test-token',
    }
    with (
        mock.patch('sys.argv', ['media', '--config', str(target)]),
        mock.patch.dict('os.environ', {'SHOWCO_STREAM_SETTINGS': json.dumps(settings)}),
    ):
        media.main()
    value = tomllib.loads(target.read_text())['streaming_service']
    assert value['service'] == 'twitch'
    assert value['ingest']['stream_key'] == 'test-key'
    assert value['client_id'] == 'test-client'
    assert value['access_token'] == 'test-token'


@pytest.mark.parametrize(
    'old_input',
    [
        'device_name = "X18"\nchannel = 17\nsample_rate = 48000\n',
        '[recs_input]\nsource = "old"\nchannels = [17, 18]\ndaemon = true\n',
        'recs_input = { source = "old", channels = [17, 18], daemon = true }\n',
    ],
)
def test_stream_input_uses_recs_and_preserves_media_and_credentials(
    old_input: str,
) -> None:
    original = (
        'video = "movie.mp4"\n# Keep operator notes\n'
        + old_input
        + '[streaming_service.ingest]\nstream_key = "private-test-key"\n'
        + '[streaming_service.encoding.audio]\nsample_rate = 48000\n'
    )
    source = 'X18: USB Audio (hw:3,0)'
    updated = media.stream_media_configuration(original, [], recs_source=source)
    parsed = tomllib.loads(updated)
    assert parsed['recs_input'] == {
        'daemon': True,
        'source': source,
        'channels': [17, 18],
    }
    assert not {'device_name', 'channel', 'sample_rate'} & parsed.keys()
    assert parsed['video'] == 'movie.mp4'
    assert parsed['streaming_service']['ingest']['stream_key'] == 'private-test-key'
    assert parsed['streaming_service']['encoding']['audio']['sample_rate'] == 48000
    assert '# Keep operator notes' in updated
    assert media.stream_media_configuration(updated, [], recs_source=source) == updated


def test_existing_stereo_pair_is_kept_when_switching_to_recs() -> None:
    parsed = tomllib.loads(
        media.stream_media_configuration(
            'channel = 5\n', [], recs_source='X18: USB Audio (hw:0,0)'
        )
    )
    assert parsed['recs_input']['channels'] == [5, 6]


def test_forwarding_resolves_exact_source_and_rejects_ambiguity() -> None:
    for names, expected in (
        (['FLOW 8', 'X18: USB Audio (hw:3,0)'], 'X18: USB Audio (hw:3,0)'),
        (['X18 one', 'X18 two'], None),
    ):
        with mock.patch('showco.provision.media.RecsControlClient') as client:
            client.return_value.call.return_value = {
                'devices': [{'name': n} for n in names]
            }
            if expected:
                assert media.forwarded_audio_source(['X18']) == expected
            else:
                with pytest.raises(ValueError, match='Ambiguous'):
                    media.forwarded_audio_source(['X18'])


def test_missing_forwarding_source_fails_without_opening_hardware() -> None:
    with (
        mock.patch('showco.provision.media.RecsControlClient') as client,
        mock.patch('showco.provision.media.time.monotonic', side_effect=[0, 31]),
    ):
        client.return_value.call.return_value = {'devices': []}
        with pytest.raises(ValueError, match='no matching device'):
            media.forwarded_audio_source(['X18'])


def test_provisioning_enables_forwarding_for_streaming_x18() -> None:
    configuration = make_config(values(stream={'enabled': True}))
    args = media.streamo_arguments(configuration)
    assert args.count('--recs-device') == 1
    assert args[-2:] == ['--recs-device', 'X18']
    assert 'RECS_FORWARD_AUDIO=true' in script.remote_command(
        configuration, '/tmp/provision.sh'
    )
    command = script.REMOTE_SCRIPT
    assert command.index('  install_recs_service\n') < command.index(
        '  configure_streamo_media\n'
    )
    runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
    install_recs_service(Path('/code'), configuration, runner)
    command = runner.call_args.args[0][-1]
    assert '--forward-audio' in command
    assert 'UMask=0077' in command
    assert 'install -d -m 700 /home/tom/.local/state/recs' in command


def test_media_selections_persist_and_only_specified_categories_are_replaced(
    tmp_path: Path,
) -> None:
    photos = tmp_path / 'photos'
    photos.mkdir()
    other = tmp_path / 'more photos'
    other.mkdir()
    audio = tmp_path / 'intro.flac'
    audio.touch()
    movie = tmp_path / "performer's movie.mp4"
    movie.touch()
    teardown = tmp_path / 'exit'
    teardown.mkdir()
    path = tmp_path / 'config.toml'
    path.write_text('# public configuration\n')
    options = provision.DeployOptions(
        config_path=path,
        photos=[photos, other],
        audio=[audio],
        teardown=[teardown],
        movie=movie,
    )
    with (
        mock.patch(
            'showco.provision.provision.config.load_values', return_value=values()
        ),
        mock.patch('showco.provision.provision.validate_config'),
        mock.patch('showco.provision.provision.gui_schema.load_gui'),
    ):
        resolved = provision.resolved_config(options)
    media.save_sources(path, resolved.media)
    saved = config.Media.model_validate(
        tomllib.loads(path.with_name('media.toml').read_text())
    )
    assert saved.photos == [photos, other]
    assert saved.audio == [audio]
    assert saved.teardown == [teardown]
    assert saved.movie == movie
    assert path.read_text() == '# public configuration\n'
    root = (
        Path('/home/tom/.local/share/showco/media/versions')
        / resolved.media_package.version
    )
    assert resolved.audio == [root / 'audio/000/intro.flac']
    assert resolved.setup == []
    assert resolved.teardown == [root / 'teardown/000']
    again = media.resolve_sources(path, provision.DeployOptions(photos=[other]))
    assert again.photos == [other]
    assert again.audio == [audio]
    assert again.teardown == [teardown]
    assert again.movie == movie
    assert media.resolve_sources(path, provision.DeployOptions()) == saved
    assignments = shlex.split(script.remote_command(resolved, '/tmp/provision.sh'))
    photos_arg = next(
        a for a in assignments if a.startswith('SHOWCO_STREAM_MEDIA_ARGS=')
    )
    assert shlex.split(photos_arg.partition('=')[2]) == [
        '--photos',
        str(root / 'photos/000'),
        '--photos',
        str(root / 'photos/001'),
        '--movie',
        str(root / 'movie/000' / movie.name),
    ]


def test_saved_relative_media_paths_are_relative_to_the_media_file(
    tmp_path: Path,
) -> None:
    (tmp_path / 'photos').mkdir()
    (tmp_path / 'media.toml').write_text('photos = ["photos"]\n')
    result = media.resolve_sources(tmp_path / 'config.toml', provision.DeployOptions())
    assert result.photos == [tmp_path / 'photos']


@pytest.mark.parametrize('kind', ['photos', 'audio', 'setup', 'teardown'])
def test_missing_local_media_is_reported_before_copying(
    tmp_path: Path, kind: str
) -> None:
    options = provision.DeployOptions.model_validate({kind: [tmp_path / 'missing']})
    with pytest.raises(SystemExit, match='does not exist'):
        media.resolve_sources(tmp_path / 'config.toml', options)


def test_scores_must_remain_usable_after_copying(tmp_path: Path) -> None:
    directory = tmp_path / 'playlist'
    directory.mkdir()
    (directory / 'one.flac').touch()
    score = directory / 'score.toml'
    score.write_text('files = ["one.flac"]\nshuffle = true\n')
    options = provision.DeployOptions(teardown=[directory])
    assert media.resolve_sources(tmp_path / 'config.toml', options).teardown == [
        directory
    ]
    score.write_text('files = ["../outside.flac"]\n')
    with pytest.raises(SystemExit, match='relative paths inside'):
        media.resolve_sources(tmp_path / 'config.toml', options)


def test_photo_settings_preserve_other_values_and_valid_weights() -> None:
    original = '''# Keep the operator's configuration
image_dir = [
    "/old/photos",
]
image_dir_weights = [3]
image_interval = 45.0
stream_title = """A multiline title
image_dir = a line of title text
[not.a.table]
"""
[streaming_service]
service = "twitch"
stream_key = "example-secret-do-not-print"
'''
    photos = [Path('/new/photos'), Path('/new/more')]
    updated = media.stream_media_configuration(original, photos)
    expected = tomllib.loads(original)
    expected['image_dir'] = [str(p) for p in photos]
    assert tomllib.loads(updated) == expected
    assert '# Keep the operator' in updated
    assert media.stream_media_configuration(updated, photos) == updated


def test_photos_enable_disabled_overlays_and_reset_incompatible_weights() -> None:
    updated = media.stream_media_configuration(
        'image_dir_weights = [4, 3, 2, 1]\nimage_interval = 0\n',
        [Path('/photos/a'), Path('/photos/b')],
    )
    values = tomllib.loads(updated)
    assert values == {
        'image_dir': ['/photos/a', '/photos/b'],
        'image_dir_weights': [2, 1],
        'image_interval': 30.0,
    }


@pytest.mark.parametrize(
    ('rsync_probe_status', 'progress_flag'),
    [(0, '--info=progress2'), (1, '--progress')],
)
@pytest.mark.parametrize('offline', [False, True])
def test_media_transfer_keeps_sources_separate_and_preserves_streamo_inbox(
    tmp_path: Path,
    rsync_probe_status: int,
    progress_flag: str,
    offline: bool,
) -> None:
    photos = tmp_path / "performer's photos"
    photos.mkdir()
    audio = tmp_path / 'song with spaces.flac'
    audio.touch()
    configuration = make_config(values(), port=2200).model_copy(
        update={
            'media': config.Media(photos=[photos], teardown=[audio]),
            'verify_media': True,
        }
    )
    operations = mock.Mock()
    with (
        mock.patch(
            'showco.provision.ssh.capture_ssh', side_effect=['', 'Avail\n10000000', '']
        ),
        mock.patch('showco.provision.ssh.run_ssh') as remote,
        mock.patch('showco.provision.ssh.run_command') as copy,
        mock.patch('showco.provision.media.which', return_value='/usr/bin/rsync'),
        mock.patch('sys.stdout.isatty', return_value=True),
        mock.patch('showco.provision.media.run') as probe,
    ):
        operations.attach_mock(remote, 'remote')
        operations.attach_mock(copy, 'copy')
        probe.return_value.returncode = rsync_probe_status
        media.synchronize(configuration, offline=offline)
    assert [c[0] for c in operations.mock_calls] == [
        'remote',
        'remote',
        'copy',
        'remote',
        'remote',
    ]
    preparation = shlex.split(remote.call_args_list[1].args[1])
    assert ('apt-get' not in remote.call_args_list[0].args[1]) is offline
    assert preparation[:-1] == ['mkdir', '--']
    assert '/media/versions/.staging-' in preparation[-1]
    command = copy.call_args.args[0]
    assert copy.call_count == 1
    assert copy.call_args.kwargs['stream_output'] is True
    assert progress_flag in command
    assert '--delete' not in command
    assert '/media/versions/.staging-' in command[-1]
    assert shlex.split(command[command.index('-e') + 1])[-2:] == [
        '-p',
        '2200',
    ]
    publication = remote.call_args_list[-2].args[1]
    assert 'sha256sum --strict -c SHA256SUMS' in publication
    assert 'mv -T -n' in publication
    assert configuration.media_package.version in publication
    assert '/media/photos/000/incoming' in publication
    assert publication.index('/media/photos/000/incoming') < publication.index(
        'mv -T -n'
    )
    cleanup = shlex.split(remote.call_args.args[1])
    assert cleanup == ['rm', '-rf', '--one-file-system', '--', preparation[-1]]


def test_insufficient_space_keeps_existing_media_and_skips_upload(
    tmp_path: Path,
) -> None:
    movie = tmp_path / 'movie.mp4'
    movie.write_bytes(b'new movie')
    configuration = make_config(values()).model_copy(
        update={'media': config.Media(movie=movie)}
    )
    with (
        mock.patch(
            'showco.provision.ssh.capture_ssh', side_effect=['', 'Avail\n8']
        ) as probe,
        mock.patch('showco.provision.ssh.run_ssh') as remote,
        mock.patch('showco.provision.ssh.run_command') as copy,
        mock.patch('showco.provision.media.which', return_value='/usr/bin/rsync'),
        pytest.raises(SystemExit, match='9 bytes required, 8 available'),
    ):
        media.synchronize(configuration)
    assert 'df -B1 --output=avail' in probe.call_args.args[1]
    remote.assert_not_called()
    copy.assert_not_called()


@pytest.mark.parametrize('verify_media', [False, True])
def test_media_transfer_reuses_only_matching_files_from_previous_packages(
    tmp_path: Path,
    verify_media: bool,
) -> None:
    stat = which('gstat') or which('stat')
    cp = which('gcp') or which('cp')
    if not stat or not cp or not which('sha256sum'):
        pytest.skip('Requires GNU stat, cp, and sha256sum')
    for tool in (stat, cp):
        if subprocess.run([tool, '--version'], capture_output=True).returncode:
            pytest.skip('Requires GNU stat and cp')

    audio = tmp_path / 'audio'
    audio.mkdir()
    movie = tmp_path / 'movie.mp4'
    files = {
        'audio/000/stable "song".wav': (
            audio / 'stable "song".wav',
            b'same',
            b'same',
            0,
        ),
        'audio/000/collision.wav': (audio / 'collision.wav', b'new!', b'old!', 0),
        'audio/000/retimed.wav': (audio / 'retimed.wav', b'same', b'same', 1),
        'movie/000/movie.mp4': (movie, b'new movie', b'old', 0),
    }
    versions = tmp_path / 'versions'
    stamp = 1_600_000_001_987_654_321
    for index, (name, (source, content, previous, offset)) in enumerate(files.items()):
        source.write_bytes(content)
        os.utime(source, ns=(stamp, stamp))
        old = versions / (str(index % 2 + 1) * 64) / name
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_bytes(previous)
        os.utime(old, ns=(stamp, stamp + offset))
    configuration = make_config(values()).model_copy(
        update={
            'media': config.Media(audio=[audio], movie=movie),
            'verify_media': verify_media,
        }
    )
    staging = versions / '.staging-test'
    staging.mkdir()
    reused = {
        'audio/000/stable "song".wav',
        'audio/000/retimed.wav' if verify_media else 'audio/000/collision.wav',
    }

    def capture(configuration: config.Config, command: str, **kwargs: object) -> str:
        if 'df -B1' in command:
            return 'Avail\n10000000'
        if 'reuse_media()' not in command:
            return ''
        _, _, body = command.split('\n', 2)
        prefix = (
            f'versions={shlex.quote(str(versions))}\n'
            f'staging={shlex.quote(str(staging))}\n'
            f'stat() {{ {shlex.quote(stat)} "$@"; }}\n'
            f'cp() {{ {shlex.quote(cp)} "$@"; }}\n'
        )
        return subprocess.check_output(['sh', '-c', prefix + body], text=True)

    def transfer(command: list[str], *, stream_output: bool) -> None:
        local = Path(command[-2])
        uploaded = {
            p.relative_to(local).as_posix() for p in local.rglob('*') if p.is_file()
        }
        expected = files.keys() - reused
        if verify_media:
            expected.update({'SHA256SUMS', 'asset-manifest.toml'})
        assert uploaded == expected
        assert {
            p.relative_to(staging).as_posix() for p in staging.rglob('*') if p.is_file()
        } == reused
        for name in reused:
            assert (staging / name).read_bytes() == files[name][2]

    with (
        mock.patch.object(media.ssh, 'capture_ssh', side_effect=capture),
        mock.patch.object(media.ssh, 'run_ssh'),
        mock.patch.object(media.ssh, 'run_command', side_effect=transfer) as copy,
        mock.patch.object(media, 'which', return_value='/usr/bin/rsync'),
    ):
        media.synchronize(configuration)
    copy.assert_called_once()


@pytest.mark.parametrize('verify_media', [False, True])
def test_existing_media_package_is_verified_and_reused_without_upload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verify_media: bool
) -> None:
    photos = tmp_path / 'photos'
    photos.mkdir()
    photo = photos / "one's.jpg"
    photo.write_bytes(b'image')
    os.utime(photo, ns=(1_600_000_000_012_345_678, 1_600_000_001_987_654_321))
    configuration = make_config(values()).model_copy(
        update={'media': config.Media(photos=[photos]), 'verify_media': verify_media}
    )
    with (
        mock.patch('showco.provision.ssh.capture_ssh', return_value='present') as probe,
        mock.patch('showco.provision.ssh.run_ssh') as remote,
        mock.patch('showco.provision.ssh.run_command') as copy,
        mock.patch('showco.provision.media.stage_media') as stage,
    ):
        media.synchronize(configuration)

    version = configuration.media_package.version
    assert f'/media/versions/{version}' in probe.call_args.args[1]
    remote.assert_called_once()
    verification = remote.call_args.args[1]
    assert f'/media/versions/{version}' in verification
    check = 'sha256sum --strict -c SHA256SUMS' if verify_media else 'stat -c'
    assert ('sha256sum' in verification) is verify_media
    assert '/media/photos/000/incoming' in verification
    assert verification.index(check) < verification.index(
        'touch -c -h -m -d @1600000001.987654321'
    )
    assert 'touch -c -h -a -d @1600000000.012345678' in verification
    copy.assert_not_called()
    stage.assert_not_called()
    assert 'Reusing verified media package' in capsys.readouterr().out


def test_failed_media_copy_stops_before_later_sources(tmp_path: Path) -> None:
    directory = tmp_path / 'photos'
    directory.mkdir()
    configuration = make_config(values()).model_copy(
        update={'media': config.Media(photos=[directory, directory])}
    )
    with (
        mock.patch(
            'showco.provision.ssh.capture_ssh', side_effect=['', 'Avail\n10000000', '']
        ),
        mock.patch('showco.provision.ssh.run_ssh') as remote,
        mock.patch('showco.provision.media.which', return_value='/usr/bin/rsync'),
        mock.patch(
            'showco.provision.ssh.run_command',
            side_effect=subprocess.CalledProcessError(23, ['rsync']),
        ) as copy,
        pytest.raises(SystemExit, match='cannot copy media package'),
    ):
        media.synchronize(configuration)
    assert copy.call_count == 1
    preparation = shlex.split(remote.call_args_list[1].args[1])
    assert '/media/versions/.staging-' in preparation[-1]
    assert shlex.split(remote.call_args.args[1]) == [
        'rm',
        '-rf',
        '--one-file-system',
        '--',
        preparation[-1],
    ]


def test_clearing_photos_disables_only_managed_photos() -> None:
    managed = (
        'image_dir = ["/home/tom/.local/share/showco/media/photos/000"]\n'
        'image_interval = 45\n'
    )
    result = tomllib.loads(media.stream_media_configuration(managed, []))
    assert result['image_interval'] == 0
    assert result['image_dir'] == tomllib.loads(managed)['image_dir']
    custom = 'image_dir = ["/custom/photos"]\nimage_interval = 45\n'
    assert media.stream_media_configuration(custom, []) == custom
    with pytest.raises(ValueError, match='remove image_feed'):
        media.stream_media_configuration(
            managed + '[image_feed]\nurl = "example"\n', []
        )


@pytest.mark.parametrize('interval', ['0 seconds', '0 ms'])
def test_photos_enable_intervals_written_with_units(interval: str) -> None:
    updated = media.stream_media_configuration(
        f'image_interval = "{interval}"\n', [Path('/photos')]
    )
    assert tomllib.loads(updated)['image_interval'] == 30.0


@pytest.mark.parametrize('kind', ['photos', 'audio', 'setup', 'teardown', 'movie'])
def test_every_media_category_compares_contents_before_copying(
    tmp_path: Path, kind: str
) -> None:
    source = tmp_path / 'source'
    if kind == 'photos':
        source.mkdir()
    else:
        source.touch()
    selection = source if kind == 'movie' else [source]
    configuration = make_config(values()).model_copy(
        update={'media': config.Media.model_validate({kind: selection})}
    )
    with (
        mock.patch(
            'showco.provision.ssh.capture_ssh', side_effect=['', 'Avail\n10000000', '']
        ),
        mock.patch('showco.provision.ssh.run_ssh'),
        mock.patch('showco.provision.ssh.run_command') as copy,
        mock.patch('showco.provision.media.which', return_value='/usr/bin/rsync'),
    ):
        media.synchronize(configuration)
    assert '--checksum' not in copy.call_args.args[0]


def test_movie_configuration_replaces_only_the_video_source() -> None:
    original = (
        'video = "/old/movie.mp4"\n'
        'image_dir = ["/custom/photos"]\nimage_interval = 45\n'
        '[streaming_service]\nservice = "twitch"\n'
    )
    movie = Path("/home/tom/.local/share/showco/media/movie/000/performer's movie.mp4")
    updated = media.stream_media_configuration(original, [], movie)
    expected = tomllib.loads(original)
    expected['video'] = str(movie)
    assert tomllib.loads(updated) == expected
    assert media.stream_media_configuration(updated, [], movie) == updated


@pytest.mark.parametrize('exists', [False, True])
def test_movie_must_be_an_existing_file(tmp_path: Path, exists: bool) -> None:
    source = tmp_path / 'movie'
    if exists:
        source.mkdir()
    with pytest.raises(SystemExit, match='movie'):
        media.resolve_sources(
            tmp_path / 'config.toml', provision.DeployOptions(movie=source)
        )


def test_removing_required_managed_movie_demands_replacement() -> None:
    original = (
        'video = "/home/t/.local/share/showco/media/movie/000/show.mp4"\n'
        '[streaming_service.encoding.video]\ncodec = "h264"\n'
    )
    with pytest.raises(ValueError, match='replacement movie is required'):
        media.stream_media_configuration(original, [])
    replacement = media.stream_media_configuration(original, [], Path('/new.mp4'))
    assert tomllib.loads(replacement)['video'] == '/new.mp4'


def test_movie_removal_preserves_independent_video_settings() -> None:
    custom = 'video = "/custom.mp4"\n'
    assert media.stream_media_configuration(custom, []) == custom
    managed = 'video = "/home/t/.local/share/showco/media/movie/000/show.mp4"\n'
    assert 'video' not in tomllib.loads(media.stream_media_configuration(managed, []))
