import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';

test('startup capture uses only ordered For You members, excluding unrelated cached videos', () => {
  const { initialForYouItems, extractPrimaryList } = globalThis.TTFeedCore;
  const first = '7000000000000000001';
  const second = '7000000000000000002';
  const unrelated = '7000000000000000003';
  const payload = {
    ItemList: { recommend: { list: [second, first] } },
    ItemModule: { [first]: { id: first }, [second]: { id: second }, [unrelated]: { id: unrelated } },
  };
  assert.deepEqual(extractPrimaryList(initialForYouItems('SIGI_STATE', payload)).map(item => item.id), [second, first]);
  assert.equal(initialForYouItems('SIGI_STATE', { ItemModule: payload.ItemModule }), null);
  const scope = { 'webapp.recommend': { itemList: [{ id: second }] }, 'webapp.video-detail': { itemList: [{ id: unrelated }] } };
  assert.deepEqual(extractPrimaryList(initialForYouItems('__UNIVERSAL_DATA_FOR_REHYDRATION__', { __DEFAULT_SCOPE__: scope })).map(item => item.id), [second]);
});

test('hook replays the first four hydrated videos when bridge starts late', () => {
  const messages = [];
  const listeners = new Map();
  const items = Array.from({ length: 4 }, (_, index) => ({ id: String(7000000000000000000n + BigInt(index)) }));
  const page = {
    TTFeedCore: globalThis.TTFeedCore,
    addEventListener: (name, handler) => listeners.set(name, handler),
    postMessage: message => messages.push(message),
    fetch() {},
  };
  function XHR() {}
  XHR.prototype.open = () => {};
  XHR.prototype.send = () => {};
  runInNewContext(readFileSync(new URL('../capture/hook.js', import.meta.url), 'utf8'), {
    window: page,
    location: { pathname: '/en', origin: 'https://www.tiktok.com' },
    document: {
      readyState: 'complete',
      addEventListener() {},
      getElementById: id => id === '__UNIVERSAL_DATA_FOR_REHYDRATION__' ? {
        tagName: 'SCRIPT',
        textContent: JSON.stringify({ __DEFAULT_SCOPE__: { 'webapp.recommend': { itemList: items } } }),
      } : null,
    },
    MutationObserver: class { observe() {} disconnect() {} },
    XMLHttpRequest: XHR,
    setTimeout() {},
    setInterval() {},
    requestAnimationFrame() { return 1; },
  });
  assert.equal(messages.filter(m => m.__tiktrust === 'FEED_BATCH').length, 0);
  listeners.get('message')({ source: page, origin: 'https://www.tiktok.com', data: { __tiktrust: 'BRIDGE_READY' } });
  const batches = messages.filter(m => m.__tiktrust === 'FEED_BATCH');
  assert.equal(batches.length, 1);
  assert.deepEqual(Array.from(batches[0].items, item => item.id), items.map(item => item.id));
});

test('bridge repeats readiness for a late main-world hook after session initialization', async () => {
  const listeners = new Map();
  const messages = [];
  const deliveries = [];
  let announce;
  const page = {
    addEventListener: (name, handler) => listeners.set(name, handler),
    postMessage: message => messages.push(message),
  };
  runInNewContext(readFileSync(new URL('../capture/bridge.js', import.meta.url), 'utf8'), {
    window: page,
    location: { origin: 'https://www.tiktok.com' },
    crypto: { randomUUID: () => 'synthetic-session' },
    chrome: { runtime: { id: 'test-extension', sendMessage: async message => { deliveries.push(message); return { ok: true }; } } },
    setInterval: callback => { announce = callback; },
    setTimeout,
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(deliveries[0].type, 'PAGE_SESSION');
  messages.length = 0; // The hook was not listening to the first announcement.
  listeners.get('message')({ source: page, origin: 'https://www.tiktok.com', data: { __tiktrust: 'HOOK_READY', v: 1 } });
  assert.equal(messages[0].__tiktrust, 'BRIDGE_READY');
  announce();
  assert.equal(messages.filter(message => message.__tiktrust === 'BRIDGE_READY').length, 2);
});

test('v0.6: the first For You videos embedded as webapp.updated-items are captured in feed order', () => {
  const { initialForYouItems, extractPrimaryList } = globalThis.TTFeedCore;
  const ids = ['7684180106167913730', '7709500629428866337', '7688009306343492865'];
  const scope = { 'webapp.app-context': {}, 'webapp.updated-items': ids.map(id => ({ id, desc: 'synthetic' })) };
  assert.deepEqual(extractPrimaryList(initialForYouItems('__UNIVERSAL_DATA_FOR_REHYDRATION__', { __DEFAULT_SCOPE__: scope })).map(item => item.id), ids);
  // webapp.recommend still wins when TikTok sends it; an empty or missing list means nothing embedded.
  assert.deepEqual(extractPrimaryList(initialForYouItems('__UNIVERSAL_DATA_FOR_REHYDRATION__',
    { __DEFAULT_SCOPE__: { ...scope, 'webapp.recommend': { itemList: [{ id: ids[2] }] } } })).map(item => item.id), [ids[2]]);
  assert.equal(initialForYouItems('__UNIVERSAL_DATA_FOR_REHYDRATION__', { __DEFAULT_SCOPE__: { 'webapp.updated-items': [] } }), null);
  assert.equal(initialForYouItems('__UNIVERSAL_DATA_FOR_REHYDRATION__', { __DEFAULT_SCOPE__: {} }), null);
});
