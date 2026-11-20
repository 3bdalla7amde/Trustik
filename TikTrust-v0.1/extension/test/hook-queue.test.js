import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { rawItem } from './_helpers.js';

const origin = 'https://www.tiktok.com';

// Runs hook.js against a fake page. `cards` is a live array the fake document returns for card queries.
function loadHook({ cards = [], hydrated = null } = {}) {
  const messages = [];
  const listeners = new Map();
  const timers = [];
  let apiResponse = null;
  const page = {
    TTFeedCore: globalThis.TTFeedCore,
    addEventListener: (name, handler) => listeners.set(name, handler),
    postMessage: message => messages.push(message),
    fetch: async () => ({ clone: () => ({ json: async () => apiResponse }) }),
  };
  function XHR() {}
  XHR.prototype.open = () => {};
  XHR.prototype.send = () => {};
  runInNewContext(readFileSync(new URL('../capture/hook.js', import.meta.url), 'utf8'), {
    window: page,
    location: { pathname: '/foryou', origin },
    document: {
      readyState: 'complete',
      addEventListener() {},
      querySelectorAll: () => cards,
      getElementById: id => hydrated && id === '__UNIVERSAL_DATA_FOR_REHYDRATION__'
        ? { tagName: 'SCRIPT', textContent: JSON.stringify({ __DEFAULT_SCOPE__: { 'webapp.recommend': { itemList: hydrated } } }) }
        : null,
    },
    MutationObserver: class { observe() {} disconnect() {} },
    XMLHttpRequest: XHR,
    setTimeout: (fn, delay) => { timers.push({ fn, delay }); return timers.length; },
    setInterval() {},
  });
  return {
    page, messages, timers,
    setApi: value => { apiResponse = value; },
    fetchFeed: () => page.fetch('/api/recommend/item_list/?n=1'),
    bridgeReady: () => listeners.get('message')({ source: page, origin, data: { __tiktrust: 'BRIDGE_READY' } }),
    batches: () => messages.filter(m => m.__tiktrust === 'FEED_BATCH'),
    // The hook also arms a 15 s observer clean-up timer; scans are the short ones.
    scanTimers: () => timers.filter(t => t.delay <= 2000),
    runNextTimer: () => { const i = timers.findIndex(t => t.delay <= 2000); if (i >= 0) timers.splice(i, 1)[0].fn(); },
  };
}

const card = (props, { index = '0', author = null, cover = null } = {}) => {
  const attrs = { 'data-scroll-index': index };
  return {
    __reactFiber$t: { memoizedProps: props },
    getAttribute: name => attrs[name] ?? null,
    setAttribute: (name, value) => { attrs[name] = value; },
    querySelector: selector => selector.startsWith('a[') && author ? { getAttribute: () => `/@${author}` }
      : selector === 'img[alt]' && cover ? { getAttribute: () => cover } : null,
    attrs,
  };
};

test('the first hydrated videos survive a slow bridge even when many later batches pile up', async () => {
  const hydrated = [1, 2, 3].map(n => rawItem(n));
  const hook = loadHook({ hydrated });
  for (let n = 0; n < 40; n++) {
    hook.setApi({ itemList: [rawItem(100 + n)] });
    await hook.fetchFeed();
    await new Promise(resolve => setImmediate(resolve));
  }
  hook.bridgeReady();
  const ids = hook.batches().flatMap(m => m.items.map(item => item.id));
  for (const item of hydrated) assert.ok(ids.includes(item.id), `first video ${item.id} was dropped`);
  assert.equal(ids.length, 43, 'nothing is evicted');
  assert.equal(hook.batches()[0].items.length, 3, 'order is preserved: hydrated batch first');
});

test('rendered cards are delivered as ONE batch per scan and tagged with their video id', () => {
  const items = [1, 2, 3, 4].map(n => rawItem(n));
  const cards = [card({ itemList: items.map(video => ({ video })) }, { index: '0' }), card({ itemList: items.map(video => ({ video })) }, { index: '1' })];
  const hook = loadHook({ cards });
  hook.bridgeReady();
  hook.runNextTimer(); // first DOM scan
  const batches = hook.batches().filter(m => m.batch.endpoint === 'dom:rendered-feed');
  assert.equal(batches.length, 1);
  assert.deepEqual(Array.from(batches[0].items, item => item.id), items.map(item => item.id));
  assert.equal(batches[0].batch.batch_size, 4);
  assert.equal(cards[0].attrs['data-tiktrust-video-id'], items[0].id);
  assert.equal(cards[1].attrs['data-tiktrust-video-id'], items[1].id);
});

test('a card whose cover cannot be matched is still tagged by its scroll index when the creator agrees', () => {
  const items = [1, 2].map(n => rawItem(n));
  items.forEach(item => { item.video.cover = `https://p16.tiktokcdn.com/obj/real-cover-${item.id}~x.jpeg`; });
  const placeholder = 'https://p16.tiktokcdn.com/obj/placeholder~x.webp';
  const good = card({ itemList: items.map(video => ({ video })) }, { index: '1', author: 'example_user', cover: placeholder });
  const wrongCreator = card({ itemList: items.map(video => ({ video })) }, { index: '0', author: 'somebody_else', cover: placeholder });
  const hook = loadHook({ cards: [good, wrongCreator] });
  hook.bridgeReady();
  hook.runNextTimer();
  assert.equal(good.attrs['data-tiktrust-video-id'], items[1].id);
  assert.equal(wrongCreator.attrs['data-tiktrust-video-id'], undefined, 'creator mismatch is never guessed');
});

test('cards that React has not hydrated yet are retried until their data appears', () => {
  const items = [1, 2, 3].map(n => rawItem(n));
  const pending = card({});
  const hook = loadHook({ cards: [pending] });
  hook.bridgeReady();
  hook.runNextTimer();
  assert.equal(hook.batches().length, 0);
  assert.equal(hook.scanTimers().length, 1, 'a retry was scheduled');
  assert.equal(hook.scanTimers()[0].delay, 500);
  pending.__reactFiber$t.memoizedProps = { itemList: items.map(video => ({ video })) }; // hydration finished, no DOM mutation
  hook.runNextTimer();
  assert.deepEqual(Array.from(hook.batches()[0].items, item => item.id), items.map(item => item.id));
  assert.equal(hook.scanTimers().length, 0, 'retrying stops once everything is read');
});
