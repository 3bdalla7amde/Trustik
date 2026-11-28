// Declarative extraction-plan executor (plan shape: contract #/$defs/ExtractionPlan).
//
// Stages form a small dependency graph via `after`. Stages with no unmet dependency start
// together, so independent work (metadata, caption fetch, cheap probes) runs concurrently.
// Within a stage, `mode` decides how providers run:
//   sequential_fallback  in listed order; advance on none/failed/timeout; stop at first ok
//   parallel_all         start all, wait for all
//   parallel_race        start all, first ok wins, the rest are aborted
// Every attempt is timed and recorded in video.timings.attempts.
import { round1, mark, addAttempt } from './timing.js';

// Used when neither the provider nor the stage sets a budget. A guess, to be replaced by measurement.
export const FALLBACK_PROVIDER_TIMEOUT_MS = 10000;

export const DEFAULT_PLAN = {
  plan_version: 1,
  stages: [
    { id: 's_metadata', capability: 'metadata', after: [], run_if: 'always', mode: 'parallel_all',
      providers: [{ id: 'metadata' }], provider_timeout_ms: 200 },
    { id: 's_captions', capability: 'transcript', after: [], run_if: 'always', mode: 'sequential_fallback',
      providers: [{ id: 'native_captions' }], provider_timeout_ms: 3000 },
    // Seams: not registered in this build, so they are recorded as skipped (not_registered).
    { id: 's_probes', capability: 'signals', after: [], run_if: 'always', mode: 'parallel_all',
      providers: [{ id: 'probe_speech', runtime: 'offscreen' }, { id: 'probe_onscreen_text', runtime: 'offscreen' }],
      provider_timeout_ms: 1500 },
    { id: 's_heavy', capability: 'transcript', after: ['s_captions', 's_probes'], run_if: 'transcript_unresolved',
      mode: 'sequential_fallback',
      providers: [
        { id: 'asr_whisper_turbo', requires_signal: 'has_speech', runtime: 'backend', timeout_ms: 20000 },
        { id: 'ocr_frames', requires_signal: 'has_onscreen_text', runtime: 'offscreen', timeout_ms: 15000 },
      ] },
  ],
};

// Only the opt-in plan dispatches heavy local providers. Native captions keep first priority.
const MULTIMODAL_PLAN = {
  ...DEFAULT_PLAN,
  stages: [...DEFAULT_PLAN.stages.filter(s => s.id !== 's_heavy'), {
    id: 's_heavy', capability: 'transcript', after: ['s_captions'], run_if: 'transcript_unresolved',
    mode: 'sequential_fallback', providers: [
      { id: 'local_asr', timeout_ms: 125000 }, { id: 'local_ocr', timeout_ms: 125000 },
    ],
  }],
};

const MODES = ['sequential_fallback', 'parallel_all', 'parallel_race'];
const RUN_IFS = ['always', 'transcript_unresolved'];
const OUTCOMES = ['ok', 'none', 'failed', 'timeout', 'aborted'];

export function validatePlan(plan) {
  if (!plan || !Array.isArray(plan.stages) || !plan.stages.length) throw new Error('plan has no stages');
  const ids = new Set();
  const providerIds = new Set();
  for (const s of plan.stages) {
    if (!s.id || ids.has(s.id)) throw new Error(`duplicate or missing stage id: ${s.id}`);
    ids.add(s.id);
    if (!MODES.includes(s.mode)) throw new Error(`bad mode in ${s.id}`);
    if (s.run_if && !RUN_IFS.includes(s.run_if)) throw new Error(`bad run_if in ${s.id}`);
    if (!Array.isArray(s.providers) || !s.providers.length) throw new Error(`stage ${s.id} has no providers`);
    for (const p of s.providers) {
      if (!p.id || providerIds.has(p.id)) throw new Error(`duplicate or missing provider id: ${p.id}`);
      providerIds.add(p.id);
    }
  }
  for (const s of plan.stages) for (const a of s.after || []) if (!ids.has(a)) throw new Error(`stage ${s.id} waits on unknown stage ${a}`);
  const byId = new Map(plan.stages.map((s) => [s.id, s]));
  const state = new Map();
  const visit = (id) => {
    if (state.get(id) === 2) return;
    if (state.get(id) === 1) throw new Error(`cycle in plan at ${id}`);
    state.set(id, 1);
    for (const a of byId.get(id).after || []) visit(a);
    state.set(id, 2);
  };
  for (const s of plan.stages) visit(s.id);
  return plan;
}

function artifactFor(ctx, p) {
  const ext = ctx.registry.get(p.id);
  return (ctx.video.artifacts[p.id] ||= { extractor: p.id, version: ext ? ext.version : null, status: 'queued', reason: null, data_ref: null });
}

