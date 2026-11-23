// Timing helpers. Shapes follow tiktrust_contract_v0.1.json (#/$defs/Timings).
export const round1 = (n) => Math.round(n * 10) / 10;

const MARKS = ['plan_started', 'metadata_ready', 'transcript_ready', 'analyze_sent', 'analyze_received', 'result_ready'];

export function newTimings(discoveredAtEpoch) {
  const marks = {};
  for (const m of MARKS) marks[m] = null;
  return { discovered_at: discoveredAtEpoch, marks, attempts: [], analyze_round_trip_ms: null };
}

// Set a mark only the first time it is reached.
export function mark(rec, name, t) {
  if (rec.timings.marks[name] == null) rec.timings.marks[name] = t;
}

export function resetMarks(rec) {
  for (const m of MARKS) rec.timings.marks[m] = null;
  rec.timings.analyze_round_trip_ms = null;
}

export function addAttempt(rec, attempt) {
  rec.timings.attempts.push(attempt);
}

// Marker entries (extractor_id starting with "_") flag a video whose timings are not a clean
// single run (worker restart, refreshed caption URLs). Stats exclude such videos.
export function addRunMarker(rec, reason) {
  rec.timings.attempts.push({ extractor_id: '_run_marker', outcome: 'aborted', reason, started_ms: 0, ended_ms: 0, duration_ms: 0 });
}
