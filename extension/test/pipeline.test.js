import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { feedResponse, discovered, makeStack, mockResponse, FakeStorage, VTT, rawItem, sleep } from './_helpers.js';
import { AUTO_RETRY_DELAYS_MS } from '../core/pipeline.js';

const core = globalThis.TTFeedCore;
const batch = (n, opts) => discovered(core.extractPrimaryList(feedResponse(n, opts)), opts);

test('a saved transcript can be analyzed once after connecting a backend', async () => {
  const s = await makeStack();
  s.pipeline.ingest(batch(1));
  await s.pipeline.idle();
  const record = s.pipeline.list()[0];
  assert.equal(s.pipeline.analyzeSaved(record.video_id), false);
  await s.settings.set({ backendUrl: 'http://127.0.0.1:8000' });
  assert.equal(s.pipeline.analyzeSaved(record.video_id), true);
  assert.equal(s.pipeline.analyzeSaved(record.video_id), false);
  await s.pipeline.idle();
  assert.equal(s.pipeline.getVideo(record.video_id).analysis.video_id, record.video_id);
});

test('a 10-item feed response becomes exactly 10 jobs with correct provenance; decoys excluded', async () => {
  const s = await makeStack();
  const r = s.pipeline.ingest(batch(10));
  assert.deepEqual(r, { created: 10, merged: 0 });
  await s.pipeline.idle();
  const recs = s.pipeline.list();
  assert.equal(recs.length, 10);
  assert.deepEqual(recs.map((x) => x.provenance[0].item_index).sort((a, b) => a - b), [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  for (const rec of recs) {
    assert.equal(rec.status, 'transcript_ready'); // no backend configured
    assert.equal(rec.transcript.source, 'native_captions');
    assert.equal(rec.transcript.text, 'Hello example world. Second line here.');
    assert.ok(rec.timings.marks.transcript_ready != null);
    assert.ok(rec.timings.attempts.some((a) => a.extractor_id === 'native_captions' && a.outcome === 'ok'));
  }
});

test('replaying the same response creates zero new jobs and adds no duplicate provenance', async () => {
  const s = await makeStack();
  s.pipeline.ingest(batch(10));
  await s.pipeline.idle();
  assert.deepEqual(s.pipeline.ingest(batch(10)), { created: 0, merged: 0 });
  assert.deepEqual(s.pipeline.ingest(batch(10, { batch_id: 'for_you:2:2' })), { created: 0, merged: 10 });
  assert.equal(s.store.size(), 10);
  assert.equal(s.pipeline.getVideo(core.extractPrimaryList(feedResponse(1))[0].id).provenance.length, 2);
});

test('video without caption track: explicit no_transcript, never silent', async () => {
  const s = await makeStack();
  s.pipeline.ingest(discovered(core.extractPrimaryList({ itemList: [rawItem(1, { tracks: false })] })));
  await s.pipeline.idle();
  const rec = s.pipeline.list()[0];
  assert.equal(rec.status, 'no_transcript');
  assert.equal(rec.artifacts.native_captions.status, 'none');
  assert.equal(rec.artifacts.native_captions.reason, 'no_caption_track');
});

test('per-extractor failure: 403 on captions does not stop metadata; status is no_transcript', async () => {
  const s = await makeStack({ fetchImpl: async () => new Response('denied', { status: 403 }) });
  s.pipeline.ingest(batch(1));
  await s.pipeline.idle();
  const rec = s.pipeline.list()[0];
  assert.equal(rec.artifacts.native_captions.reason, 'http_403');
  assert.equal(rec.artifacts.metadata.status, 'ok');
  assert.equal(rec.status, 'no_transcript');
});

test('re-delivery with fresh caption URLs re-runs once after a failed first attempt', async () => {
  let calls = 0;
  const s = await makeStack({ fetchImpl: async () => (++calls === 1 ? new Response('x', { status: 403 }) : new Response(VTT)) });
  s.pipeline.ingest(batch(1));
  await s.pipeline.idle();
  assert.equal(s.pipeline.list()[0].status, 'no_transcript');
  s.pipeline.ingest(batch(1, { batch_id: 'for_you:9:9' }));
  await s.pipeline.idle();
  const rec = s.pipeline.list()[0];
  assert.equal(calls, 2);
  assert.equal(rec.status, 'transcript_ready');
  assert.ok(rec.timings.attempts.some((a) => a.extractor_id === '_run_marker'), 'rerun must be flagged as not a clean timing');
});

test('with a backend configured, a transcript flows to analysis and the record completes', async () => {
  const s = await makeStack({ backendUrl: 'http://localhost:8080' });
  s.pipeline.ingest(batch(1));
  await s.pipeline.idle();
  const rec = s.pipeline.list()[0];
  assert.equal(rec.status, 'completed');
  assert.equal(rec.analysis.video_id, rec.video_id);
  assert.ok(rec.timings.marks.result_ready != null);
  assert.ok(rec.timings.analyze_round_trip_ms != null);
});

test('a transient analysis failure retries automatically and completes', async () => {
  let n = 0;
  const analyzerFetch = async (_u, i) => (++n === 1 ? new Response('boom', { status: 500 }) : new Response(JSON.stringify(mockResponse(JSON.parse(i.body))), { status: 200 }));
  const s = await makeStack({ backendUrl: 'http://localhost:8080', analyzerFetch });
  s.pipeline.ingest(batch(1));
  await s.pipeline.idle();
  const rec = s.pipeline.list()[0];
  assert.equal(rec.status, 'completed');
  assert.equal(n, 2);
  assert.equal(s.pipeline.retryAnalysis(rec.video_id), false);
  assert.equal(s.pipeline.getVideo(rec.video_id).status, 'completed');
});

test('restart recovery: an orphaned extracting record is re-run and flagged', async () => {
  const storage = new FakeStorage();
  const a = await makeStack({ storage, fetchImpl: () => new Promise(() => {}) }); // never answers
  a.pipeline.ingest(batch(1));
  await a.store.flush();
  assert.equal(Object.values(storage.data).find((v) => v && v.video_id).status, 'extracting');
  const b = await makeStack({ storage, resume: true });
  // URLs were persisted with the record, so the restarted worker can still fetch.
  await b.pipeline.idle();
  const rec = b.pipeline.list()[0];
  assert.equal(rec.status, 'transcript_ready');
  assert.ok(rec.timings.attempts.some((x) => x.extractor_id === '_run_marker' && x.reason === 'worker_restart'));
});

test('restart recovery replays the persisted request ID of an orphaned analysis', async () => {
  const storage = new FakeStorage();
  const firstSubmission = Promise.withResolvers();
  const oldWorkerResponse = Promise.withResolvers();
  const backendUrl = 'http://localhost:8080';
  const a = await makeStack({ storage, backendUrl, analyzerFetch: async (_url, init) => {
    firstSubmission.resolve(JSON.parse(init.body));
    return oldWorkerResponse.promise;
  } });
  a.pipeline.ingest(batch(1));
  const first = await firstSubmission.promise;
  const reopened = new FakeStorage();
  reopened.data = structuredClone(storage.data);
  const b = await makeStack({ storage: reopened, resume: true, analyzerFetch: async (_url, init) => {
    const resumed = JSON.parse(init.body);
    assert.equal(resumed.request_id, first.request_id);
    return Response.json(mockResponse(resumed));
  } });
  oldWorkerResponse.resolve(Response.json(mockResponse(first)));
  await Promise.all([a.pipeline.idle(), b.pipeline.idle()]);
  const result = b.pipeline.getVideo(first.video_id);
  assert.equal(result.status, 'completed');
  assert.equal(result.pending_analysis, undefined);
});

test('store prune removes artifact payload keys with the right key, not a v: prefixed one', async () => {
  const { createStore } = await import('../core/store.js');
  const storage = new FakeStorage();
  const store = createStore({ storage, flushMs: 1, maxRecords: 1 });
  const mk = (id, t) => ({ video_id: id, status: 'completed', artifacts: { x: { data_ref: store.putPayload(id, 'x', { big: 1 }) } }, timings: { discovered_at: t } });
  store.create(mk('a', 1));
  await store.flush();
  assert.ok('a:a:x' in storage.data);
  for (let i = 0; i < 52; i++) store.create(mk(`id${i}`, 10 + i));
  await store.flush();
  assert.ok(!('a:a:x' in storage.data), 'payload of pruned record must be deleted');
});

test('videos run concurrently by default within the configured bound', async () => {
  const { sleep } = await import('./_helpers.js');
  let active = 0;
  let maxActive = 0;
  const order = [];
  const fetchImpl = async (url) => {
    active++;
    maxActive = Math.max(maxActive, active);
    order.push(url.match(/(\d+)\.vtt/)[1]);
    await sleep(15);
    active--;
    return new Response(VTT);
  };
  const s = await makeStack({ fetchImpl });
  s.pipeline.ingest(batch(5));
  await s.pipeline.idle();
  assert.ok(maxActive > 1 && maxActive <= 4, `maxActive was ${maxActive}`);
  assert.deepEqual(order, core.extractPrimaryList(feedResponse(5)).map((i) => i.id));
});

test('videoConcurrency > 1 lets several videos run at once', async () => {
  const { sleep } = await import('./_helpers.js');
  let active = 0;
  let maxActive = 0;
  const fetchImpl = async () => {
    active++;
    maxActive = Math.max(maxActive, active);
    await sleep(15);
    active--;
    return new Response(VTT);
  };
  const s = await makeStack({ fetchImpl, settingsPatch: { videoConcurrency: 3 } });
  s.pipeline.ingest(batch(6));
  await s.pipeline.idle();
  assert.ok(maxActive > 1 && maxActive <= 3, `maxActive was ${maxActive}`);
});


test('ready analyses use free capacity while an earlier caption is still loading', async () => {
  const items = batch(3);
  const [first, second, third] = items.map(item => item.video_id);
  let releaseFirstCaption;
  const firstCaption = new Promise(resolve => { releaseFirstCaption = resolve; });
  let secondCaptionStarted;
  const secondCaption = new Promise(resolve => { secondCaptionStarted = resolve; });
  const sent = [];
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    fetchImpl: async url => {
      if (String(url).includes(first)) await firstCaption;
      if (String(url).includes(second)) secondCaptionStarted();
      return new Response(VTT);
    },
    analyzerFetch: async (_url, options) => {
      const request = JSON.parse(options.body);
      sent.push(request.video_id);
      return new Response(JSON.stringify(mockResponse(request)), { status: 200 });
    },
  });
  stack.pipeline.ingest(items);
  await secondCaption;
  // Wait for the second caption to finish parsing while rank 1 is blocked.
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(stack.pipeline.getVideo(second).transcript);
  assert.deepEqual(sent, [second, third]);
  releaseFirstCaption();
  await stack.pipeline.idle();
  assert.deepEqual(sent, [second, third, first]);
});


