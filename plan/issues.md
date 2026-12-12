# showCo issue review

## Resolution record

The findings below describe revision `22ac33f`. Line numbers, old names and
reproduction steps refer to that revision. See the [operator guide](../doc/README.md)
for current controls. These checks use fakes and disposable files.

| Findings | Resolution | Regression coverage in `test/` |
| --- | --- | --- |
| 1 | On a rejected poweroff, restore only the pause taken for that request in the same recorder session. Report uncertain power and recording states independently. | `test_operator.py` |
| 2, 11 | Store text per draft, check for intervening edits, require explicit recovery and bound requests. Ignore late reads and superseded failures. | `browser_operator.cjs` |
| 3, 7, 8 | Separate the open show from publisher ownership. Serialize launches, release failed workers and retry on deadlines. Unknown delivery triggers a status check. | `test_show.py`, `test_operator.py` |
| 4, 5 | Cancel cable tests, wait for routing restoration and serialize audio transitions. Shutdown supersedes pending Stop work. | `test_show.py`, `test_cable_test.py`, `test_music.py` |
| 6, 18, 19 | Check ancestry and collisions before downtime, exclude simultaneous updates, save settings after writers stop and reinstall the previous manual publisher unit during rollback. | `test_target_update.py` |
| 9, 10 | Separate Main action capacity from polls, cancel during preparation and refresh recorder evidence independently when the composite snapshot expires. | `test_server.py`, `test_show.py`, `test_operator.py` |
| 12, 21 | Ignore historical peaks and retain up to 16 recent waveform sources. Resynchronize browsers on eviction. | `test_waveforms.py`, `test_server.py`, `browser_operator.cjs` |
| 13–15 | Preserve committed profiles, retry missing labels separately, show recorder assignments during mixer disagreement and share device counts and selectors. | `test_operator.py`, `test_provision_config.py` |
| 16, 17 | Require new write evidence per recorder session and show input write faults on Main. | `test_recording_progress.py`, `browser_operator.cjs` |
| 20 | Reject incomplete stereo frames and stop stalled decoders. Preserve playlist order with a set for membership. | `test_music.py` |
| 22, 23 | Use closed journal bounds to select groups and read full details only where needed. Keep later evidence after a malformed monitoring line. | `test_report.py` covers a four-hour open journal and 101 closed sessions separately. |
| 24 | Check rendered content against its digest before reuse and publish atomically. | `test_movie.py` |

Show control lives in `runtime/show.py`. Publisher grants, maintenance retry
timing, the device inventory and mute intent now have distinct names. Exact
page names take priority, Main and People are reserved, and `/show` opens
the maintenance page. Mixer validation uses field constraints. Provisioning
uses standard shell quoting and rollback uses reccy's atomic file writer.
The two guides separate performance steps from setup and deployment.

The Node checks exercise both operator scripts with controlled replies,
storage, events and time. They do not measure tablet rendering or prove
physical audio, broadcast delivery, Pi poweroff or live rollback.

## Original audit at `22ac33f`

## First priority

Start with recording continuity, unexpected mixer changes and loss of operator
control. Keep all three Main buttons available throughout recovery.

### 1. Failed poweroff can leave the rest of the show unrecorded

`showco/runtime/app.py:569–637`, `recs.py:495–508`, `music.py:383–406`.
Shutdown pauses recs before requesting poweroff. The return value even says
whether this call caused the pause. On failure, the controller clears its
shutdown flags but never uses that information. A subsequent Start marks the
session and can stream while recs is still paused.

On definite rejection, resume only a pause owned by this request in the same
session. On timeout, report the uncertain power state and actual recorder state
separately. Check both poweroff paths, an already paused recorder and a
recorder restart between pause and failure.

### 2. A stale browser draft can change the next show's live mix

`site/people.js` stores mute, link, assignment and profile edits together.
The storage key distinguishes rehearsal from live operation only. Every reload
marks every entry ready, including failed commands and unfinished typing.
The first successful poll submits them. A failed mute from yesterday can mute
today's musician on the same input. Another tab can overwrite the entire
draft collection with its older copy.

