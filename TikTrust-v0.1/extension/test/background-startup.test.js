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
