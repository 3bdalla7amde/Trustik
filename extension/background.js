// Service worker entry. Listeners are registered synchronously (MV3 requirement); handlers
// wait for boot (storage load + resume of orphaned jobs) before touching state.
import { createFeedSessions } from './core/feed-session.js';
import { shadowVisit } from './core/shadow-scheduler.js';
import { createStore } from './core/store.js';
import { createRegistry } from './core/registry.js';
import { createPipeline } from './core/pipeline.js';
import { createSettings } from './core/settings.js';
import { createDashboardBus } from './core/dashboard-bus.js';
import { sanitizeDiscovered } from './core/sanitize.js';
import { MSG, PROTOCOL_VERSION } from './core/messages.js';
import { metadataExtractor } from './extractors/metadata.js';
import { createLocalMediaProviders, createMediaRefs } from './extractors/local-media.js';
import { createNativeCaptions } from './extractors/native-captions.js';
import { createMediaClient } from './extractors/media-client.js';
import { createAnalyzer } from './analysis/client.js';
import { refreshFeed } from './core/feed-archive.js';

const storage = chrome.storage.local;
const feedSessions = createFeedSessions(storage);
const settings = createSettings(storage);
const dashboardPorts = new Set();
const dashboardStorage = chrome.storage.session;
const dashboardStorageKey = 'pipeline_dashboard_history';
let savingDashboard = false;
let dashboardChanged = false;

async function saveDashboard() {
  if (!dashboardStorage || savingDashboard) return;
  savingDashboard = true;
  try {
    while (dashboardChanged) {
      dashboardChanged = false;
      await dashboardStorage.set({ [dashboardStorageKey]: dashboard.snapshot() });
    }
  } catch (error) {
    console.warn('Trustik could not save pipeline event history', error);
  } finally {
    savingDashboard = false;
  }
}
const dashboard = createDashboardBus({
  enabled: () => settings.get().enableDashboardEvents,
  publish: event => {
    dashboardChanged = true;
    void saveDashboard();
    for (const port of dashboardPorts) {
      try { port.postMessage([event]); }
      catch { dashboardPorts.delete(port); }
    }
  },
});
// The pipeline view follows the dashboard's video list: whatever empties that list empties the view.
function resetDashboard(options) {
  dashboard.reset(options);
  dashboardChanged = true;
  void saveDashboard();
  for (const port of dashboardPorts) {
    try { port.postMessage({ reset: dashboard.events() }); }
    catch { dashboardPorts.delete(port); }
  }
}
chrome.runtime.onConnect?.addListener(port => {
  if (port.name !== 'trustik-dashboard') return;
  let disconnected = false;
  port.onDisconnect.addListener(() => {
    disconnected = true;
    dashboardPorts.delete(port);
  });
  port.onMessage?.addListener(message => {
    if (message?.type === 'reset') void startup?.then(error => { if (!error) resetDashboard(); });
  });
  startup ??= start();
  void startup.then(error => {
    if (disconnected) return;
    try {
      if (error) {
        port.disconnect();
        return;
      }
      port.postMessage(dashboard.events());
      dashboardPorts.add(port);
    } catch {
      // A dashboard can close while the worker is restoring the session.
    }
  });
});
const store = createStore({ storage });
const registry = createRegistry()
  .register(metadataExtractor)
  .register(createNativeCaptions());
const mediaRefs = createMediaRefs();
for (const extractor of createLocalMediaProviders({ getRefs: id => mediaRefs.get(id), extractMedia: createMediaClient(settings.get) })) registry.register(extractor);