Keep unsent text recoverable. Never replay mixer commands on page load.
Compare the original assignment with the current one before applying recovered
text. Check by losing a mute response, changing the same channel elsewhere
and reopening People. Opening the page must send no mixer command.

### 3. Two ways of stopping Twitch disagree about whether a show is active

`showco/runtime/app.py:638–740, 809–851, 923–956`. Start on Main, then use
Stop Twitch on Performance. The latter cancels the Twitch generation, so
the publisher exits. It leaves `show_active` true. Main now answers “Show
already started” or wakes a worker that has exited. Several music actions
also cancel the generation directly.

Give all control surfaces one way to end or suspend publishing. Decide whether
a stream-only stop keeps the current show marker open. Check that the next
Start really launches once and that marker counts match that decision.

### 4. Cable testing and a live show can own the same hardware

`showco/runtime/app.py:437–518, 765–773` and `showco/x18/cable_test.py:295–330`.
With Performance Lock off, the cable test checks music state but misses a
live show in record mode. The test pauses recording, changes routing and
plays tones. Conversely Main bypasses the cable-test conflict list. A test
finishing after Shutdown can even send a late resume.

Prevent a test from acquiring the mixer during a show. Give Main priority
when a test is already running and ensure restoration finishes before a new
owner changes routing. Exercise both start orders and Shutdown during cleanup.

### 5. Stop and Shutdown can run opposing audio operations concurrently

`showco/runtime/app.py:569–637`, `runtime/music.py:305–356, 412–457`,
`x18/music.py:214–311`. Shutdown may enter while Stop is marking the end.
The control lock covers flags only. Shutdown can finish player cleanup before
Stop resumes and starts exit audio or a closing observer. The player lock
does not protect a whole start or stop. A stop can close the stream between
its first assignment and publication to the playback thread.

Make Shutdown supersede pending teardown work and serialize ownership of
player and routing changes. Hold Stop at the marker with an event, request
Shutdown, then release Stop. Verify no later play, return enable or observer
start. Include a failed poweroff so a late operation remains observable.

### 6. Updating a clean target can discard local work

`showco/deployment/update.py:193–224` filters out untracked files.
`target_update.py:39–70` selects the upstream revision without checking
ancestry. `install_revisions` resets hard. A clean target-only commit can
disappear from main, and an untracked file in the way of an incoming tracked
path can be overwritten. Rolling back a commit cannot recover that file.

Check ancestry and path collisions before stopping services. Keep unrelated
local files allowed. Test a target ahead of upstream, diverging history and a
new upstream file colliding with an untracked local file in disposable repos.

## Service availability and recovery

### 7. A failed publisher start can strand Main

`showco/runtime/app.py:638–740`. The app sets `show_active` before starting
the thread. A thread-start failure escapes the show-action exception handler.
An unexpected worker exception also leaves the flag set. Subsequent Start
requests can report success without a publisher. The status observer skips
ordinary recovery while that flag is true.

Publish a worker-start failure and clear ownership on exit only if the
generation still belongs to that worker. Test a failed thread start, a failed
status call and an old worker exiting after a new Start.

### 8. Reconnecting can promise a retry that never happens

`showco/runtime/app.py:670–740` and `showco/streamo/client.py:51–144`.
After a live connection, an unreachable control socket can produce
`offline/unknown`. That branch only sets an error. Start can still say
“Show already started”. If already reconnecting, a tap sets the wake event
but unknown status never consumes it. A publisher stuck in `starting` has no
automatic retry deadline here. The delay clock also starts on the next
eligible observation after a launch returns.

Distinguish unknown delivery from confirmed failure. Bound status recovery,
show what a manual tap actually did and avoid launching a duplicate publisher.
Use a fake clock for live, offline, starting, failed and recovered states.
Check the immediate attempt, 200 ms, 1 s and repeated 2 s waits, plus Stop
during each wait. The manual permit timeout alone does not test the schedule.

### 9. Stop can wait behind Start, or fail before reaching the controller

