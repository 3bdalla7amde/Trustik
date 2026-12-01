import test from 'node:test';
import assert from 'node:assert/strict';
import { createAnalyzer, checkResponse } from '../analysis/client.js';
import { sanitizeSettings } from '../core/settings.js';
import { mockResponse } from './_helpers.js';

const rec = { video_id: '7000000000000000001', metadata: { description: 'd' }, transcript: { text: 'hello', language: 'en', source: 'native_captions', completeness: 'complete' }, timings: { marks: { transcript_ready: 12 } } };
const settings = () => sanitizeSettings({ backendUrl: 'http://localhost:8080/' });
const make = (fetchImpl) => createAnalyzer({ getSettings: settings, fetchImpl, newId: () => 'req_test_0001', sleepImpl: async () => {} });

test('request has exactly the contract fields and one transcript', () => {
  const req = make(null).buildRequest(rec);
  assert.deepEqual(Object.keys(req).sort(), ['client', 'context', 'contract_version', 'options', 'request_id', 'transcript', 'video_id']);
  assert.deepEqual(Object.keys(req.transcript).sort(), ['completeness', 'language', 'source', 'text']);
  assert.equal(req.client.time_to_transcript_ms, 12);
});

test('backend bearer token stays in the request header and redirects are refused', async () => {
  const analyzer = createAnalyzer({
    getSettings: () => sanitizeSettings({ backendUrl: 'http://127.0.0.1:8000', serverToken: 'fixture-authorization' }),
    fetchImpl: async (_url, init) => {
      assert.equal(init.headers.Authorization, 'Bearer fixture-authorization');
      assert.equal(init.redirect, 'error');
      assert.equal(init.body.includes('fixture-authorization'), false);
      return Response.json(mockResponse(JSON.parse(init.body)));
    },
  });
  assert.equal((await analyzer.analyze(structuredClone(rec))).status, 'completed');
  assert.equal(sanitizeSettings({ backendUrl: 'http://example.org' }).backendUrl, '');
  assert.equal(sanitizeSettings({ backendUrl: 'https://example.org/?token=fixture' }).backendUrl, '');
});

test('checkResponse guards request/video echo and rejects any non-contract fact-check state', () => {
  const req = { request_id: 'r1', video_id: '7000000000000000001' };
  assert.equal(checkResponse(mockResponse(req), req), null);
  assert.equal(checkResponse(mockResponse({ ...req, request_id: 'other' }), req), 'request_id_mismatch');
  assert.equal(checkResponse(mockResponse({ ...req, video_id: '7000000000000000002' }), req), 'video_id_mismatch');
  const bad = mockResponse(req, { claims: [{ claim_id: 'c', text: 't', fact_check: { state: 'true', reviews: [] } }] });
  assert.equal(checkResponse(bad, req), 'bad_fact_check_state');
});

test('HTTP error with contract-shaped body is passed through; other failures become retryable/non-retryable failures', async () => {
  const errBody = (req) => ({ ...mockResponse(req, { status: 'failed', claims: [] }), error: { code: 'rate_limited', message: 'slow down', retryable: true, retry_after_ms: 2000 } });
  let r = await make(async (_u, i) => new Response(JSON.stringify(errBody(JSON.parse(i.body))), { status: 429 })).analyze(rec);
  assert.equal(r.status, 'failed');
  assert.equal(r.error.code, 'rate_limited');
  r = await make(async () => new Response('slow down', { status: 429 })).analyze(rec);
  assert.equal(r.error.code, 'rate_limited');
  assert.equal(r.error.category, 'rate_limit');
  r = await make(async () => new Response('<html>bad gateway</html>', { status: 502 })).analyze(rec);
  assert.equal(r.error.code, 'http_error');
  assert.equal(r.error.category, 'http');
  assert.equal(r.error.retryable, true);
  assert.match(r.error.message, /^client:/);
  r = await make(async () => new Response('{"hello":1}', { status: 200 })).analyze(rec);
  assert.equal(r.error.code, 'invalid_response');
  assert.equal(r.error.category, 'validation');
  assert.equal(r.error.retryable, false);
  r = await make(async () => { throw new TypeError('x'); }).analyze(rec);
  assert.equal(r.error.category, 'transport');
  assert.equal(r.error.retryable, true);
  assert.equal(r.request_id, 'req_test_0001');
});

