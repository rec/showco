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
    return fetch(main.action, {
      method: 'POST',
      signal: AbortSignal.timeout(15000),
      headers: {Accept: 'application/json'},
      body: new URLSearchParams(fields),
    }).then(response => {
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      return response.json();
    }).then(outcome => {
      if (request === submission) result.textContent = outcome.message;
      return outcome.ok;
    }).catch(error => {
      if (request === submission) result.textContent = error.name === 'TimeoutError'
        ? 'No reply. Check show status before retrying.' : error.message;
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
    const peaks = subscribePeaks((source, channels) => {
      for (const [channel, entry] of meters.get(source) ?? []) {
        showPeak(entry, channels?.get(channel)?.peak ?? null);
      }
    });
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
          const bar = document.createElement('span');
          bar.className = 'peak-meter';
          const meter = document.createElement('meter');
          meter.min = peakScale.floor;
          meter.max = 0;
          meter.setAttribute('aria-label', `${name} input ${channel}`);
          bar.append(meter);
          label.append(bar, String(channel));
          bars.append(label);
          const entry = {label, bar, meter};
          showPeak(entry, online ? peaks.get(device.name)?.get(channel)?.peak ?? null : null);
          channels.set(channel, entry);
        }
        row.append(bars);
        levels.append(row);
      }
    };

    function showPeak(entry, peak) {
      if (entry.peak === peak) return;
      entry.peak = peak;
      const db = Math.max(peakScale.floor, Math.min(0, peakDb(peak)));
      entry.meter.value = db;
      entry.bar.style.setProperty('--peak-empty', `${100 - peakScale.display(db)}%`);
      const value = peakText(peak);
      entry.meter.title = value;
      entry.meter.setAttribute('aria-valuetext', value);
      entry.label.toggleAttribute('data-unavailable', peak === null);
      entry.label.toggleAttribute('data-full-scale', peak !== null && peak >= 1);
    }

  }

  function poll() {
    fetch('/main-status', {cache: 'no-store', signal: AbortSignal.timeout(2000)}).then(response => {
      if (!response.ok) throw new Error('Status unavailable');
      return response.json();
    }).then(status => {
      state = status;
      if (main) {
        const start = main.querySelector('[value=show-start]');
        const label = state.show_reconnecting ? 'Reconnecting' : 'Start show';
        if (start.textContent !== label) start.textContent = label;
        const fault = state.recording_inputs.find(input => input.fault);
        const recording = state.shutdown_recording_confirmed ? 'Recording stopped'
          : state.recs.service.state !== 'connected' || !state.recs.snapshot_available
          ? 'Recording status unavailable' : state.recs.paused ? 'Recording paused'
          : fault ? `${fault.name} · ${fault.message}` : 'Recording enabled';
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
