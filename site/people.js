(() => {
  const layout = document.querySelector('.people-layout');
  const devices = document.getElementById('people-devices');
  const results = document.getElementById('action-result');
  const musicianOptions = document.getElementById('musician-options');
  const profile = {
    name: document.getElementById('profile-name'),
    who: document.getElementById('profile-who'),
    instruments: document.getElementById('profile-instruments'),
  };
  const storageKey = 'showco-people-drafts:' + layout.dataset.rehearsal;
  const rows = new Map();
  const peaks = subscribePeaks((source, channels) => {
    for (const entry of rows.values()) {
      if (entry.source === source) showSignal(entry, channels);
    }
  });
  let state;
  let selected = '';
  let signature = '';
  let sending = false;
  let drafts = {};
  try {
    drafts = JSON.parse(localStorage.getItem(storageKey) || '{}');
  } catch {
    results.textContent = 'Could not load unsaved People edits';
  }
  for (const draft of Object.values(drafts)) draft.ready = true;
  const failed = new Set();

  function persist() {
    try {
      localStorage.setItem(storageKey, JSON.stringify(drafts));
    } catch {
      results.textContent = 'Local draft storage is unavailable';
    }
  }

  function draft(key, fields, ready = false) {
    failed.delete(drafts[key]);
    drafts[key] = {fields, ready};
    persist();
    if (ready) flush();
  }

  function finish(key) {
    if (drafts[key]) {
      drafts[key].ready = true;
      persist();
      flush();
    }
  }

  async function flush() {
    if (sending || !state || state.error) return;
    const pending = Object.entries(drafts).find(([, edit]) => edit.ready && !failed.has(edit));
    if (!pending) return;
    const [key, edit] = pending;
    sending = true;
    try {
      const response = await fetch('/actions', {
        method: 'POST',
        headers: {Accept: 'application/json'},
        body: new URLSearchParams(edit.fields),
        keepalive: true,
      });
      if (!response.ok) throw Error(`Save failed (${response.status})`);
      const result = await response.json();
      if (!result.ok) throw Error(result.message);
      if (drafts[key] === edit) delete drafts[key];
      if (edit.fields.action === 'people-profile' && 'name' in edit.fields) {
        const previous = edit.fields.musician;
        const name = edit.fields.name.trim();
        if (previous !== name) {
          if (selected === previous) selected = name;
          for (const [draftKey, pendingEdit] of Object.entries(drafts)) {
            const fields = pendingEdit.fields;
            if (fields.action === 'people-assign' && fields.name === previous) {
              fields.name = name;
            }
            if (fields.action === 'people-profile' && fields.musician === previous) {
              fields.musician = name;
              delete drafts[draftKey];
              drafts[`profile:${name}:${draftKey.split(':').at(-1)}`] = pendingEdit;
            }
          }
        }
      }
      persist();
      results.textContent = edit.fields.action === 'people-profile' ? '' : result.message;
    } catch (error) {
      failed.add(edit);
      results.textContent = `${error.message}. Your edit is still in this browser.`;
      sending = false;
      flush();
      return;
    }
    try {
      await refresh();
    } catch (error) {
      results.textContent = error.message;
    }
    sending = false;
    flush();
  }

  function findMusician(name) {
    return Object.values(state.musicians).find(
      m => m.name.toLowerCase() === name.trim().toLowerCase()
    );
  }

  function options(list, values) {
    const signature = JSON.stringify(values);
    if (list.dataset.values === signature) return;
    list.dataset.values = signature;
    list.replaceChildren(...values.map(value => new Option(value)));
  }

  function loadProfile(name) {
    selected = name;
    const musician = Object.hasOwn(state.musicians, name) ? state.musicians[name] : null;
    for (const [field, input] of Object.entries(profile)) {
      input.disabled = !name;
      const saved = field === 'name' ? name
        : field === 'instruments' ? (musician?.instruments || []).join('\n')
        : musician?.who || '';
      if (document.activeElement !== input) {
        input.value = drafts[`profile:${name}:${field}`]?.fields[field] ?? saved;
      }
    }
  }

  for (const [field, input] of Object.entries(profile)) {
    input.addEventListener('input', () => {
      if (!selected) return;
      const fields = {action: 'people-profile', musician: selected, [field]: input.value};
      draft(`profile:${selected}:${field}`, fields);
    });
    input.addEventListener('blur', () => finish(`profile:${selected}:${field}`));
  }

  function makeInput(id, label) {
    const input = document.createElement('input');
    input.setAttribute('list', id);
    input.setAttribute('aria-label', label);
    input.autocomplete = 'off';
    return input;
  }

  function toggle(letter, label) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = letter;
    button.title = label;
    button.setAttribute('aria-label', label);
    return button;
  }

  function showSignal(entry, channels) {
    let peak = null;
    if (entry.online) {
      for (const channel of entry.track.channels) {
        const value = channels?.get(channel)?.peak;
        if (value != null) peak = Math.max(peak ?? 0, value);
      }
    }
    const db = peakDb(peak);
    entry.dot.dataset.signal = db >= peakScale.orange ? 'orange'
      : db >= peakScale.yellow ? 'yellow' : peak > 0 ? 'green' : 'off';
    const value = peakText(peak);
    entry.dot.title = value;
    entry.dot.setAttribute('aria-label', `Input peak: ${value}`);
  }

  function makeRow(device, track, index) {
    const key = `${device.source}:${track.channels.join(',')}`;
    const fields = {source: device.source, channels: track.channels.join(',')};
    const row = document.createElement('div');
    row.className = 'channel-row';
    row.toggleAttribute('data-stereo-row', track.channels.length === 2);
    const dot = document.createElement('span');
    dot.className = 'channel-signal';
    dot.setAttribute('role', 'img');
    const number = document.createElement('span');
    number.className = 'channel-label';
    number.textContent = track.channels.join('–');
    const identity = `${device.name} ${number.textContent}`;
    const mute = toggle('M', 'Mute');
    const stereo = toggle('S', 'Stereo');
    const instruments = document.createElement('datalist');
    instruments.id = `instruments-${index}`;
    const musician = makeInput('musician-options', `${identity} musician`);
    const instrument = makeInput(instruments.id, `${identity} instrument`);
    const entry = {musician, instrument, instruments, mute, stereo, dot, track,
      source: device.source, online: device.online};
    rows.set(key, entry);
    row.append(dot, number, mute, stereo, musician, instrument, instruments);

    function select() {
      const text = musician.value.trim();
      const existing = findMusician(text);
      const name = existing?.name || text;
      options(instruments, existing?.instruments || []);
      loadProfile(name);
      return name;
    }
    for (const input of [musician, instrument]) {
      input.addEventListener('focus', select);
      input.addEventListener('input', () => {
        if (input === musician) instrument.value = '';
        const name = select();
        draft(key, {
          ...fields, action: 'people-assign', name, instrument: instrument.value,
        });
      });
      input.addEventListener('blur', () => finish(key));
    }
    mute.addEventListener('click', () => draft(`mute:${key}`, {
      ...fields, action: 'people-mute', on: !entry.track.muted,
    }, true));
    stereo.addEventListener('click', () => draft(`stereo:${key}`, {
      ...fields, action: 'people-stereo', on: !entry.track.stereo,
    }, true));
    return row;
  }

  function render() {
    const next = JSON.stringify(state.devices.map(d => [
      d.name, d.source, d.tracks.map(t => t.channels),
    ]));
    if (next !== signature) {
      if (devices.contains(document.activeElement) &&
          document.activeElement.tagName === 'INPUT') return;
      signature = next;
      rows.clear();
      devices.replaceChildren(...state.devices.map(device => {
        const section = document.createElement('section');
        section.className = 'people-device';
        const heading = document.createElement('h2');
        heading.textContent = device.name;
        section.append(heading);
        for (const track of device.tracks) {
          section.append(makeRow(device, track, rows.size));
        }
        return section;
      }));
    }
    options(musicianOptions, Object.keys(state.musicians).sort());
    for (const device of state.devices) {
      for (const track of device.tracks) {
        const key = `${device.source}:${track.channels.join(',')}`;
        const entry = rows.get(key);
        if (!entry) continue;
        entry.track = track;
        entry.online = device.online;
        showSignal(entry, peaks.get(device.source));
        const pendingMute = drafts[`mute:${key}`];
        const pendingStereo = drafts[`stereo:${key}`];
        entry.mute.disabled = !device.online || track.muted === null ||
          Boolean(pendingMute && !failed.has(pendingMute));
        entry.mute.setAttribute('aria-pressed', track.muted ?? 'false');
        entry.stereo.disabled = !device.online || !track.stereo_editable ||
          Boolean(pendingStereo && !failed.has(pendingStereo));
        entry.stereo.setAttribute('aria-pressed', track.stereo);
        entry.musician.disabled = entry.instrument.disabled = !device.online || !!state.error;
        const pending = drafts[key]?.fields;
        if (document.activeElement !== entry.musician) {
          entry.musician.value = pending?.name ?? track.musician;
        }
        if (document.activeElement !== entry.instrument) {
          entry.instrument.value = pending?.instrument ?? track.instrument;
        }
        options(entry.instruments, findMusician(entry.musician.value)?.instruments || []);
      }
    }
    if (selected && Object.hasOwn(state.musicians, selected)) loadProfile(selected);
    if (state.error) results.textContent = state.error;
  }

  async function refresh() {
    const response = await fetch('/people-status', {
      cache: 'no-store', signal: AbortSignal.timeout(3000),
    });
    if (!response.ok) throw Error('People status unavailable');
    state = await response.json();
    render();
  }

  async function poll() {
    try {
      await refresh();
      flush();
    } catch (error) {
      results.textContent = error.message;
    } finally {
      setTimeout(poll, 1800);
    }
  }

  addEventListener('pagehide', () => {
    for (const edit of Object.values(drafts)) edit.ready = true;
    persist();
    flush();
  });
  poll();
})();
