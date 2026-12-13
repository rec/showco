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

### Updating and releasing the suspects

Start in the showCo development checkout, with the other projects beside
it. Use a clean `main` branch in each project. With `--suspects`, updates
and releases fetch and fast-forward checkouts that are only behind
`origin/main` before reading the release plan. If a checkout has local
commits or tracked edits, finish or set aside that work first. Untracked
files such as local media can stay in the checkout.

| Command | What it does |
|---|---|
| `showco deploy --release-dry --suspects` | Preview the dependency order, proposed versions, source changes and blockers offline. |
| `showco deploy --update-only --suspects` | Use existing releases, test changes and push dependency commits. |
| `showco deploy --release-only --suspects` | Update and release each project before moving on to its consumers. |
| `showco deploy --release-only --suspects --include-optional` | Update and release the full set, including cntrl and tuney. |
| `showco deploy --release` | Release the deployment projects and their dependencies, then deploy after all succeed. |

`--suspects` selects the default projects. Add `--include-optional` to include
cntrl and tuney in a release, preview, or dependency update. To release tuney
and its dependencies by themselves, run `showco deploy --release-only tuney`.
Omit `--suspects` and repository names for the default deployment set.
Use `--push` or `--sync` separately if you intend to publish local history.

showCo checks remote `main` and stable `vX.Y.Z` tags together. Independent
projects can proceed in parallel. Consumers wait for their providers.
showCo checks PyPI after publishing and before committing a dependency
update that adopts an internal version from PyPI.
Consumer requirements get that minimum version in their existing dependency
groups. Internal Python Git sources, overrides, sibling paths and Rust Git
dependencies move to release tags. A release outside a declared range
blocks the consumer. With `--update-only`, a provider may need a release
before a consumer can update.

Release runs skip dependency resolution for a published checkout whose
manifests and locks already match the selected internal releases. Use
`--update-only` to look for newer external dependencies on those checkouts.
When a refresh is needed, showCo resolves dependencies with uv and Cargo in a
temporary clone. It updates exact package pins and checks changed projects with
pytest, Ruff and ty, plus Cargo checks and tests for Rust workspaces.
Only changed manifests and locks are committed and pushed. The offline
preview cannot predict newly available external versions.
The release script builds packages for PyPI from the release tag.
If a project fails, independent projects continue. The terminal shows a
short failure summary. The full output of failed commands is saved to
`~/.local/state/showco/releases/release.log`. Each release or dependency
update run overwrites that file.

`release.py` publishes a patch for dependency changes alone and a minor
release for other pending commits. Decide major versions and release
candidates separately. An unsuccessful project blocks its consumers.
Independent projects continue. Check the errors, fix the cause and rerun.
If publication or a dependency update reports missing PyPI files, finish
publishing that version and rerun.

### Reports and provisioning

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