test('redelivery recovers a saved retryable analysis failure automatically once', async () => {
  const stack = await makeStack({ backendUrl: 'http://localhost:8080' });
  const initial = batch(1);
  stack.pipeline.ingest(initial);
  await stack.pipeline.idle();
  const rec = stack.pipeline.getVideo(initial[0].video_id);
  rec.analysis = { status: 'failed', claims: [], error: { retryable: true } };
  rec.status = 'analysis_failed';
  const redelivered = structuredClone(initial);
  redelivered[0].provenance.batch_id = 'fresh-page';
  stack.pipeline.ingest(redelivered);
  await stack.pipeline.idle();
  assert.equal(rec.status, 'completed');
  assert.ok(rec.timings.attempts.some(attempt => attempt.reason === 'analysis_recovered'));
});

test('analysisConcurrency > 1 overlaps analyses but still starts them in feed order', async () => {
  const items = batch(4);
  const ids = items.map(item => item.video_id);
  const sent = [];
  let inFlight = 0;
  let peak = 0;
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    settingsPatch: { analysisConcurrency: 2 },
    analyzerFetch: async (_url, options) => {
      const request = JSON.parse(options.body);
      sent.push(request.video_id);
      peak = Math.max(peak, ++inFlight);
      await sleep(15);
      inFlight--;
      return new Response(JSON.stringify(mockResponse(request)), { status: 200 });
    },
  });
  stack.pipeline.ingest(items);
  await stack.pipeline.idle();
  assert.deepEqual(sent, ids);
  assert.equal(peak, 2);
  assert.ok(ids.every(id => stack.pipeline.getVideo(id).status === 'completed'));
});

