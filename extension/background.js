// Service worker entry. Listeners are registered synchronously (MV3 requirement); handlers
// wait for boot (storage load + resume of orphaned jobs) before touching state.
import { createFeedSessions } from './core/feed-session.js';
import { shadowVisit } from './core/shadow-scheduler.js';
import { createStore } from './core/store.js';
import { createRegistry } from './core/registry.js';
import { createPipeline } from './core/pipeline.js';
import { createSettings } from './core/settings.js';
import { sanitizeDiscovered } from './core/sanitize.js';
import { MSG, PROTOCOL_VERSION } from './core/messages.js';
import { metadataExtractor } from './extractors/metadata.js';
import { createLocalMediaProviders, createMediaRefs } from './extractors/local-media.js';
import { createNativeCaptions } from './extractors/native-captions.js';
import { createAnalyzer } from './analysis/client.js';
import { refreshFeed } from './core/feed-archive.js';

const storage = chrome.storage.local;
const feedSessions = createFeedSessions(storage);
const settings = createSettings(storage);
const store = createStore({ storage });
const registry = createRegistry()
  .register(metadataExtractor)
  .register(createNativeCaptions());
const mediaRefs = createMediaRefs();
for (const extractor of createLocalMediaProviders({ getRefs: id => mediaRefs.get(id) })) registry.register(extractor);

const analyzer = createAnalyzer({
  getSettings: settings.get,
  extensionVersion: chrome.runtime.getManifest().version,
  onProgress: (record, progress) => {
    record.analysis_progress = progress;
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
  store, registry, analyzer, getSettings: settings.get, notify,
  isInFeed: id => feedSessions.includes(id),
  feedRank: id => feedSessions.rank(id),
  log: (...a) => console.warn('[tiktrust]', ...a),
});

let startup;
async function start() {
  let step = 'loading settings';
  try {
    await settings.load();
    step = 'loading saved videos';
    await store.load();
    await feedSessions.load();
    step = 'resuming saved jobs';
    pipeline.resume();
    return null;
  } catch (error) {
    startup = undefined;
    const detail = error instanceof Error ? error.message : String(error);
    return `TikTrust startup failed while ${step}: ${detail}`;
  }
}

// While a feed refresh is wiping state, messages that would write state WAIT for it instead of
// being refused: a refused first batch was lost for good, which is how the first pre-rendered
// videos of the new feed went missing. They run, in arrival order, once the refresh is done.
let refreshing = null;
const WAIT_FOR_REFRESH = new Set([MSG.PAGE_SESSION, MSG.DISCOVERED, MSG.ANALYZE_VIDEO, MSG.RETRY_ANALYSIS, MSG.CLEAR_ALL]);
const TIKTOK_TABS = ['https://www.tiktok.com/*', 'https://tiktok.com/*'];

async function reloadTikTokTabs() {
  if (!chrome.tabs?.query) return;
  for (const tab of await chrome.tabs.query({ url: TIKTOK_TABS })) {
    try { await chrome.tabs.reload(tab.id); } catch { /* The tab closed meanwhile. */ }
  }
}

async function runRefresh() {
  mediaRefs.clear();
  const files = await refreshFeed({ pipeline, store, downloads: chrome.downloads, sessions: feedSessions });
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
        await feedSessions.begin(_sender.tab?.id ?? 0, msg.session_id);
        notify();
        return sendResponse({ ok: true });
      case 'SHADOW_VISIT': {
        const tab = _sender.tab?.id;
        const opts = settings.get();
        if (!opts.enabled || !opts.enableAdaptiveScheduler || !opts.schedulerShadowMode ||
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
        await feedSessions.shadow(tab, previous => shadowVisit(previous, records, msg, opts, busy));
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
        return sendResponse({ ok: true, ...pipeline.ingest(clean) });
      }
      case MSG.GET_VIDEO:
        return sendResponse({ ok: true, video: pipeline.getVideo(String(msg.video_id)) });
      case MSG.LIST_VIDEOS:
        return sendResponse({ ok: true, session: feedSessions.summary(msg.tab_id ?? _sender.tab?.id ?? 0), videos: feedSessions.filter(msg.tab_id ?? _sender.tab?.id ?? 0, pipeline.list(1000)).slice(0, Math.min(Number(msg.limit) || 200, 1000)) });
      case MSG.RETRY_ANALYSIS:
        return sendResponse({ ok: pipeline.retryAnalysis(String(msg.video_id)) });
      case MSG.ANALYZE_VIDEO:
        return sendResponse({ ok: pipeline.analyzeSaved(String(msg.video_id)) });
      case MSG.GET_SETTINGS:
        return sendResponse({ ok: true, settings: settings.get() });
      case MSG.SET_SETTINGS:
        return sendResponse({ ok: true, settings: await settings.set(msg.patch) });
      case MSG.CLEAR_ALL:
        await store.clearAll();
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
