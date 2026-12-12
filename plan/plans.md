# Remaining showCo work

## Verify the live setup

Record the date, revisions, hardware, mixer scene, recording destination,
measurements and result for each check.

- Power-cycle the Pi with both mixers offline. Connect the X18 and FLOW 8
  after boot. Check discovery, cached channel counts after restart and
  resizing when the live count changes.
- On the Redmi Pad 2 in stage orientation, check that Main fits without
  scrolling and all three buttons work during warnings or stale status.
  Check mono and stereo assignments and separate left and right meters.
- Run several shows in one recording session. Check one start and end marker
  per show. Drop Twitch, disconnect the tablet and verify automatic recovery.
  Test manual retry, then Stop and Shutdown during an in-flight retry.
  Confirm no late publisher stays live and the Pi powers off cleanly.
- Run all live services for five hours. Measure CPU, memory, disk use and
  input coverage. Check tablet and mixer access, physical lights, external
  stream reception and readable recordings after remounting the disk.

## Verify X18 transitions and closing credits

- Check USB returns and master faders through setup, recording and teardown.
  Interrupt a transition and verify the returns mute and completed steps
  are reported.
- Capture room and stream output during short credits. Check page fades,
  simultaneous silence and black, then two seconds of black. The room mix
  should hold until that interval, then Main LR should fade to zero.
  Verify streamO stops before instruments leave LR and exit music fades in.
  Check that recs continues throughout. Repeat with a failed stream and
  verify the recovery controls.

## Qualify the X18 cable test

- Measure capture and playback startup delay on the Pi. Allow enough lead
  and tail time to avoid false failures while preserving real dropout reports.
- Test other active sends and nondefault AUX assignments. Isolate the test
  signal to the selected outputs and verify scene restoration after success,
  cancellation and failure.
- Measure noise, level and tone similarity with known-good cables at the
  intended gain. Check disconnected, attenuated, clipped and distorted
  signals. Record the setup and adjust thresholds only if measurements
  warrant it.

## Deferred terminal

Confirm the third tab before implementation. Keep authenticated showbox
terminal access available independently of showCo.

## Additional work beyond the prompt

None.