test('analyze posts to /v1/analyze without cookies', async () => {
  let seen;
  await make(async (u, i) => { seen = { u, i }; return new Response(JSON.stringify(mockResponse(JSON.parse(i.body))), { status: 200 }); }).analyze(rec);
  assert.equal(seen.u, 'http://localhost:8080/v1/analyze');
  assert.equal(seen.i.method, 'POST');
  assert.equal(seen.i.credentials, 'omit');
});

test('dated requests use the new contract and transport failures are distinguishable', async () => {
  const video = structuredClone(rec);
  video.metadata.create_time = 1795046400;
  const client = make(async () => { throw new TypeError('offline'); });
  const request = client.buildRequest(video);
  assert.equal(request.contract_version, '0.3.0-draft');
  assert.equal(request.context.published_at_unix, video.metadata.create_time);
  assert.equal((await client.analyze(video)).error.code, 'transport_error');
});

test('wrong wire version and malformed polling replies are validation failures', async () => {
  const wrong = await make(async (_url, init) => {
    const request = JSON.parse(init.body);
    return new Response(JSON.stringify(mockResponse(request, { contract_version: '0.2.0-draft' })));
  }).analyze(structuredClone(rec));
  assert.equal(wrong.error.code, 'invalid_response');
  assert.match(wrong.error.message, /unsupported_contract_version/);

  const malformed = await make(async () => new Response('{', { status: 202 })).analyze(structuredClone(rec));
  assert.equal(malformed.error.code, 'invalid_response');
  assert.equal(malformed.error.retryable, false);
});

test('analyze requests v0.3 draft and preserves the backend assessment', async () => {
  const assessment = { label: 'needs_double_check', rationale: 'Insufficient evidence.' };
  const result = await make(async (_url, init) => {
    const req = JSON.parse(init.body);
    assert.equal(req.contract_version, '0.3.0-draft');
    return new Response(JSON.stringify(mockResponse(req, {
      contract_version: '0.3.0-draft', video_assessment: assessment, mock: true,
    })));
  }).analyze(rec);
  assert.deepEqual(result.video_assessment, assessment);
  assert.equal(result.mock, true);
});

test('settings are clamped and non-http backend URLs are dropped', () => {
  assert.equal(sanitizeSettings({ backendUrl: 'javascript:alert(1)' }).backendUrl, '');
  assert.equal(sanitizeSettings({ maxClaims: 999 }).maxClaims, 20);
});


test('analysis polls a background job and preserves the final correlated response', async () => {
  let calls = 0;
  let request;
  const client = make(async (url, init) => {
    calls++;
    if (calls === 1) {
      request = JSON.parse(init.body);
      assert.equal(init.headers['X-TikTrust-Async'], '1');
      return new Response(JSON.stringify({
        job_id: 'a'.repeat(32), request_id: request.request_id, video_id: request.video_id,
      }), { status: 202 });
    }
    assert.ok(url.endsWith('/v1/jobs/' + 'a'.repeat(32)));
    return new Response(JSON.stringify(mockResponse(request)), { status: 200 });
  });
  const result = await client.analyze(rec);
  assert.equal(calls, 2);
  assert.equal(result.status, 'completed');
});


test('network readings measure UTF-8 bytes across polling and accumulate reruns', async () => {
  const video = structuredClone(rec);
  video.transcript.text = 'العلم 😀';
  delete video.timings.backend_network;
  let requestBytes = 0;
  let responseBytes = 0;
  let currentRequest;
  let calls = 0;
  const encoder = new TextEncoder();
  const client = make(async (_url, init) => {
    calls++;
    let text;
    if (init.method === 'POST') {
      currentRequest = JSON.parse(init.body);
      requestBytes += encoder.encode(init.body).length;
      assert.ok(encoder.encode(init.body).length > init.body.length);
      text = JSON.stringify({
        job_id: 'b'.repeat(32), video_id: currentRequest.video_id, request_id: currentRequest.request_id,
      });
    } else {
      text = JSON.stringify(mockResponse(currentRequest, { uncertainty_notes: ['تم التحليل 😀'] }));
    }
    responseBytes += encoder.encode(text).length;
    return new Response(text, { status: init.method === 'POST' ? 202 : 200 });
  });
  await client.analyze(video);
  await client.analyze(video);
  const measured = video.timings.backend_network;
  assert.equal(measured.sent_bytes, requestBytes);
  assert.equal(measured.received_bytes, responseBytes);
  assert.equal(measured.requests, calls);
  assert.equal(measured.poll_requests, 2);
  assert.equal(measured.analysis_runs, 2);
});