`showco/runtime/app.py:638–664` holds the control lock through room preparation
and the recs marker. A fade and a slow recorder call delay cancellation.
`runtime/server.py:64–84, 210–216` also charges People polls and action POSTs
to the same eight slots. Each People poll can involve recs and 26 sequential
X18 reads. Enough slow reads leave Stop returning HTTP 503.

Keep slow preparation outside the short intent change, recheck cancellation
before launch and isolate or coalesce People reads. Test with preparation
blocked and with all ordinary request slots occupied. Check actual dispatch
of Stop and Shutdown, not just enabled HTML buttons.

### 10. Slow status collection can make a healthy subsystem invisible

`showco/runtime/app.py:177–195, 232–242, 299–425`. Snapshot age starts before
serial probes. If every collection takes at least five seconds the freshly
published result is already expired. While one probe hangs the status lock
prevents a replacement. Both situations can leave Main without recorder
status indefinitely.

Track freshness of essential observations independently from optional probes.
Test a prompt recs reply and a slow optional service across multiple refresh
cycles. Do not mask old measurements by resetting every timestamp at completion.

### 11. People saves can stall indefinitely or regress after success

`site/people.js`, functions `flush`, `refresh` and `poll`. A save has no
deadline. While it is pending, `sending` prevents all later saves. Meanwhile
a poll started before a save can finish after the post-save refresh and
replace the new values. The user can then edit a stale row.

Bound the wait, distinguish unknown outcome from rejection and discard
superseded reads. Test out-of-order replies and a POST that never settles.
Main's `action` in `site/operator.js` can also leave “Sending…” indefinitely.

### 12. Replayed waveforms can look like fresh signal

`showco/runtime/waveforms.py:71–83`, `runtime/server.py:177–199` and
`site/peaks.js`. Initial connection and resync send up to 80 retained batches
per source. The browser timestamps each at receipt. Reopening a tab after
samples stop can light up old peaks for another 750 ms or more. Repainting
every historical batch also wastes tablet time.

Distinguish historical batches from new arrivals or carry sample age through
the snapshot. Feed a loud batch, wait for expiry, then reconnect without new
audio. Main and People should remain unavailable until fresh samples arrive.

## People and recording accuracy

### 13. A successful rename can be reported as a failed save

`showco/runtime/people.py`, methods `_profile`, `_assign` and `_label`.
recs commits before the X18 confirms its labels. A label failure becomes
an overall failure. The browser keeps the old musician key and skips the
rename of dependent drafts. Retrying can now produce “Unknown musician”.

Report the committed edit and the mixer warning separately. Retry only the
missing label. Test failure on the second strip after a rename with a pending
instrument edit. Also check partial success when creating a musician succeeds
but assignment fails.

### 14. Mixer and recorder can disagree on stereo layout

`showco/runtime/people.py:45–100` and `_stereo`. A readable X18 link switch
takes precedence over the recs grouping. A linked mixer can hide a separate
right-hand assignment because `_track` reads only the first channel. A lost
confirmation after writing the link can leave the mixer changed before recs
is contacted. A recs timeout can also mean the change landed despite a local
rollback.

Compare both layouts after uncertain writes. Keep both assignments visible
until reconciled. Check opposing initial layouts, lost OSC confirmation and a
recs operation that completes after its caller times out.

### 15. People invents channel counts and relies on display names

`showco/runtime/people.py:45–100` fabricates 18 and 8 rows when the inventory
has no count. Main uses `DeviceInventory` directly. Renaming a configured
mixer can make Main show its real inputs while People shows an offline
placeholder. Fixed groups and X18 behavior also depend on these strings.

Use the same configured inventory and learned counts on both tabs. Keep
device-specific capabilities distinct from labels. Check first boot, renamed
devices, offline after discovery and reconnection with fewer channels.

### 16. Recording progress can carry over into a different session

`showco/runtime/recording_progress.py:17–64`. Unlike `InputMonitor`,
`ProgressMonitor` only compares counters. A new session with an equal count
inherits the previous 15-second success window. A larger first count is
treated as observed progress. Reset on a daemon or session change and require
a second observation. Test equal, larger and smaller replacement counters.

