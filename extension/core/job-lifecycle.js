export const JOB_TRANSITIONS = Object.freeze({
  discovered: Object.freeze(['queued', 'skipped', 'cancelled']),
  queued: Object.freeze(['running', 'skipped', 'cancelled']),
  running: Object.freeze(['completed', 'failed', 'cancelled']),
  completed: Object.freeze([]),
  failed: Object.freeze([]),
  skipped: Object.freeze([]),
  cancelled: Object.freeze([]),
});

// Duplicate completion/cancellation events are safe. A later attempt uses a new job identity.
export function transitionJob(current, next) {
  if (!Object.hasOwn(JOB_TRANSITIONS, current)) throw new Error('Unknown job state');
  if (current === next || JOB_TRANSITIONS[current].includes(next)) return next;
  throw new Error('Invalid job transition: ' + current + ' -> ' + next);
}

// A paid job can finish after a visit ends. Its saved result is still scoped to that visit.
export function canPublishForVisit(job, visit) {
  return job.state === 'completed' && visit.active === true &&
    job.session_id === visit.session_id && job.video_id === visit.video_id &&
    job.visit_generation === visit.visit_generation;
}
