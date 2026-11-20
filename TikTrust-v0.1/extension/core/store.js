// In-memory source of truth with batched, serialised persistence to chrome.storage.local.
// All mutation happens synchronously on the in-memory objects (single JS thread), so there are
// no write races; flush() only persists. Keys: v:<id> record, u:<id> short-lived caption URLs,
// a:<id>:<extractor> large artifact payloads.
// Accepted loss window: state changes newer than `flushMs` can be lost if the worker is killed.
const V = 'v:';
const U = 'u:';
const A = 'a:';

export function createStore({ storage, flushMs = 100, maxRecords = 1000, onError = (e) => console.error(e) }) {
  const videos = new Map();
  const urls = new Map();
  const payloads = new Map();
  const dirty = new Set();
  const dirtyUrls = new Set();
  const removedIds = new Set(); // video ids: remove v:<id> and u:<id>
  const removedKeys = new Set(); // raw storage keys (artifact payloads)
  let timer = null;
  let chain = Promise.resolve();

  function schedule() {
    if (timer) return;
    timer = setTimeout(() => {
      timer = null;
      flush().catch(onError);
    }, flushMs);
  }

  function flush() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    const set = {};
    const rm = [];
    for (const id of dirty) if (videos.has(id)) set[V + id] = videos.get(id);
    for (const id of dirtyUrls) {
      if (urls.has(id)) set[U + id] = urls.get(id);
      else rm.push(U + id);
    }
    for (const [k, v] of payloads) set[k] = v;
    for (const id of removedIds) rm.push(V + id, U + id);
    for (const k of removedKeys) rm.push(k);
    dirty.clear();
    dirtyUrls.clear();
    payloads.clear();
    removedIds.clear();
    removedKeys.clear();
    // A failed write (quota, worker shutdown) must not poison the chain: without the catch, every
    // later flush would be skipped for the rest of the worker's life. The caller still sees the error.
    const run = chain.catch(() => {}).then(async () => {
      if (Object.keys(set).length) await storage.set(set);
      if (rm.length) await storage.remove(rm);
    });
    chain = run;
    return run;
  }

  function prune() {
    if (videos.size <= maxRecords + 50) return;
    const sorted = [...videos.values()].sort((a, b) => a.timings.discovered_at - b.timings.discovered_at);
    let toDrop = videos.size - maxRecords;
    for (const rec of sorted) {
      if (toDrop <= 0) break;
      if (['discovered', 'extracting', 'analysis_queued', 'analyzing'].includes(rec.status)) continue;
      for (const a of Object.values(rec.artifacts || {})) if (a.data_ref) removedKeys.add(a.data_ref);
      videos.delete(rec.video_id);
      urls.delete(rec.video_id);
      removedIds.add(rec.video_id);
      toDrop--;
    }
  }

  return {
    async load() {
      const all = await storage.get(null);
      for (const [k, v] of Object.entries(all || {})) {
        if (k.startsWith(V)) videos.set(k.slice(V.length), v);
        else if (k.startsWith(U)) urls.set(k.slice(U.length), v);
      }
    },
    get: (id) => videos.get(id),
    all: () => [...videos.values()],
    size: () => videos.size,
    create(rec) {
      videos.set(rec.video_id, rec);
      dirty.add(rec.video_id);
      prune();
      schedule();
    },
    touch(id) {
      dirty.add(id);
      schedule();
    },
    putUrls(id, list) {
      if (list && list.length) urls.set(id, list);
      else urls.delete(id);
      dirtyUrls.add(id);
      schedule();
    },
    getUrls: (id) => urls.get(id) || [],
    delUrls(id) {
      urls.delete(id);
      dirtyUrls.add(id);
      schedule();
    },
    // Returns the storage key to keep in artifact.data_ref.
    putPayload(id, extractorId, payload) {
      const key = `${A}${id}:${extractorId}`;
      payloads.set(key, payload);
      schedule();
      return key;
    },
    async getPayload(ref) {
      if (payloads.has(ref)) return payloads.get(ref);
      const got = await storage.get(ref);
      return got ? got[ref] : undefined;
    },
    flush,
    async clearAll() {
      videos.clear();
      urls.clear();
      payloads.clear();
      dirty.clear();
      dirtyUrls.clear();
      removedIds.clear();
      removedKeys.clear();
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      await chain.catch(() => {});
      const all = await storage.get(null);
      const keys = Object.keys(all || {}).filter((k) => k.startsWith(V) || k.startsWith(U) || k.startsWith(A));
      if (keys.length) await storage.remove(keys);
    },
  };
}
