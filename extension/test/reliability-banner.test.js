import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';
import '../ui/assessment-copy.js';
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

test('a shared visible player resolves its tagged video through nested feed wrappers', () => {
  const tagged = { getAttribute: () => a };
  const player = {
    paused: false, ended: false, closest: selector => selector.includes('tiktrust') ? tagged : null,
    getBoundingClientRect: () => ({ top: 0, bottom: 500, height: 500 }),
  };
  const wrapper = { querySelector: selector => selector === 'video' ? player : null };
  const doc = { querySelectorAll: () => [wrapper, { ...wrapper }] };
  assert.deepEqual(currentVideo(doc, origin, 800), { id: a, state: 'playing' });
});

test('the paused feed player can be identified from its XGPlayer wrapper', () => {
  const card = (id, top) => ({ querySelector: selector => selector === 'video' ? {
    paused: true, closest: () => ({ id: `xgwrapper-0-${id}` }),
    getBoundingClientRect: () => ({ top, bottom: top + 650, height: 650 }),
  } : null });
  const doc = { querySelectorAll: () => [card(a, 16), card(b, 687)] };
  assert.deepEqual(currentVideo(doc, origin, 800), { id: a, state: 'in_view' });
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

test('verdict badges require a decisive traced assessment for the matching video', () => {
  const record = { video_id: a, analysis: { video_id: a, status: 'completed', claims: [] } };
  for (const [label, color] of [['trusted', 'green'], ['misinformation', 'red']]) {
    const trusted = label === 'trusted';
    record.analysis.claims = [{ claim_id: 'central', assessment: { label: trusted ? 'supported' : 'contradicted' } }];
    record.analysis.video_assessment = {
      label, rationale: 'Example explanation', main_message_assessed: true, material_claim_ids: ['central'],
      policy_trace: { trusted_eligible: trusted, misinformation_eligible: !trusted, contradicted_central_claim_ids: ['central'] },
    };
    assert.equal(display(record, a).color, color);
    assert.equal(display(record, a).text, label === 'trusted'
      ? 'Evidence supports the main transcript claims'
      : 'Evidence contradicts a main transcript claim');
    assert.equal(display(record, a).explanation, 'Example explanation');
  }
  assert.equal(display(record, b), null);
  assert.equal(display({ ...record, video_id: b }, b), null);
  assert.equal(display({ video_id: a }, a), null);
  for (const label of ['needs_double_check', 'unassessed']) {
    record.analysis.video_assessment = { label };
    assert.equal(display(record, a).color, 'neutral');
  }
  record.analysis.video_assessment.label = 'trusted';
  record.analysis.claims = [{ assessment: { label: 'contradicted' } }];
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'Assessment inconclusive' });
  record.analysis.claims = [{}];
  record.analysis.mock = true;
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'Synthetic test result' });
  record.analysis.mock = false;
  for (const status of ['partial', 'failed']) {
    record.analysis.status = status;
    assert.equal(display(record, a).color, 'neutral');
  }
});

test('matched videos show neutral transcript and analysis progress badges', () => {
  const record = { video_id: a, status: 'no_transcript', timings: { attempts: [
    { extractor_id: 'native_captions', reason: 'no_caption_track', outcome: 'none' },
  ] } };
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'No TikTok captions available' });
  assert.deepEqual(display({ ...record, status: 'analyzing' }, a), { color: 'neutral', text: 'Analyzing the transcript…' });
  assert.equal(display(record, b), null);
});

test('a partial analysis can warn only with a proven central contradiction from the policy', () => {
  const record = { video_id: a, analysis: {
    video_id: a, status: 'partial',
    claims: [{ claim_id: 'central', assessment: { label: 'contradicted' } }],
    video_assessment: {
      label: 'misinformation', material_claim_ids: ['central'],
      policy_trace: { misinformation_eligible: true, contradicted_central_claim_ids: ['central'] },
      reasons: [
        { code: 'context_mismatch', explanation: 'Untrusted model interpretation.' },
        { code: 'central_claim_contradicted', direct_match: true, explanation: 'Direct evidence contradicts the claim.' },
      ],
    },
  } };
  assert.equal(display(record, a)?.text, 'Evidence contradicts a main transcript claim');
  assert.deepEqual(display(record, a).reasons.map(reason => reason.explanation), ['Direct evidence contradicts the claim.']);
  record.analysis.video_assessment.policy_trace.misinformation_eligible = false;
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'Analysis incomplete' });
  delete record.analysis.video_assessment.policy_trace;
  record.analysis.status = 'completed';
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'Assessment inconclusive' });
});

