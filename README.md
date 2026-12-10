# 🎪 `showco`: Local show control for recs, lyte and streamo 🎪

showCo is the browser-facing control and status service for a self-contained
live-show system. It coordinates recording through recs, optional lighting
through lyte, optional streaming through streamO, mixer reachability,
and Raspberry Pi health without taking ownership of those services' core work.

showCo requires Python 3.13. The deployed system uses five sibling repositories:
`reccy`, `recs`, `streamo`, `lyte`, and `showco`.

## Web interface

The target runs a standard-library `ThreadingHTTPServer`. Its pages are:

- **Performance**: large runtime controls, pinned inputs, dimming, and fault visibility.
- **Set list**: songs, notes, durations, and manual next-song markers on Performance.
- **Soundcheck**: saved disk, input, sample-recording, playback, and optional output checks.
- **Recovery**: diagnostics, confirmed service restarts, and separate recovery verification.
- **Channels**: recording state, track names, stereo grouping, and live
  waveforms reported by recs.
- **Attributes**: mutable recs configuration.
- **Musicians**: add and edit recs musician identities, aliases, public keys, and contacts.
- **Actions**: recs, lyte, and optional streamO commands with recent results.
- **Errors**: recs errors from the current showCo run.

The root URL opens Main, with one row of vertical input peak meters per device.
`GET /status` provides the current JSON
status snapshot, and `GET /waveforms` provides the waveform event stream.

Every page shows the persistent performance lock and active-fault banner. The target
monitors services without an open browser and retains its latest 100 incident events.

In `/status`, `recs.service.state` reports connectivity, `recs.snapshot_available`
reports whether a snapshot has been received (including retained data), and
`recs.paused` reports the recording switch. `recording_progress` separately
reports whether recorded audio is advancing. There is no derived `recs.recording`
boolean claiming that connectivity proves capture.

OAuth exchange requires the full callback URL in `stream.callback_url`, with the
state from the pending authorization. Raw authorization codes are not accepted.

## Commands

Run these on the provisioning machine unless stated otherwise:

```bash
showco                         # provision if configuration changed, else update
showco --no-media              # prepare an existing Pi without media or service restarts
showco --media-only            # upload media and finish provisioning over local SSH
showco deploy                      # same as showco
showco deploy recs showco          # update selected repositories and consumers
showco deploy --remote             # update the target directly from GitHub
showco deploy --upgrade            # provision and run apt-get upgrade
showco render                  # render and validate the movie in the local deploy cache
showco --push [repository ...] # publish local histories only
showco --sync [repository ...] # publish and synchronize internal lockfiles
showco logs [service ...]      # read target service log files
showco clear-logs              # clear target service log files without restarting
showco report                  # latest show with more than 60 seconds of captured audio
showco report -1               # previous qualifying show (-2 through -9 go further back)
showco python 'CODE'           # run one Python expression on the target
showco prepare-card            # prepare and eject an Imager-written SD card
```

Reports retain the existing grouping of recording sessions separated by less
than three hours (`--gap-hours` changes that threshold). Empty and trivial show
groups are skipped before counting history offsets. Captured duration is the
sum of each session's longest captured track, so parallel channels do not
multiply the duration. MIDI-only and metadata-only groups do not qualify; short
sessions within a qualifying group remain in its report.

Ordinary provisioning installs missing packages without running `apt-get upgrade`; add `--upgrade` when a package upgrade is intended.

Internal target commands live under `showco run`. To rehearse a show on the
development machine, run `uv run showco run --rehearsal` and open
<http://127.0.0.1:17352/main>. Use **Start show**, **Stop show**, and **Shutdown**
with simulated recording, streaming, lighting, mixer controls, and incidental
music. Closing credits run for six seconds, including a two-second black
interval. Rehearsal musicians are saved in `.showco-rehearsal/musicians.json`
in the checkout and survive a server restart.

To keep rehearsal running as the showCo user service, run this from the checkout:

```bash
uv run --locked showco run install-service --root .. --rehearsal
uv run --locked showco run service-status showco
```

Reccy installs the same showCo service in rehearsal mode, using a LaunchAgent on
macOS or a systemd user unit on Linux. Rehearsal defaults to loopback on port
17352 and labels the operator UI **Rehearsal**. On a provisioned Pi, installing
the service without `--rehearsal` selects live operation again. Use the usual
provisioned arguments when returning to live operation.

## Documentation

- [Operations and deployment](doc/README.md)

## Development

Install the locked environment and run the checks with `uv`:

Use a Git source checkout, including the top-level `site/` assets, on both the
development machine and target. Standalone wheel installations are not supported.
The browser regression tests also require Node.js on the development machine.

```bash
uv sync --locked
uv run pytest
uv run ruff check showco test
uv run ty check showco
```

`uv run pytest` uses four workers and keeps each test file in one worker. Run
`uv run pytest -n 0` to reproduce a failure serially.

Automated tests do not establish that audio was recorded, a mixer is reachable,
lighting frames were displayed, or the streaming service accepted an operation. Use the
hardware acceptance tests before relying on a deployed system.

Media deployment now inventories and stages all selected files as one verified
package. Targets use content-versioned directories under
`~/.local/share/showco/media/versions/`; transfer and target checksum verification
finish before service configuration selects that version. A failed copy or
verification leaves the previous package and configuration available. The
existing `media/photos/NNN/incoming` directories remain the persistent upload
inboxes, linked from each version, so supplied-media updates preserve audience
photos and feed cursors. Old versions and failed staging directories are retained;
this change does not automatically delete them. Local staging requires space for
a complete media package, and selected files changing after preflight abort the
transfer. These guarantees require the normal host-owned deployment directories.

For a split provision, run `showco --no-media` first on a Pi with the required
system packages already installed. This prepares the target software while
services keep running. Then run `showco --media-only` with the same configuration
to transfer media and apply the remaining provisioning steps, including service
changes and any required reboot. The second pass needs SSH access to the Pi and
works without internet access. If a movie needs rendering, the provisioning
machine must have a cached render or the renderer's dependencies available offline.
Pass explicit media selections to the second command.