const visualQueue = new Map();
let visualRunning = null;
let isCurrentVideo = () => false;
let visualTimer;
function queueVisual(record, context, signal, dashboardRow) {
  if (!settings.get().enableVisualEnrichment || visualQueue.size >= 8 ||
      signal?.aborted || visualQueue.has(record.video_id) || visualRunning?.id === record.video_id) return;
  const previous = record.visual_coverage;
  if (previous && previous.status !== 'skipped') return;
  const visit = pipeline.visitFor(record.video_id) ?? record.analysis_visit;
  const coverage = { ...previous, status: 'queued', context, material_missing: true, ...(visit ? { visit } : {}) };
  record.visual_coverage = coverage;
  const controller = new AbortController();
  visualQueue.set(record.video_id, { record, coverage, signal, controller, visit, dashboardRow });
  if (dashboardRow) dashboard.emit(dashboardRow, 'ocr', 'queued');
  visualTimer ??= setTimeout(runVisual, 500);
}

async function runVisual() {
  clearTimeout(visualTimer);
  visualTimer = undefined;
  if (visualRunning || !visualQueue.size) return;
  if (store.all().some(record => record.status === 'extracting')) {
    visualTimer = setTimeout(runVisual, 500);
    return;
  }
  const id = [...visualQueue.keys()].find(isCurrentVideo) ?? visualQueue.keys().next().value;
  const { record, coverage, signal, controller, visit, dashboardRow } = visualQueue.get(id);
  visualQueue.delete(id);
  visualRunning = { id, controller, visit };
  const deadline = AbortSignal.timeout(125000);
  const combined = AbortSignal.any([deadline, controller.signal, ...(signal ? [signal] : [])]);
  let ocrRunning = false;
  let analyzingVisual = false;
  try {
    combined.throwIfAborted();
    if (dashboardRow) dashboard.emit(dashboardRow, 'ocr', 'running');
    ocrRunning = true;
    const result = coverage.artifact
      ? { outcome: 'ok', transcript: coverage.artifact.transcript, payload: coverage.artifact }
      : await registry.get('local_ocr').run(record, { signal: deadline, optionalVisual: true });
    if (dashboardRow) dashboard.emit(dashboardRow, 'ocr',
      result.outcome === 'ok' ? 'done' : result.outcome === 'none' ? 'na' : 'failed');
    ocrRunning = false;
    if (result.outcome !== 'ok') {
      coverage.status = 'unavailable';
      return;
    }
    coverage.artifact = { transcript: result.transcript, ...result.payload };
    combined.throwIfAborted();
    const { text, language, completeness } = result.transcript;
    if (store.get(id) === record && !record.visual_analysis_attempted && settings.get().enableVisualEnrichment &&
        analyzer.enabled() && !combined.aborted &&
        typeof text === 'string' && text.trim() && /^[A-Za-z0-9-]{1,64}$/.test(language) &&
        ['complete', 'truncated', 'unknown'].includes(completeness)) {
      record.visual_analysis_attempted = true;
      analyzingVisual = true;
      store.touch(id);
      await store.flush();
      combined.throwIfAborted();
      if (store.get(id) !== record || !settings.get().enableVisualEnrichment) return;
      // Keep the sampled text's claims and evidence separate from the primary video verdict.
      const visual = { ...record, transcript: { text, language, completeness, source: 'ocr' } };
      const observe = dashboardRow && settings.get().enableDashboardEvents;
      if (observe) {
        dashboard.emit(dashboardRow, 'extract', 'queued');
        dashboard.observe(dashboardRow);
      }
      const result = await analyzer.analyze(visual, {
        onDashboardStage: observe ? (stage, state, time, note) => {
          if (!note) dashboard.serverStage(dashboardRow, stage, state, time);
        } : undefined,
        visit, visitSignal: combined, retryTransport: false, canPublishProgress: () => false,
      });
      if (result.error?.code === 'visit_skipped') combined.throwIfAborted();
      coverage.analysis = result;
    }
    coverage.status = 'text_extracted';
  } catch {
    coverage.status = (signal?.aborted || controller.signal.aborted) ? 'skipped' : 'unavailable';
    if (analyzingVisual && coverage.status === 'skipped') delete record.visual_analysis_attempted;
    if (dashboardRow && ocrRunning) dashboard.emit(dashboardRow, 'ocr',
      coverage.status === 'skipped' ? 'skipped' : 'failed');
  } finally {
    visualRunning = null;
    if (store.get(id) === record) {
      store.touch(id);
      if (!visit || isCurrentVideo(id)) notify();
      if (isCurrentVideo(id) && coverage.status === 'skipped') queueVisual(record, coverage.context, undefined, dashboardRow);
    }
    if (visualQueue.size) visualTimer = setTimeout(runVisual, 500);
  }
}

