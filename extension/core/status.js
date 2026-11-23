// Overall video status is DERIVED from artifacts / transcript / analysis, never set by hand.
export function deriveStatus(rec, { analyzerEnabled = false } = {}) {
  if (rec.analysis) {
    return ['completed', 'no_checkable_claims', 'partial'].includes(rec.analysis.status) ? rec.analysis.status : 'analysis_failed';
  }
  if (rec.transcript) {
    if (rec.timings.marks.analyze_sent != null) return 'analyzing';
    return analyzerEnabled ? 'analysis_queued' : 'transcript_ready';
  }
  const arts = Object.values(rec.artifacts || {});
  if (!arts.length) return 'discovered';
  if (arts.some((a) => a.status === 'queued' || a.status === 'running')) return 'extracting';
  return 'no_transcript';
}

export const TERMINAL_STATUSES = new Set(['completed', 'no_checkable_claims', 'partial', 'no_transcript', 'analysis_failed', 'transcript_ready']);
