import '../debug/dashboard-events.js';

const local = ['captions', 'asr', 'ocr'];
const downstream = ['serper', 'fetch', 'crawl', 'analysis', 'badge'];
const paid = ['extract', 'serper', 'analysis'];

export function createDashboardBus({ enabled = () => false, publish = () => {}, clock = () => Date.now() / 1000 } = {}) {
  const events = [];
  const rows = new Map();
  let start;
  function append(video, stage, state, note, details) {
    const time = clock();
    const event = { t: Math.max(0, time - (start ?? time)), video, stage, state,
      ...(note === undefined ? {} : { note }), ...details };
    if (!globalThis.TrustikDashboardEvents.valid(event)) return;
    start ??= time;
    events.push(event);
    publish(event);
    return true;
  }
  function suppress(video, row) {
    if (paid.some(stage => row.running.get(stage) > 0)) return;
    for (const stage of ['extract', ...downstream]) {
      if (row.states.has(stage) && !['queued', 'running'].includes(row.states.get(stage))) continue;
      append(video, stage, 'skipped', stage === 'badge' ? 'suppressed' : 'not started');
      row.states.set(stage, 'skipped');
    }
  }
  function markSkipped(video, row) {
    if (row.skipped) return;
    row.skipped = true;
    append(video, 'visit', 'skipped', 'viewer moved on');
    for (const stage of local) {
      if (!['queued', 'running'].includes(row.states.get(stage))) continue;
      append(video, stage, 'skipped', 'not started');
      row.states.set(stage, 'skipped');
    }
    suppress(video, row);
  }
  return {
    observe(video) {
      const row = rows.get(video);
      if (row) row.observing = true;
    },
    serverStage(video, stage, state) {
      const row = rows.get(video);
      if (!row || !enabled()) return;
      if (stage === 'visit') markSkipped(video, row);
      else if (stage) this.emit(video, stage, state);
      else {
        row.observing = false;
        if (row.skipRequested) markSkipped(video, row);
        if (row.badge && !row.skipped) this.emit(video, ...row.badge);
        delete row.badge;
      }
    },
    events: () => events.slice(),
    emit(video, stage, state, note, details) {
      if (!enabled() || !video) return;
      const row = rows.get(video) ?? { states: new Map(), running: new Map(), skipped: false };
      if (row.skipRequested && local.includes(stage)) return;
      if (row.observing && stage === 'badge') {
        row.badge = [stage, state, note, details];
        return;
      }
      if (row.skipped && !(paid.includes(stage) && row.running.get(stage) > 0 &&
          ['done', 'failed'].includes(state))) return;
      if (!append(video, stage, state, note, details)) return;
      if (paid.includes(stage)) {
        const running = row.running.get(stage) ?? 0;
        if (state === 'running') row.running.set(stage, running + 1);
        else if (['done', 'failed', 'skipped'].includes(state) && running > 0) {
          row.running.set(stage, running - 1);
        }
      }
      row.states.set(stage, state);
      rows.set(video, row);
      if (row.skipped) suppress(video, row);
    },
    skip(video) {
      const row = rows.get(video);
      if (!enabled() || !row || row.skipped) return;
      row.skipRequested = true;
      if (!row.observing) markSkipped(video, row);
    },
  };
}