const analyzer = createAnalyzer({
  getSettings: settings.get,
  extensionVersion: chrome.runtime.getManifest().version,
  onProgress: (record, progress) => {
    record.analysis_progress = progress;
    if (progress?.visual_context?.needs_visual_context) queueVisual(record, progress.visual_context, pipeline.signalFor(record.video_id));
    store.touch(record.video_id);
    notify();
  },
  getNetworkSession: id => feedSessions.networkSession(id),
  onNetwork: async (token, network) => {
    await feedSessions.recordNetwork(token, network);
    notify();
  },
});

// Coalesce change notifications so an open popup (and the banners in TikTok tabs) refresh
// without flooding. runtime.sendMessage only reaches extension pages; content scripts need
// tabs.sendMessage, so the tabs that have an active feed session are messaged directly.
let notifyTimer = null;
function notify() {
  if (notifyTimer) return;
  notifyTimer = setTimeout(() => {
    notifyTimer = null;
    const message = { type: MSG.VIDEOS_CHANGED, v: PROTOCOL_VERSION };
    chrome.runtime.sendMessage(message)?.catch?.(() => {});
    if (chrome.tabs?.sendMessage) {
      for (const tab of feedSessions.tabIds()) chrome.tabs.sendMessage(tab, message)?.catch?.(() => {});
    }
  }, 150);
}


const pipeline = createPipeline({
  store, registry, analyzer, getSettings: settings.get, notify, dashboard,
  onDeferred: scheduleRecovery,
  isInFeed: id => feedSessions.includes(id),
  feedRank: id => feedSessions.rank(id),
  feedOrder: tab => feedSessions.order(tab),
  onVisual: queueVisual,
  onVisitChange(isCurrent, isRetained) {
    isCurrentVideo = isCurrent;
    for (const [id, item] of visualQueue) {
      if (item.visit && !isRetained(id)) {
        item.controller.abort();
        item.coverage.status = 'skipped';
        store.touch(id);
        visualQueue.delete(id);
      }
    }
    if (visualRunning?.visit && !isRetained(visualRunning.id)) visualRunning.controller.abort();
  },
  log: (...a) => console.warn('[tiktrust]', ...a),
});

chrome.tabs?.onRemoved?.addListener(tab => pipeline.endVisit(tab));

let startup;
const recoveryAlarm = 'tiktrust-analysis-recovery';
async function scheduleRecovery(when) {
  try {
    const alarm = await chrome.alarms?.get(recoveryAlarm);
    if (!alarm || alarm.scheduledTime > when) await chrome.alarms?.create(recoveryAlarm, { when });
  } catch (error) {
    console.warn('Trustik could not schedule analysis recovery', error);
  }
}
chrome.alarms?.onAlarm.addListener(alarm => {
  if (alarm.name !== recoveryAlarm) return;
  startup ??= start();
  void startup.then(error => { if (!error) pipeline.resume(); });
});
chrome.runtime.onStartup?.addListener(() => { startup ??= start(); });

// v0.6: a freshly loaded extension has an empty backend URL, which silently disables analysis
// (videos stop at "transcript ready", so no badge can ever appear). Once per install, point an
// empty URL at the local backend that Start-TikTrust.ps1 runs. A URL the user clears later stays cleared.
const DEMO_BACKEND_URL = 'http://127.0.0.1:8000';
const DEMO_DEFAULT_FLAG = 'v06_backend_default_applied';
async function applyDemoBackendDefault() {
  try {
    const saved = await storage.get(DEMO_DEFAULT_FLAG);
    if (saved?.[DEMO_DEFAULT_FLAG]) return;
    if (!settings.get().backendUrl) await settings.set({ backendUrl: DEMO_BACKEND_URL });
    await storage.set({ [DEMO_DEFAULT_FLAG]: true });
  } catch (error) {
    console.warn('Trustik could not apply the local backend default', error);
  }
}

