import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';
import '../reliability-banner/placement.js';
import '../capture/feed-core.js';
import { orderVideos, resolveCurrent } from '../debug/video-order.js';

const { owner, display, createCoverIndex, currentVideo } = globalThis.TikTrustBannerPlacement;
const origin = 'https://www.tiktok.com';
const a = '7000000000000000001';
const b = '7000000000000000002';
const link = id => `/@creator/video/${id}`;

test('creator and caption can pin a likely row but a duplicate stays unresolved', () => {
  const current = { id: null, state: 'playing', creator: 'creator', caption: 'A caption' };
  const record = { video_id: a, metadata: { author_unique_id: 'Creator', description: 'A caption ' } };
  assert.deepEqual(resolveCurrent([record], current), { ...current, id: a, inferred: true });
  assert.equal(resolveCurrent([record, { ...record, video_id: b }], current).id, null);
  assert.equal(resolveCurrent([record], { ...current, caption: 'A' }).id, null);
});

test('current video follows the visible player as playback changes', () => {
  function card(id, paused, top, bottom) {
    const player = { paused, ended: false, getBoundingClientRect: () => ({ top, bottom, height: bottom - top }) };
    return { player, querySelector: selector => selector === 'video' ? player : description([link(id)]) };
  }
  const first = card(a, true, 0, 500);
  const second = card(b, false, 500, 900);
  const doc = { querySelectorAll: () => [first, second] };
  assert.deepEqual(currentVideo(doc, origin, 800), { id: b, state: 'playing' });
  first.player.paused = false;
  second.player.paused = true;
  assert.deepEqual(currentVideo(doc, origin, 800), { id: a, state: 'playing' });
  assert.deepEqual(currentVideo(doc, origin + link(b), 800), { id: b, state: 'open' });
});

test('new batches append and rows preserve the feed order within each batch', () => {
  const row = (video_id, received_at, item_index) => ({
    video_id, provenance: [{ received_at, item_index, batch_id: String(received_at) }],
  });
  const rows = [row('third', 2, 2), row('first', 2, 0), row('older', 1, 0), row('second', 2, 1)];
  assert.deepEqual(orderVideos(rows).map(r => r.video_id), ['older', 'first', 'second', 'third']);
});

function description(links, count = 1) {
  return { closest: () => ({
    querySelectorAll: selector => selector.startsWith('a[')
      ? links.map(href => ({ getAttribute: () => href }))
      : Array(count).fill({}),
  }) };
}

test('placement requires an unambiguous video link in the description card', () => {
  assert.equal(owner(description([link(a), link(a)]), origin), a);
  assert.equal(owner(description([link(a), link(b)]), origin), null);
  assert.equal(owner(description([link(a)], 2), origin), null);
  assert.equal(owner(description([`https://example.com${link(a)}`]), origin), null);
  assert.equal(owner(description([]), origin), null);
});

test('a captured cover resolves a linkless card across CDN renditions but rejects collisions', () => {
  const path = '/tos-alisg-p-0037/SyntheticObjectKey001';
  const cover = `https://p16-common-sign.tiktokcdn.com${path}~tplv-tiktokx-origin.image?secret=sample`;
  const rendered = `https://p19-common-sign.tiktokcdn.com${path}~tplv-tiktokx-resize.jpeg`;
  const item = globalThis.TTFeedCore.unwrapItem({ id: a, video: { cover } }, 0);
  assert.equal(item.cover_refs[0].includes('?'), false);
  const card = { closest: () => ({
    querySelectorAll: selector => selector.startsWith('a[') ? []
      : selector.includes('img') ? [{ currentSrc: rendered }] : [{}],
  }) };
  const covers = createCoverIndex();
  assert.equal(owner(card, origin, covers), null);
  covers.add([item]);
  assert.equal(owner(card, origin, covers), a);
  assert.equal(covers.match(['data:image/gif;base64,example']), null);
  covers.add([{ ...item, id: b }]);
  assert.equal(owner(card, origin, covers), null);
});

test('label and color require matching record and response IDs', () => {
  const record = { video_id: a, analysis: { video_id: a, mock: true } };
  for (const [label, color] of [
    ['trusted', 'green'], ['needs_double_check', 'yellow'],
    ['misinformation', 'red'], ['unassessed', 'orange'],
  ]) {
    record.analysis.video_assessment = { label, rationale: 'Example explanation' };
    assert.equal(display(record, a).color, color);
    assert.equal(display(record, a).mock, true);
    assert.equal(display(record, a).explanation, 'Example explanation');
  }
  assert.equal(display(record, b), null);
  assert.equal(display({ ...record, video_id: b }, b), null);
  assert.equal(display({ video_id: a }, a), null);
});


test('banner shows caption and analysis outcomes without requiring a verdict', () => {
  const record = { video_id: a, status: 'no_transcript', timings: { attempts: [
    { extractor_id: 'native_captions', outcome: 'none', reason: 'no_caption_track' },
  ] } };
  assert.equal(display(record, a).text, 'No TikTok captions available');
  assert.equal(display(record, b), null);
  record.status = 'analyzing';
  assert.equal(display(record, a).text, 'Analyzing transcript');
  record.analysis = { video_id: a, status: 'no_checkable_claims' };
  assert.deepEqual(display(record, a), { color: 'green', text: 'No checkable claims found', mock: false });
  record.analysis = { video_id: a, status: 'partial', pipeline_stages: [
    { provider: 'gemini', error_code: 'deadline_exceeded' },
  ] };
  assert.equal(display(record, a).text, 'Gemini timed out');
  record.analysis.status = 'failed';
  record.analysis.pipeline_stages[0].error_code = 'gemini_http_429';
  assert.equal(display(record, a).text, 'Gemini rate limit reached');
});

test('banner is a sibling of the whole description and scrolls in normal DOM flow', async () => {
  let nextFrame;
  const events = new Map();
  let attached;
  const caption = {
    isConnected: true,
    after(host) { attached = host; this.nextElementSibling = host; },
  };
  runInNewContext(readFileSync(new URL('../reliability-banner/banner.js', import.meta.url), 'utf8'), {
    TikTrustBannerPlacement: {
      descriptions: 'caption', owner: () => a,
      display: () => ({ color: 'orange', text: 'No TikTok captions available' }),
      createCoverIndex: () => ({}),
      placementFor: () => caption,
    },
    document: {
      body: {},
      querySelectorAll: () => [caption],
      createElement: () => ({
        style: {}, dataset: {}, append() {}, setAttribute() {},
        attachShadow: () => ({ append() {} }),
      }),
    },
    chrome: { runtime: {
      sendMessage: async () => ({ ok: true }),
      onMessage: { addListener() {} },
    } },
    MutationObserver: class { observe() {} },
    setInterval() {},
    addEventListener: (type, callback) => events.set(type, callback),
    setTimeout: callback => { nextFrame = callback; return 1; },
    location: { origin: 'https://www.tiktok.com' },
  });
  nextFrame();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(attached);
  assert.match(attached.style.cssText, /position:relative/);
  assert.equal(attached.style.top, undefined);
  assert.equal(events.has('scroll'), false);
  events.get('resize')();
  nextFrame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(caption.nextElementSibling, attached);
});
