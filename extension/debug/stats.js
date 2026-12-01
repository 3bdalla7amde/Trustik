// Pure functions over VideoRecords, used by the debug popup and by tests.
// These produce MEASURED numbers for the pilot; nothing here is an estimate.
export function percentile(sortedAsc, p) {
  if (!sortedAsc.length) return null;
  const idx = Math.min(sortedAsc.length - 1, Math.max(0, Math.ceil((p / 100) * sortedAsc.length) - 1));
  return sortedAsc[idx];
}

function stageMatches(id, stage) {
  return stage === 'claim_extraction'
    ? id === stage || id?.endsWith('_claim_extraction')
    : id?.startsWith(stage);
}

function timingDelta(marks, start, end) {
  return Number.isFinite(marks[start]) && Number.isFinite(marks[end])
    ? marks[end] - marks[start] : null;
}

function dist(values) {
  const v = values.filter((x) => Number.isFinite(x) && x >= 0).sort((a, b) => a - b);
  return { n: v.length, median: percentile(v, 50), p95: percentile(v, 95), max: v.length ? v[v.length - 1] : null };
}

// Videos whose timings are not a clean single run (worker restart, refreshed URLs, retried analysis).
export const isCleanTiming = (rec) => !rec.timings.attempts.some((a) => a.extractor_id.startsWith('_'));

export function summarize(records) {
  const byStatus = {};
  for (const r of records) byStatus[r.status] = (byStatus[r.status] || 0) + 1;
  const clean = records.filter(isCleanTiming);
  return {
    total: records.length,
    byStatus,
    withTranscript: records.filter((r) => r.transcript).length,
    cleanRuns: clean.length,
    // Hook-to-worker delay: page and worker share one machine clock, so this difference is meaningful.
    bridgeLatencyMs: dist(clean.map((r) => r.timings.discovered_at - r.provenance?.[0]?.received_at)),
    queueWaitMs: dist(clean.map((r) => r.timings.marks.plan_started)),
    timeToTranscriptMs: dist(clean.map((r) => r.timings.marks.transcript_ready)),
    analyzeRoundTripMs: dist(clean.map((r) => r.timings.analyze_round_trip_ms)),
    timeToResultMs: dist(clean.map((r) => r.timings.marks.result_ready)),
  };
}

function counts(values) {
  return Object.fromEntries(Object.entries(values.reduce((out, value) => {
    out[value] = (out[value] ?? 0) + 1;
    return out;
  }, Object.create(null))));
}

const SERVER_TIMINGS = {
  total_ms: ['Backend total'],
  claim_extraction_ms: ['Claim extraction', 'claim_extraction'],
  fact_check_ms: ['Fact-check search', 'fact_check_'],
  grounded_search_ms: ['Grounded search', 'grounded_search_'],
  evidence_interpretation_ms: ['Evidence interpretation', 'evidence_interpretation_'],
  assessment_ms: ['Assessment policy'],
};

export function measureCrawl(results) {
  const crawls = results.filter(a => !a.telemetry?.cache?.hit &&
    Number.isFinite(a.server_timings?.document_retrieval_ms));
  const summaries = crawls.map(a => a.server_timings.evidence_retrieval).filter(Boolean);
  const pages = crawls.flatMap(a => (a.claims ?? []).flatMap(c =>
    (c.evidence ?? []).map(e => e.document_retrieval).filter(Boolean)));
  const attempted = pages.filter(p => p.attempted === true);
  const total = (items, key) => items.reduce((sum, item) => sum + (item[key] ?? 0), 0);
  const causes = Object.create(null);
  for (const summary of summaries) {
    for (const [cause, count] of Object.entries(summary.failure_causes ?? {})) {
      causes[cause] = (causes[cause] ?? 0) + count;
    }
  }
  return {
    runs: crawls.length,
    stageMs: dist(crawls.map(a => a.server_timings.document_retrieval_ms)),
    pageMs: dist(attempted.map(p => p.duration_ms)),
    results: total(summaries, 'serper_results_found'),
    snippets: total(summaries, 'snippets_provided'),
    attempted: total(summaries, 'webpages_attempted'),
    freshPages: attempted.filter(p => p.status === 'retrieved').length,
    retrieved: total(summaries, 'webpages_retrieved'),
    failures: total(summaries, 'retrieval_failures'),
    skipped: total(summaries, 'webpages_skipped_due_to_budget'),
    stored: pages.filter(p => p.cache === 'stored').length,
    coalesced: pages.filter(p => p.cache === 'coalesced').length,
    requests: total(pages, 'http_requests'),
    received: total(pages, 'bytes_received'),
    causes,
  };
}