async function start() {
  let step = 'loading settings';
  try {
    await settings.load();
    await applyDemoBackendDefault();
    if (dashboardStorage) {
      try {
        const saved = await dashboardStorage.get(dashboardStorageKey);
        dashboard.restore(saved[dashboardStorageKey]);
      } catch (error) {
        console.warn('Trustik could not restore pipeline event history', error);
      }
    }
    step = 'loading saved videos';
    await store.load();
    await feedSessions.load();
    step = 'resuming saved jobs';
    const opts = settings.get();
    const savedVisits = opts.enableAdaptiveScheduler && !opts.schedulerShadowMode
      ? feedSessions.tabIds().flatMap(tab => {
          const session = feedSessions.summary(tab);
          const active = session?.shadow_visits?.at(-1);
          if (!active) return [];
          const anchor = session.shadow_visits.findLast(visit => visit.video_id)?.video_id;
          return [[tab, { ...active, session_id: session.id, retention_anchor_id: anchor }]];
        })
      : [];
    pipeline.resume(savedVisits);
    return null;
  } catch (error) {
    startup = undefined;
    const detail = error instanceof Error ? error.message : String(error);
    return `Trustik startup failed while ${step}: ${detail}`;
  }
}

// While a feed refresh is wiping state, messages that would write state WAIT for it instead of
// being refused: a refused first batch was lost for good, which is how the first pre-rendered
// videos of the new feed went missing. They run, in arrival order, once the refresh is done.
let refreshing = null;
const WAIT_FOR_REFRESH = new Set(['SHADOW_VISIT', MSG.PAGE_SESSION, MSG.DISCOVERED, MSG.ANALYZE_VIDEO, MSG.RETRY_ANALYSIS, MSG.CLEAR_ALL]);
const TIKTOK_TABS = ['https://www.tiktok.com/*', 'https://tiktok.com/*'];

async function reloadTikTokTabs() {
  if (!chrome.tabs?.query) return;
  for (const tab of await chrome.tabs.query({ url: TIKTOK_TABS })) {
    try { await chrome.tabs.reload(tab.id); } catch { /* The tab closed meanwhile. */ }
  }
}

