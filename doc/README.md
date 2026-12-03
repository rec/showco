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

| Page | Purpose |
| --- | --- |
| Show | Default page: input recording evidence, faults, Twitch and End show. |
| Performance | Song cues, markers, pause/resume, capacity, pinned inputs and dimming. |
| Channels / Health | Levels, waveforms, track names, storage and service health. |
| Soundcheck / Playback | Verify recording and listen to the saved sample. |
| Set list / Lighting cues | Prepare songs and manual lighting cues. |
| Recovery | Diagnostics and confirmed restarts of failed recs or lyte services. |
| Actions / Attributes / Musicians | Show modes, service actions and recorder settings. |
| Errors | Recent recs errors. |

Service readiness does not prove recording. Check the intended destination and
every required input on Show. Silence filtering can legitimately pause file
growth; capture loss and stalled requested writes are separate faults.

Enable **Performance lock** before performing. It blocks configuration, tests,
new sessions, show transitions, shutdown and service restarts. Manual cues,
markers, pause/resume and Stop Twitch remain available. Unlock explicitly before
changing protected controls. Lock state survives a panel restart.

- **Setup** stops broadcasting, pauses recs and plays setup music.
- **Record** fades music out, mutes its returns and starts a new recs session.
  Repeating Record preserves an active session or resumes it if paused.
- **Start Twitch** is a separate request and leaves recs running. Provisioning
  and streamO updates leave the publisher stopped; it stays off at boot.
  After a failure, showCo keeps retrying after checking storage, clock
  synchronization and fresh recorder audio. The delay between recovery checks
  grows from 5 to 10 to 15 seconds and stays there. A confirmed live broadcast
  resets the backoff. Stop Twitch and End show cancel recovery. Restarting
  showCo clears recovery authorization.
- **End show** runs streamO closing credits while recording continues. During
  final black it fades the room master down; after broadcasting stops it pauses
  recs, isolates instruments from LR and fades in teardown music. If Twitch is
  already stopped, teardown starts without credits.
- **Resume show**, on Actions, stops the closing observer, restores the room mix
  and starts a new recording session. Check recording, then start Twitch separately.
- **Stop and shut down** attempts music cleanup and requests Pi poweroff.

For failed closing credits, inspect the stream and recorder before recovering.
Abandoning closing restarts recording; manually finishing teardown requires
confirmation that broadcasting ended.

Set-list cues and lighting Go/Back are manual and independent. Saving a list
resets its cursor. Resolve lost cue acknowledgments explicitly: retrying can
duplicate a marker or restart a lighting look. Acknowledgment is not proof of
physical output.

### Before the performance

1. Confirm the intended removable recording disk, capacity and required inputs.
2. In Soundcheck, select inputs, make sound and verify at least one second saved
   per input. If paused, first resume recording, then start the sample.
3. Pause through Soundcheck, select the sample on Playback, listen and confirm
   what you heard. Resume recording afterward.
4. Check physical lighting and receive the broadcast externally when enabled.
5. Enable Performance lock and keep recording evidence visible.

Repeat soundcheck after cabling, gain or hardware changes. For installation
acceptance, also test power cycling, late devices, recordings after remounting,
tablet/mixer access and a five-hour run with all services. See [hardware checks](../plan/hardware.md).
The first lighting installation is planned for two Twinkly strings; wearable
lighting is deferred while the garment hardware is out of use; retain its lyte
catalogue without changing the default installation for it. End-to-end
acceptance for the performance hardware and revisions remains unrecorded.

## Configure and deploy

Public settings live in [`showco/provision/config.toml`](../showco/provision/config.toml).
Private values overlay them from ignored `showco/provision/secrets.toml`.
Keep passwords, stream keys, tokens and client secrets there.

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
Affected services stop during replacement. Failed updates attempt rollback;
power loss is not covered. Deployment is not a read-only diagnostic.

Release options are mutually exclusive: `--release-dry` previews versions,
`--release-only` publishes releases, and `--release` publishes then deploys.
Publication requires clean worktrees, including untracked files.

For split provisioning, `showco --no-media` prepares software on a Pi with its
system packages installed. Later, `showco --media-only` transfers media and
finishes service configuration over local SSH without Internet access. Use the
same configuration and explicit media selections. Local rendering dependencies
must already be available offline.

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

Packages stage before configuration changes. Matching files can be reused from
the Pi. Default comparison uses paths, sizes and modification times;
`verify_media = true` checks SHA-256 contents. Local staging needs space for
the full package. Transfer failure leaves the installed version available.
`--stop-streamo` stops publishing before applying replacement configuration.
Published versions remain on disk and may need maintenance cleanup. Downloaded
photo inboxes remain outside the versioned package.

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
