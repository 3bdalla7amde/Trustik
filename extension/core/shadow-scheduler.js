const positive = value => Number.isFinite(value) && value > 0;

function quantile(values, fraction) {
  const sorted = values.filter(positive).sort((a, b) => a - b);
  return sorted.length ? sorted[Math.ceil(fraction * sorted.length) - 1] : null;
}

// Observational only. This function has no access to the analyzer or its queue.
export function shadowVisit(previous, records, arrival, settings, busy) {
  const { video_id, timestamp_ms, video_duration_ms } = arrival;
  if (!Number.isFinite(timestamp_ms) || timestamp_ms < 0 ||
      (previous && timestamp_ms <= previous.timestamp_ms) || previous?.video_id === video_id) return previous;
  const index = records.findIndex(record => record.video_id === video_id);
  if (video_id !== null && index < 0) return previous;
  const dwell = [...(previous?.dwell_ms ?? [])];
  if (previous?.video_id) dwell.push(timestamp_ms - previous.timestamp_ms);
  const recent = dwell.slice(-32);
  const service = records.filter(record => record.analysis && !record.analysis.mock &&
    ['completed', 'no_checkable_claims', 'partial'].includes(record.analysis.status))
    .map(record => record.timings?.analyze_round_trip_ms).filter(positive);
  const extraction = records.map(record => record.timings?.attempts?.find(attempt =>
    attempt.extractor_id === 'native_captions' && attempt.outcome === 'ok')?.duration_ms).filter(positive);
  const typicalDwell = quantile(recent, 0.5);
  const firstDwell = typicalDwell && positive(video_duration_ms) ? Math.min(typicalDwell, video_duration_ms) : typicalDwell;
  const queued = records.filter(record => record.status === 'analysis_queued').length;
  const geminiMs = quantile(service, 0.9);
  const localMs = quantile(extraction, 0.9);
  const horizon = geminiMs === null ? null : geminiMs * (1 + (busy + queued) / settings.analysisConcurrency);
  const local = [], paid = [];
  if (video_id !== null) {
    for (const [distance, record] of records.slice(index).entries()) {
      const eta = distance === 0 ? 0 : firstDwell === null ? null : firstDwell + (distance - 1) * typicalDwell;
      if (distance && (eta === null || horizon === null || eta > horizon + (localMs ?? 0))) break;
      if (record.status === 'discovered' && local.length < settings.videoConcurrency) local.push(record.video_id);
      if (record.status === 'analysis_queued' && paid.length < Math.max(0, settings.analysisConcurrency - busy) &&
          (!distance || (settings.enableSpeculativeGemini && eta <= horizon))) paid.push(record.video_id);
    }
  }
  return { video_id, timestamp_ms, visit_generation: (previous?.visit_generation ?? 0) + 1,
    dwell_ms: recent, observed_service_n: service.length, typical_dwell_ms: typicalDwell,
    analyzing_count: busy, analysis_queued_count: queued,
    dwell_p90_ms: quantile(recent, 0.9), predicted_service_ms: geminiMs, extraction_p90_ms: localMs,
    shadow_extraction_ids: local, shadow_analysis_ids: paid };
}