test('validated claims start the next video before checks finish, with a bounded queue', { timeout: 4000 }, async () => {
  const items = batch(3);
  const sent = [];
  const jobs = new Map();
  const firstResult = Promise.withResolvers();
  const secondStarted = Promise.withResolvers();
  const secondProgress = Promise.withResolvers();
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    analyzerFetch: async (url, options) => {
      if (options.method === 'POST') {
        const request = JSON.parse(options.body);
        sent.push(request.video_id);
        if (sent.length === 3) return Response.json(mockResponse(request));
        const job_id = String(sent.length).repeat(32);
        jobs.set(job_id, { request, polls: 0 });
        if (sent.length === 2) secondStarted.resolve();
        return Response.json({ job_id, request_id: request.request_id, video_id: request.video_id }, { status: 202 });
      }
      const job_id = url.split('/').at(-1);
      const job = jobs.get(job_id);
      if (++job.polls === 1) {
        return Response.json({ job_id, progress: { claims_extracted: true } }, { status: 202 });
      }
      if (job_id.startsWith('2')) secondProgress.resolve();
      await firstResult.promise;
      return Response.json(mockResponse(job.request));
    },
  });
  stack.pipeline.ingest(items);
  try {
    await secondStarted.promise;
    await secondProgress.promise;
    assert.deepEqual(sent, items.slice(0, 2).map(item => item.video_id));
    assert.equal(stack.pipeline.getVideo(items[0].video_id).analysis, null);
  } finally {
    firstResult.resolve();
  }
  await stack.pipeline.idle();
  assert.deepEqual(sent, items.map(item => item.video_id));
  for (const item of items) assert.equal(stack.pipeline.getVideo(item.video_id).analysis.video_id, item.video_id);
});

