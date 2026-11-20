import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { feedResponse, discovered } from './_helpers.js';

const core = globalThis.TTFeedCore;
const items = (n, start) => discovered(core.extractPrimaryList(feedResponse(n, { start })), { batch_id: `b${start}` })
  .map(item => ({ ...item, track_urls: [], metadata: { ...item.metadata, caption_tracks: [] } }));

test('page messages that arrive during Feed refresh wait and are applied, never refused', async () => {
  const data = {};
  const reloaded = [];
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let listener;
  let downloads = 0;
  globalThis.chrome = {
    storage: { local: {
      async get(keys) {
        if (keys == null) return structuredClone(data);
        const out = {};
        for (const key of [].concat(keys)) if (key in data) out[key] = structuredClone(data[key]);
        return out;
      },
      async set(obj) { Object.assign(data, structuredClone(obj)); },
      async remove(keys) { for (const key of [].concat(keys)) delete data[key]; },
    } },
    runtime: {
      getManifest: () => ({ version: '0.1.0' }),
      onMessage: { addListener(fn) { listener = fn; } },
      sendMessage: async () => {},
    },
    downloads: {
      onChanged: { addListener() {}, removeListener() {} },
      async download() { if (++downloads === 1) await gate; return downloads; },
      async search() { return [{ state: 'complete' }]; },
    },
    tabs: {
      query: async () => [{ id: 7 }],
      reload: async id => { reloaded.push(id); },
      sendMessage: async () => {},
    },
  };
  try {
    await import('../background.js');
    const call = (msg, tab = 7) => new Promise(resolve => listener({ v: 1, ...msg }, { tab: { id: tab } }, resolve));

    assert.equal((await call({ type: 'PAGE_SESSION', session_id: 'old' })).ok, true);
    assert.equal((await call({ type: 'DISCOVERED', session_id: 'old', items: items(2, 1) })).ok, true);

    let refreshDone = false;
    const refresh = call({ type: 'REFRESH_FEED' }).then(r => { refreshDone = true; return r; });
    await new Promise(resolve => setTimeout(resolve, 20)); // refresh is now blocked inside its first download

    // The reloaded page announces itself and sends its first (pre-rendered) videos mid-refresh.
    let sessionAnswered = false;
    let batchAnswered = false;
    const session = call({ type: 'PAGE_SESSION', session_id: 'new' }).then(r => { sessionAnswered = true; return r; });
    const batch = call({ type: 'DISCOVERED', session_id: 'new', items: items(3, 100) }).then(r => { batchAnswered = true; return r; });
    await new Promise(resolve => setTimeout(resolve, 20));
    assert.equal(sessionAnswered || batchAnswered, false, 'held, not refused');
    assert.equal((await call({ type: 'REFRESH_FEED' })).ok, false, 'a second refresh is refused');

    release();
    assert.equal((await refresh).ok, true);
    assert.equal((await session).ok, true);
    const accepted = await batch;
    assert.equal(accepted.ok, true);
    assert.equal(accepted.created, 3);
    assert.deepEqual(reloaded, [7]);

    const listed = await call({ type: 'LIST_VIDEOS', tab_id: 7 });
    assert.equal(listed.videos.length, 3, 'all first videos of the new feed survive; none of the old feed does');
    assert.ok(refreshDone);
  } finally {
    await new Promise(resolve => setTimeout(resolve, 400)); // let the coalesced change notification fire
    delete globalThis.chrome;
  }
});
