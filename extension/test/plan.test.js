import test from 'node:test';
import assert from 'node:assert/strict';
import { runPlan, validatePlan, DEFAULT_PLAN } from '../core/plan.js';
import { createRegistry } from '../core/registry.js';
import { createLimiter } from '../core/limiter.js';
import { newTimings } from '../core/timing.js';
import { realClock } from '../core/clock.js';
import { createLocalMediaProviders, createMediaRefs } from '../extractors/local-media.js';
import { createNativeCaptions } from '../extractors/native-captions.js';
import { sleep } from './_helpers.js';

function harness(plan, extractors, { signals } = {}) {
  const registry = createRegistry();
  for (const e of extractors) registry.register({ version: '1', runtime: 'worker', capability: 'transcript', ...e });
  const video = {
    video_id: '7000000000000000001', metadata: { description: '' }, signals: signals || { has_caption_track: true, has_speech: null, has_onscreen_text: null },
    artifacts: {}, transcript: null, analysis: null, timings: newTimings(Date.now()),
  };
  const t0 = realClock.now();
  const transcripts = [];
  const store = { getUrls: () => [], putPayload: () => 'ref' };
  const ctx = {
    plan, video, registry, clock: realClock, limiter: createLimiter(), store, getSettings: () => ({}),
    t: () => Math.round((realClock.now() - t0) * 10) / 10,
    hooks: { update() {}, transcript: (v) => transcripts.push(v.transcript.source) },
  };
  return { ctx, video, transcripts };
}
const ok = (text, source = 'native_captions') => ({ outcome: 'ok', transcript: { text, language: 'en', source, completeness: 'complete' } });
const stage = (o) => ({ after: [], run_if: 'always', ...o });
const attempt = (video, id) => video.timings.attempts.find((a) => a.extractor_id === id);

test('multimodal plan keeps usable native captions and skips both local providers', async () => {
  const calls = [];
  const localProviders = createLocalMediaProviders({ getRefs: (id) => { calls.push(id); } });
  const native = createNativeCaptions({
    fetchImpl: async () => new Response('WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nNative text\n'),
  });
  const { ctx, video, transcripts } = harness(DEFAULT_PLAN, [native, ...localProviders]);
  video.metadata.caption_tracks = [{ language: 'eng-US' }];
  ctx.store.getUrls = () => [{ language: 'eng-US', format: 'vtt', url: 'https://example.tiktokcdn.com/captions' }];
  ctx.getSettings = () => ({ enableMultimodalFallback: true });

  await runPlan(ctx);

  assert.equal(video.transcript.text, 'Native text');
  assert.deepEqual(transcripts, ['native_captions']);
  assert.deepEqual(calls, []);
  assert.equal(attempt(video, 'local_asr').reason, 'transcript_resolved');
  assert.equal(attempt(video, 'local_ocr').reason, 'transcript_resolved');
});

test('multimodal plan uses local speech for an empty caption track only when enabled', async () => {
  const calls = [];
  const refs = createMediaRefs();
  const native = { id: 'native_captions', run: async () => ok('  ') };
  const providers = createLocalMediaProviders({
    getRefs: refs.get,
    transcribe: async ({ videoId }) => {
      calls.push(videoId);
      return { text: 'نص من الصوت', language: 'ar' };
    },
  });
  const disabled = harness(DEFAULT_PLAN, [native, ...providers]);
  refs.remember(disabled.video.video_id, { videoUrl: 'https://example.tiktokcdn.com/video' });
  await runPlan(disabled.ctx);
  assert.equal(disabled.video.transcript, null);
  assert.deepEqual(calls, []);

  const { ctx, video, transcripts } = harness(DEFAULT_PLAN, [native, ...providers]);
  ctx.getSettings = () => ({ enableMultimodalFallback: true });
  await runPlan(ctx);
  assert.equal(attempt(video, 'native_captions').reason, 'empty_transcript');
  assert.deepEqual(calls, [video.video_id]);
  assert.deepEqual(transcripts, ['asr']);
  assert.equal(video.transcript.language, 'ar');
  assert.equal(attempt(video, 'local_ocr').reason, 'earlier_provider_succeeded');
});