test('reset() discards a call that was in flight and frees its analysis slot', async () => {
  const [first, second] = batch(2);
  let releaseFirst;
  const gate = new Promise(resolve => { releaseFirst = resolve; });
  const sent = [];
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    analyzerFetch: async (_url, options) => {
      const request = JSON.parse(options.body);
      sent.push(request.video_id);
      if (request.video_id === first.video_id) await gate;
      return new Response(JSON.stringify(mockResponse(request)), { status: 200 });
    },
  });
  stack.pipeline.ingest([first]);
  while (!sent.length) await sleep(2);
  await stack.store.clearAll();
  stack.pipeline.reset();
  stack.pipeline.ingest([second]); // must not queue behind the abandoned call
  while (!stack.pipeline.getVideo(second.video_id)?.analysis) await sleep(2);
  assert.deepEqual(sent, [first.video_id, second.video_id]);
  releaseFirst();
  assert.equal(await stack.pipeline.idle(2000), true);
  assert.equal(stack.pipeline.getVideo(first.video_id), null);
});

test('idle(timeout) gives up instead of waiting for a slow job', async () => {
  const [only] = batch(1);
  const stack = await makeStack({ fetchImpl: () => new Promise(() => {}) });
  stack.pipeline.ingest([only]);
  assert.equal(await stack.pipeline.idle(30), false);
});