export function measure(records) {
  const transcripts = records.filter(r => r.transcript);
  const analyses = records.filter(r => r.analysis);
  const groups = {
    'Live backend': analyses.filter(r => r.analysis.mock === false),
    'Synthetic backend': analyses.filter(r => r.analysis.mock === true),
    'Unspecified mode / client errors': analyses.filter(r => typeof r.analysis.mock !== 'boolean'),
  };
  return {
    ...summarize(records),
    network: networkSummary(records),
    acquisition: counts(transcripts.map(r => r.transcript.source)),
    languages: counts(transcripts.map(r => r.transcript.language || 'Unknown')),
    completeness: counts(transcripts.map(r => r.transcript.completeness || 'Unknown')),
    captionOutcomes: counts(records.flatMap(r => r.timings.attempts
      .filter(a => a.extractor_id === 'native_captions')
      .map(a => a.reason ? `${a.outcome} (${a.reason})` : a.outcome))),
    captionMs: dist(records.filter(isCleanTiming).flatMap(r => r.timings.attempts
      .filter(a => a.extractor_id === 'native_captions' && a.outcome === 'ok').map(a => a.duration_ms))),
    pendingAnalysis: transcripts.length - analyses.filter(r => r.transcript).length,
    groups: Object.fromEntries(Object.entries(groups).map(([name, rows]) => {
      const results = rows.map(r => r.analysis);
      const claims = results.flatMap(a => a.claims || []);
      const clean = rows.filter(isCleanTiming);
      const server = clean.map(r => r.analysis).filter(a => !a.telemetry?.cache?.hit);
      const timings = {
        'Client round trip': dist(clean.map(r => r.timings.analyze_round_trip_ms)),
        'Analysis queue wait': dist(clean.map(r => timingDelta(r.timings.marks, 'transcript_ready', 'analyze_sent'))),
        'Time to result': dist(clean.map(r => r.timings.marks.result_ready)),
      };
      if (name !== 'Unspecified mode / client errors') {
        for (const [key, [label, stage]] of Object.entries(SERVER_TIMINGS)) {
          const measured = stage ? server.filter(a => a.pipeline_stages?.some(
            s => s.status !== 'skipped' && stageMatches(s.stage_id, stage))) : server;
          timings[label] = dist(measured.map(a => a.server_timings?.[key]));
        }
        timings['Per-claim lookup'] = dist(server.flatMap(a =>
          (a.server_timings?.lookups ?? []).map(lookup => lookup.duration_ms)));
      }
      const fresh = results.filter(a => !a.telemetry?.cache?.hit);
      const finalReview = a => a.pipeline_stages?.find(s => s.stage_id === 'evidence_interpretation_video');
      return [name, {
        crawl: measureCrawl(results),
        review: {
          noClaims: fresh.filter(a => a.status === 'no_checkable_claims').length,
          attempted: fresh.filter(a => finalReview(a) && finalReview(a).status !== 'skipped').length,
          skipped: fresh.filter(a => finalReview(a)?.status === 'skipped').length,
        },
        cacheHits: results.filter(a => a.telemetry?.cache?.hit).length,
        cacheMisses: results.filter(a => a.telemetry?.cache?.hit === false).length,
        retries: results.reduce((sum, a) => sum + (a.telemetry?.retry_count ?? 0) + (a.client_retry_count ?? 0), 0),
        storageMs: dist(results.map(a => a.telemetry?.cache?.lookup_ms)),
        responseMs: dist(results.map(a => a.telemetry?.response_ms)),
        retryWaitMs: dist(results.map(a => a.telemetry?.retry_wait_ms).filter(ms => ms > 0)),
        storageWriteMs: dist(fresh.map(a => a.telemetry?.storage_write_ms)),
        domains: counts(claims.filter(c => c.domain).map(c => c.domain)),
        claimEvidence: claims.filter(c => c.evidence?.some(e => e.relevance === 'relevant')).length,
        providers: Object.fromEntries(['gemini', 'groq', 'nvidia', 'google_factcheck', 'serper'].map(provider => {
          const calls = results.flatMap(a => a.telemetry?.calls ?? []).filter(c => c.provider === provider);
          const stages = results.flatMap(a => a.telemetry?.cache?.hit ? [] :
            (a.telemetry?.attempts ?? [{ pipeline_stages: a.pipeline_stages ?? [] }]).flatMap(attempt => attempt.pipeline_stages))
            .filter(s => s.provider === provider && s.status !== 'skipped');
          return [provider, {
            calls: calls.length, success: calls.filter(c => c.success).length,
            stages: stages.length,
            stageFailures: stages.filter(s => ['failed', 'timeout'].includes(s.status)).length,
            latency: dist(calls.map(c => c.duration_ms)),
            tokens: calls.reduce((sum, c) => sum + (c.usage?.totalTokenCount ?? c.usage?.total_tokens ?? 0), 0),
            tokenSamples: calls.filter(c => c.usage?.totalTokenCount != null || c.usage?.total_tokens != null).length,
            credits: calls.reduce((sum, c) => sum + (c.credits ?? 0), 0),
            creditSamples: calls.filter(c => c.credits != null).length,
          }];
        })),
        videos: rows.length,
        claims: claims.length,
        processing: counts(results.map(a => a.status)),
        labels: counts(results.map(a => a.video_assessment?.label ?? 'No assessment')),
        badges: counts(results.map(a => a.video_assessment?.badge ?? 'No badge field (older backend)')),
        verdict: (() => {
          const reasons = results.flatMap(a => a.video_assessment?.reasons ?? []);
          const stages = fresh.flatMap(a => a.pipeline_stages ?? []);
          const scholar = stages.filter(s => s.stage_id?.startsWith('scholar_search') && s.status !== 'skipped');
          return {
            misleadingConclusion: reasons.filter(r => r.code === 'conclusion_contradicted').length,
            trustedWithSideError: results.filter(a => a.video_assessment?.badge === 'trusted' &&
              a.video_assessment?.label === 'trusted_with_minor_misinformation').length,
            outdated: reasons.filter(r => r.code === 'time_sensitive').length,
            scholarLookups: scholar.length,
            scholarFailures: scholar.filter(s => ['failed', 'timeout'].includes(s.status)).length,
            requiredSources: counts(claims.map(c => c.assessment?.policy_trace?.min_independent_web_sources)
              .filter(n => n != null).map(n => `${n} sources`)),
            llmFailures: counts(results.filter(a => a.error?.code).map(a => a.error.message?.match(/\((\w+)\)/)?.[1] ?? a.error.code)),
          };
        })(),
        lookups: counts(claims.map(c => c.fact_check?.state ?? 'Unknown')),
        claimLabels: counts(claims.map(c => c.assessment?.label ?? 'No assessment')),
        relevantClaims: claims.filter(c => c.evidence?.some(e => e.kind === 'published_review' && e.relevance === 'relevant')).length,
        timings,
      }];
    })),
  };
}


export function networkSummary(records) {
  const measured = records.filter(record => record.timings?.backend_network);
  const totals = {};
  for (const key of ['sent_bytes', 'received_bytes', 'requests', 'responses', 'poll_requests', 'incomplete_requests', 'analysis_runs']) {
    totals[key] = measured.reduce((sum, record) => sum + (record.timings.backend_network[key] ?? 0), 0);
  }
  return {
    ...totals, videos: measured.length,
    total_bytes: totals.sent_bytes + totals.received_bytes,
    average_bytes_per_video: measured.length ? (totals.sent_bytes + totals.received_bytes) / measured.length : null,
    sent: dist(measured.map(record => record.timings.backend_network.sent_bytes)),
    received: dist(measured.map(record => record.timings.backend_network.received_bytes)),
  };
}
