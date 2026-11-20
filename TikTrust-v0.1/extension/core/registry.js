// Extractor registry. Adding an extractor = one module + one register() call.
//
// Extractor interface:
//   id, version, capability ('metadata'|'transcript'|'signals'|...), runtime ('worker'|'offscreen'|'backend')
//   maxConcurrent optional cap on simultaneous runs across all videos
//   run(video, ctx) -> Promise<{ outcome: 'ok'|'none'|'failed', reason?, transcript?, metadata?, signals?, payload? }>
//     ctx = { signal, clock, getUrls(), getSettings() }
//     'none' = ran and definitively has nothing; the plan advances immediately.
//     The executor enforces timeouts; an extractor that ignores `signal` still gets cut off.
const RUNTIMES = ['worker', 'offscreen', 'backend'];

export function createRegistry() {
  const map = new Map();
  return {
    register(ext) {
      for (const k of ['id', 'version', 'capability', 'runtime']) {
        if (typeof ext[k] !== 'string' || !ext[k]) throw new Error(`extractor missing ${k}`);
      }
      if (!RUNTIMES.includes(ext.runtime)) throw new Error(`bad runtime for ${ext.id}`);
      if (typeof ext.run !== 'function') throw new Error(`extractor ${ext.id} has no run()`);
      if (map.has(ext.id)) throw new Error(`duplicate extractor ${ext.id}`);
      map.set(ext.id, ext);
      return this;
    },
    get: (id) => map.get(id),
    ids: () => [...map.keys()],
  };
}
