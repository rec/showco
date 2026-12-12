# 🎪 `showco`: Local show control for recs, lyte and streamo 🎪

showCo is the browser-facing control and status service for a self-contained
live-show system. It coordinates recording through recs, optional lighting
through lyte, optional streaming through streamO, mixer reachability,
and Raspberry Pi health without taking ownership of those services' core work.

showCo requires Python 3.13. The deployed system uses five sibling repositories:
`reccy`, `recs`, `streamo`, `lyte`, and `showco`.

## Web interface

Open the Pi's web address for **Main** (`/main`). Start or stop the show,
check recording and Twitch status, watch input meters or shut down the Pi.
**People** (`/people`) assigns musicians and instruments to tracks, edits
profiles and controls supported mixer mutes and stereo links.

For setup and troubleshooting, open these paths directly on the same host.

- `/soundcheck`, `/playback` and `/performance` for recording checks and Performance Lock
- `/show` for recording coverage and separate Twitch controls
- `/setlist` and `/lighting` for manual cues
- `/channels`, `/track-names`, `/musicians` and `/attributes` for recorder settings
- `/actions`, `/errors` and `/recovery` for music, service controls and diagnostics

Follow the [soundcheck checklist](doc/soundcheck.md) before going live.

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

Run `showco deploy --release-dry --suspects` from the development checkout
to preview all 18 sibling projects in dependency order. Without `--suspects`,
the planner starts from the deployment projects. It includes a consumer
when its dependency has a release pending or its lockfile is behind.

Review any publication blockers first. The planner checks Git overrides in
`tool.uv.override-dependencies` as well as `tool.uv.sources`.
Local sibling paths and Git pins
appear in the preview with a provisional version. Release candidates such
as safaz 0.3.0rc1 require a separate version decision. Resolve blockers
before publishing. The planner leaves their source choices unchanged.
`--release-only --suspects` publishes minor releases without deploying and
requires internal Git sources to follow main. Keep `--suspects` separate
from repository names and from `--release`, which also deploys.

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

- [Operator guides](doc/index.md)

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
