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
  const unsaved = document.getElementById('unsaved-edits');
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
  let revision = 0;
  const drafts = Object.create(null);
  const recovered = new Map();
  const isText = fields => ['people-assign', 'people-profile'].includes(fields.action);

  function recover() {
    try {
      for (const id of Object.keys(localStorage)) {
        if (!id.startsWith(storageKey + ':') && id !== storageKey) continue;
        const saved = JSON.parse(localStorage.getItem(id));
        // The original shared collection can include mixer commands. Never replay them.
        const edits = id === storageKey ? Object.values(saved) : [saved];
        for (const {fields} of edits) {
          if (!isText(fields)) continue;
          const item = id === storageKey ? newId() : id;
          if (id === storageKey) localStorage.setItem(item, JSON.stringify({fields}));
          recovered.set(item, fields);
        }
        if (id === storageKey) localStorage.removeItem(id);
      }
    } catch {
      results.textContent = 'Could not load unsaved People edits';
    }
  }
  recover();

  function newId() {
    return storageKey + ':' + crypto.getRandomValues(new Uint32Array(4)).join('-');
  }

  function persist(edit, remove = false) {
    if (!edit.id) return;
    try {
      if (remove) localStorage.removeItem(edit.id);
      else localStorage.setItem(edit.id, JSON.stringify({fields: edit.fields}));
    } catch {
      results.textContent = 'Local draft storage is unavailable';
    }
  }

  function draft(key, fields, ready = false) {
    const id = isText(fields) ? drafts[key]?.id ?? newId() : null;
    drafts[key] = {fields, ready, id};
    persist(drafts[key]);
    if (ready) flush();
  }

  function finish(key) {
    if (drafts[key] && !drafts[key].failed) {
      drafts[key].ready = true;
      flush();
    }
  }

  async function flush() {
    if (sending || !state || state.error) return;
    const pending = Object.entries(drafts).find(([, edit]) => edit.ready && !edit.failed);
    if (!pending) return;
    const [key, edit] = pending;
    sending = true;
    try {
      const response = await fetch('/actions', {
        method: 'POST',
        headers: {Accept: 'application/json'},
        body: new URLSearchParams(edit.fields),
        keepalive: true,
        signal: AbortSignal.timeout(12000),
      });
      if (!response.ok) throw Error(`Save failed (${response.status})`);
      const result = await response.json();
      if (!result.ok) throw Error(result.message);
      revision++;
      if (drafts[key] === edit) {
        delete drafts[key];
        persist(edit, true);
      } else if (drafts[key] && edit.fields.action === 'people-assign') {
        drafts[key].fields.previous_name = edit.fields.name;
        drafts[key].fields.previous_instrument = edit.fields.instrument.trim();
        persist(drafts[key]);
      }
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
            if (fields.previous_name === previous) fields.previous_name = name;
            if (fields.action === 'people-profile' && fields.musician === previous) {
              fields.musician = name;
              delete drafts[draftKey];
              drafts[`profile:${name}:${draftKey.split(':').at(-1)}`] = pendingEdit;
            }
            persist(pendingEdit);
          }
        }
      }
      results.textContent = result.message;
    } catch (error) {
      edit.failed = true;
      const message = error.name === 'TimeoutError' || error.name === 'TypeError'
        ? 'Save outcome unknown. Check the current values.' : error.message;
      results.textContent = message + (edit.id ? ' Draft retained.' : '');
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
    if (entry.peak === peak) return;
    entry.peak = peak;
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
          previous_name: entry.track.musician, previous_instrument: entry.track.instrument,
        });
      });
      input.addEventListener('blur', () => finish(key));
    }
    mute.addEventListener('click', () => draft(`mute:${key}`, {
      ...fields, action: 'people-mute', muted: !entry.track.muted,
    }, true));
    stereo.addEventListener('click', () => draft(`stereo:${key}`, {
      ...fields, action: 'people-stereo', on: entry.track.link_mismatch
        ? entry.track.stereo : !entry.track.stereo,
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
        heading.textContent = device.name + (device.online ? '' : ' · Offline');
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
          Boolean(pendingMute && !pendingMute.failed);
        entry.mute.setAttribute('aria-pressed', track.muted ?? 'false');
        entry.stereo.disabled = !device.online || !track.stereo_editable ||
          Boolean(pendingStereo && !pendingStereo.failed);
        entry.stereo.textContent = track.link_mismatch ? '!' : 'S';
        entry.stereo.title = track.link_mismatch ? 'Match mixer link to recs tracks' : 'Stereo';
        entry.stereo.setAttribute('aria-label', entry.stereo.title);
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
    if (recovered.size && !unsaved.childElementCount) {
      unsaved.hidden = false;
      for (const [id, fields] of recovered) {
        const row = document.createElement('div');
        const assignment = fields.action === 'people-assign';
        const field = ['name', 'who', 'instruments'].find(f => f in fields);
        const key = assignment ? `${fields.source}:${fields.channels}`
          : `profile:${fields.musician}:${field}`;
        row.textContent = assignment ? `Unsaved ${key}: ${fields.name} · ${fields.instrument} `
          : `Unsaved ${fields.musician} ${field}: ${fields[field]} `;
        function unchanged() {
          try {
            if (localStorage.getItem(id) === JSON.stringify({fields})) return true;
          } catch {
            results.textContent = 'Local draft storage is unavailable';
            return false;
          }
          results.textContent = 'Draft changed in another tab. Reload People to review.';
          return false;
        }
        function discard() {
          persist({id}, true);
          recovered.delete(id);
          row.remove();
          unsaved.hidden = !recovered.size;
        }
        const apply = toggle('Save', 'Save recovered draft');
        apply.addEventListener('click', () => {
          if (!unchanged()) return;
          const track = rows.get(key)?.track;
          if (drafts[key] || (assignment && (!track || track.musician !== fields.previous_name ||
              track.instrument !== fields.previous_instrument))) {
            results.textContent = 'Track or draft changed. Review and edit the current values.';
            return;
          }
          draft(key, fields, true);
          discard();
        });
        const clear = toggle('Discard', 'Discard recovered draft');
        clear.addEventListener('click', () => { if (unchanged()) discard(); });
        row.append(apply, clear);
        unsaved.append(row);
      }
    }
    if (state.error) results.textContent = state.error;
  }

  async function refresh() {
    const request = ++revision;
    const response = await fetch('/people-status', {
      cache: 'no-store', signal: AbortSignal.timeout(3000),
    });
    if (!response.ok) throw Error('People status unavailable');
    const next = await response.json();
    if (request !== revision) return;
    state = next;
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

  poll();
})();
