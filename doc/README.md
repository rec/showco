# Operations and deployment

showCo controls recs recording, streamO broadcasting and lyte lighting from a
browser. Run it from a Git checkout with `site/` present. The Pi uses sibling
checkouts of `reccy`, `recs`, `streamo`, `lyte` and `showco` with locked uv
environments; standalone wheel installation is unsupported.

## Perform a show

Join the private show network and open the configured Pi address and web port.
From the development machine, `showco panel` opens it through SSH without
switching Wi-Fi. Leave the command running; Ctrl-C closes the tunnel. Use
`showco panel --port 17353` if the local port is occupied.

Main and People use the light theme by default. Set `light_mode = false` at
the top level of the GUI TOML file to use the dark theme.

### Before the performance

1. Open `/soundcheck` on the same host. Check the recording disk, free space
   and expected inputs. Resume recording if paused and begin a sample.
2. Make sound on each input. Check that at least one second was saved per
   input. Meters show incoming signal. Silence filtering can stop file growth.
3. Pause recording from Soundcheck and listen to the sample on `/playback`.
   Confirm playback in Soundcheck. **Resume recording** on `/performance`
   immediately afterwards and check that saved audio advances with sound.
4. Check physical lighting and receive a test broadcast externally if enabled.
   Enable Performance Lock on `/performance`. It protects maintenance actions.
   Main's three buttons remain available throughout.

Repeat soundcheck after cabling, gain or hardware changes. For installation
tests see [hardware checks](../plan/hardware.md).

### Main

Open `/main`. recs normally records from boot until shutdown. Starting and
stopping a show leave the recording session running.

- **Start show** requests a recs marker and starts Twitch. A marker or
  “Starting show” alone does not confirm delivery. Look for Twitch streaming
  and check the broadcast from a second device.
- **Reconnecting** means showCo is checking or retrying. After a confirmed
  drop it tries immediately, then after 200 ms, 1 second and every 2 seconds.
  Tap to retry with a 200 ms deadline. When Twitch status is unavailable,
  tapping checks status first to avoid launching a second publisher.
- **Stop show** marks the end and cancels retries, including a late connection.
  With music control configured, a live stream can run closing credits before
  exit music fades in. A disconnected stream skips credits once stopped.
  Without music control, Stop ends the stream directly.
- **Shutdown** stops publishing, requests a recording pause and powers down
  the Pi. Wait for poweroff before unplugging. If rejected, check recording
  status and resume on `/performance` if needed. If the request times out,
  verify whether the Pi is shutting down before taking further action.

To stop only Twitch, use **Stop Twitch** on `/show`. Start on Main resumes
publishing within the open show without adding a second start marker.
If credits fail, check the stream and recorder before using `/actions`.
Abandoning closing restarts recording. Finish teardown manually only after
confirming the broadcast has ended.

### People

Open `/people`. Select a saved musician and instrument or type new values.
Select a musician to edit their profile. Leave a field to save. After a
lost reply, check current values before retrying. Reopening the page lets
you **Save** or **Discard** recovered text. Re-enter an assignment if its
track changed. Mute and link commands are never replayed on reload.

**M** controls mixer mute. **S** links or splits supported pairs in both
the mixer and recs. **!** means their layouts differ. Check the displayed
recs assignments, then tap **!** to match the mixer to them. Fixed pairs
and unavailable switches cannot be changed.

Both tabs remember channel counts while a device is offline. A new device
needs to connect once to show its inputs. Meters need fresh samples.

### Cues

Set-list cues and lighting Go/Back are independent. Saving a list resets
its cursor. Check physical output before retrying a lost acknowledgment.
Retrying can duplicate a marker or restart a lighting look.

## Configure and deploy

Public settings live in [`showco/provision/config.toml`](../showco/provision/config.toml).
Private values overlay them from ignored `showco/provision/secrets.toml`.
Keep passwords, stream keys, tokens and client secrets there. For Twitch
authorization put the full callback URL, including the pending state, in
`stream.callback_url`. A code alone will fail.

| Setting | Meaning |
| --- | --- |
| `[network]` | SSH host/user/port, web port, topology and ingress policy. |
| `[paths].root` | Absolute target directory containing sibling checkouts. |
| `[networks.internal]` | Mixer IPv4 subnet; device addresses are host offsets. |
| `[[mixers]]` | Audio/MIDI name prefixes and optional network probes. |
| `recs_capture_latency` | Requested capture latency, e.g. `"100ms"`; `0` uses the driver default. |
| `[stream]` | Enable streaming, Twitch metadata, numeric channel `id` and credentials. |
| `[lyte]` | Enable lighting and select a file relative to the lyte checkout. |
| `[gui].path` | GUI TOML path relative to the showCo checkout. |

NetworkManager can connect using Wi-Fi profiles already saved on the Pi,
including by Raspberry Pi Imager. No showCo network name or password is needed.
To let showCo manage an external profile, set its `name` in a table such as
`[networks.external.wifi.home]` and its `password` under the same table in
secrets. Use `open = true` only for an open network. A name alone leaves saved
profiles untouched. Earlier managed entries have higher autoconnect priority.

Topology is `public` (external Wi-Fi and mixer Ethernet), `private` (hotspot
bridged to mixer Ethernet), or `mixed` (separate private and external Wi-Fi
adapters). An empty value selects automatically. showCo reports active Wi-Fi
client connections separately from the private hotspot and leaves reconnection
to NetworkManager.