### 17. Main omits evidence that enabled recording is failing

`site/operator.js` checks connection, snapshot and pause state. It can say
“Recording enabled” with moving meters while `recording_inputs` reports
“Writes disabled” or “Signal present · writes stalled”. This is a switch
indication, not confirmation of saved sound. Surface a concise write fault
without blocking controls. Check that normal silence filtering stays quiet.

## Deployment, resources and data integrity

### 18. Two updates can interleave rollback and service restarts

`showco/deployment/bootstrap.py` and `target_update.update_target` have no
transaction lock of their own. `showco/provision/state.py` already defines
a target lock for configuration and media application. Two direct updates
can snapshot different service states or one can restore revisions over the
other's completed install.

Use the same target exclusion boundary for preflight through recovery. Pause
one fake update after service shutdown. A second must exit before mutation.

### 19. Rollback can restore stale settings and leave a new publisher unit

`showco/deployment/target_update.py:114–251`. With settings clearing enabled,
the backup is taken before stopping recs. A settings write during shutdown
can be lost on rollback. The forward path also installs the streamO unit,
but rollback restores checkouts and dependencies and restarts a list that
explicitly excludes streamO. The newly installed unit can survive a failed
deployment against older code.

Snapshot settings after writers stop and before clearing. Restore or verify
the previous manual publisher definition without starting a broadcast.
Inject a final settings write on stop and fail verification after unit install.

### 20. A truncated audio block can silently kill playback

`showco/x18/music.py:323–405`. A final pipe read with an incomplete float
or stereo frame raises `ValueError` in NumPy. The worker catches other
decoder errors but misses this one, leaving the published state “playing”.
A stalled pipe read can also outlive the five-second stop join because
the kill fallback runs only after the read returns.

Check whole stereo frames before conversion. Route malformed output through
the existing skip/failure handling. Test truncated output and a fake child
that ignores termination with stdout still open. Verify the child is reaped
and playback state reflects the failure.

### 21. Waveform memory is bounded per source, not for the entire run

`showco/runtime/waveforms.py` caps the event deque and each batch deque.
A new source key adds a layout and potentially 80 batches until bridge reset.
`site/peaks.js` expires channel entries but retains source and generation
keys. A stable two-device setup limits the impact. Repeated distinct source
names on one connection do not have that bound.

Test source churn without a transport disconnect. Retire removed sources on
both sides while retaining layouts for temporarily quiet devices.

### 22. Report generation scales with the whole recording archive

`showco/deployment/report_scan.py:142–296, 316–320` parses every journal
and checks every media path before choosing even the latest show. It holds
a complete journal, a timestamp list and per-file maps for the current
session, then retains summaries for all sessions. This is peak memory and
I/O cost, distinct from a leak.

Measure a multi-hour journal and a large archive separately. Track the latest
timestamp incrementally. Consider separating qualification from detailed
reporting while preserving end-to-start grouping, missing-file checks and
encoding deduplication.

### 23. One malformed monitoring record can hide later evidence

`showco/deployment/report_scan.py:386–427` catches errors around a whole day
of JSON lines. A broken middle line drops the rest of that day. A valid JSON
object with `errors` set to null raises an uncaught attribute error. A
non-object incident file has a similar failure. Validate the expected shape
per record, report the affected file and line and continue. Check that a
later low-disk event survives.

### 24. A damaged movie cache is trusted indefinitely

`showco/provision/movie.py:40–95` hashes recipe and inputs but accepts any
existing output file at the resulting path. A truncated cached movie skips
rendering and validation. Transfer checksums can faithfully copy the damaged
file. Verify cached output integrity before reuse. Check with an empty file
and with two renderers publishing the same recipe concurrently.

## Simplification and naming