test('ASR keeps routing metadata and emits only a short dashboard note', async () => {
  const refs = createMediaRefs();
  const metadata = { detected_language: 'ar', language_probability: 0.93, routed_model: 'ar',
    model_dir: 'egyptian', routing_fallback: null, quality_flags: ['preprocessor_config_invalid'] };
  const providers = createLocalMediaProviders({ getRefs: refs.get,
    transcribe: async () => ({ text: 'private speech', language: 'ar', completeness: 'complete', ...metadata }) });
  const { ctx, video } = harness(DEFAULT_PLAN, [createNativeCaptions(), ...providers]);
  refs.remember(video.video_id, { videoUrl: 'https://example.tiktokcdn.com/video' });
  ctx.getSettings = () => ({ enableMultimodalFallback: true });
  const events = [];
  ctx.hooks.dashboard = (...args) => events.push(args);

  await runPlan(ctx);
  assert.deepEqual(video.transcript, { text: 'private speech', source: 'asr', language: 'ar',
    completeness: 'complete', ...metadata });
  assert.deepEqual(events.find(([stage, state]) => stage === 'asr' && state === 'done'),
    ['asr', 'done', 'ar 0.93, egyptian model (ar), preprocessor_config_invalid']);
  assert.ok(!JSON.stringify(events).includes('private speech'));
});

test('multimodal plan falls back to ordered carousel OCR without fetching duplicate or disallowed slides', async () => {
  const first = 'https://example.tiktokcdn.com/slide-a';
  const second = 'https://example.tiktokcdn.com/slide-b';
  const fetched = [];
  const refs = createMediaRefs();
  const providers = createLocalMediaProviders({
    getRefs: refs.get,
    transcribe: async () => assert.fail('carousel should skip speech recognition'),
    fetchImpl: async (url, options) => {
      fetched.push({ url, credentials: options.credentials, redirect: options.redirect });
      return new Response(url === first ? 'أول' : 'ثاني');
    },
    detect: (blob) => blob.text(),
  });
  const { ctx, video, transcripts } = harness(DEFAULT_PLAN, [createNativeCaptions(), ...providers]);
  refs.remember(video.video_id, {
    slideCount: 4,
    slides: [first, first, 'https://tiktokcdn.com.example.org/slide', second].map((url, index) => ({ index, url })),
  });
  let payload;
  ctx.store.putPayload = (_id, _extractorId, value) => { payload = value; return 'ref'; };
  ctx.getSettings = () => ({ enableMultimodalFallback: true });

  await runPlan(ctx);

  assert.equal(attempt(video, 'native_captions').reason, 'no_caption_track');
  assert.equal(attempt(video, 'local_asr').outcome, 'none');
  assert.deepEqual(fetched, [first, second].map(url => ({ url, credentials: 'omit', redirect: 'error' })));
  assert.deepEqual(transcripts, ['ocr']);
  assert.deepEqual(video.transcript, { text: 'أول\nثاني', language: 'und', source: 'ocr', completeness: 'truncated' });
  assert.deepEqual(payload.pages, [
    { index: 0, status: 'ok', text: 'أول' },
    { index: 1, status: 'duplicate', first_index: 0 },
    { index: 2, status: 'unavailable' },
    { index: 3, status: 'ok', text: 'ثاني' },
  ]);
});

test('validatePlan: default plan valid; cycles, unknown deps and duplicate providers rejected', () => {
  validatePlan(DEFAULT_PLAN);
  assert.throws(() => validatePlan({ plan_version: 1, stages: [stage({ id: 'a', after: ['b'], mode: 'parallel_all', providers: [{ id: 'x' }] }), stage({ id: 'b', after: ['a'], mode: 'parallel_all', providers: [{ id: 'y' }] })] }), /cycle/);
  assert.throws(() => validatePlan({ plan_version: 1, stages: [stage({ id: 'a', after: ['zzz'], mode: 'parallel_all', providers: [{ id: 'x' }] })] }), /unknown stage/);
  assert.throws(() => validatePlan({ plan_version: 1, stages: [stage({ id: 'a', mode: 'parallel_all', providers: [{ id: 'x' }, { id: 'x' }] })] }), /duplicate/);
});

