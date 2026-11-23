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

test('Crawl4AI measurements distinguish fresh downloads, shared pages and analysis cache hits', () => {
  const fresh = record(false, 100);
  fresh.analysis.server_timings.document_retrieval_ms = 40;
  fresh.analysis.server_timings.evidence_retrieval = {
    serper_results_found: 5, snippets_provided: 4, webpages_attempted: 2, webpages_retrieved: 3,
    retrieval_failures: 1, failure_causes: { retrieval_budget: 1 }, webpages_skipped_due_to_budget: 1,
  };
  fresh.analysis.claims[0].evidence = [
    { status: 'retrieved', cache: 'fresh', attempted: true, duration_ms: 18, http_requests: 2, bytes_received: 620 },
    { status: 'retrieved', cache: 'coalesced', attempted: false, duration_ms: 12 },
    { status: 'retrieved', cache: 'stored', attempted: false, duration_ms: 0 },
    { status: 'timeout', attempted: true, duration_ms: 40, http_requests: 1, bytes_received: 100 },
    { status: 'not_selected', attempted: false },
  ].map(document_retrieval => ({ document_retrieval }));
  const cached = { ...fresh, analysis: { ...fresh.analysis, telemetry: { cache: { hit: true } } } };
  const { crawl } = measure([fresh, cached, record(false, 10)]).groups['Live backend'];
  assert.equal(crawl.runs, 1);
  assert.equal(crawl.stageMs.p95, 40);
  assert.equal(crawl.pageMs.n, 2);
  assert.equal(crawl.freshPages, 1);
  assert.equal(crawl.stored, 1);
  assert.equal(crawl.coalesced, 1);
  assert.equal(crawl.received, 720);
  assert.equal(crawl.requests, 3);
  assert.equal(crawl.skipped, 1);
  assert.equal(crawl.causes.retrieval_budget, 1);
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


test('connects prefixed extraction stages, conditional review and measured queue delay', () => {
  const fresh = record(false, 80);
  fresh.analysis.server_timings.claim_extraction_ms = 19;
  fresh.analysis.server_timings.evidence_interpretation_ms = 34;
  fresh.analysis.pipeline_stages = [
    { stage_id: 'gemini_claim_extraction', status: 'ok' },
    { stage_id: 'evidence_interpretation_video', status: 'ok' },
  ];
  fresh.timings.marks = { transcript_ready: 20, analyze_sent: 70 };
  fresh.analysis.telemetry = { cache: { hit: false }, storage_write_ms: 0.5, retry_wait_ms: 10000 };
  fresh.analysis.claims[0].domain = 'science';

  const cached = structuredClone(fresh);
  cached.analysis.telemetry = { cache: { hit: true }, calls: [] };
  const empty = record(false, 5);
  empty.analysis.status = 'no_checkable_claims';
  empty.analysis.claims = [];

  const stats = measure([fresh, cached, empty]).groups['Live backend'];
  assert.deepEqual(stats.review, { noClaims: 1, attempted: 1, skipped: 0 });
  assert.equal(stats.timings['Claim extraction'].median, 19);
  assert.equal(stats.timings['Claim extraction'].n, 1);
  assert.equal(stats.timings['Evidence interpretation'].median, 34);
  assert.equal(stats.timings['Analysis queue wait'].median, 50);
  assert.equal(stats.storageWriteMs.median, 0.5);
  assert.equal(stats.retryWaitMs.median, 10000);
  assert.equal(stats.domains.science, 2);
  assert.equal(stats.claimEvidence, 2);
});