function record(ctx, p, art, outcome, reason, started, ended) {
  art.status = outcome;
  art.reason = reason ?? null;
  addAttempt(ctx.video, {
    extractor_id: p.id, outcome, ...(reason ? { reason } : {}),
    started_ms: started, ended_ms: ended, duration_ms: round1(ended - started),
  });
}

const dashboardStages = { native_captions: 'captions', local_asr: 'asr', local_ocr: 'ocr' };

function dashboardProvider(ctx, id, state, note) {
  const stage = dashboardStages[id];
  if (!ctx.hooks.dashboard || !stage) return;
  if (ctx.video.metadata.video_type === 'photo_carousel' && stage !== 'ocr') {
    if (state === 'running' || state === 'na') ctx.hooks.dashboard(stage, 'na');
    return;
  }
  ctx.hooks.dashboard(stage, state, note);
}

function asrDashboardNote(transcript) {
  const { detected_language, language_probability, routed_model, model_dir, routing_fallback, quality_flags } = transcript;
  if (!['en', 'ar'].includes(routed_model)) return undefined;
  const language = /^[a-z]{2,3}$/.test(detected_language ?? '') ? detected_language : 'und';
  const probability = Number.isFinite(language_probability) ? ` ${language_probability.toFixed(2)}` : '';
  const model = typeof model_dir === 'string' ? model_dir.replace(/[^\w.-]/g, '_').slice(0, 48) : routed_model;
  const flags = ['detection_failed', 'preprocessor_config_invalid'].filter(flag => quality_flags?.includes(flag));
  const fallback = ['en_model_unavailable', 'ar_model_unavailable'].includes(routing_fallback) ? routing_fallback : null;
  return [`${language}${probability}`, `${model} model (${routed_model})`, fallback, ...flags].filter(Boolean).join(', ');
}

function skipProvider(ctx, p, reason) {
  dashboardProvider(ctx, p.id, ['visit_ended', 'outside_active_visit'].includes(reason) ? 'skipped' : 'na');
  const t = ctx.t();
  record(ctx, p, artifactFor(ctx, p), 'skipped', reason, t, t);
  ctx.hooks.update();
}

// Applies an accepted result to the video. Returns true if it set the transcript.
function apply(ctx, ext, res, art) {
  const v = ctx.video;
  let newTranscript = false;
  if (res.transcript && !v.transcript) {
    v.transcript = res.transcript;
    mark(v, 'transcript_ready', ctx.t());
    newTranscript = true;
  }
  if (res.metadata) {
    v.metadata = { ...v.metadata, ...res.metadata };
    mark(v, 'metadata_ready', ctx.t());
  }
  if (res.signals) Object.assign(v.signals, res.signals);
  if (res.payload !== undefined) art.data_ref = ctx.store.putPayload(v.video_id, ext.id, res.payload);
  return newTranscript;
}