test('live scheduling defers paid lookahead and analyzes the current visit first', async () => {
  const s = await makeStack();
  await s.settings.set({ backendUrl: 'http://127.0.0.1:8000', enableAdaptiveScheduler: true,
    schedulerShadowMode: false, videoConcurrency: 2 });
  const items = batch(2);
  s.pipeline.ingest(items);
  assert.equal(s.pipeline.getVideo(items[0].video_id).status, 'discovered');
  s.pipeline.visit(1, { video_id: items[1].video_id, shadow_extraction_ids: [items[0].video_id] });
  await s.pipeline.idle();
  assert.equal(s.pipeline.getVideo(items[1].video_id).analysis.video_id, items[1].video_id);
  assert.equal(s.pipeline.getVideo(items[0].video_id).analysis, null);
  s.pipeline.visit(1, { video_id: items[0].video_id });
  await s.pipeline.idle();
  assert.equal(s.pipeline.getVideo(items[0].video_id).analysis.video_id, items[0].video_id);
});

test('rapid A-B-A visits reuse the in-flight analysis and then the completed result', async () => {
  const [a, b] = batch(2);
  const release = Promise.withResolvers();
  const started = Promise.withResolvers();
  let calls = 0;
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    settingsPatch: { enableAdaptiveScheduler: true, schedulerShadowMode: false, analysisConcurrency: 2 },
    analyzerFetch: async (_url, init) => {
      const req = JSON.parse(init.body);
      if (req.video_id === a.video_id) {
        calls++;
        started.resolve(req.request_id);
        await release.promise;
      }
      return Response.json(mockResponse(req));
    },
  });
  const visit = (record, visit_generation) => stack.pipeline.visit(1, {
    video_id: record.video_id, session_id: 'session-a', visit_generation,
  });
  stack.pipeline.ingest([a, b]);
  visit(a, 1);
  try {
    const requestId = await started.promise;
    visit({ video_id: null }, 2);
    assert.equal(stack.pipeline.signalFor(a.video_id).aborted, false);
    visit(b, 3);
    assert.equal(stack.pipeline.signalFor(a.video_id).aborted, false);
    assert.equal(stack.pipeline.getVideo(a.video_id, 1).analysis, null);
    visit(a, 4);
    release.resolve();
    assert.equal(await stack.pipeline.idle(1000), true);
    assert.equal(stack.pipeline.getVideo(a.video_id, 1).analysis.request_id, requestId);
    visit(b, 5);
    visit(a, 6);
    assert.equal(await stack.pipeline.idle(1000), true);
    assert.equal(stack.pipeline.getVideo(a.video_id, 1).analysis.request_id, requestId);
    assert.equal(calls, 1);
  } finally {
    release.resolve();
  }
});

test('a running analysis is kept four feed positions back and stopped at the fifth', async () => {
  const items = batch(6);
  const release = Promise.withResolvers();
  const started = Promise.withResolvers();
  const first = items[0].video_id;
  const calls = [];
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    settingsPatch: { enableAdaptiveScheduler: true, schedulerShadowMode: false },
    analyzerFetch: async (_url, init) => {
      const req = JSON.parse(init.body);
      calls.push(req.video_id);
      if (req.video_id === first) {
        started.resolve();
        await release.promise;
      }
      return Response.json(mockResponse(req));
    },
  });
  const visit = index => stack.pipeline.visit(1, { video_id: items[index].video_id, visit_generation: index + 1 });
  stack.pipeline.ingest(items);
  visit(0);
  try {
    await started.promise;
    const signal = stack.pipeline.signalFor(first);
    visit(4);
    assert.equal(signal.aborted, false);
    visit(5);
    assert.equal(signal.aborted, true);
  } finally {
    release.resolve();
  }
  assert.equal(await stack.pipeline.idle(1000), true);
  assert.equal(calls[1], items[5].video_id);
  assert.equal(stack.pipeline.getVideo(first).analysis.status, 'completed');
});

