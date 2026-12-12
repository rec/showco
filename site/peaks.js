const peakScale = {
  floor: -60,
  yellow: -12,
  orange: -4,
  display(db) {
    return Math.max(0, Math.min(100, 100 * (db - this.floor) / -this.floor));
  },
};

for (const band of ['yellow', 'orange']) {
  document.documentElement.style.setProperty(`--peak-${band}-start`,
    `${peakScale.display(peakScale[band])}%`);
}

function peakDb(peak) {
  return peak > 0 ? 20 * Math.log10(peak) : -Infinity;
}

function peakText(peak) {
  return peak === null ? 'Signal unavailable'
    : peak === 0 ? 'No signal' : `${Math.round(peakDb(peak))} dBFS`;
}

function subscribePeaks(render) {
  const sources = new Map();
  const generations = new Map();
  const events = new EventSource('/waveforms?history=0');

  events.addEventListener('waveform_layout', event => {
    const {source, generation} = JSON.parse(event.data);
    if (generations.get(source) !== generation) {
      generations.set(source, generation);
      sources.delete(source);
      render(source, sources.get(source));
    }
  });
  function reset() {
    generations.clear();
    const names = [...sources.keys()];
    sources.clear();
    for (const source of names) render(source, sources.get(source));
  }
  events.addEventListener('waveform_resync', reset);
  events.addEventListener('error', reset);
  events.addEventListener('waveform', event => {
    const batch = JSON.parse(event.data);
    if (batch.historical || generations.get(batch.source) !== batch.generation) return;
    const channels = sources.get(batch.source) ?? new Map();
    sources.set(batch.source, channels);
    const updated = performance.now();
    for (const track of batch.tracks) {
      track.channels.forEach((channel, index) => {
        let peak = null;
        for (let bucket = 0; bucket < batch.present.length; bucket++) {
          if (batch.present[bucket]) {
            peak = Math.max(peak ?? 0,
              Math.abs(track.minimum[index][bucket]), Math.abs(track.maximum[index][bucket]));
          }
        }
        const entry = channels.get(channel);
        if (entry) {
          entry.peak = peak;
          entry.updated = updated;
        } else {
          channels.set(channel, {peak, updated});
        }
      });
    }
    render(batch.source, channels);
  });
  setInterval(() => {
    const now = performance.now();
    for (const [source, channels] of sources) {
      const count = channels.size;
      for (const [channel, entry] of channels) {
        if (now - entry.updated > 750) channels.delete(channel);
      }
      if (channels.size !== count) render(source, channels);
    }
  }, 250);

  return sources;
}