With `restrict_external_ingress = true`, external interfaces accept SSH and mDNS;
reach the panel through private Wi-Fi or `showco panel`. This requires private
or mixed topology. The panel has no login; use a trusted network. Wi-Fi connection
alone does not establish Internet access.

Write a new card with Raspberry Pi Imager using the matching user, hostname,
Wi-Fi and SSH key. Leave it attached to the Mac. `showco prepare-card` confirms
preparation and ejects it; `showco deploy` can continue through first boot and
provisioning. Verify changed SSH key fingerprints before accepting them.

Run these on the development machine:

```bash
showco deploy                       # provision changed configuration, otherwise update
showco deploy recs showco            # publish and update selected repos and consumers
showco deploy --remote recs showco   # update code from published GitHub commits
showco deploy --upgrade              # provision with apt-get upgrade
showco --push recs                   # publish local work only
showco --sync recs                   # publish and refresh internal dependency pins
```

Normal provisioning installs missing system packages without upgrading existing
ones. Code updates preserve recs settings unless `--clear-settings` is requested.
Target updates require a fast-forward and reject untracked files that would
be overwritten. Preserve conflicting work before retrying. Wait for any other
update or configuration change to finish. Affected services stop during
replacement. Failed updates attempt rollback. Check service status and start
Twitch manually when ready. Rollback cannot recover from power loss.

Release options are mutually exclusive: `--release-dry` previews versions,
`--release-only` publishes releases, and `--release` publishes then deploys.
Publication requires clean worktrees, including untracked files.

For split provisioning, run `showco --no-media` on a Pi with system packages
already installed. Services keep running. Then use `showco --media-only`
with the same configuration and explicit media selections to finish over
local SSH, including service changes and any required reboot. Before going
offline, run `showco render` for a movie recipe or ensure local rendering
dependencies are available. Old renders without a content checksum and
damaged cached movies need rendering again.

### Media and rendering

Provisioning takes local paths and saves selections beside the configuration in
ignored `media.toml`. Omitted categories retain saved selections; supplied
categories replace their lists. Set repeatable categories to `[]` there to clear.

```bash
showco --photos ./rouen-images --audio ./music/common \
  --setup ./music/open --teardown ./music/close --movie ./background.mp4
```

Photo and audio flags repeat; audio accepts files or directories. Setup and
teardown override common audio for their phase. No selection means silence.
Target runtime flags refer to paths already on the Pi.

A recipe in provisioning configuration renders locally using streamO and FFmpeg:

```toml
[movie]
inputs = ["clips/*.mp4", "photos/*.jpg"]
duration = "4h"
title_card = "title.md"
width = 1280
height = 720
fps = 30
```

Paths are relative to the configuration file. `showco render` validates into
the same local cache deployment uses without contacting the Pi. A recipe
replaces the saved movie and cannot be combined with `--movie`. `--photos`
supplies live photos separately from images baked into the movie. Photos pan
and zoom; title and closing cards stay fixed.

Allow local space for a full package. Keep selected files unchanged until
transfer finishes. The Pi can reuse files matching path, size and modification
time. Set `verify_media = true` to compare SHA-256 contents. Transfer and
verification finish before switching configuration. On failure, fix the
source or connection and repeat the transfer. The prior version stays available.
Use `--stop-streamo` to stop publishing before applying changes.

Allow space on the Pi for retained versions under
`~/.local/share/showco/media/versions/` and failed staging directories.
Photo inboxes in `media/photos/NNN/incoming` and feed cursors persist across
versions.

Audio directories play alphabetically unless `score.toml` supplies an order:

```toml
files = ["intro.flac", "ambient.flac", "interlude.wav"]
shuffle = [4, 1]
```

Paths resolve against the score directory. `false` or `[]` preserves order,
`true` shuffles uniformly, and weights choose order without replacement,
repeating short weight lists. Every track plays once per cycle; zero weights
follow positive weights. All-zero weights shuffle uniformly.

See [sample-music-config.toml](sample-music-config.toml) for target music settings.
Reserve the configured X18 stereo return pair for music. By default it uses
Aux 17–18 at a 40-percent fader. showCo maintains Main LR post-fader capture on
USB 17–18; recs captures and forwards audio to streamO. Set closing pages in
streamO's `closing_credits` configuration.

## Diagnose a problem

```bash
showco logs
showco logs recs showco --lines 500
showco report                 # latest qualifying show
showco report -1              # previous show, through -9
showco report --gap-hours 2   # change session grouping
```

Reports group sessions with gaps under three hours by default and skip groups
with at most 60 seconds of captured audio. They show saved media, per-track
durations, recording issues, service warnings and available resource history.
Parallel tracks do not multiply show duration. Unfinished media is provisional.
File contents and Twitch delivery are not verified; unavailable disks and expired
logs leave gaps in evidence.

Download diagnostics from Recovery, or run `showco bundle` on the target.
Bundles include logs, public configuration and incident/recovery history;
review before sharing. `showco-errors.txt` holds the last failed CLI invocation's
output and is replaced on the next invocation.

`showco clear-logs` clears current and rotated service logs without restarting
services. Generate reports first. Recordings, session journals, saved incidents,
monitoring history and the systemd journal remain intact.

Target logs are under `~/.local/state/SERVICE/SERVICE.log`. showCo retains seven
UTC days of minute resource summaries and the latest 100 incident events.
Recovery cannot restore missed audio. Stale status retains old evidence and
does not confirm current recording.

For separate cable diagnostics on the target, use `showco cable-test 9-14 1-6`.
It sends tones, temporarily changes routing and pauses recording. Physical AUX
assignments must match the buses; consult the hardware plan before relying on results.