test('sequential_fallback: none advances immediately, later provider wins, rest skipped', async () => {
  const plan = { plan_version: 1, stages: [stage({ id: 's', mode: 'sequential_fallback', providers: [{ id: 'a' }, { id: 'b' }, { id: 'c' }] })] };
  const { ctx, video, transcripts } = harness(plan, [
    { id: 'a', async run() { return { outcome: 'none', reason: 'no_caption_track' }; } },
    { id: 'b', async run() { return ok('from b', 'asr'); } },
    { id: 'c', async run() { throw new Error('must not run'); } },
  ]);
  await runPlan(ctx);
  assert.equal(video.transcript.text, 'from b');
  assert.deepEqual(transcripts, ['asr']);
  assert.equal(attempt(video, 'a').outcome, 'none');
  assert.equal(attempt(video, 'b').outcome, 'ok');
  assert.equal(attempt(video, 'c').outcome, 'skipped');
  assert.equal(attempt(video, 'c').reason, 'earlier_provider_succeeded');
});

test('stall: extractor that ignores its abort signal is cut off at the timeout, then the next one runs', async () => {
  const plan = { plan_version: 1, stages: [stage({ id: 's', mode: 'sequential_fallback', provider_timeout_ms: 40, providers: [{ id: 'slow' }, { id: 'fast' }] })] };
  let lateRan = false;
  const { ctx, video } = harness(plan, [
    { id: 'slow', async run() { await sleep(200); lateRan = true; return ok('late', 'asr'); } },
    { id: 'fast', async run() { return ok('fast'); } },
  ]);
  const t0 = Date.now();
  await runPlan(ctx);
  assert.ok(Date.now() - t0 < 150, 'plan must not wait for the stalled provider');
  assert.equal(video.transcript.text, 'fast');
  assert.equal(attempt(video, 'slow').outcome, 'timeout');
  await sleep(250);
  assert.ok(lateRan);
  assert.equal(video.transcript.text, 'fast', 'late result must be discarded');
});

test('unregistered providers are recorded as skipped (seams), not errors', async () => {
  const plan = { plan_version: 1, stages: [stage({ id: 's', mode: 'sequential_fallback', providers: [{ id: 'ghost' }, { id: 'real' }] })] };
  const { ctx, video } = harness(plan, [{ id: 'real', async run() { return ok('real'); } }]);
  await runPlan(ctx);
  assert.equal(attempt(video, 'ghost').outcome, 'skipped');
  assert.equal(attempt(video, 'ghost').reason, 'not_registered');
  assert.equal(video.transcript.text, 'real');
});

test('requires_signal: provider is skipped unless the signal is true', async () => {
  const plan = { plan_version: 1, stages: [stage({ id: 's', mode: 'sequential_fallback', providers: [{ id: 'asr', requires_signal: 'has_speech' }] })] };
  const run = async () => ok('asr text', 'asr');
  const a = harness(plan, [{ id: 'asr', run }]);
  await runPlan(a.ctx);
  assert.equal(attempt(a.video, 'asr').reason, 'signal_unknown:has_speech');
  assert.equal(a.video.transcript, null);
  const b = harness(plan, [{ id: 'asr', run }], { signals: { has_speech: true } });
  await runPlan(b.ctx);
  assert.equal(b.video.transcript.text, 'asr text');
});

test('parallel_race: first ok wins, loser is aborted and discarded', async () => {
  const plan = { plan_version: 1, stages: [stage({ id: 's', mode: 'parallel_race', providers: [{ id: 'a' }, { id: 'b' }] })] };
  const { ctx, video } = harness(plan, [
    { id: 'a', async run() { await sleep(100); return ok('a'); } },
    { id: 'b', async run() { return ok('b'); } },
  ]);
  await runPlan(ctx);
  assert.equal(video.transcript.text, 'b');
  assert.equal(attempt(video, 'a').outcome, 'aborted');
});

