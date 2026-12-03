# New showCo UI

Rebuild showCo for live operation on a Xiaomi Redmi Pad 2. Keep the operator
interface to short tabs that fit on the tablet. **Main** and **People** are
specified below. The third tab is open. An embedded showbox terminal is the
candidate discussed so far.

The tablet has an 11-inch 16:10 screen with 2560 × 1600 physical pixels in
landscape. Check the actual browser viewport in the orientation and display
settings used on stage. **Main** must fit without scrolling. Keep **People**
compact by showing the tracks for the selected device and keeping assignment
controls close to the track they affect.
[Xiaomi specifications](https://www.mi.com/global/product/redmi-pad-2/specs/)

## Main

Use three large buttons and a short status line. Keep all three buttons
enabled, including during reconnects and when status is unavailable. Handle
repeated presses and conflicting requests in the server. Present action
results next to the controls. Remove the per-fault acknowledgement list from
the operator interface and keep detailed diagnostics accessible separately.
Routine warnings and Performance Lock must not gate normal show operations.
If an action cannot complete, give the operator the specific reason in plain
language.

- **Start show** adds a start marker to the current recs session and starts
  Twitch.
- **Stop show** adds an end marker to the same recs session, runs the existing
  stream closing sequence, and fades into the exit music when configured.
- **Shutdown** cancels stream reconnects and requests a clean Pi poweroff so
  it can be unplugged once shutdown completes.

recs records from boot until shutdown. Starting or stopping a show leaves the
same recording session running. Update boot behavior and the closing sequence
accordingly. In particular, remove the recording pause from the normal
closing path, including its completion after closing credits.

### Twitch reconnect

- Once a show is started, a lost stream triggers an immediate reconnect.
  The **Start show** button displays **Reconnecting** and stays enabled.
- After failed attempts, use waits of 200 ms, then 1 second, then 2 seconds
  between attempts. Repeat at 2-second intervals until the stream reconnects
  or the operator presses **Stop show** or **Shutdown**. Reset the retry
  schedule after a successful reconnect.
- Pressing **Reconnecting** requests an immediate attempt with a 200 ms
  timeout. A manual retry uses the same reconnect operation as the automatic
  retries. Reconnects do not add show markers.
- **Stop show** cancels scheduled retries immediately and runs the normal
  stop sequence even if the stream is down. If an in-flight reconnect
  succeeds after Stop, disconnect that publisher. Give Shutdown the same
  priority over retries.

Reconnect scheduling belongs on showbox so it continues if the tablet loses
its connection. Review the current streamO launch and cancellation path when
implementing the timing and late-success requirements.

## People

Keep the existing recs musician and instrument assignment flow. Select an
existing musician or add one, then assign the musician and instrument to one
track or a stereo pair. Keep the existing controls for joining and splitting
pairs. recs already persists the musician list and track assignments.

### Devices and channel counts

The configured devices are **X18** and **FLOW 8**. Use the recs status
snapshot to distinguish expected devices that are missing from devices with
live capture.

1. If a configured device is offline and has never been observed, show its
   name greyed out, with no track or meter display.
2. On first live detection, use the actual hardware input channel count and
   persist it on showbox for that configured device. Store the physical count
   separately from mono or stereo track grouping. Retain the count across
   recs and showCo restarts.
3. If a known device goes offline, keep its last known count for the layout.
   Grey out its controls and meters and mark the signal unavailable.
4. On every return, prefer the live count. If it differs from the cache,
   resize the meter display and update the stored count. Leave musician
   assignments and stereo grouping under the existing recs workflow.

### Level meters

Use the existing recs waveform feed for live peak meters, with one meter per
physical channel and separate left and right meters for a stereo pair. The
feed supplies per-channel sample minima and maxima in 20 ms windows, batched
every 100 ms by default. Use these to display sample peaks in dBFS and mark
missing data as unavailable. The slower status snapshot supplies a smoothed
signal value averaged across a stereo pair. Use waveform peaks for a
full-scale indicator. The feed carries sample peaks, with no RMS, LUFS, or
hardware clip flag.

## Possible third tab

An interactive SSH terminal into showbox would provide the command-line
fallback used during the last show. If selected as the third tab, run it as a
separate HTTPS service with operator authentication so it can still work
when showCo is unavailable. Provide a way to open the terminal independently
of showCo as well as a link from the UI. The current action origin checks do
not authenticate an operator for shell access. Confirm the third tab before
implementing it.

## Verification

- Check Main on the Redmi Pad 2. All three actions must fit on one screen
  and remain usable with active warnings or a stale status feed.
- Verify that recs runs across several start and stop cycles in one session,
  with one start and one end marker per show. Verify exit music when
  configured and clean poweroff after Shutdown.
- Simulate a stream drop, manual retry, and a connection that succeeds after
  Stop. Verify that Stop and Shutdown cancel retries and prevent a late
  publisher from remaining live.
- Verify an unseen offline device, first detection, offline display after
  restart, and a return with a different channel count. Check mono and
  stereo assignment and independent stereo peak meters.

## Additional work beyond the prompt

None.