test('network failures retain attempted request bytes without inventing received bytes', async () => {
  const video = structuredClone(rec);
  delete video.timings.backend_network;
  const client = make(async () => { throw new TypeError('offline'); });
  const result = await client.analyze(video);
  assert.equal(result.status, 'failed');
  assert.ok(video.timings.backend_network.sent_bytes > 0);
  assert.equal(video.timings.backend_network.received_bytes, 0);
  assert.equal(video.timings.backend_network.incomplete_requests, 2);
});


test('client retries a connection failure once after 10 seconds', async () => {
  const waits = [];
  const progress = [];
  let calls = 0;
  const submissions = [];
  const client = createAnalyzer({
    getSettings: settings,
    sleepImpl: async ms => waits.push(ms),
    onProgress: (_record, value) => progress.push(value?.phase),
    fetchImpl: async (_url, init) => {
      submissions.push(init.body);
      if (++calls === 1) throw new TypeError('offline');
      return new Response(JSON.stringify(mockResponse(JSON.parse(init.body))));
    },
  });
  const result = await client.analyze(structuredClone(rec));
  assert.equal(result.status, 'completed');
  assert.deepEqual(waits, [10000]);
  assert.deepEqual(progress, ['retry_wait', 'retrying', undefined]);
  assert.equal(calls, 2);
  assert.equal(submissions[0], submissions[1]);
});

test('client does not repeat the backend automatic retry', async () => {
  let calls = 0;
  const client = make(async (_url, init) => {
    calls++;
    return new Response(JSON.stringify({
      ...mockResponse(JSON.parse(init.body), { status: 'failed' }),
      error: { code: 'upstream_llm_failed', retryable: true },
      telemetry: { retry_count: 1 },
    }), { status: 502 });
  });
  assert.equal((await client.analyze(structuredClone(rec))).status, 'failed');
  assert.equal(calls, 1);
});

test('a single dropped poll does not discard a running backend job; the server poll interval is honoured', async () => {
  let polls = 0;
  const sleeps = [];
  const analyzer = createAnalyzer({
    getSettings: settings, newId: () => 'req_test_0001', sleepImpl: async ms => { sleeps.push(ms); },
    fetchImpl: async (url, init = {}) => {
      if (init.method === 'POST') {
        const request = JSON.parse(init.body);
        return new Response(JSON.stringify({ job_id: 'c'.repeat(32), request_id: request.request_id, video_id: request.video_id, poll_after_ms: 1500 }), { status: 202 });
      }
      polls++;
      if (polls === 1) throw new TypeError('network blip');
      if (polls === 2) return new Response(JSON.stringify({ job_id: 'c'.repeat(32), poll_after_ms: 1000, progress: { phase: 'analyzing' } }), { status: 202 });
      return new Response(JSON.stringify(mockResponse({ request_id: 'req_test_0001', video_id: rec.video_id })), { status: 200 });
    },
  });
  const result = await analyzer.analyze(rec);
  assert.equal(result.status, 'completed');
  assert.equal(polls, 3);
  assert.equal(sleeps[0], 1500);
  // Three consecutive dropped polls still fail, as a retryable error.
  polls = -10;
  const failing = createAnalyzer({
    getSettings: settings, newId: () => 'req_test_0001', sleepImpl: async () => {}, retryDelayMs: 0,
    fetchImpl: async (url, init = {}) => {
      if (init.method === 'POST') {
        const request = JSON.parse(init.body);
        return new Response(JSON.stringify({ job_id: 'c'.repeat(32), request_id: request.request_id, video_id: request.video_id }), { status: 202 });
      }
      throw new TypeError('network down');
    },
  });
  const failed = await failing.analyze(rec);
  assert.equal(failed.status, 'failed');
  assert.equal(failed.error.retryable, true);
});