test('run_if transcript_unresolved: later stage is skipped once a transcript exists', async () => {
  const plan = { plan_version: 1, stages: [
    stage({ id: 's1', mode: 'sequential_fallback', providers: [{ id: 'first' }] }),
    stage({ id: 's2', after: ['s1'], run_if: 'transcript_unresolved', mode: 'sequential_fallback', providers: [{ id: 'heavy' }] }),
  ] };
  const { ctx, video } = harness(plan, [
    { id: 'first', async run() { return ok('first'); } },
    { id: 'heavy', async run() { throw new Error('must not run'); } },
  ]);
  await runPlan(ctx);
  assert.equal(attempt(video, 'heavy').outcome, 'skipped');
  assert.equal(attempt(video, 'heavy').reason, 'transcript_resolved');
});

test('carousel OCR marks complete only when every slide is readable and text fits', async () => {
  const video_id = '7000000000000000001';
  const refs = createMediaRefs();
  const modes = [];
  const [, ocr] = createLocalMediaProviders({
    getRefs: refs.get, fetchImpl: async () => new Response('image'),
    extractMedia: async mode => {
      modes.push(mode);
      return { status: 'ok', text: 'The council opened on Monday.' };
    },
  });
  const slides = [0, 1].map(index => ({ index, url: 'https://example.tiktokcdn.com/slide-' + index }));
  const ctx = { signal: new AbortController().signal };
  for (const [list, expected] of [[slides, 'complete'], [slides.slice(0, 1), 'truncated'],
    [[slides[0], { index: 1, url: null }], 'truncated']]) {
    refs.remember(video_id, { slideCount: 2, slides: list });
    assert.equal((await ocr.run({ video_id }, ctx)).transcript.completeness, expected);
  }
  await ocr.run({ video_id }, { ...ctx, optionalVisual: true });
  assert.deepEqual(modes, ['slide', 'slide', 'slide', 'slide', 'visual-slide']);
});

test('ASR honors explicit full coverage and caps; sampled frame OCR stays unknown', async () => {
  const video_id = '7000000000000000001';
  const refs = createMediaRefs();
  refs.remember(video_id, { videoUrl: 'https://example.tiktokcdn.com/video' });
  let completeness;
  let text = 'The council opened on Monday.';
  const [asr, ocr] = createLocalMediaProviders({
    getRefs: refs.get, fetchImpl: async () => new Response('video'),
    extractMedia: async () => ({ status: 'ok', text, completeness }),
  });
  const ctx = { signal: new AbortController().signal };
  for (completeness of ['complete', 'truncated', 'unknown']) {
    assert.equal((await asr.run({ video_id }, ctx)).transcript.completeness, completeness);
  }
  completeness = 'complete';
  assert.equal((await ocr.run({ video_id }, ctx)).transcript.completeness, 'unknown');
  text = 'x'.repeat(20001);
  assert.equal((await asr.run({ video_id }, ctx)).transcript.completeness, 'truncated');
});

for (const [name, photo, hasCaptions, expected] of [
  ['no captions falls back to running ASR', false, false, ['captions:running', 'captions:fallback', 'asr:running']],
  ['native captions make ASR and OCR unnecessary', false, true, ['captions:running', 'captions:done', 'asr:na', 'ocr:na']],
  ['photo post goes straight to OCR', true, false, ['captions:na', 'asr:na', 'ocr:running']],
]) {
  test(name, async () => {
    const { ctx, video } = harness(DEFAULT_PLAN, [
      { id: 'native_captions', run: async () => hasCaptions ? ok('caption') : { outcome: 'none' } },
      { id: 'local_asr', run: async () => photo ? { outcome: 'none' } : ok('audio', 'asr') },
      { id: 'local_ocr', run: async () => ok('slide', 'ocr') },
    ]);
    if (photo) video.metadata.video_type = 'photo_carousel';
    ctx.getSettings = () => ({ enableMultimodalFallback: true });
    const events = [];
    ctx.hooks.dashboard = (stage, state) => events.push(stage + ':' + state);
    await runPlan(ctx);
    assert.deepEqual(events.slice(0, expected.length), expected);
  });
}