test('supported banner mounts beside the description and clears on a no-claims update', async () => {
  let nextFrame;
  let onMessage;
  const analysis = {
    video_id: a, status: 'completed', claims: [{ claim_id: 'central', assessment: { label: 'supported' } }],
    video_assessment: {
      label: 'trusted', material_claim_ids: ['central'], main_message_assessed: true,
      policy_trace: { trusted_eligible: true }, rationale: 'The evidence supports the central claim.',
      limitations: ['Only transcript claims were checked.'],
    },
  };
  const events = new Map();
  let attached;
  let shadow;
  const caption = {
    isConnected: true,
    after(host) { attached = host; this.nextElementSibling = host; },
  };
  runInNewContext(readFileSync(new URL('../reliability-banner/banner.js', import.meta.url), 'utf8'), {
    TikTrustAssessmentCopy: globalThis.TikTrustAssessmentCopy,
    TikTrustBannerPlacement: {
      descriptions: 'caption', owner: () => a,
      display,
      createCoverIndex: () => ({}),
      placementFor: () => caption,
    },
    document: {
      body: {},
      querySelectorAll: () => [caption],
      createElement: tag => ({
        tag, style: {}, dataset: {}, children: [], append(...nodes) { this.children.push(...nodes); }, setAttribute() {},
        remove() { if (caption.nextElementSibling === this) caption.nextElementSibling = null; },
        attachShadow: () => (shadow = { children: [], append(...nodes) { this.children.push(...nodes); } }),
      }),
    },
    chrome: { runtime: {
      sendMessage: async () => ({ ok: true, video: { video_id: a, analysis } }),
      onMessage: { addListener(listener) { onMessage = listener; } },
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
  const disclosure = shadow.children[1];
  assert.equal(disclosure.tag, 'details');
  assert.equal(disclosure.open, false);
  assert.equal(disclosure.children[0].tag, 'summary');
  assert.equal(disclosure.children[0].children[1].textContent, 'Trusted');
  assert.match(disclosure.children[1].children[0].textContent, /covers the transcript/);
  assert.equal(disclosure.children[1].children[1].textContent, 'The evidence supports the central claim.');
  assert.equal(disclosure.children[1].children[3].children[0].textContent, 'Only transcript claims were checked.');
  assert.match(attached.style.cssText, /position:relative/);
  assert.equal(attached.style.top, undefined);
  assert.equal(events.has('scroll'), false);
  events.get('resize')();
  nextFrame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(caption.nextElementSibling, attached);
  analysis.status = 'no_checkable_claims';
  analysis.claims = [];
  for (const label of ['trusted', 'unassessed']) {
    analysis.video_assessment.label = label;
    onMessage({ type: 'VIDEOS_CHANGED', v: 1 });
    nextFrame();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(caption.nextElementSibling, null);
  }
  assert.equal(display({ video_id: a, status: 'no_checkable_claims' }, a), null);
});


test('trusted badge follows the backend material claims when secondary evidence disagrees', () => {
  const record = { video_id: a, analysis: {
    video_id: a, status: 'completed', video_assessment: {
      label: 'trusted', material_claim_ids: ['central'], main_message_assessed: true,
      policy_trace: { trusted_eligible: true },
    },
    claims: [
      { claim_id: 'central', assessment: { label: 'supported' } },
      { claim_id: 'secondary', assessment: { label: 'contradicted' } },
    ],
  } };
  assert.equal(display(record, a).text, 'Evidence supports the main transcript claims');
  record.v04 = true;
  record.analysis.claims[0].assessment.policy_trace = { policy_mode: 'model', public_evidence_verified: false };
  assert.equal(display(record, a), null);
  record.analysis.claims[0].assessment.policy_trace.public_evidence_verified = true;
  assert.equal(display(record, a).text, 'Trusted');
  delete record.v04;
  record.analysis.status = 'no_checkable_claims';
  assert.equal(display(record, a), null);
  record.analysis.status = 'completed';
  record.analysis.video_assessment.material_claim_ids.push('secondary');
  assert.deepEqual(display(record, a), { color: 'neutral', text: 'Assessment inconclusive' });
});

test('v0.5 badge field drives Trusted, Misleading and Misinformation', () => {
  const base = (badge, label, claimLabel, reasons = []) => ({ video_id: a, v04: true, analysis: {
    video_id: a, status: 'completed',
    claims: [{ claim_id: 'central', text: 'Central claim', assessment: { label: claimLabel } }],
    video_assessment: {
      label, badge, rationale: 'r', main_message_assessed: true, material_claim_ids: ['central'], reasons,
      policy_trace: { trusted_eligible: badge === 'trusted', misinformation_eligible: badge !== 'trusted',
        contradicted_central_claim_ids: ['central'] },
    },
  } });
  const peripheral = { code: 'secondary_claim_contradicted', explanation: 'Side claim is wrong', claim_ids: [], evidence_ids: [] };
  const minor = display(base('trusted', 'trusted_with_minor_misinformation', 'supported', [peripheral]), a);
  assert.deepEqual([minor.color, minor.text], ['green', 'Trusted']);
  assert.equal(minor.reasons[0].explanation, 'Side claim is wrong');
  const misleading = display(base('misleading', 'misleading', 'contradicted'), a);
  assert.deepEqual([misleading.color, misleading.text], ['orange', 'Misleading']);
  const misinfo = display(base('misinformation', 'misinformation', 'contradicted'), a);
  assert.deepEqual([misinfo.color, misinfo.text], ['red', 'Misinformation detected']);
  assert.equal(display(base('none', 'partly_verified', 'supported'), a), null);
});
test('v0.6: a description inside a tagged container resolves even when an inner article is the nearest card', () => {
  const container = { getAttribute: name => name === 'data-tiktrust-video-id' ? a : null,
    querySelectorAll: () => [{}] };
  const article = { getAttribute: () => null, querySelectorAll: selector => selector.startsWith('a[') ? [] : [{}] };
  const desc = { closest: selector => selector === '[data-tiktrust-video-id]' ? container : article };
  assert.equal(owner(desc, origin), a);
  // A tagged ancestor that holds several descriptions is a feed wrapper, not one video's card.
  container.querySelectorAll = () => [{}, {}];
  assert.equal(owner(desc, origin), null);
});

test('v0.6: a partial analysis shows the backend warning badge but never Trusted', () => {
  const record = (badge, label, status) => ({ video_id: a, v04: true, analysis: {
    video_id: a, status,
    claims: [{ claim_id: 'central', text: 'Central claim', assessment: { label: badge === 'trusted' ? 'supported' : 'contradicted' } }],
    video_assessment: { label, badge, rationale: 'r', material_claim_ids: ['central'], reasons: [],
      policy_trace: { trusted_eligible: badge === 'trusted', misinformation_eligible: badge !== 'trusted' } },
  } });
  assert.equal(display(record('misinformation', 'misinformation', 'partial'), a)?.text, 'Misinformation detected');
  assert.equal(display(record('trusted', 'trusted', 'partial'), a), null);
  assert.equal(display(record('none', 'unverified', 'partial'), a), null);
  assert.equal(display(record('misinformation', 'misinformation', 'failed'), a).color, 'neutral'); // grey note, never a verdict
});

test('v0.6: a stale visual-coverage flag does not hide a Trusted badge the current analysis earned', () => {
  const record = { video_id: a, v04: true, visual_coverage: { status: 'text_extracted', material_missing: true }, analysis: {
    video_id: a, status: 'completed', extraction: { visual_context: { needs_visual_context: false } },
    claims: [{ claim_id: 'central', text: 'Central claim', assessment: { label: 'supported' } }],
    video_assessment: { label: 'trusted', badge: 'trusted', rationale: 'r', material_claim_ids: ['central'], reasons: [],
      main_message_assessed: true, policy_trace: { trusted_eligible: true } },
  } };
  assert.equal(display(record, a)?.text, 'Trusted');
  record.analysis.extraction.visual_context.needs_visual_context = true;
  assert.equal(display(record, a), null);
  delete record.analysis.extraction;
  assert.equal(display(record, a), null); // no extraction info: fall back to the extension flag
});
test('v0.6: the shared anchoring caption belongs to the playing card only when its cover text matches', () => {
  const caption = 'كلنا بنخاف فلوسنا تخلص في أي لحظة، ونفلس. لكن انت تقدر تحمي نفسك';
  const card = (id, playing, top, alt) => {
    const wrapper = { id: `xgwrapper-0-${id}`, closest: () => self };
    const player = { paused: !playing, ended: false, closest: selector => selector.startsWith('[id^="xgwrapper-"]') ? wrapper : null,
      getBoundingClientRect: () => ({ top, bottom: top + 615, height: 615 }) };
    const self = { player, wrapper, getAttribute: () => null,
      querySelector: selector => selector === 'video' ? player : selector === 'img[alt]' ? { getAttribute: () => alt } : null };
    return self;
  };
  const first = card(a, true, 16, 'كلنا بنخاف فلوسنا تخلص في أي لحظة، ونفلس');
  const second = card(b, false, 631, "What's a greater achievement?");
  const win = { location: { href: origin + '/foryou' }, innerHeight: 647 };
  const doc = { defaultView: win,
    querySelectorAll: () => [first, second],
    querySelector: selector => [first, second].find(c => selector.includes(c.wrapper.id.split('-').pop()))?.wrapper ?? null };
  const desc = { ownerDocument: doc, textContent: caption,
    closest: selector => selector.includes('anchoring') ? {} : null };
  assert.equal(owner(desc, origin), a);
  // Mid-swipe: the second video plays but the layer still shows the first caption, so nobody owns it.
  first.player.paused = true;
  second.player.paused = false;
  assert.equal(owner(desc, origin), null);
  desc.textContent = "What's a greater achievement? #fyp";
  assert.equal(owner(desc, origin), b);
  // A caption outside both a card and the shared layer stays unowned.
  assert.equal(owner({ ...desc, closest: () => null }, origin), null);
});

test('v0.6: an untagged, linkless card is owned by its own player when the cover text matches', () => {
  const makeCard = (players, alt) => ({ getAttribute: () => null,
    querySelectorAll: selector => selector.startsWith('[id^="xgwrapper-"]') ? players.map(id => ({ id: `xgwrapper-0-${id}` }))
      : selector.startsWith('a[') ? [] : [{}],
    querySelector: selector => selector === 'img[alt]' ? { getAttribute: () => alt } : null });
  const desc = (card, text) => ({ textContent: text, closest: selector => selector.includes('tiktrust') ? null : card });
  const caption = 'ايام تسيب نفسك تعتاد القبح ! #fyp';
  assert.equal(owner(desc(makeCard([a], 'ايام تسيب نفسك تعتاد القبح ! '), caption), origin), a);
  assert.equal(owner(desc(makeCard([a, b], 'ايام تسيب نفسك تعتاد القبح ! '), caption), origin), null);
  assert.equal(owner(desc(makeCard([a], 'A completely different caption'), caption), origin), null);
});

test('v0.6: a failed analysis shows a grey reason on the video, with its automatic retry', () => {
  const failed = (code, extra = {}) => ({ video_id: a, v04: true, ...extra, analysis: {
    video_id: a, status: 'failed', claims: [], error: { code, message: 'client: raw detail', retryable: true } } });
  const busy = display(failed('upstream_llm_failed', { auto_retry: { count: 1, limit: 2, at: Date.now() + 15000 } }), a);
  assert.deepEqual(busy, { color: 'neutral', text: 'Not checked: The AI model (Gemini) was busy or unavailable. Retrying automatically.' });
  const offline = display(failed('transport_error', { auto_retry: { count: 2, limit: 2, exhausted: true } }), a);
  assert.equal(offline.text, 'Not checked: The Trustik backend could not be reached. Is it running?');
  assert.equal(display(failed('visit_skipped'), a), null);
  assert.equal(display(failed('some_new_code'), a).text, 'Not checked: raw detail');
  const copy = globalThis.TikTrustAssessmentCopy;
  assert.equal(copy.retryNote({ auto_retry: { count: 1, limit: 2, at: 1 } }), 'Trustik will retry automatically (retry 1 of 2).');
  assert.match(copy.retryNote({ auto_retry: { count: 2, limit: 2, exhausted: true } }), /Retried automatically 2 times/);
  assert.equal(copy.partialReason({ pipeline_stages: [
    { stage_id: 'grounded_search_0', status: 'failed' }, { stage_id: 'evidence_interpretation_video', status: 'failed' },
    { stage_id: 'gemini_claim_extraction', status: 'ok' }] }), 'Some steps failed: web search, evidence check.');
});
