# Choose music, photos and video

Run media commands on the provisioning computer between shows. Use local
files or directories. Leave space for a full package on both machines.

## Music

Choose different music for the audience arriving and leaving.

```sh
showco --setup ./welcome --teardown ./exit
```

Use `--audio ./music` for both phases. A phase-specific selection takes
precedence. Reserve the X18 stereo return for music. The default pair
is 17 and 18.

Tracks play alphabetically. For a fixed order, put a `score.toml` file
in the music directory.

```toml
files = ["intro.flac", "ambient.wav"]
```

## Stream visuals

Supply a movie and a directory of live photos.

```sh
showco --movie ./background.mp4 --photos ./photos
```

To render a movie from clips, add a recipe to
`showco/provision/config.toml`. Paths are relative to that file.

```toml
[movie]
inputs = ["clips/*.mp4"]
duration = "4h"
```

Run `showco render` with FFmpeg available before deploying. Omit
`--movie` while a recipe is configured.

## Transfer at the venue

On a Pi with the system packages already installed, prepare the software
while you have Internet access. Finish over local SSH at the venue using
the same configuration.

```sh
showco --no-media
showco --media-only --audio ./music
```

Keep source files unchanged during transfer. If it fails, correct the
problem and repeat the transfer. Previous selections persist in
`showco/provision/media.toml`. To clear a saved list, set it to `[]`.
