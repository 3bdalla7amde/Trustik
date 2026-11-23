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

test('visual OCR gets one schema-shaped evidence pass and unresolved visual context blocks Trusted', async () => {
  const { FakeStorage, mockResponse, sleep, VTT } = await import('./_helpers.js');
  await import('../ui/assessment-copy.js');
  await import('../reliability-banner/placement.js');
  const storage = new FakeStorage();
  storage.data.settings = {
    backendUrl: 'http://127.0.0.1:8000', enableVisualEnrichment: true,
    mediaUrl: 'http://127.0.0.1:8000', mediaToken: 'synthetic-media-token-no-secret',
  };
  const id = '7000000000000000001';
  const claimText = 'The council opened on Monday.';
  const ctx = { needs_visual_context: true, visual_reason: 'references_on_screen_text', visual_targets: ['ocr_frames'] };
  const requests = [];
  const originalFetch = globalThis.fetch;
  let listener;
  globalThis.chrome = {
    storage: { local: storage },
    runtime: { getManifest: () => ({ version: '0.1.0' }), sendMessage() {},
      onMessage: { addListener(value) { listener = value; } } },
  };
  globalThis.fetch = async (url, init) => {
    const path = new URL(url).pathname;
    if (path === '/captions') return new Response(VTT.replaceAll('Hello example world.', 'Look at the text on screen.'));
    if (path === '/video') return new Response('fake mp4');
    if (path === '/v1/local-media/frames') return Response.json({ status: 'ok', text: claimText });
    assert.equal(path, '/v1/analyze');
    const req = JSON.parse(init.body);
    requests.push(req);
    if (req.transcript.source === 'ocr') {
      return Response.json(mockResponse(req, {
        claims: [{ claim_id: 'c1', text: claimText, fact_check: { state: 'no_matching_review_found', reviews: [] },
          assessment: { label: 'supported' } }],
      }));
    }
    return Response.json(mockResponse(req, {
      status: 'no_checkable_claims', extraction: { visual_context: ctx },
    }));
  };
  try {
    await import('../background.js?visual-evidence');
    const call = msg => new Promise(resolve => listener({ v: 1, ...msg }, { tab: { id: 7 } }, resolve));
    assert.equal((await call({ type: 'PAGE_SESSION', session_id: 'visual-test' })).ok, true);
    const item = {
      video_id: id,
      metadata: { caption_tracks: [{ language: 'eng-US', source: 'ASR', format: 'webvtt' }] },
      track_urls: [{ language: 'eng-US', source: 'ASR', format: 'webvtt', url: 'https://test.tiktokcdn.com/captions' }],
      media: { videoUrl: 'https://test.tiktokcdn.com/video' },
      provenance: { feed_type: 'for_you', item_index: 0, batch_size: 1, received_at: Date.now() },
    };
    assert.equal((await call({ type: 'DISCOVERED', session_id: 'visual-test', items: [item] })).created, 1);
    let video;
    for (let i = 0; i < 120; i++) {
      ({ video } = await call({ type: 'GET_VIDEO', video_id: id }));
      if (video.visual_coverage?.analysis || video.visual_coverage?.status === 'text_extracted') break;
      await sleep(10);
    }
    assert.deepEqual(requests.map(req => req.transcript.source), ['native_captions', 'ocr']);
    assert.deepEqual(requests[1].transcript, { text: claimText, language: 'und', source: 'ocr', completeness: 'unknown' });
    assert.equal(requests[1].video_id, id);
    assert.equal(storage.data['v:' + id].visual_analysis_attempted, true);
    assert.equal(video.visual_coverage.analysis.claims[0].text, claimText);
    assert.equal(video.visual_coverage.analysis.claims[0].assessment.label, 'supported');
    assert.equal(globalThis.TikTrustBannerPlacement.display(video, id), null);
  } finally {
    await sleep(175);
    globalThis.fetch = originalFetch;
    delete globalThis.chrome;
  }
});

test('dashboard export replays source events after a worker restart', async () => {
  const { FakeStorage } = await import('./_helpers.js');
  const { newTimings } = await import('../core/timing.js');
  await import('../debug/dashboard-events.js');
  const video_id = '7000000000000000001';
  const local = new FakeStorage();
  const session = new FakeStorage();
  const event = { t: 1.25, video: video_id + ':preload', stage: 'feed', state: 'done' };
  local.data.settings = { enableDashboardEvents: true };
  local.data['v:' + video_id] = {
    video_id, metadata: {}, provenance: [], status: 'no_transcript',
    timings: newTimings(Date.now()),
  };
  session.data.pipeline_dashboard_history = { start: Date.now() / 1000 - 2, events: [event] };
  let listener;
  globalThis.chrome = {
    storage: { local, session },
    runtime: { getManifest: () => ({ version: '0.4.0' }),
      onMessage: { addListener(callback) { listener = callback; } } },
  };
  try {
    await import('../background.js?dashboard-history');
    const response = await new Promise(resolve => listener({ type: 'EXPORT_DASHBOARD', v: 1 }, {}, resolve));
    assert.equal(response.ok, true);
    assert.equal(response.file.records[0].video_id, video_id);
    assert.deepEqual(globalThis.TrustikDashboardEvents.parseEvents(JSON.stringify(response.file)), [event]);
  } finally {
    delete globalThis.chrome;
  }
});
