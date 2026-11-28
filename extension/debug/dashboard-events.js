(() => {
  const stages = ['feed', 'captions', 'asr', 'ocr', 'extract', 'serper', 'fetch', 'crawl', 'analysis', 'badge', 'visit'];
  const states = ['queued', 'running', 'done', 'failed', 'skipped', 'fallback', 'na', 'nobadge'];
  const optional = ['note', 'legacy', 'label', 'kind', 'meta'];
  function valid(event) {
    if (!event || typeof event !== 'object' || Array.isArray(event)) return false;
    const { t, video, stage, state, kind, note } = event;
    return Object.keys(event).every(key => ['t', 'video', 'stage', 'state', ...optional].includes(key)) &&
      optional.every(key => !Object.hasOwn(event, key) ||
        (typeof event[key] === 'string' && event[key].length <= 160 &&
          !/https?:\/\/|^\s*http/i.test(event[key]))) &&
      Number.isFinite(t) && t >= 0 &&
      typeof video === 'string' && /^[a-z0-9:_-]{1,120}$/i.test(video) && !/^http/i.test(video) &&
      stages.includes(stage) && states.includes(state) &&
      (kind === undefined || ['video', 'carousel'].includes(kind)) &&
      (stage !== 'visit' || state === 'skipped') &&
      (state !== 'nobadge' || stage === 'badge') &&
      (stage !== 'badge' || state !== 'done' || ['Trusted', 'Misleading', 'Misinformation detected'].includes(note));
  }
  function parseEvents(json) {
    const file = JSON.parse(json);
    const events = file?.format === 'trustik-dashboard-v1' ? file.events : file;
    if (!Array.isArray(events)) throw new Error('Expected an array of events.');
    const index = events.findIndex(event => !valid(event));
    if (index !== -1) throw new Error('Invalid event at position ' + (index + 1) + '.');
    return events.sort((a, b) => a.t - b.t);
  }
  globalThis.TrustikDashboardEvents = { valid, parseEvents };
})();
