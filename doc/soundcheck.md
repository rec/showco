# Assign musicians and check recording

Open the Pi's web address on the tablet or connect from the provisioning
computer.

```sh
showco panel
```

## Assign inputs on People

1. Find the mixer and input number. **S** joins or splits a supported
   stereo pair. If **!** appears, check the displayed assignments, then
   tap **!** to match the mixer to the recorder.
2. Select a saved musician or type a new name. Enter the instrument.
   Leave the field to save. Select the musician to edit their profile.
3. Check mixer mute with **M**. Watch both sides of a stereo pair on Main.
   An offline mixer shows its last known layout after its first connection.

If a save loses its connection, check the current assignment before
retrying. Reopen People to **Save** or **Discard** recovered text.

## Verify saved sound

Open these paths on the same host as Main.

1. On `/soundcheck`, select the expected inputs and choose **Begin a fresh
   soundcheck**. Confirm the removable disk and available space.
2. Make sound on every input. Check signal and clipping. Choose **Resume
   recording and begin sample**. If prompted to start the sample after
   resuming, press it again. Play for a few seconds, then **Check sample
   writes**. Verify at least one second saved per input.
3. Choose **Pause recording to finish sample**. Listen on `/playback`.
   Return to Soundcheck, enter the session or file and confirm playback.
4. **Resume recording** on `/performance`. Make sound again and verify
   recording progress. Silence filtering can stop file growth.
5. Check lights in the room and receive the test stream on a second device
   if enabled. Stop the test stream on `/show`. Enable Performance Lock
   on `/performance`.

Repeat after changing cables, gain or devices. Then [run the show](show.md).