async function runRefresh() {
  for (const item of visualQueue.values()) item.controller.abort();
  visualQueue.clear();
  visualRunning?.controller.abort();
  mediaRefs.clear();
  const files = await refreshFeed({ pipeline, store, downloads: chrome.downloads, sessions: feedSessions });
  resetDashboard({ newFeed: true });
  // Reload only AFTER the worker is warm and state is clean: the fresh page then meets a ready
  // worker and a hook with no stale per-page memory of the old feed.
  await reloadTikTokTabs();
  return files;
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.v !== PROTOCOL_VERSION) return false;
  startup ??= start();
  startup.then(async startupError => {
    if (startupError) return sendResponse({ ok: false, error: startupError, retry: true });
    if (refreshing && WAIT_FOR_REFRESH.has(msg.type)) await refreshing.catch(() => {});
    switch (msg.type) {
      case MSG.PAGE_SESSION:
        if (settings.get().enableAdaptiveScheduler || settings.get().enableDashboardEvents) pipeline.endVisit(_sender.tab?.id ?? 0);
        await feedSessions.begin(_sender.tab?.id ?? 0, msg.session_id);
        resetDashboard({ newFeed: true });
        notify();
        return sendResponse({ ok: true });
      case 'SHADOW_VISIT': {
        const tab = _sender.tab?.id;
        const opts = settings.get();
        if (!opts.enabled || (!opts.enableAdaptiveScheduler && !opts.enableDashboardEvents) ||
            !Number.isInteger(tab) || !msg.session_id || !feedSessions.accepts(tab, msg.session_id) ||
            !Number.isFinite(msg.timestamp_ms) || msg.timestamp_ms < 0 ||
            (msg.video_id !== null && (typeof msg.video_id !== 'string' || !/^\d{8,}$/.test(msg.video_id)))) {
          return sendResponse({ ok: false });
        }
        const all = pipeline.list(1000);
        const records = feedSessions.filter(tab, all).sort((a, b) => a.feed_rank - b.feed_rank);
        if (msg.video_id !== null && !records.some(record => record.video_id === msg.video_id)) {
          return sendResponse({ ok: false });
        }
        const busy = all.filter(record => record.status === 'analyzing').length;
        await feedSessions.shadow(tab, previous => {
          const forecast = shadowVisit(previous, records, msg, opts, busy);
          const observedAt = Number.isFinite(msg.observed_at_ms) &&
            Math.abs(Date.now() - msg.observed_at_ms) < 60000 ? msg.observed_at_ms / 1000 : undefined;
          if (opts.enableDashboardEvents && (!opts.enableAdaptiveScheduler || opts.schedulerShadowMode) &&
              forecast && forecast !== previous) {
            pipeline.dashboardVisit(tab, { ...forecast, session_id: msg.session_id }, observedAt);
          }
          if (opts.enableAdaptiveScheduler && !opts.schedulerShadowMode && forecast && forecast !== previous) {
            pipeline.visit(tab, { ...forecast, session_id: msg.session_id }, observedAt);
            notify();
          }
          return forecast;
        });
        return sendResponse({ ok: true });
      }
      case MSG.DISCOVERED: {
        if (!feedSessions.accepts(_sender.tab?.id ?? 0, msg.session_id)) return sendResponse({ ok: false });
        if (!settings.get().enabled || !Array.isArray(msg.items)) return sendResponse({ ok: false });
        const clean = [];
        for (const item of msg.items.slice(0, 200)) {
          const video = sanitizeDiscovered(item);
          if (!video) continue;
          if (settings.get().enableMultimodalFallback || settings.get().enableVisualEnrichment) {
            const refs = mediaRefs.remember(video.video_id, item.media);
            if (refs) {
              video.metadata.video_type = refs.kind;
              video.metadata.video_duration_ms = refs.durationMs;
              video.metadata.slide_count = refs.slideCount;
            }
          }
          clean.push(video);
        }
        await feedSessions.add(_sender.tab?.id ?? 0, clean.map(item => item.video_id),
          Object.fromEntries(clean.filter(item => item.provenance.feed_index != null)
            .map(item => [item.video_id, item.provenance.feed_index])));
        const result = pipeline.ingest(clean);
        const tab = _sender.tab?.id;
        const opts = settings.get();
        const previous = feedSessions.summary(tab)?.shadow_visits?.at(-1);
        if (previous && opts.enableAdaptiveScheduler && !opts.schedulerShadowMode) {
          const all = pipeline.list(1000);
          const records = feedSessions.filter(tab, all).sort((a, b) => a.feed_rank - b.feed_rank);
          const busy = all.filter(record => record.status === 'analyzing').length;
          const forecast = shadowVisit(previous, records, previous, opts, busy, { refresh: true });
          if (forecast) pipeline.visit(tab, { ...forecast, session_id: msg.session_id ?? feedSessions.summary(tab)?.id });
        }
        return sendResponse({ ok: true, ...result });
      }
      case MSG.GET_VIDEO: {
        const video = pipeline.getVideo(String(msg.video_id), _sender.tab?.id ?? msg.tab_id ?? 0);
        const opts = settings.get();
        const v04 = opts.enableMultimodalFallback || opts.enableVisualEnrichment ||
          (opts.enableAdaptiveScheduler && !opts.schedulerShadowMode);
        return sendResponse({ ok: true, video: video && { ...video, v04 } });
      }
      case MSG.EXPORT_DASHBOARD:
      case MSG.LIST_VIDEOS: {
        // The dashboard follows the TikTok page loaded last, like the pipeline view.
        const tab = (msg.follow ? feedSessions.latest() : null) ?? msg.tab_id ?? _sender.tab?.id ?? 0;
        const videos = pipeline.list(1000).map(record => pipeline.getVideo(record.video_id, tab));
        const records = feedSessions.filter(tab, videos).slice(0, Math.min(Number(msg.limit) || 200, 1000));
        if (msg.type === MSG.EXPORT_DASHBOARD) {
          const ids = new Set(records.map(record => record.video_id));
          const events = dashboard.events().filter(event => ids.has(event.video.split(':', 1)[0]));
          return sendResponse({ ok: true, file: { format: 'trustik-dashboard-v1',
            build: { research_build: 'v0.4', extension_version: chrome.runtime.getManifest().version },
            records, events } });
        }
        return sendResponse({ ok: true, session: feedSessions.summary(tab), tab_id: tab, videos: records });
      }
      case MSG.RETRY_ANALYSIS:
        return sendResponse({ ok: pipeline.retryAnalysis(String(msg.video_id)) });
      case MSG.ANALYZE_VIDEO:
        return sendResponse({ ok: pipeline.analyzeSaved(String(msg.video_id)) });
      case MSG.GET_SETTINGS: {
        const { serverToken, mediaToken, ...view } = settings.get();
        return sendResponse({ ok: true, settings: { ...view, serverTokenConfigured: Boolean(serverToken) } });
      }
      case MSG.SET_SETTINGS: {
        if (_sender.url && !_sender.url.startsWith(chrome.runtime.getURL(''))) {
          return sendResponse({ ok: false, error: 'Settings require a Trustik extension page.' });
        }
        const { serverToken, mediaToken, ...updated } = await settings.set(msg.patch);
        pipeline.resume();
        return sendResponse({ ok: true, settings: updated });
      }
      case MSG.BACKEND_SETTINGS: {
        if (_sender.url?.split(/[?#]/, 1)[0] !== chrome.runtime.getURL('debug/toolbar.html')) {
          return sendResponse({ ok: false, message: 'Open the Trustik dashboard to edit the backend profile.' });
        }
        const { backendUrl, serverToken } = settings.get();
        if (!backendUrl) return sendResponse({ ok: false, message: 'Connect a local backend in Diagnostics first.' });
        const url = new URL(backendUrl);
        if (url.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(url.hostname) || url.pathname !== '/') {
          return sendResponse({ ok: false, message: 'The startup profile can only be edited on a local HTTP backend.' });
        }
        try {
          const response = await fetch(url.origin + '/v1/runtime-settings', {
            method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
            signal: AbortSignal.timeout(6000),
            headers: { 'Content-Type': 'application/json', ...(serverToken ? { Authorization: 'Bearer ' + serverToken } : {}) },
            body: JSON.stringify(msg.update ?? {}),
          });
          const profile = await response.json();
          return sendResponse({ ...profile, ok: response.ok });
        } catch {
          return sendResponse({ ok: false, message: 'Could not reach the backend settings editor. Start the v0.4 backend and reload this tab.' });
        }
      }
      case MSG.CLEAR_ALL:
        await store.clearAll();
        resetDashboard({ newFeed: true });
        return sendResponse({ ok: true });
      case MSG.REFRESH_FEED: {
        if (refreshing) return sendResponse({ ok: false, error: 'Feed refresh is in progress.' });
        const run = refreshing = runRefresh();
        try {
          return sendResponse({ ok: true, ...await run });
        } finally {
          refreshing = null;
        }
      }
      default:
        return sendResponse({ ok: false, error: 'unknown_type' });
    }
  }).catch((e) => sendResponse({ ok: false, error: String((e && e.message) || e) }));
  return true; // async response
});
