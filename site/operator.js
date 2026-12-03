(() => {
  const result = document.getElementById('action-result');
  const main = document.querySelector('.show-buttons');
  const stop = main?.querySelector('[value=show-stop]');
  const live = document.getElementById('live-status');
  const device = document.getElementById('device');
  let state;
  let submission = 0;
  let renderPeople = () => {};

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

  if (device) {
    const tracks = document.getElementById('track');
    const levels = document.getElementById('levels');
    const status = document.getElementById('device-status');
    const assignment = document.getElementById('assignment');
    const musician = document.getElementById('musician');
    const instrument = document.getElementById('instrument');
    const stereo = assignment.querySelector('[value=stereo]');
    const meters = new Map();
    const generations = new Map();
    let deviceSignature = '';
    let layoutSignature = '';
    let knownDevices = {};
    let availableTracks = [];
    let source;

    function updateStereo() {
      const channels = tracks.value.split(',').map(Number);
      stereo.textContent = channels.length === 2 ? 'Split stereo pair' : 'Join stereo pair';
      stereo.disabled = channels.length !== 2 && !availableTracks.some(
        track => track.channels.length === 1 && track.channels[0] === channels[0] + 1
      );
    }

    renderPeople = () => {
      if (state) knownDevices = state.people_devices;
      const devices = state ? knownDevices : Object.fromEntries(
        Object.entries(knownDevices).map(([name, value]) => [
          name, value && {...value, online: false},
        ])
      );
      if (devices && JSON.stringify(devices) !== deviceSignature) {
        deviceSignature = JSON.stringify(devices);
        const selected = device.value;
        device.replaceChildren(...Object.entries(devices).map(([name, value]) => {
          const option = new Option(value?.online ? name : `${name} (offline)`, name);
          option.toggleAttribute('data-offline', !value?.online);
          return option;
        }));
        if (Object.hasOwn(devices, selected)) device.value = selected;
      }
      const selected = devices?.[device.value];
      source = selected?.online ? selected.name : undefined;
      availableTracks = source
        ? state.recs.channels.filter(track => track.source_key === source)
        : [];
      const message = !state ? 'Input status unavailable'
        : !device.value ? 'No input devices configured'
        : !selected?.online ? 'Offline'
        : `${selected.channels} inputs online`;
      if (status.textContent !== message) status.textContent = message;
      assignment.hidden = !availableTracks.length;
      const signature = JSON.stringify([device.value, selected?.channels, source,
        availableTracks.map(track => [track.channels, track.name])]);
      if (signature === layoutSignature) return;
      layoutSignature = signature;
      const previousTrack = tracks.value;
      tracks.replaceChildren(...availableTracks.map(track => new Option(
        `${track.channels.join('–')} · ${track.name}`, track.channels.join(',')
      )));
      if (availableTracks.some(track => track.channels.join(',') === previousTrack)) {
        tracks.value = previousTrack;
      }
      updateStereo();
      meters.clear();
      levels.replaceChildren();
      for (let channel = 1; channel <= (selected?.channels || 0); channel++) {
        const row = document.createElement('label');
        row.className = 'level';
        row.dataset.unavailable = '';
        const meter = document.createElement('meter');
        meter.min = -60;
        meter.max = 0;
        meter.value = -60;
        const value = document.createElement('span');
        value.textContent = '—';
        row.append(String(channel), meter, value);
        levels.append(row);
        meters.set(channel, {row, meter, value, updated: 0});
      }
    };

    device.addEventListener('change', renderPeople);
    tracks.addEventListener('change', updateStereo);
    assignment.addEventListener('submit', event => {
      event.preventDefault();
      if (source && tracks.value) action({
        action: 'recs-musician-assign', source, channels: tracks.value,
        name: musician.value, instrument: instrument.value,
      });
    });
    stereo.addEventListener('click', () => {
      if (!source || !tracks.value) return;
      action({action: 'recs-set-stereo', device: source, channels: tracks.value});
    });
    document.getElementById('new-musician').addEventListener('submit', event => {
      event.preventDefault();
      const form = event.target;
      const name = new FormData(form).get('name').trim();
      if (!name) return;
      action({action: 'recs-musician-add', name}).then(ok => {
        if (!ok) return;
        musician.add(new Option(name, name, false, true));
        form.reset();
        form.closest('details').open = false;
      });
    });

    function showPeak(entry, peak) {
      const db = peak === null ? -60 : Math.max(-60, 20 * Math.log10(peak));
      entry.meter.value = db;
      entry.value.textContent = peak === null ? '—' : `${Math.round(db)} dBFS`;
      entry.row.toggleAttribute('data-unavailable', peak === null);
      entry.row.toggleAttribute('data-full-scale', peak !== null && peak >= 1);
    }

    const events = new EventSource('/waveforms');
    events.addEventListener('waveform_layout', event => {
      const layout = JSON.parse(event.data);
      generations.set(layout.source, layout.generation);
    });
    events.addEventListener('waveform_resync', () => {
      generations.clear();
      meters.forEach(entry => showPeak(entry, null));
    });
    events.addEventListener('waveform', event => {
      const batch = JSON.parse(event.data);
      if (batch.source !== source || generations.get(source) !== batch.generation) return;
      const now = performance.now();
      for (const track of batch.tracks) {
        track.channels.forEach((channel, index) => {
          const entry = meters.get(channel);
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
      meters.forEach(entry => {
        if (performance.now() - entry.updated > 750) showPeak(entry, null);
      });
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
      renderPeople();
    });
  }
  poll();
})();
