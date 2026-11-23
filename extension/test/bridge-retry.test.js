import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';

test('bridge keeps retrying a worker that is slow to start instead of giving up after three tries', async () => {
  const listeners = new Map();
  const posted = [];
  const events = [];
  const sent = [];
  let failuresLeft = 6; // old code gave up after 3 attempts and never recovered
  const page = {
    addEventListener: (name, handler) => listeners.set(name, handler),
    postMessage: m => posted.push(m),
    dispatchEvent: event => events.push(event.type),
  };
  runInNewContext(readFileSync(new URL('../capture/bridge.js', import.meta.url), 'utf8'), {
    window: page,
    Event,
    location: { origin: 'https://www.tiktok.com' },
    crypto: { randomUUID: () => 'session-1' },
    chrome: { runtime: { id: 'ext', async sendMessage(message) {
      if (failuresLeft-- > 0) throw new Error('Could not establish connection. Receiving end does not exist.');
      sent.push(message);
      return { ok: true };
    } } },
    setInterval() {},
    setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms, 1)), // compress the back-off
  });
  const feed = { __tiktrust: 'FEED_BATCH', v: 1, batch: { feed_type: 'for_you', endpoint: 'dom:rendered-feed', batch_id: 'b', batch_size: 1, received_at: 1 },
    items: [{ id: '7000000000000000001', index: 0, description: '', author_unique_id: 'u', hashtags: [], create_time: 0, view_count: 0, tracks: [] }] };
  listeners.get('message')({ source: page, origin: 'https://www.tiktok.com', data: feed });
  for (let i = 0; i < 200 && sent.length < 2; i++) await new Promise(resolve => setTimeout(resolve, 5));
  assert.deepEqual(sent.map(m => m.type), ['PAGE_SESSION', 'DISCOVERED'], 'session first, then the first batch, in order');
  assert.equal(sent[1].items[0].video_id, '7000000000000000001');
  assert.equal(sent[1].items[0].metadata.view_count, 0);
  assert.ok(posted.some(m => m.__tiktrust === 'BRIDGE_READY'), 'readiness is announced once the session is accepted');
  assert.deepEqual(events, ['tiktrust-visit-session-ready']);
});
