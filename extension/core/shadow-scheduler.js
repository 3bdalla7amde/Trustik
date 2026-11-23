const positive = value => Number.isFinite(value) && value > 0;

function quantile(values, fraction) {
  const sorted = values.filter(positive).sort((a, b) => a - b);
  return sorted.length ? sorted[Math.ceil(fraction * sorted.length) - 1] : null;
}

// Observational only. This function has no access to the analyzer or its queue.
export function shadowVisit(previous, records, arrival, settings, busy, { refresh = false } = {}) {
  const { video_id, timestamp_ms, video_duration_ms } = arrival;
  if (!Number.isFinite(timestamp_ms) || timestamp_ms < 0 ||
      (!refresh && ((previous && timestamp_ms <= previous.timestamp_ms) || previous?.video_id === video_id))) return previous;
  const index = records.findIndex(record => record.video_id === video_id);
  if (video_id !== null && index < 0) return previous;
  const live = settings.schedulerShadowMode === false;
  const dwell = [...(previous?.dwell_ms ?? [])];
  if (!refresh && previous?.video_id) dwell.push(timestamp_ms - previous.timestamp_ms);
  const recent = dwell.slice(-32);
  const service = records.filter(record => record.analysis && !record.analysis.mock &&
    ['completed', 'no_checkable_claims', 'partial'].includes(record.analysis.status) &&
    (!live || (!record.analysis.telemetry?.cache?.hit && !record.analysis.client_retry_count)))
    .map(record => record.timings?.analyze_round_trip_ms).filter(positive);
  const extraction = records.map(record => record.timings?.attempts?.find(attempt =>
    attempt.extractor_id === 'native_captions' && attempt.outcome === 'ok')?.duration_ms).filter(positive);
  const typicalDwell = quantile(recent, 0.5);
  const expectedDwell = typicalDwell ?? (live ? 4500 : null);
  const firstDwell = expectedDwell && positive(video_duration_ms) ? Math.min(expectedDwell, video_duration_ms) : expectedDwell;
  const queued = records.filter(record => record.status === 'analysis_queued').length;
  const geminiMs = quantile(service, 0.9);
  const localMs = quantile(extraction, 0.9);
  const horizon = geminiMs === null && !live ? null :
    Math.min(90000, (geminiMs ?? 18000) * (1 + Math.min(2, (busy + queued) / settings.analysisConcurrency)));
  const uncertainty = quantile(recent, 0.9) ?? 8000;
  let liveEta = firstDwell ?? 0;
  const local = [], paid = [];
  if (video_id !== null) {
    for (const [distance, record] of records.slice(index).entries()) {
      const candidateEta = distance === 0 ? 0 : liveEta;
      const length = record.metadata?.video_duration_ms;
      if (distance) liveEta += positive(length) ? Math.max(500, Math.min(uncertainty, expectedDwell, length)) : expectedDwell;
      const eta = live ? candidateEta : distance === 0 ? 0 : firstDwell === null ? null : firstDwell + (distance - 1) * typicalDwell;
      if (distance && (eta === null || horizon === null || eta > horizon + (localMs ?? 0) ||
          (live && distance > Math.ceil(Math.min(Math.max(uncertainty, expectedDwell), 18000) / 2000)))) break;
      if (record.status === 'discovered' && local.length < settings.videoConcurrency) local.push(record.video_id);
      if ((record.status === 'analysis_queued' || (live && record.status === 'discovered')) && paid.length < Math.max(0, settings.analysisConcurrency - busy) &&
          (!distance || (settings.enableSpeculativeGemini && eta <= horizon && (!live || (recent.length >= 3 && typicalDwell >= 2500))))) paid.push(record.video_id);
    }
  }
  return { video_id, timestamp_ms, visit_generation: (previous?.visit_generation ?? 0) + Number(!refresh),
    video_duration_ms,
    dwell_ms: recent, observed_service_n: service.length, typical_dwell_ms: typicalDwell,
    analyzing_count: busy, analysis_queued_count: queued,
    dwell_p90_ms: quantile(recent, 0.9), predicted_service_ms: geminiMs, extraction_p90_ms: localMs,
    shadow_extraction_ids: local, shadow_analysis_ids: paid };
}
