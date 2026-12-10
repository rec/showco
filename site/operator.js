(() => {
  const result = document.getElementById('action-result');
  const main = document.querySelector('.show-buttons');
  const stop = main?.querySelector('[value=show-stop]');
  const live = document.getElementById('live-status');
  const levels = document.getElementById('levels');
  let state;
  let submission = 0;
  let renderMeters = () => {};

  function action(fields) {
    const request = ++submission;
    result.textContent = 'Sending…';
    return fetch('/actions', {
      method: 'POST',
      headers: {Accept: 'application/json'},
      body: new URLSearchParams(fields),
    }).then(response => {
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      return response.json();
    }).then(outcome => {
      if (request === submission) result.textContent = outcome.message;
      return outcome.ok;
    }).catch(error => {
      if (request === submission) result.textContent = error.message;
      return false;
    });
  }

  if (main) {
    main.addEventListener('submit', event => {
      event.preventDefault();
      if (event.submitter) action({action: event.submitter.value});
    });
  }

  if (levels) {
    const meters = new Map();
    const generations = new Map();
    let knownDevices = {};
    let deviceSignature = '';

    renderMeters = () => {
      if (state) knownDevices = state.people_devices;
      const signature = JSON.stringify([Boolean(state), knownDevices]);
      if (signature === deviceSignature) return;
      deviceSignature = signature;
      meters.clear();
      levels.replaceChildren();
      for (const [name, device] of Object.entries(knownDevices)) {
        const row = document.createElement('section');
        row.className = 'device-row';
        const heading = document.createElement('h2');
        heading.textContent = name;
        row.append(heading);
        const channels = new Map();
        const online = state && device?.online;
        if (online) meters.set(device.name, channels);
        if (!online) row.append('Offline');
        const bars = document.createElement('div');
        bars.className = 'device-meters';
        for (let channel = 1; channel <= (device?.channels || 0); channel++) {
          const label = document.createElement('label');
          label.className = 'level';
          const meter = document.createElement('meter');
          meter.min = -60;
          meter.max = 0;
          meter.setAttribute('aria-label', `${name} input ${channel}`);
          label.append(meter, String(channel));
          bars.append(label);
          const entry = {label, meter, updated: 0};
          showPeak(entry, null);
          channels.set(channel, entry);
        }
        row.append(bars);
        levels.append(row);
      }
    };

    function showPeak(entry, peak) {
      const db = peak === null ? -60 : Math.max(-60, 20 * Math.log10(peak));
      entry.meter.value = db;
      const value = peak === null ? 'Signal unavailable' : `${Math.round(db)} dBFS`;
      entry.meter.title = value;
      entry.meter.setAttribute('aria-valuetext', value);
      entry.label.toggleAttribute('data-unavailable', peak === null);
      entry.label.toggleAttribute('data-full-scale', peak !== null && peak >= 1);
    }

    const events = new EventSource('/waveforms');
    events.addEventListener('waveform_layout', event => {
      const layout = JSON.parse(event.data);
      generations.set(layout.source, layout.generation);
    });
    events.addEventListener('waveform_resync', () => {
      generations.clear();
      meters.forEach(channels => channels.forEach(entry => showPeak(entry, null)));
    });
    events.addEventListener('waveform', event => {
      const batch = JSON.parse(event.data);
      const channels = meters.get(batch.source);
      if (!channels || generations.get(batch.source) !== batch.generation) return;
      const now = performance.now();
      for (const track of batch.tracks) {
        track.channels.forEach((channel, index) => {
          const entry = channels.get(channel);
          if (!entry) return;
          let peak = null;
          for (let bucket = 0; bucket < batch.present.length; bucket++) {
            if (batch.present[bucket]) {
              peak = Math.max(peak || 0,
                Math.abs(track.minimum[index][bucket]), Math.abs(track.maximum[index][bucket]));
            }
          }
          showPeak(entry, peak);
          entry.updated = now;
        });
      }
    });
    setInterval(() => {
      meters.forEach(channels => channels.forEach(entry => {
        if (performance.now() - entry.updated > 750) showPeak(entry, null);
      }));
    }, 250);
  }

  function poll() {
    fetch('/status', {cache: 'no-store', signal: AbortSignal.timeout(2000)}).then(response => {
      if (!response.ok) throw new Error('Status unavailable');
      return response.json();
    }).then(status => {
      state = status;
      if (main) {
        main.querySelector('[value=show-start]').textContent = state.show_reconnecting
          ? 'Reconnecting' : 'Start show';
        const recording = state.shutdown_recording_confirmed ? 'Recording stopped'
          : state.recs.service.state !== 'connected' || !state.recs.snapshot_available
          ? 'Recording status unavailable' : state.recs.paused ? 'Recording paused' : 'Recording enabled';
        stop.toggleAttribute('data-twitch-live', state.streamo.ffmpeg_alive &&
          ['streaming', 'muted'].includes(state.streamo.stream_state));
        const stream = state.show_reconnecting ? 'reconnecting'
          : state.streamo.stream_state === 'publishing' ? 'publishing, delivery unverified'
          : state.streamo.stream_state;
        const message = `${recording} · Twitch ${stream}` +
          (state.show_stream_error ? ` · ${state.show_stream_error}` : '');
        if (live.textContent !== message) live.textContent = message;
      }
    }).catch(() => {
      state = undefined;
      stop?.removeAttribute('data-twitch-live');
      if (live && live.textContent !== 'Live status unavailable') {
        live.textContent = 'Live status unavailable';
      }
    }).finally(() => {
      setTimeout(poll, 500);
      renderMeters();
    });
  }
  poll();
})();
