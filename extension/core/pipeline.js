// Pipeline controller: turns discovered videos into per-video jobs, runs the extraction plan,
// starts analysis as soon as a transcript exists (without waiting for the rest of the plan),
// and resumes orphaned work after a service-worker restart.
//
// Orphan detection: when a worker starts, nothing is in flight in this process, so any record
// still in discovered/extracting/analysis_queued/analyzing is an orphan by definition.
import { runPlan, validatePlan, DEFAULT_PLAN } from './plan.js';
import { canPublishForVisit } from './job-lifecycle.js';
import { deriveStatus } from './status.js';
import { newTimings, mark, round1, addRunMarker } from './timing.js';
import { createLimiter } from './limiter.js';
import { realClock } from './clock.js';
import { orderVideos } from './video-order.js';
import { DEFAULT_SETTINGS } from './settings.js';
import { publicationTime } from './sanitize.js';
import '../ui/assessment-copy.js';
import '../reliability-banner/placement.js';

const MAX_PROVENANCE = 50;
export const AUTO_RETRY_DELAYS_MS = [15000, 45000];
const ANALYSIS_MARKS = ['analyze_sent', 'analyze_received', 'result_ready'];

export function createPipeline({ store, registry, plan = DEFAULT_PLAN, analyzer = null, clock = realClock, getSettings = () => ({}), notify = () => {}, log = () => {}, isInFeed = () => true, feedRank = () => 0, feedOrder = () => orderVideos(store.all()).map(rec => rec.video_id), onVisual = null, onVisitChange = null, dashboard = null, onDeferred = () => {} }) {
  validatePlan(plan);
  const limiter = createLimiter();
  const runtime = new Map(); // video_id -> { t0, reruns, running }
  const analysisQueue = new Set();
  const activeAnalyses = new Map(); // video ID -> whether the backend finished claim extraction
  let epoch = 0; // bumped by reset(): work started in an older epoch must not touch current state
  let dispatchScheduled = false;
  const inflight = new Set();
  const visits = new Map();
  const local = new Map();
  const paid = new Map();
  const manual = new Set();
  let quotaUntil = 0;
  const adaptive = () => getSettings().enableAdaptiveScheduler && !getSettings().schedulerShadowMode;
  const current = id => [...visits.values()].some(visit => visit.video_id === id);
  const activeVisit = id => [...visits.entries()].find(([, value]) => value.video_id === id);
  const matchesVisit = (job, value) => !!job && !!value &&
    canPublishForVisit({ ...job, state: 'completed' }, { ...value, active: true });
  const dashboardVisits = new Map();
  const dashboardId = (id, active = activeVisit(id) ??
    [...dashboardVisits.entries()].find(([, value]) => value.video_id === id)) => active
    ? [id, active[0], active[1].visit_generation, active[1].session_id].join(':')
    : id + ':preload';
  function dashboardBadge(row, rec, result) {
    const candidate = { ...rec, analysis: result, status: result.status };
    const placement = globalThis.TikTrustBannerPlacement;
    const shown = placement.display({ ...candidate, v04: true }, rec.video_id);
    const strict = shown?.color === 'neutral' ? null : shown; // a grey "Not checked" note is not a verdict badge
    const legacy = placement.display({ ...candidate, v04: false }, rec.video_id);
    dashboard.emit(row, 'badge', strict ? 'done' : 'nobadge', strict?.text, {
      ...(legacy?.text ? { legacy: legacy.text } : {}),
      ...(result.video_assessment?.label
        ? { meta: globalThis.TikTrustAssessmentCopy.finding(result.video_assessment.label, result.video_assessment) } : {}),
    });
  }
  // A stored video returning in a new feed is not analyzed again: show its outcome, marked as saved.
  function dashboardSaved(row, rec) {
    const saved = (stage, state) => dashboard.emit(row, stage, state, 'saved result');
    const stage = { native_captions: 'captions', asr: 'asr', ocr: 'ocr' }[rec.transcript?.source];
    if (stage) saved(stage, 'done');
    else if (rec.status === 'no_transcript') saved('captions', 'na');
    const result = rec.analysis;
    if (!result || result.mock) return;
    if (result.status === 'failed') return saved('extract', 'failed');
    if (!['completed', 'partial', 'no_checkable_claims'].includes(result.status)) return;
    saved('extract', 'done');
    if (result.status !== 'no_checkable_claims') saved('analysis', 'done');
    dashboardBadge(row, rec, result);
  }
  const canUpdate = job => matchesVisit(job, visits.get(job?.tab));
  const view = (rec, tab) => {
    if (!rec || !adaptive() || tab == null) return rec;
    const value = visits.get(tab);
    const analysis = value?.video_id === rec.video_id ? rec.analysis : null;
    const analysis_progress = matchesVisit(paid.get(rec.video_id)?.visit, value) ? rec.analysis_progress : null;
    const visible = { ...rec, analysis, analysis_progress };
    if (visible.visual_coverage?.visit && value?.video_id !== rec.video_id) delete visible.visual_coverage;
    delete visible.stale_analysis;
    visible.status = deriveStatus(visible, { analyzerEnabled: analyzerEnabled() && !expired(rec.video_id) });
    return visible;
  };
  const forecast = (id, field) => [...visits.values()].some(visit => visit[field]?.includes(id));
  let retained = new Set();
  let behind = new Set();
  function updateRetention() {
    retained = new Set();
    behind = new Set();
    const limit = getSettings().backwardRetentionVideos ?? DEFAULT_SETTINGS.backwardRetentionVideos;
    for (const [tab, visit] of visits) {
      const ids = feedOrder(tab);
      const index = ids.indexOf(visit.video_id ?? visit.retention_anchor_id);
      if (!visit.video_id && index >= 0) retained.add(ids[index]);
      for (let i = 0; i < index; i++) (index - i <= limit ? retained : behind).add(ids[i]);
    }
  }
  const expired = id => behind.has(id) && !retained.has(id) && !current(id) &&
    !forecast(id, 'shadow_extraction_ids') && !forecast(id, 'shadow_analysis_ids');
  const next = id => [...visits.values()].some(visit => visit.shadow_analysis_ids?.[0] === id);
  const priority = id => current(id) ? 3 : next(id) ? 2 :
    forecast(id, 'shadow_analysis_ids') || retained.has(id) ? 1 : 0;
  const retainedPaid = id => retained.has(id) && (runtime.get(id)?.requested || runtime.get(id)?.paidForecast);
  const shouldPay = id => current(id) || manual.has(id) ||
    (Date.now() >= quotaUntil && (retainedPaid(id) || forecast(id, 'shadow_analysis_ids')));

  function dispatchLocal() {
    if (!adaptive()) return;
    const candidates = orderVideos(store.all()).filter(rec =>
      isInFeed(rec.video_id) && !rec.transcript && !local.has(rec.video_id) &&
      (current(rec.video_id) || (retained.has(rec.video_id) && runtime.get(rec.video_id)?.requested) ||
        forecast(rec.video_id, 'shadow_extraction_ids')) &&
      (!runtime.get(rec.video_id)?.attempted || (current(rec.video_id) && !runtime.get(rec.video_id)?.activeAttempted)));
    candidates.sort((a, b) => priority(b.video_id) - priority(a.video_id));
    for (const rec of candidates) {
      const capacity = getSettings().videoConcurrency || 4;
      if (local.size >= capacity) break;
      if (!current(rec.video_id) && !retained.has(rec.video_id) && local.size >= capacity - 1) break;
      startVideo(rec);
    }
  }

  function dashboardVisit(tab, value, observedAt) {
    if (!getSettings().enableDashboardEvents || !dashboard) return;
    const previous = dashboardVisits.get(tab);
    if (matchesVisit(previous, value)) return;
    if (!adaptive() && previous?.video_id) dashboard.skip(dashboardId(previous.video_id, [tab, previous]), observedAt);
    if (value?.video_id) {
      dashboardVisits.set(tab, value);
      dashboard.emit(dashboardId(value.video_id, [tab, value]), 'feed', 'done', undefined, undefined, observedAt);
    } else {
      dashboardVisits.delete(tab);
    }
  }

  function visit(tab, value, observedAt) {
    dashboardVisit(tab, value, observedAt);
    if (value) {
      const previous = visits.get(tab);
      const anchor = value.video_id ?? previous?.video_id ?? previous?.retention_anchor_id;
      visits.set(tab, value.video_id ? value : { ...value, retention_anchor_id: anchor });
      for (const id of value.shadow_analysis_ids ?? []) rt(id).paidForecast = true;
    } else visits.delete(tab);
    updateRetention();
    for (const id of analysisQueue) {
      if (expired(id) && !store.get(id)?.pending_analysis?.cancel_only) {
        manual.delete(id);
        analysisQueue.delete(id);
        const record = store.get(id);
        if (record) changed(record);
      }
    }
    for (const [id, controller] of local) {
      if (current(id)) {
        controller.activeVisit = rt(id).activeAttempted = true;
        controller.expired = false;
      } else if (retained.has(id)) {
        controller.expired = false;
      } else if (expired(id)) {
        controller.expired = true;
      } else if (!forecast(id, 'shadow_extraction_ids')) controller.abort();
    }
    for (const [id, controller] of paid) {
      const active = activeVisit(id);
      if (active && !controller.signal.aborted) {
        controller.visit = { ...active[1], tab: active[0] };
      } else if (!retained.has(id) && !forecast(id, 'shadow_analysis_ids')) {
        if (!controller.signal.aborted && controller.dashboardRow) dashboard.skip(controller.dashboardRow, observedAt);
        controller.abort();
      }
    }
    onVisitChange?.(current, id => current(id) || retained.has(id));
    const rec = value && store.get(value.video_id);
    if (rec) {
      rt(rec.video_id).requested = true;
      if (!rec.analysis && ['completed', 'no_checkable_claims'].includes(rec.stale_analysis?.result?.status)) {
        rec.analysis = rec.stale_analysis.result;
        delete rec.stale_analysis;
        changed(rec);
      }
      const context = rec.analysis?.extraction?.visual_context;
      if (context?.needs_visual_context) onVisual?.(rec, context, undefined, getSettings().enableDashboardEvents && dashboard ? dashboardId(rec.video_id) : null);
    }
    if (rec?.transcript && !rec.analysis) startAnalysis(rec);
    dispatchLocal();
    scheduleAnalysis();
  }

  const analyzerEnabled = () => !!(analyzer && analyzer.enabled());
  const rt = (id) => {
    let r = runtime.get(id);
    if (!r) {
      r = { t0: clock.now(), reruns: 0, running: false };
      runtime.set(id, r);
    }
    return r;
  };
  const tOf = (id) => () => round1(clock.now() - rt(id).t0);

  function changed(rec, publish = true) {
    const settings = getSettings();
    if (settings.enableMultimodalFallback || settings.enableVisualEnrichment || adaptive()) rec.v04 = true;
    rec.status = deriveStatus(rec, { analyzerEnabled: analyzerEnabled() && (!adaptive() || !expired(rec.video_id)) });
    store.touch(rec.video_id);
    if (publish) notify(rec);
  }

  function track(p) {
    inflight.add(p);
    p.finally(() => inflight.delete(p));
    return p;
  }

  function newRecord(item) {
    const tracks = item.metadata.caption_tracks || [];
    return {
      schema_version: 1,
      video_id: item.video_id,
      url: item.url,
      status: 'discovered',
      ...(adaptive() ? { v04: true } : {}),
      metadata: item.metadata,
      provenance: [item.provenance],
      signals: { has_caption_track: tracks.length > 0, has_speech: null, has_onscreen_text: null },
      artifacts: {},
      transcript: null,
      analysis: null,
      timings: newTimings(clock.epoch()),
    };
  }

  // Videos run with bounded concurrency (videoConcurrency), in discovery order. The per-video clock
  // starts at enqueue, so timings include the wait behind earlier videos; the plan_started mark
  // shows when the work actually began.
  async function runQueued(ctx) {
    const release = await limiter.acquire('video', getSettings().videoConcurrency || 4);
    try {
      return await runPlan(ctx);
    } finally {
      release();
    }
  }

  function startVideo(rec) {
    const r = rt(rec.video_id);
    r.t0 = clock.now();
    r.running = true;
    let controller;
    if (adaptive()) {
      controller = new AbortController();
      controller.activeVisit = current(rec.video_id);
      local.set(rec.video_id, controller);
      r.attempted = true;
      r.activeAttempted ||= controller.activeVisit;
    }
    const row = dashboard && getSettings().enableDashboardEvents && dashboardId(rec.video_id);
    const ctx = {
      plan, video: rec, registry, clock, limiter, store, getSettings,
      t: tOf(rec.video_id), signal: controller?.signal,
      allowStage: () => !controller?.expired,
      reuseArtifacts: r.interrupted || Object.values(rec.artifacts).some(artifact => artifact.reason === 'visit_ended'),
      allowMedia: () => !adaptive() || current(rec.video_id) || (controller.activeVisit && retained.has(rec.video_id)),
      hooks: { update: () => changed(rec), transcript: () => onTranscript(rec),
        dashboard: row ? (stage, state, note) => dashboard.emit(row, stage, state, note) : undefined },
    };
    return track(
      runQueued(ctx)
        .catch((err) => {
          log('plan_error', rec.video_id, err);
          for (const a of Object.values(rec.artifacts)) if (a.status === 'queued' || a.status === 'running') { a.status = 'failed'; a.reason = 'plan_error'; }
        })
        .finally(() => {
          r.running = false;
          r.interrupted = !!controller?.expired;
          if (r.interrupted && !rec.transcript) {
            r.attempted = false;
            r.activeAttempted = false;
          }
          if (controller?.signal.aborted && !rec.transcript) {
            r.activeAttempted = false;
            rec.artifacts = {};
          }
          if (local.get(rec.video_id) === controller) local.delete(rec.video_id);
          // After a reset() this record may be an orphan whose id has since been re-ingested:
          // only the record the store currently owns may clean up shared per-id state.
          if (store.get(rec.video_id) === rec && !r.interrupted && !controller?.signal.aborted) store.delUrls(rec.video_id); // caption URLs are short-lived
          changed(rec);
          dispatchLocal();
          scheduleAnalysis();
        })
    );
  }

  function onTranscript(rec) {
    changed(rec);
    if (analyzerEnabled()) startAnalysis(rec);
  }

  function startAnalysis(rec) {
    const id = rec.video_id;
    if ((!rec.pending_analysis?.cancel_only && (!isInFeed(id) || adaptive() && expired(id))) ||
        activeAnalyses.has(id) || analysisQueue.has(id) || rec.analysis || !rec.transcript || !analyzerEnabled()) return false;
    if (analysisQueue.size >= 128) {
      if (!current(id) && !next(id) && !manual.has(id)) return false;
      const speculative = [...analysisQueue].reverse().find(queued => !current(queued) && !manual.has(queued));
      if (!speculative) return false;
      analysisQueue.delete(speculative);
    }
    rt(id).analysisQueuedAt = clock.now();
    analysisQueue.add(id);
    changed(rec);
    scheduleAnalysis();
    return true;
  }

  const analysisLimit = () => Math.max(1, Math.floor(getSettings().analysisConcurrency) || 1);

  function hasAnalysisCapacity() {
    const limit = analysisLimit();
    if (activeAnalyses.size >= limit * 2) return false;
    const extracting = [...activeAnalyses.values()].filter(done => !done).length;
    return extracting < limit;
  }

  // Rank ready work only. An unfinished caption fetch must not hold an analysis slot idle.
  function scheduleAnalysis() {
    if (dispatchScheduled || !analysisQueue.size || !hasAnalysisCapacity()) return;
    dispatchScheduled = true;
    track(Promise.resolve().then(() => {
      dispatchScheduled = false;
      if (!analyzerEnabled()) {
        for (const id of analysisQueue) {
          const rec = store.get(id);
          if (rec) changed(rec);
        }
        analysisQueue.clear();
        return;
      }
      for (const id of analysisQueue) {
        const rec = store.get(id);
        if (!rec || !isInFeed(id) && !rec.pending_analysis?.cancel_only) analysisQueue.delete(id);
      }
      // Rank each record once: calling feedRank inside the comparator is O(n log n) lookups.
      const ranked = orderVideos(store.all()).filter(rec => analysisQueue.has(rec.video_id))
        .map(rec => ({ rec, rank: feedRank(rec.video_id) }))
        .sort((a, b) => a.rank - b.rank);
      const shown = new Set([...dashboardVisits.values()].map(visit => visit.video_id));
      const rankPriority = id => adaptive() ? priority(id) : Number(shown.has(id));
      ranked.sort((a, b) => rankPriority(b.rec.video_id) - rankPriority(a.rec.video_id));
      for (const { rec } of ranked) {
        if (!hasAnalysisCapacity()) return;
        const id = rec.video_id;
        if (rec.pending_analysis?.retry_at > Date.now()) continue;
        if (!rec.pending_analysis?.cancel_only && !current(id) && !manual.has(id) && Date.now() < quotaUntil) continue;
        if (adaptive() && !rec.pending_analysis?.cancel_only) {
          if (!shouldPay(id)) continue;
          if (!current(id) && !manual.has(id)) {
            const reserved = activeAnalyses.size >= analysisLimit() - 1;
            const activeNeedsSlot = [...visits.values()].some(visit => {
              const active = store.get(visit.video_id);
              return active && !active.analysis && !activeAnalyses.has(visit.video_id) &&
                (active.transcript || local.has(visit.video_id));
            });
            if (reserved && (activeNeedsSlot || (!retained.has(id) && !next(id)))) continue;
          }
        }
        if (!analysisQueue.delete(id)) continue;
        track(runAnalysis(rec));
      }
    }));
  }

  async function runAnalysis(rec) {
    const id = rec.video_id;
    const mine = epoch;
    activeAnalyses.set(id, false);
    const controller = adaptive() ? new AbortController() : null;
    if (controller) {
      const active = activeVisit(id);
      if (active) controller.visit = { ...active[1], tab: active[0] };
      paid.set(id, controller);
    }
    manual.delete(id);
    const dashboardRow = getSettings().enableDashboardEvents && dashboard ? dashboardId(id) : null;
    if (controller) controller.dashboardRow = dashboardRow;
    if (dashboardRow) {
      dashboard.emit(dashboardRow, 'extract', 'queued');
      dashboard.observe(dashboardRow);
    }
    const t = tOf(id);
    let deferred = false;
    try {
      mark(rec, 'analyze_sent', t());
      rec.timings.analysis_queue_ms = round1(clock.now() - (rt(id).analysisQueuedAt ?? clock.now()));
      changed(rec);
      const started = clock.now();
      const result = await analyzer.analyze(rec, {
        async onSubmission(submission) {
          if (mine !== epoch) return;
          rec.pending_analysis = { ...submission, recovery_count: rec.pending_analysis?.recovery_count ?? 0 };
          store.touch(id);
          try { await store.flush(); } catch (error) { log('analysis_recovery_persist_failed', id, error); }
        },
        visitSignal: controller?.signal,
        priority: () => ['background', 'preload', 'next', 'active'][priority(id)],
        onDashboardStage: dashboardRow ? (stage, state, time, note) =>
          dashboard.serverStage(dashboardRow, stage, state, time, note) : undefined,
        visit: controller?.visit,
        canPublishProgress: controller ? () => canUpdate(controller.visit) && !controller.signal.aborted : undefined,
        onClaimsExtracted() {
          if (mine !== epoch) return;
          activeAnalyses.set(id, true);
          scheduleAnalysis();
        },
      });
      if (mine !== epoch) return; // the feed was reset while this call was in flight
      rec.timings.analyze_round_trip_ms = round1(clock.now() - started);
      mark(rec, 'analyze_received', t());
      if (result.error?.category === 'rate_limit' ||
          result.pipeline_stages?.some(stage => stage.error_category === 'rate_limit')) {
        quotaUntil = Date.now() + (result.error?.retry_after_ms ?? 60_000);
        onDeferred(quotaUntil);
      }
      if (result.transport_deferred && rec.pending_analysis &&
          (!controller?.signal.aborted || rec.pending_analysis.cancel_only)) {
        deferred = true;
        const count = ++rec.pending_analysis.recovery_count;
        rec.pending_analysis.retry_at = Date.now() + Math.min(30000, 5000 * 2 ** count);
        analysisQueue.add(id);
        onDeferred(rec.pending_analysis.retry_at);
        return;
      }
      if (rec.pending_analysis?.cancel_only) {
        clearAnalysis(rec);
        return;
      }
      if (controller?.signal.aborted &&
          !['completed', 'no_checkable_claims'].includes(result.status)) {
        clearAnalysis(rec);
        return;
      }
      rec.analysis = result;
      noteAutoRetry(rec, result);
      if (dashboardRow && !result.mock) {
        dashboardBadge(dashboardRow, rec, result);
      }
      if (controller) rec.analysis_visit = controller.visit;
      if (result.extraction?.visual_context?.needs_visual_context &&
          (!controller || current(id) || retained.has(id))) {
        onVisual?.(rec, result.extraction.visual_context, controller?.signal, dashboardRow);
      }
      mark(rec, 'result_ready', t());
    } catch (error) {
      if (mine !== epoch) return;
      if (controller?.signal.aborted) {
        clearAnalysis(rec);
        return;
      }
      log('analysis_error', id, error);
      if (controller) rec.analysis_visit = controller.visit;
      rec.analysis = {
        status: 'failed', claims: [],
        error: { code: 'internal', message: 'Video analysis failed unexpectedly.', retryable: true },
      };
      noteAutoRetry(rec, rec.analysis);
    } finally {
      if (mine === epoch) {
        if (!deferred) delete rec.pending_analysis;
        activeAnalyses.delete(id);
        paid.delete(id);
        rec.analysis_progress = null;
        if (!deferred && controller && !rec.analysis && current(id)) {
          clearAnalysis(rec);
          startAnalysis(rec);
        }
        if (store.get(id) === rec) changed(rec, !controller || canUpdate(controller.visit));
        scheduleAnalysis();
      }
    }
  }

  function analyzeSaved(id) {
    const record = store.get(id);
    if (!record || (adaptive() && expired(id))) return false;
    if (adaptive() && record.transcript && !record.analysis) manual.add(id);
    const queued = startAnalysis(record);
    scheduleAnalysis();
    return queued;
  }

  function clearAnalysis(rec) {
    rec.analysis = null;
    delete rec.analysis_visit;
    rec.analysis_progress = null;
    for (const m of ANALYSIS_MARKS) rec.timings.marks[m] = null;
    rec.timings.analyze_round_trip_ms = null;
  }

  function ingest(items) {
    let created = 0;
    let merged = 0;
    const showInDashboard = (rec, item) => {
      const row = dashboardId(rec.video_id);
      if (!dashboard || !getSettings().enableDashboardEvents || dashboard.has?.(rec.video_id)) return false;
      dashboard.emit(row, 'feed', 'done', undefined, {
        kind: rec.metadata?.video_type === 'photo_carousel' ? 'carousel' : 'video',
      }, item.provenance?.received_at > 0 ? item.provenance.received_at / 1000 : undefined);
      return true;
    };
    for (const item of items) {
      const existing = store.get(item.video_id);
      if (!existing) {
        const rec = newRecord(item);
        store.create(rec);
        showInDashboard(rec, item);
        store.putUrls(rec.video_id, item.track_urls);
        created++;
        if (!adaptive()) startVideo(rec);
        continue;
      }
      if (showInDashboard(existing, item)) dashboardSaved(dashboardId(existing.video_id), existing);
      const p = item.provenance;
      const dup = existing.provenance.some((x) => x.batch_id === p.batch_id && x.item_index === p.item_index);
      if (dup) continue;
      if (existing.provenance.length < MAX_PROVENANCE) existing.provenance.push(p);
      const previous = existing.metadata;
      const latest = item.metadata;
      previous.published_at ??= publicationTime(previous.create_time) ?? latest.published_at ?? null;
      previous.create_time = previous.published_at ?? 0;
      if (latest.stats_captured_at != null && latest.stats_captured_at > (previous.stats_captured_at ?? 0)) {
        previous.view_count = latest.view_count;
        previous.stats_captured_at = latest.stats_captured_at;
      }
      previous.view_count ??= null;
      previous.stats_captured_at ??= null;
      merged++;
      // Fresh caption URLs after a failed first attempt: re-run once, flagged as not a clean timing run.
      const r = rt(existing.video_id);
      if (!existing.transcript && existing.status === 'no_transcript' && !r.running && r.reruns < 1 && item.track_urls.length) {
        r.reruns++;
        store.putUrls(existing.video_id, item.track_urls);
        addRunMarker(existing, 'urls_refreshed');
        existing.artifacts = {};
        if (!adaptive() || current(existing.video_id)) startVideo(existing);
      } else {
        store.touch(existing.video_id);
        if (!adaptive() && existing.transcript && existing.analysis?.status === 'failed'
            && existing.analysis.error?.retryable && !r.running && r.reruns < 1
            && !activeAnalyses.has(existing.video_id) && !analysisQueue.has(existing.video_id)) {
          r.reruns++;
          addRunMarker(existing, 'analysis_recovered');
          clearAnalysis(existing);
        }
        if (existing.transcript && !existing.analysis) startAnalysis(existing);
      }
    }
    dispatchLocal();
    return { created, merged };
  }

  function resume(savedVisits = []) {
    for (const [tab, value] of savedVisits) {
      visits.set(tab, value);
      if (value.video_id) rt(value.video_id).requested = true;
      for (const id of value.shadow_analysis_ids ?? []) rt(id).paidForecast = true;
    }
    updateRetention();
    for (const rec of store.all()) {
      if (runtime.get(rec.video_id)?.running || activeAnalyses.has(rec.video_id)) continue;
      // v0.6: a pending automatic retry outlives a worker restart.
      if (rec.analysis?.status === 'failed' && rec.auto_retry?.at && !rec.auto_retry.exhausted) {
        if (rec.auto_retry.at <= Date.now()) runAutoRetry(rec.video_id, rec.auto_retry.at);
        else armAutoRetry(rec.video_id, rec.auto_retry.at);
        continue;
      }
      if (!['discovered', 'extracting', 'analysis_queued', 'analyzing'].includes(rec.status)) continue;
      if (rec.pending_analysis?.retry_at > Date.now()) onDeferred(rec.pending_analysis.retry_at);
      addRunMarker(rec, 'worker_restart');
      if (!rec.transcript) {
        rec.artifacts = {};
        if (!adaptive()) startVideo(rec);
      } else if (!rec.analysis) {
        clearAnalysis(rec);
        if (analyzerEnabled()) startAnalysis(rec);
        else changed(rec);
      }
    }
    dispatchLocal();
    scheduleAnalysis();
  }

  // v0.6: a video whose analysis FAILED with a retryable error (Gemini busy or timed out, backend restarting,
  // rate limit) is retried automatically, up to AUTO_RETRY_DELAYS_MS.length times with growing waits.
  // The schedule lives on the record (auto_retry) so the panel can show it and a restarted worker can resume it.
  function noteAutoRetry(rec, result) {
    if (result.status !== 'failed') {
      delete rec.auto_retry;
      return;
    }
    const count = rec.auto_retry?.count ?? 0;
    if (result.mock || result.error?.retryable !== true || result.error.code === 'visit_skipped') return;
    if (count >= AUTO_RETRY_DELAYS_MS.length) {
      rec.auto_retry = { count, limit: AUTO_RETRY_DELAYS_MS.length, exhausted: true };
      return;
    }
    const delay = Math.max(AUTO_RETRY_DELAYS_MS[count], Number(result.error.retry_after_ms) || 0);
    rec.auto_retry = { count: count + 1, limit: AUTO_RETRY_DELAYS_MS.length, at: Date.now() + delay };
    armAutoRetry(rec.video_id, rec.auto_retry.at);
  }

  function armAutoRetry(id, at) {
    const armedEpoch = epoch;
    onDeferred(at); // an alarm wakes a sleeping worker, which then calls resume()
    const timer = setTimeout(() => {
      if (armedEpoch === epoch) runAutoRetry(id, at);
    }, Math.max(0, at - Date.now()));
    timer?.unref?.();
  }

  function runAutoRetry(id, at) {
    const rec = store.get(id);
    if (!rec || rec.auto_retry?.at !== at || rec.analysis?.status !== 'failed') return false;
    addRunMarker(rec, 'analysis_auto_retry');
    return retryAnalysis(id);
  }

  function retryAnalysis(id) {
    const rec = store.get(id);
    if (!rec || (adaptive() && expired(id)) || !rec.transcript || !analyzerEnabled() || activeAnalyses.has(id) || analysisQueue.has(id)) return false;
    if (!(rec.analysis && rec.analysis.status === 'failed')) return false;
    addRunMarker(rec, 'analysis_retried');
    clearAnalysis(rec);
    analyzeSaved(id);
    return true;
  }

  return {
    ingest,
    visit,
    dashboardVisit,
    signalFor: id => paid.get(id)?.signal,
    visitFor: id => paid.get(id)?.visit,
    canUpdate,
    endVisit: tab => visit(tab, null),
    resume,
    analyzeSaved,
    retryAnalysis,
    getVideo: (id, tab) => view(store.get(id) || null, tab),
    list: (limit = 200) => orderVideos(store.all()).slice(0, limit),
    // Resolves when no job is in flight, or after timeoutMs (default: wait as long as it takes).
    // Returns true if the pipeline really is idle.
    async idle(timeoutMs = Infinity) {
      const until = Date.now() + timeoutMs;
      while (inflight.size) {
        const left = until - Date.now();
        if (left <= 0) return false;
        let timer;
        const waiting = Promise.all([...inflight]);
        const timeout = new Promise(resolve => { timer = setTimeout(resolve, Number.isFinite(left) ? left : 2 ** 31 - 1); });
        await Promise.race([waiting, timeout]);
        clearTimeout(timer);
      }
      return true;
    },
    // Forget everything in flight (used after the store is wiped for a new feed). Calls already on the
    // wire cannot be cancelled, but their results are discarded and they stop holding analysis slots.
    reset() {
      epoch++;
      for (const controller of local.values()) controller.abort();
      for (const controller of paid.values()) controller.abort();
      local.clear();
      paid.clear();
      manual.clear();
      visits.clear();
      updateRetention();
      dashboardVisits.clear();
      analysisQueue.clear();
      activeAnalyses.clear();
      runtime.clear();
      dispatchScheduled = false;
    },
  };
}
