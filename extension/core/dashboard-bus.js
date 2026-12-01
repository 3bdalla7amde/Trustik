import '../debug/dashboard-events.js';

const local = ['captions', 'asr', 'ocr'];
const downstream = ['serper', 'fetch', 'crawl', 'analysis', 'badge'];
const paid = ['extract', 'serper', 'analysis'];

export function createDashboardBus({ enabled = () => false, publish = () => {}, clock = () => (performance.timeOrigin + performance.now()) / 1000 } = {}) {
  const events = [];
  const rows = new Map();
  const retired = new Set(); // rows removed by a reset: their late events are dropped until the feed shows them again
  let start;
  function append(video, stage, state, note, details, time = clock()) {
    const event = { t: Math.max(0, time - (start ?? time)), video, stage, state,
      ...(note === undefined ? {} : { note }), ...details };
    if (!globalThis.TrustikDashboardEvents.valid(event)) return;
    start ??= time;
    events.push(event);
    publish(event);
    return true;
  }
  function suppress(video, row, time) {
    if (paid.some(stage => row.running.get(stage) > 0)) return;
    for (const stage of ['extract', ...downstream]) {
      if (row.states.has(stage) && !['queued', 'running'].includes(row.states.get(stage))) continue;
      append(video, stage, 'skipped', stage === 'badge' ? 'suppressed' : 'not started', undefined, time);
      row.states.set(stage, 'skipped');
    }
  }
  function markSkipped(video, row, time = clock()) {
    if (row.skipped) return;
    row.skipped = true;
    append(video, 'visit', 'skipped', 'viewer moved on', undefined, time);
    for (const stage of local) {
      if (!['queued', 'running'].includes(row.states.get(stage))) continue;
      append(video, stage, 'skipped', 'not started', undefined, time);
      row.states.set(stage, 'skipped');
    }
    suppress(video, row, time);
  }
  return {
    observe(video) {
      const row = rows.get(video);
      if (row) row.observing = (row.observing ?? 0) + 1;
    },
    serverStage(video, stage, state, time = clock(), note) {
      const row = rows.get(video);
      if (!row || !enabled()) return;
      if (stage === 'visit') markSkipped(video, row, time);
      else if (stage) this.emit(video, stage, state, note, undefined, time);
      else {
        row.observing = Math.max(0, (row.observing ?? 0) - 1);
        if (row.observing) return;
        if (row.skipRequested) markSkipped(video, row, row.skipTime);
        if (row.badge && !row.skipped) this.emit(video, ...row.badge);
        delete row.badge;
      }
    },
    events: () => events.slice().sort((a, b) => a.t - b.t),
    // Forget every row. newFeed also silences work left over from the old feed; without it, videos
    // still in progress reappear with their next event.
    reset({ newFeed = false } = {}) {
      if (newFeed) for (const row of [...rows.keys(), ...events.map(event => event.video)]) retired.add(row);
      rows.clear();
      events.length = 0;
      start = undefined;
    },
    // Any visible row for this video ID.
    has: id => [...rows.keys()].some(row => row.split(':')[0] === id) || events.some(event => event.video.split(':')[0] === id),
    snapshot: () => ({ start, events: events.slice() }),
    restore(snapshot) {
      if (start !== undefined || !Number.isFinite(snapshot?.start) || !Array.isArray(snapshot.events)) return;
      start = snapshot.start;
      for (const event of snapshot.events) {
        if (globalThis.TrustikDashboardEvents.valid(event)) events.push(event);
      }
    },
    emit(video, stage, state, note, details, time = clock()) {
      if (!enabled() || !video) return;
      if (retired.has(video)) {
        if (stage !== 'feed') return;
        retired.delete(video);
      }
      const row = rows.get(video) ?? { states: new Map(), running: new Map(), skipped: false };
      if (row.skipRequested && local.includes(stage)) return;
      if (row.observing && stage === 'badge') {
        row.badge = [stage, state, note, details, time];
        return;
      }
      if (row.skipped && !(paid.includes(stage) && row.running.get(stage) > 0 &&
          ['done', 'failed'].includes(state))) return;
      if (!append(video, stage, state, note, details, time)) return;
      if (paid.includes(stage)) {
        const running = row.running.get(stage) ?? 0;
        if (state === 'running') row.running.set(stage, running + 1);
        else if (['done', 'failed', 'skipped'].includes(state) && running > 0) {
          row.running.set(stage, running - 1);
        }
      }
      row.states.set(stage, state);
      rows.set(video, row);
      if (row.skipped) suppress(video, row, time);
    },
    skip(video, time = clock()) {
      const row = rows.get(video);
      if (!enabled() || !row || row.skipped) return;
      row.skipRequested = true;
      row.skipTime ??= time;
      if (!row.observing) markSkipped(video, row);
    },
  };
}