test('a persisted durable handle resumes with one result wait and no duplicate POST', async () => {
  const video = structuredClone(rec);
  const jobId = 'd'.repeat(32);
  const requestId = 'req_durable_001';
  video.pending_analysis = { request_id: requestId, session_id: null, job_id: jobId, first_at: Date.now() };
  const requested = [];
  const analyzer = make(async (url, init) => {
    requested.push([url, init.method]);
    return Response.json(mockResponse({ video_id: video.video_id, request_id: requestId }));
  });
  assert.equal((await analyzer.analyze(video)).status, 'completed');
  assert.equal(requested.length, 1);
  assert.equal(requested[0][1], undefined);
  assert.ok(requested[0][0].endsWith('/v1/jobs/' + jobId + '?wait_ms=18000'));
});

test('an expired polling handle is recovered using the original submission', async () => {
  const bodies = [];
  const analyzer = make(async (_url, init) => {
    if (init.method !== 'POST') return new Response(null, { status: 404 });
    bodies.push(init.body);
    const request = JSON.parse(init.body);
    if (bodies.length === 2) return Response.json(mockResponse(request));
    return Response.json({ job_id: 'a'.repeat(32), video_id: request.video_id, request_id: request.request_id }, { status: 202 });
  });
  assert.equal((await analyzer.analyze(structuredClone(rec))).status, 'completed');
  assert.deepEqual(bodies, [bodies[0], bodies[0]]);
});

test('reconnecting to the same job keeps one dashboard poll loop', async () => {
  const dashboardResponse = Promise.withResolvers();
  let request;
  let resultPolls = 0;
  let dashboardPolls = 0;
  const analyzer = createAnalyzer({
    getSettings: () => ({ ...settings(), enableDashboardEvents: true }),
    sleepImpl: async () => {},
    fetchImpl: async (url, init) => {
      if (init.method === 'POST') {
        request = JSON.parse(init.body);
        return Response.json({ job_id: 'b'.repeat(32), video_id: request.video_id, request_id: request.request_id }, { status: 202 });
      }
      if (url.includes('/dashboard?')) {
        dashboardPolls++;
        return dashboardResponse.promise;
      }
      if (++resultPolls === 1) return new Response(null, { status: 404 });
      return Response.json(mockResponse(request));
    },
  });
  const completed = await analyzer.analyze(structuredClone(rec), { onDashboardStage() {} });
  dashboardResponse.resolve(Response.json({ done: true, events: [], server_at_ms: Date.now() }));
  assert.equal(completed.status, 'completed');
  assert.equal(resultPolls, 2);
  assert.equal(dashboardPolls, 1);
});

test('visit abort sends exactly one skip while poll sleep is pending', async () => {
  const visit = new AbortController();
  const sleeping = Promise.withResolvers();
  const wake = Promise.withResolvers();
  const skipReply = Promise.withResolvers();
  let skips = 0;
  const analyzer = createAnalyzer({
    getSettings: settings,
    getNetworkSession: () => ({ id: 'session' }),
    sleepImpl: () => { sleeping.resolve(); return wake.promise; },
    fetchImpl: async (url, init) => {
      if (url.includes('/skip?')) {
        assert.equal(init.method, 'POST');
        skips++;
        return skipReply.promise;
      }
      const { request_id, video_id } = JSON.parse(init.body);
      return Response.json({ job_id: 'a'.repeat(32), request_id, video_id }, { status: 202 });
    },
  });
  const result = analyzer.analyze(structuredClone(rec), { visitSignal: visit.signal });
  await sleeping.promise;
  try {
    visit.abort();
    visit.abort();
    assert.equal(skips, 1);
    const outcome = await Promise.race([
      result,
      new Promise(resolve => setImmediate(() => resolve(null))),
    ]);
    assert.equal(outcome?.error.code, 'visit_skipped');
  } finally {
    wake.resolve();
    skipReply.resolve(Response.json({}));
    await result;
  }
  assert.equal(skips, 1);
});

test('visit abort after completed polling sends no skip', async () => {
  const visit = new AbortController();
  let req;
  let skips = 0;
  const analyzer = createAnalyzer({
    getSettings: settings,
    getNetworkSession: () => ({ id: 'session' }),
    sleepImpl: async () => {},
    fetchImpl: async (url, init) => {
      if (url.includes('/skip?')) skips++;
      if (init.body) {
        req = JSON.parse(init.body);
        return Response.json({ ...req, job_id: 'a'.repeat(32) }, { status: 202 });
      }
      return Response.json(mockResponse(req));
    },
  });
  assert.equal((await analyzer.analyze(structuredClone(rec), { visitSignal: visit.signal })).status, 'completed');
  visit.abort();
  assert.equal(skips, 0);
});
