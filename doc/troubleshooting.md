# Check a recording or diagnose a problem

## During a show

- **Panel unavailable.** Rejoin the private show network. From the
  provisioning computer, try `showco panel`. If the local port is busy,
  use `showco panel --port 17353`.
- **Meters move but recording stalls.** Check the destination and input
  coverage on `/show`. Check disk space and `/errors`. If paused, resume
  on `/performance` and check progress while playing.
- **Credits fail.** Check Twitch and recording status. Open `/actions`.
  Abandon closing to resume recording. Finish teardown manually only
  after confirming the broadcast has ended.
- **Shutdown fails.** Leave power connected. If the request timed out,
  check whether the Pi is shutting down. If it stays up, check recording
  and resume on `/performance` if needed.

## Reading input coverage

Service readiness checks the recorder, storage and other services. Look
at Recording inputs on `/show` to check capture. While recording is
enabled, each mixer with audio needs fresh samples from one of its device
names. Each separately configured input needs its own samples. A running
input can keep sending samples after it disappears from discovery.

“Capture unconfirmed” means showCo lacks current evidence. A failed
discovery scan alone cannot establish that an input is missing. A write
stall is separate. Samples can still arrive while recording has stopped
advancing. The full status includes the per-input `capture_readiness`
report when there are required inputs and recording is enabled.

## Save incident evidence

Beside `incidents.json`, showCo saves a snapshot and a matching
`incidents.<run>.contribution.json` for baccy. These update together
during one server run. A restart uses new filenames, leaving the earlier
snapshot available. The retained history has up to 100 incidents and
can include events from before the restart. Check the timestamps before
attributing an event to a show.

## After a show

From the provisioning computer, compare the latest show with the previous one.

```sh
showco report
showco report -1
```

Reports group sessions less than three hours apart and skip groups with
60 seconds or less of captured audio. Mount the recording disk before
running a report. Play the files to verify the sound.

Check the latest recorder and panel logs.

```sh
showco logs recs showco --lines 100
```

Download diagnostics from `/recovery` before restarting a service. Review
the bundle before sharing. After a restart, verify recording and streaming
again.