| Location | Problem and proposed change |
| --- | --- |
| `showco/runtime/app.py` | Over 1,200 lines combine status storage, cable tests, show control, two Twitch recovery paths and workflow dispatch. First unify publisher ownership from issue 3. Keep HTTP composition separate from the resulting lifecycle logic. |
| `runtime/app.py`, `runtime/twitch.py` | `show_active`, `BroadcastRun` and `ffmpeg_alive` describe requested operation, a launch grant with retry state and process liveness. Use names that expose those differences. The 5–15 s maintenance retry policy and Main's 0.2–2 s policy should be visibly distinct. |
| `runtime/app.py`, `runtime/people.py`, `site/people.js` | `self.people` is a device inventory while `people_editor` handles people. Rename the former to `device_inventory`. The mute field `on` means muted in JavaScript and is inverted to mean audible in Python. Use `muted` up to the OSC boundary. |
| `runtime/gui_schema.py:340–358` | `Gui.page` returns the first matching name **or title**. An earlier title can shadow a later exact name, while `page_at` uses names only. Prefer exact identifiers and test a title matching another page's name. |
| `runtime/server.py:109–129`, `showco/gui.toml` | With the shipped default, both root and `/show` bypass the configured Show page. Changing the default can make `/show` render something else. Reserve operator routes explicitly and remove or give the configured page a distinct reachable route. Check navigation and tests before pruning assets. |
| `runtime/mixer.py:20–77` | Probe and OSC specs repeat identical host and port validators. Use Pydantic field constraints for nonempty strings and bounded ports. Require finite positive resubscription periods. The current comparison admits NaN. |
| `showco/provision/network.py:541–569` | Replace manual word quoting and `shlex_quote` with `shlex.join` and `shlex.quote`. No in-tree caller of `default_config_path` was found. Remove it if it has no external contract. |
| `showco/deployment/target_update.py:230–247` | The settings restore duplicates temporary-file creation, sync, replacement and cleanup. The sibling `reccy.runtime.files.atomic_output(path, sync=True)` already provides these operations and showCo uses it in `streamo/auth.py`. Check permissions and missing-parent behavior. |
| `showco/x18/music.py:323–350` | List membership for every playlist item makes a pass quadratic. Use a set of playable paths and discard failed paths. Keep the ordered playlist for playback, including repeated tracks. |
| `site/people.js` | The failed-edit Set holds edit objects. On replacement during an in-flight save, a late failure adds the obsolete object after the draft has moved on. Repeated races retain unreachable edits for the page lifetime. Record failure only on the current draft. |

## User documentation and coverage

- **README.md, Web interface** omits People from the page list and promises a
  lock and fault banner on every page. Neither appears in the operator template.
  Lead with Main and People. Put maintenance links separately. Move server
  class names and JSON field definitions out of the operator introduction.
- **doc/README.md, Before the performance** asks the operator to find Soundcheck,
  Playback and Performance Lock from a two-tab interface. Give the direct
  paths `/soundcheck`, `/playback` and `/performance`. Explain when to resume
  recording after a sample and how to verify saved sound.
- **doc/README.md, Perform a show** promises the full closing sequence on every
  Stop. Explain the disconnected case, a missing music controller and how
  to distinguish a saved marker from successful publishing. Include a short
  failed-poweroff instruction. Relocate the wearable-lighting roadmap and
  engineering acceptance history out of the performance checklist.
- **README.md, Development** contains media deployment and split-provision
  instructions after the test commands. Put those beside deployment in
  `doc/README.md`. Keep the space requirements, offline prerequisites and
  recovery steps in one place.
- **Browser coverage** in `test/test_operator.py` checks HTML before the scripts
  and exercises Python fakes. Extend the existing Node browser checks to run
  the operator scripts with controlled fetch replies, storage, event streams
  and timers. Prioritize issues 2, 11 and 12 and verify both stereo channels,
  missing samples, expiry and the −12 and −4 dBFS boundaries.

## Review limits

I found blocking and ownership races but no demonstrated cyclic lock deadlock,
native use-after-free, dangling pointer or unchecked native array access.
The recs waveform models check array dimensions before browser delivery.
Native audio libraries and hardware behavior were outside this static review.
A stalled subprocess, stale state and a growing collection need different
tests even when the operator sees the same frozen screen.

## Additional work beyond the prompt

None.
