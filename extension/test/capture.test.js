import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { sanitizeDiscovered } from '../core/sanitize.js';
import { feedResponse, rawItem } from './_helpers.js';

const core = globalThis.TTFeedCore;

test('identifyRequest: endpoint must agree with the active page route', () => {
  assert.equal(core.identifyRequest('/api/recommend/item_list/?x=1', '/', 'https://www.tiktok.com').feed_type, 'for_you');
  assert.equal(core.identifyRequest('/api/recommend/item_list/', '/foryou', 'https://www.tiktok.com').feed_type, 'for_you');
  assert.equal(core.identifyRequest('/api/following/item_list/', '/following', 'https://www.tiktok.com').feed_type, 'following');
  assert.equal(core.identifyRequest('/api/post/item_list/', '/@someone', 'https://www.tiktok.com').feed_type, 'profile');
  assert.equal(core.identifyRequest('/api/post/item_list/', '/', 'https://www.tiktok.com'), null);
  assert.equal(core.identifyRequest('/api/related/item_list/', '/', 'https://www.tiktok.com'), null);
  assert.equal(core.identifyRequest('https://evil.example/api/recommend/item_list/', '/', 'https://www.tiktok.com'), null);
});

test('extractPrimaryList: only the primary list, with original positions', () => {
  const items = core.extractPrimaryList(feedResponse(10));
  assert.equal(items.length, 10);
  assert.deepEqual(items.map((i) => i.index), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  const ids = new Set(items.map((i) => i.id));
  assert.ok(!ids.has(rawItem(900).id) && !ids.has(rawItem(902).id), 'related/nested decoys must be excluded');
});

test('extractPrimaryList: skipped entries keep correct item_index; duplicates collapse', () => {
  const resp = { itemList: [rawItem(1), { junk: true }, rawItem(2), rawItem(2)] };
  const items = core.extractPrimaryList(resp);
  assert.deepEqual(items.map((i) => [i.id.slice(-1), i.index]), [['1', 0], ['2', 2]]);
});

test('extractPrimaryList: wrapped and data-wrapped shapes; empty list does not fall through', () => {
  assert.equal(core.extractPrimaryList({ data: { itemList: [rawItem(1, { wrapper: true })] } }).length, 1);
  assert.equal(core.extractPrimaryList({ itemList: [], related: [rawItem(5)] }).length, 0);
  assert.deepEqual(core.extractPrimaryList(null), []);
});

test('unwrapItem: tracks, hashtags, no track case', () => {
  const a = core.unwrapItem(rawItem(1), 0);
  assert.equal(a.tracks.length, 1);
  assert.equal(a.tracks[0].language, 'eng-US');
  assert.deepEqual(a.hashtags, ['example']);
  assert.equal(core.unwrapItem(rawItem(2, { tracks: false }), 0).tracks.length, 0);
});

test('sanitizeDiscovered rejects spoofed/malformed input', () => {
  const good = { video_id: '7000000000000000001', metadata: { description: 'x' }, track_urls: [{ language: 'en', url: 'https://a.tiktokcdn.com/x' }], provenance: { feed_type: 'for_you', endpoint: '/e', batch_id: 'b', item_index: 0, batch_size: 1, received_at: 1 } };
  assert.ok(sanitizeDiscovered(good));
  assert.equal(sanitizeDiscovered({ ...good, video_id: 'abc' }), null);
  assert.equal(sanitizeDiscovered({ ...good, provenance: { ...good.provenance, feed_type: 'weird' } }), null);
  assert.equal(sanitizeDiscovered({ ...good, provenance: { ...good.provenance, batch_size: 0 } }), null);
  assert.equal(sanitizeDiscovered(null), null);
});


test('localized TikTok home and feed routes accept primary feed requests', () => {
  for (const path of ['/en', '/en/', '/en?lang=en', '/ar', '/en/foryou', '/ar/foryou/']) {
    assert.equal(core.routeType(path), 'for_you', path);
    assert.equal(core.identifyRequest('/api/recommend/item_list/', path, 'https://www.tiktok.com').feed_type, 'for_you');
  }
  assert.equal(core.routeType('/en/following'), 'following');
  assert.equal(core.routeType('/en/@someone'), 'profile');
  assert.equal(core.identifyRequest('/api/post/item_list/', '/en', 'https://www.tiktok.com'), null);
  assert.equal(core.routeType('/entertainment'), null);
  assert.equal(core.routeType('/en/@someone/video/7000000000000000001'), null);
});
