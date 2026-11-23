// Pipeline controller: turns discovered videos into per-video jobs, runs the extraction plan,
// starts analysis as soon as a transcript exists (without waiting for the rest of the plan),
// and resumes orphaned work after a service-worker restart.
//
// Orphan detection: when a worker starts, nothing is in flight in this process, so any record
// still in discovered/extracting/analysis_queued/analyzing is an orphan by definition.
import { runPlan, validatePlan, DEFAULT_PLAN } from './plan.js';
import { deriveStatus } from './status.js';
import { newTimings, mark, round1, addRunMarker } from './timing.js';
import { createLimiter } from './limiter.js';
import { realClock } from './clock.js';
import { orderVideos } from './video-order.js';
import { publicationTime } from './sanitize.js';

const MAX_PROVENANCE = 50;
const ANALYSIS_MARKS = ['analyze_sent', 'analyze_received', 'result_ready'];

export function createPipeline({ store, registry, plan = DEFAULT_PLAN, analyzer = null, clock = realClock, getSettings = () => ({}), notify = () => {}, log = () => {}, isInFeed = () => true, feedRank = () => 0 }) {
  validatePlan(plan);
  const limiter = createLimiter();
  const runtime = new Map(); // video_id -> { t0, reruns, running }
  const analysisQueue = new Set();
  const activeAnalyses = new Map(); // video ID -> whether the backend finished claim extraction
  let epoch = 0; // bumped by reset(): work started in an older epoch must not touch current state
  let dispatchScheduled = false;
  const inflight = new Set();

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

  function changed(rec) {
    rec.status = deriveStatus(rec, { analyzerEnabled: analyzerEnabled() });
    store.touch(rec.video_id);
    notify(rec);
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
    const ctx = {
      plan, video: rec, registry, clock, limiter, store, getSettings,
      t: tOf(rec.video_id),
      hooks: { update: () => changed(rec), transcript: () => onTranscript(rec) },
    };
    return track(
      runQueued(ctx)
        .catch((err) => {
          log('plan_error', rec.video_id, err);
          for (const a of Object.values(rec.artifacts)) if (a.status === 'queued' || a.status === 'running') { a.status = 'failed'; a.reason = 'plan_error'; }
        })
        .finally(() => {
          r.running = false;
          // After a reset() this record may be an orphan whose id has since been re-ingested:
          // only the record the store currently owns may clean up shared per-id state.
          if (store.get(rec.video_id) === rec) store.delUrls(rec.video_id); // caption URLs are short-lived
          changed(rec);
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
    if (!isInFeed(id) || activeAnalyses.has(id) || analysisQueue.has(id) || rec.analysis || !rec.transcript || !analyzerEnabled()) return false;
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

  // Starts queued analyses in feed order while there is capacity. A higher-ranked video that is
  // still fetching its captions holds the queue briefly, so earlier videos are never overtaken.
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
      for (const id of analysisQueue) if (!store.get(id) || !isInFeed(id)) analysisQueue.delete(id);
      // Rank each record once: calling feedRank inside the comparator is O(n log n) lookups.
      const ranked = orderVideos(store.all()).filter(rec => isInFeed(rec.video_id))
        .map(rec => ({ rec, rank: feedRank(rec.video_id) }))
        .sort((a, b) => a.rank - b.rank);
      for (const { rec } of ranked) {
        if (!hasAnalysisCapacity()) return;
        const id = rec.video_id;
        // Wait for higher-ranked caption jobs to resolve before choosing a video.
        if (!rec.transcript && runtime.get(id)?.running) return;
        if (!analysisQueue.delete(id)) continue;
        track(runAnalysis(rec));
      }
    }));
  }

  async function runAnalysis(rec) {
    const id = rec.video_id;
    const mine = epoch;
    activeAnalyses.set(id, false);
    const t = tOf(id);
    try {
      mark(rec, 'analyze_sent', t());
      changed(rec);
      const started = clock.now();
      const result = await analyzer.analyze(rec, {
        onClaimsExtracted() {
          if (mine !== epoch) return;
          activeAnalyses.set(id, true);
          scheduleAnalysis();
        },
      });
      if (mine !== epoch) return; // the feed was reset while this call was in flight
      rec.timings.analyze_round_trip_ms = round1(clock.now() - started);
      mark(rec, 'analyze_received', t());
      rec.analysis = result;
      mark(rec, 'result_ready', t());
    } catch (error) {
      if (mine !== epoch) return;
      log('analysis_error', id, error);
      rec.analysis = {
        status: 'failed', claims: [],
        error: { code: 'internal', message: 'Video analysis failed unexpectedly.', retryable: true },
      };
    } finally {
      if (mine === epoch) {
        activeAnalyses.delete(id);
        if (store.get(id) === rec) changed(rec);
        scheduleAnalysis();
      }
    }
  }

  function analyzeSaved(id) {
    const record = store.get(id);
    return record ? startAnalysis(record) : false;
  }

  function clearAnalysis(rec) {
    rec.analysis = null;
    rec.analysis_progress = null;
    for (const m of ANALYSIS_MARKS) rec.timings.marks[m] = null;
    rec.timings.analyze_round_trip_ms = null;
  }

  function ingest(items) {
    let created = 0;
    let merged = 0;
    for (const item of items) {
      const existing = store.get(item.video_id);
      if (!existing) {
        const rec = newRecord(item);
        store.create(rec);
        store.putUrls(rec.video_id, item.track_urls);
        created++;
        startVideo(rec);
        continue;
      }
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
        startVideo(existing);
      } else {
        store.touch(existing.video_id);
        if (existing.transcript && existing.analysis?.status === 'failed'
            && existing.analysis.error?.retryable && !r.running && r.reruns < 1
            && !activeAnalyses.has(existing.video_id) && !analysisQueue.has(existing.video_id)) {
          r.reruns++;
          addRunMarker(existing, 'analysis_recovered');
          clearAnalysis(existing);
        }
        if (existing.transcript && !existing.analysis) startAnalysis(existing);
      }
    }
    return { created, merged };
  }

  function resume() {
    for (const rec of store.all()) {
      if (!['discovered', 'extracting', 'analysis_queued', 'analyzing'].includes(rec.status)) continue;
      addRunMarker(rec, 'worker_restart');
      if (!rec.transcript) {
        rec.artifacts = {};
        startVideo(rec);
      } else if (!rec.analysis) {
        clearAnalysis(rec);
        if (analyzerEnabled()) startAnalysis(rec);
        else changed(rec);
      }
    }
  }

  function retryAnalysis(id) {
    const rec = store.get(id);
    if (!rec || !rec.transcript || !analyzerEnabled() || activeAnalyses.has(id) || analysisQueue.has(id)) return false;
    if (!(rec.analysis && rec.analysis.status === 'failed')) return false;
    addRunMarker(rec, 'analysis_retried');
    clearAnalysis(rec);
    startAnalysis(rec);
    return true;
  }

  return {
    ingest,
    resume,
    analyzeSaved,
    retryAnalysis,
    getVideo: (id) => store.get(id) || null,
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
      analysisQueue.clear();
      activeAnalyses.clear();
      runtime.clear();
      dispatchScheduled = false;
    },
  };
}
