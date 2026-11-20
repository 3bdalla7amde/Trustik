import test from 'node:test';
import assert from 'node:assert/strict';
import { measure } from '../debug/stats.js';
import { addRunMarker, newTimings } from '../core/timing.js';

function record(mock, total) {
  return {
    status: 'completed',
    transcript: { source: 'native_captions', language: 'ara-SA', completeness: 'complete' },
    timings: { ...newTimings(150), analyze_round_trip_ms: total + 10 },
    provenance: [{ received_at: 100 }],
    analysis: {
      mock, status: 'completed', server_timings: { total_ms: total, grounded_search_ms: 0 },
      video_assessment: { label: 'needs_double_check' },
      claims: [{ fact_check: { state: 'reviews_found' }, evidence: [{ kind: 'published_review', relevance: 'relevant' }] }],
      pipeline_stages: [{ stage_id: 'grounded_search_0', status: 'skipped' }],
    },
  };
}

test('measurements separate backend modes and exclude retry latency and skipped stages', () => {
  const retried = record(false, 999);
  addRunMarker(retried, 'retry');
  const s = measure([record(false, 20), record(true, 400), retried, record(undefined, 0)]);
  assert.equal(s.languages['ara-SA'], 4);
  assert.equal(s.cleanRuns, 3);
  assert.equal(s.groups['Live backend'].relevantClaims, 2);
  assert.deepEqual(s.groups['Live backend'].timings['Backend total'], { n: 1, median: 20, p95: 20, max: 20 });
  assert.equal(s.groups['Synthetic backend'].timings['Backend total'].median, 400);
  assert.equal(s.groups['Live backend'].timings['Grounded search'].n, 0);
  assert.equal(s.groups['Unspecified mode / client errors'].timings['Backend total'], undefined);
});

test('empty and pending records do not produce timing samples or completed analyses', () => {
  assert.equal(measure([]).timeToTranscriptMs.n, 0);
  const pending = { ...record(false, 20), analysis: null, status: 'transcript_ready' };
  const s = measure([pending]);
  assert.equal(s.pendingAnalysis, 1);
  assert.equal(s.groups['Live backend'].videos, 0);
});


test('cache and provider usage measurements count fresh calls once', () => {
  const first = record(false, 10);
  first.analysis.telemetry = {
    cache: { hit: false, lookup_ms: 1.2 }, retry_count: 1, response_ms: 21000,
    calls: [{ provider: 'gemini', success: true, duration_ms: 50, usage: { totalTokenCount: 75 } },
            { provider: 'serper', success: true, duration_ms: 20, credits: 1 }],
  };
  const cached = record(false, 10);
  cached.analysis.telemetry = { cache: { hit: true, lookup_ms: .2 }, retry_count: 0, calls: [] };
  const stats = measure([first, cached]).groups['Live backend'];
  assert.equal(stats.cacheHits, 1);
  assert.equal(stats.cacheMisses, 1);
  assert.equal(stats.retries, 1);
  assert.equal(stats.providers.gemini.tokens, 75);
  assert.equal(stats.providers.serper.credits, 1);
  assert.equal(stats.timings['Backend total'].n, 1);
});


test('network totals include retries, cache responses and records outside clean timing samples', () => {
  const fresh = record(false, 20);
  fresh.timings.backend_network = { sent_bytes: 100, received_bytes: 900, requests: 3, poll_requests: 2, analysis_runs: 1 };
  const retried = record(false, 30);
  addRunMarker(retried, 'retry');
  retried.timings.backend_network = { sent_bytes: 200, received_bytes: 1000, requests: 4, analysis_runs: 2 };
  const stats = measure([fresh, retried, record(false, 0)]).network;
  assert.equal(stats.total_bytes, 2200);
  assert.equal(stats.videos, 2);
  assert.equal(stats.average_bytes_per_video, 1100);
  assert.equal(stats.requests, 7);
  assert.equal(stats.analysis_runs, 3);
});