async function runProvider(ctx, stage, p, parentSignal) {
  const ext = ctx.registry.get(p.id);
  if (!ext) return skipProvider(ctx, p, 'not_registered'), { outcome: 'skipped' };
  if (p.requires_signal && ctx.video.signals[p.requires_signal] !== true) {
    const val = ctx.video.signals[p.requires_signal];
    return skipProvider(ctx, p, val == null ? `signal_unknown:${p.requires_signal}` : `signal_false:${p.requires_signal}`), { outcome: 'skipped' };
  }
  const prior = ctx.video.artifacts[p.id];
  if (ctx.reuseArtifacts && ['ok', 'none'].includes(prior?.status)) return { outcome: prior.status };
  if (parentSignal?.aborted || ctx.allowStage?.() === false) return skipProvider(ctx, p, 'visit_ended'), { outcome: 'skipped' };
  const art = artifactFor(ctx, p);
  const release = await ctx.limiter.acquire(`ext:${p.id}`, ext.maxConcurrent ?? Infinity);
  if (parentSignal?.aborted || ctx.allowStage?.() === false) {
    release();
    return skipProvider(ctx, p, 'visit_ended'), { outcome: 'skipped' };
  }
  const ac = new AbortController();
  const signal = parentSignal ? AbortSignal.any([ac.signal, parentSignal]) : ac.signal;
  const started = ctx.t();
  art.status = 'running';
  dashboardProvider(ctx, p.id, 'running');
  ctx.hooks.update();

  const timeoutMs = p.timeout_ms ?? stage.provider_timeout_ms ?? FALLBACK_PROVIDER_TIMEOUT_MS;
  let timer;
  let res;
  try {
    const runP = Promise.resolve().then(() =>
      ctx.allowStage?.() === false ? { outcome: 'aborted', reason: 'visit_ended' } : ext.run(ctx.video, { signal, clock: ctx.clock, getUrls: () => ctx.store.getUrls(ctx.video.video_id), getSettings: ctx.getSettings })
    );
    runP.catch(() => {}); // a late rejection after a timeout must not become unhandled
    const racers = [
      runP,
      new Promise((r) => { timer = setTimeout(() => r({ outcome: 'timeout', reason: 'provider_timeout' }), timeoutMs); }),
    ];
    if (parentSignal) {
      racers.push(new Promise((r) => {
        const f = () => r({ outcome: 'aborted', reason: 'lost_race' });
        if (parentSignal.aborted) f();
        else parentSignal.addEventListener('abort', f, { once: true });
      }));
    }
    res = (await Promise.race(racers)) || {};
  } catch (e) {
    res = e && e.name === 'AbortError' ? { outcome: 'aborted', reason: 'abort' } : { outcome: 'failed', reason: `exception:${String((e && e.message) || e).slice(0, 120)}` };
  } finally {
    clearTimeout(timer);
    ac.abort(); // cut off anything still running (a timed-out or losing provider)
    release();
  }

  let { outcome, reason } = res;
  if (!OUTCOMES.includes(outcome)) { outcome = 'failed'; reason = 'bad_outcome'; }
  if (outcome === 'ok' && parentSignal?.aborted) { outcome = 'aborted'; reason = 'lost_race'; }
  if (outcome === 'ok' && ext.capability === 'transcript' && !(res.transcript && String(res.transcript.text || '').trim())) {
    outcome = 'none';
    reason = 'empty_transcript';
  }
  const ended = ctx.t();
  const newTranscript = outcome === 'ok' ? apply(ctx, ext, res, art) : false;
  record(ctx, p, art, outcome, reason, started, ended);
  dashboardProvider(ctx, p.id, {
    ok: 'done', none: p.id === 'local_ocr' ? 'na' : 'fallback',
    aborted: 'skipped', failed: 'failed', timeout: 'failed',
  }[outcome] ?? 'na', newTranscript && p.id === 'local_asr' ? asrDashboardNote(res.transcript) : undefined);
  if (newTranscript) ctx.hooks.transcript(ctx.video);
  else ctx.hooks.update();
  return { outcome };
}

async function execStage(ctx, stage) {
  const { video } = ctx;
  if (stage.providers.some(provider => provider.id === 'local_asr') && ctx.allowMedia?.() === false) {
    for (const p of stage.providers) skipProvider(ctx, p, 'outside_active_visit');
    return;
  }
  if (stage.run_if === 'transcript_unresolved' && video.transcript) {
    for (const p of stage.providers) skipProvider(ctx, p, 'transcript_resolved');
    return;
  }
  if (stage.mode === 'sequential_fallback') {
    let won = false;
    for (const p of stage.providers) {
      if (won) { skipProvider(ctx, p, 'earlier_provider_succeeded'); continue; }
      const r = await runProvider(ctx, stage, p, ctx.signal);
      if (r.outcome === 'ok') won = true;
    }
  } else if (stage.mode === 'parallel_all') {
    await Promise.all(stage.providers.map((p) => runProvider(ctx, stage, p, ctx.signal)));
  } else {
    const ac = new AbortController();
    await Promise.all(stage.providers.map(async (p) => {
      const r = await runProvider(ctx, stage, p, ctx.signal ? AbortSignal.any([ctx.signal, ac.signal]) : ac.signal);
      if (r.outcome === 'ok') ac.abort();
    }));
  }
}

// ctx = { plan, video, registry, clock, limiter, store, getSettings, t(), hooks: { update(), transcript(video) } }
export async function runPlan(ctx) {
  const { video } = ctx;
  const plan = ctx.plan === DEFAULT_PLAN && ctx.getSettings().enableMultimodalFallback === true
    ? MULTIMODAL_PLAN : ctx.plan;
  mark(video, 'plan_started', ctx.t());
  // Synchronous: queue every registered provider so status reads "extracting" immediately.
  for (const s of plan.stages) for (const p of s.providers) if (ctx.registry.get(p.id)) artifactFor(ctx, p);
  ctx.hooks.update();

  const byId = new Map(plan.stages.map((s) => [s.id, s]));
  const started = new Map();
  const start = (id) => {
    if (!started.has(id)) {
      const s = byId.get(id);
      started.set(id, Promise.all((s.after || []).map(start)).then(() => execStage(ctx, s)));
    }
    return started.get(id);
  };
  await Promise.all(plan.stages.map((s) => start(s.id)));
  ctx.hooks.update();
}
