# Run a live show

After [soundcheck](soundcheck.md), open **Main** on the tablet. Confirm
that recording is enabled and there are no write faults. The three show
buttons stay available with Performance Lock on.

## Start

Press **Start show** once. It marks the current recording and starts
Twitch. Wait for streaming status and check the broadcast on a second
device. A saved marker alone cannot confirm delivery.

If Twitch drops, leave **Reconnecting** alone for automatic retries or
tap it to try immediately. If status is unavailable, showCo checks the
connection first. Retries continue even if the tablet disconnects.

To interrupt only the broadcast, use **Stop Twitch** on `/show`.
**Start show** on Main resumes the same show.

## Cue songs and lights

Prepare songs on `/setlist` before the show. Saving resets the list to
the beginning. Use **Start next song** on `/performance` to mark the recording.
Use **Go** and **Back** on `/lighting` separately. Check the result
before retrying a cue to avoid duplicates.

## Finish

1. Press **Stop show** to mark the end and cancel retries. With music
   control configured, let closing credits finish and exit music fade in.
   A disconnected stream can skip credits. Without music control, the
   stream stops directly.
2. Leave the Pi running to keep recording or start another show.
3. Press **Shutdown** when finished. Wait for poweroff before unplugging.
   If shutdown fails, [check the Pi and recorder](troubleshooting.md).

## Tablet display

For a dark display, set this at the top of `showco/gui.toml` before
deployment. The default is light.

```toml
light_mode = false
```
