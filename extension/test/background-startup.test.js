import test from 'node:test';
import assert from 'node:assert/strict';

test('a failed settings load is reported and the next message can start the worker', async () => {
  let reads = 0;
  let messageListener;
  globalThis.chrome = {
    storage: { local: { async get() {
      if (++reads === 1) throw new Error('No SW');
      return {};
    } } },
    runtime: {
      getManifest: () => ({ version: '0.1.0' }),
      onMessage: { addListener(listener) { messageListener = listener; } },
    },
  };
  try {
    await import('../background.js');
    assert.equal(reads, 0);
    const getSettings = () => new Promise(resolve => messageListener({ type: 'GET_SETTINGS', v: 1 }, {}, resolve));
    assert.match((await getSettings()).error, /loading settings: No SW/);
    const result = await getSettings();
    assert.equal(result.ok, true);
    assert.equal(result.settings.enabled, true);
  } finally {
    delete globalThis.chrome;
  }
});

for (const oldDeadline of [6000, 20000, 28000]) {
  test(`loading settings upgrades the saved ${oldDeadline} ms deadline`, async () => {
    const { createSettings } = await import('../core/settings.js');
    const saved = { backendUrl: 'http://127.0.0.1:8000', maxClaims: 2, analyzeDeadlineMs: oldDeadline };
    const writes = [];
    const storage = {
      async get() { return { settings: structuredClone(saved) }; },
      async set({ settings }) {
        writes.push(structuredClone(settings));
        Object.assign(saved, settings);
      },
    };
    assert.equal((await createSettings(storage).load()).analyzeDeadlineMs, 45000);
    assert.equal((await createSettings(storage).load()).analyzeDeadlineMs, 45000);
    assert.deepEqual(writes, [{ backendUrl: 'http://127.0.0.1:8000', maxClaims: 2, analyzeDeadlineMs: 45000 }]);
    saved.analyzeDeadlineMs = 15000;
    assert.equal((await createSettings(storage).load()).analyzeDeadlineMs, 15000);
    assert.equal(writes.length, 1);
  });
}

test('worker restart prioritizes the persisted active visit without a new observation', async () => {
  const { FakeStorage, mockResponse, sleep } = await import('./_helpers.js');
  const { newTimings } = await import('../core/timing.js');
  const storage = new FakeStorage();
  const active = '7000000000000000001';
  const queued = '7000000000000000002';
  const transcript = { text: 'A claim.', source: 'native_captions', language: 'en', completeness: 'complete' };
  for (const video_id of [queued, active]) {
    storage.data['v:' + video_id] = {
      video_id, transcript, metadata: {}, provenance: [], status: 'analysis_queued', timings: newTimings(Date.now()),
    };
  }
  storage.data.settings = {
    backendUrl: 'http://127.0.0.1:8000', enableAdaptiveScheduler: true, schedulerShadowMode: false, analysisConcurrency: 1,
  };
  storage.data.feed_sessions = {
    7: { id: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', videos: [queued, active],
      shadow_visits: [{ video_id: active, visit_generation: 4, shadow_analysis_ids: [queued] }] },
  };
  let listener;
  const requests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (_url, init) => {
    const req = JSON.parse(init.body);
    requests.push(req.video_id);
    return Response.json(mockResponse(req));
  };
  globalThis.chrome = {
    storage: { local: storage },
    runtime: {
      getManifest: () => ({ version: '0.1.0' }),
      sendMessage() {},
      onMessage: { addListener(value) { listener = value; } },
    },
  };
  try {
    await import('../background.js?restart');
    await new Promise(resolve => listener({ type: 'GET_SETTINGS', v: 1 }, {}, resolve));
    for (let i = 0; i < 20 && !requests.length; i++) await sleep(5);
    assert.equal(requests[0], active);
  } finally {
    await sleep(175);
    globalThis.fetch = originalFetch;
    delete globalThis.chrome;
  }
});