test('queued work beyond the window waits for a revisit while retained work follows the active video', async () => {
  const items = batch(5);
  const ids = items.map(item => item.video_id);
  const release = Promise.withResolvers();
  const started = Promise.withResolvers();
  const calls = [];
  const stack = await makeStack({
    backendUrl: 'http://127.0.0.1:8000',
    settingsPatch: { enableAdaptiveScheduler: true, schedulerShadowMode: false, backwardRetentionVideos: 1 },
    analyzerFetch: async (_url, init) => {
      const req = JSON.parse(init.body);
      calls.push(req.video_id);
      if (req.video_id === ids[0]) {
        started.resolve();
        await release.promise;
      }
      return Response.json(mockResponse(req));
    },
  });
  const visit = (index, visit_generation) => stack.pipeline.visit(1, { video_id: ids[index], visit_generation });
  const waitForTranscript = async id => {
    for (let i = 0; i < 50 && !stack.pipeline.getVideo(id).transcript; i++) await sleep(5);
    assert.ok(stack.pipeline.getVideo(id).transcript);
  };
  stack.pipeline.ingest(items);
  visit(0, 1);
  try {
    await started.promise;
    visit(1, 2);
    await waitForTranscript(ids[1]);
    visit(3, 3);
    await waitForTranscript(ids[3]);
    visit(4, 4);
    await waitForTranscript(ids[4]);
    assert.deepEqual(calls, [ids[0]]);
    assert.equal(stack.pipeline.getVideo(ids[1]).status, 'transcript_ready');
  } finally {
    release.resolve();
  }
  assert.equal(await stack.pipeline.idle(1000), true);
  assert.deepEqual(calls, [ids[0], ids[4], ids[3]]);
  visit(1, 5);
  assert.equal(await stack.pipeline.idle(1000), true);
  assert.deepEqual(calls, [ids[0], ids[4], ids[3], ids[1]]);
});

test('v0.6: a retryable backend failure is retried automatically, at most twice, then marked exhausted', async () => {
  const saved = [...AUTO_RETRY_DELAYS_MS];
  AUTO_RETRY_DELAYS_MS.splice(0, AUTO_RETRY_DELAYS_MS.length, 5, 10);
  try {
    let calls = 0;
    const failure = request => ({ ...mockResponse(request, { status: 'failed', claims: [] }),
      error: { code: 'upstream_llm_failed', message: 'Gemini busy', retryable: true } });
    const stack = await makeStack({ backendUrl: 'http://localhost:8080', analyzerFetch: async (_url, init) => {
      calls++;
      return new Response(JSON.stringify(failure(JSON.parse(init.body))), { status: 200 });
    } });
    const [item] = batch(1);
    stack.pipeline.ingest([item]);
    await stack.pipeline.idle();
    assert.equal(calls, 1);
    assert.deepEqual([stack.pipeline.getVideo(item.video_id).auto_retry.count, stack.pipeline.getVideo(item.video_id).auto_retry.limit], [1, 2]);
    for (let i = 0; i < 40 && calls < 3; i++) { await sleep(10); await stack.pipeline.idle(); }
    await sleep(30);
    await stack.pipeline.idle();
    const rec = stack.pipeline.getVideo(item.video_id);
    assert.equal(calls, 3); // the first attempt plus two automatic retries, never more
    assert.equal(rec.auto_retry.exhausted, true);
    assert.equal(rec.timings.attempts.filter(attempt => attempt.reason === 'analysis_auto_retry').length, 2);
  } finally {
    AUTO_RETRY_DELAYS_MS.splice(0, AUTO_RETRY_DELAYS_MS.length, ...saved);
  }
});

test('v0.6: a non-retryable failure is not retried', async () => {
  let calls = 0;
  const stack = await makeStack({ backendUrl: 'http://localhost:8080', analyzerFetch: async (_url, init) => {
    calls++;
    const request = JSON.parse(init.body);
    return new Response(JSON.stringify({ ...mockResponse(request, { status: 'failed', claims: [] }),
      error: { code: 'payload_too_large', message: 'too long', retryable: false } }), { status: 200 });
  } });
  const [item] = batch(1);
  stack.pipeline.ingest([item]);
  await stack.pipeline.idle();
  await sleep(30);
  assert.equal(calls, 1);
  assert.equal(stack.pipeline.getVideo(item.video_id).auto_retry, undefined);
});
