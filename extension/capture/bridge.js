// Isolated-world bridge: receives FEED_BATCH posted by hook.js (main world) and forwards
// normalised items to the background immediately (no debounce, no waiting for the batch to finish).
// NOTE: page scripts share `window`, so a page can post a fake FEED_BATCH. The background
// re-validates every field (core/sanitize.js). Accepted prototype risk.
(function () {
  'use strict';
  if (window.__tiktrustBridge) return;
  window.__tiktrustBridge = true;

  const capture = { hook: null, received: 0, accepted: 0, error: null, session: false };
  chrome.runtime.onMessage?.addListener((message, _sender, respond) => {
    if (message?.type !== 'GET_CAPTURE_STATUS' || message.v !== 1) return;
    window.postMessage({ __tiktrust: 'CAPTURE_PING', v: 1 }, location.origin);
    respond({ ...capture, build: 'capture-diagnostics-1' });
  });
  const sessionId = crypto.randomUUID();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  // A cold or restarting worker can take seconds to answer. Never give the first feed batch up
  // after a fixed number of tries: back off and keep going while this page's extension context lives.
  const alive = () => { try { return Boolean(chrome.runtime?.id); } catch { return false; } };
  async function deliver(message, { maxAttempts = Infinity } = {}) {
    for (let attempt = 0; attempt < maxAttempts && alive(); attempt++) {
      try {
        const response = await chrome.runtime.sendMessage(message);
        if (response?.ok) {
          capture.error = null;
          if (message.type === 'DISCOVERED') capture.accepted += message.items.length;
          return response;
        }
        capture.error = response?.error || 'Worker rejected ' + message.type;
        if (response && response.retry !== true) return response; // refused on purpose, e.g. extension disabled
      } catch (error) { capture.error = String(error?.message || error); }
      await sleep(Math.min(5000, 300 * 2 ** Math.min(attempt, 5)));
    }
    throw new Error('TikTrust worker did not accept feed data');
  }
  globalThis.tikTrustVisitSession = () => sessionReady ? sessionId : null;
  let delivery = deliver({ type: 'PAGE_SESSION', v: 1, session_id: sessionId });
  let sessionReady = false;
  const announce = () => {
    if (sessionReady) window.postMessage({ __tiktrust: 'BRIDGE_READY', v: 1 }, location.origin);
    window.postMessage({ __tiktrust: 'CAPTURE_PING', v: 1 }, location.origin);
  };
  delivery.then(reply => {
    sessionReady = Boolean(reply?.ok);
    capture.session = sessionReady;
    if (sessionReady) window.dispatchEvent(new Event('tiktrust-visit-session-ready'));
    announce();
  }).catch(() => {});
  // Re-announce so a late-injected main-world hook still hears readiness (silent once the extension is reloaded).
  setInterval(() => { if (alive()) announce(); }, 1000);

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const d = event.data;
    if (d?.__tiktrust === 'CAPTURE_STATUS' && d.v === 1) { capture.hook = d.status; return; }
    if (d?.__tiktrust === 'HOOK_READY' && d.v === 1) { announce(); return; }
    if (!d || d.__tiktrust !== 'FEED_BATCH' || d.v !== 1 || !d.batch || !Array.isArray(d.items)) return;
    capture.received += d.items.length;
    const b = d.batch;

    const items = d.items.map((it) => ({
      video_id: it.id,
      url: `https://www.tiktok.com/@${it.author_unique_id || '_'}/video/${it.id}`,
      metadata: {
        description: it.description,
        title: it.title,
        author_unique_id: it.author_unique_id,
        hashtags: it.hashtags,
        create_time: it.create_time,
        view_count: it.view_count,
        caption_tracks: (it.tracks || []).map((t) => ({ language: t.language, source: t.source, format: t.format })),
      },
      track_urls: it.tracks || [],
      media: it.media,
      provenance: {
        ...(b.endpoint === 'dom:rendered-feed' ? { feed_index: it.index } : {}),
        feed_type: b.feed_type,
        endpoint: b.endpoint,
        batch_id: b.batch_id,
        item_index: it.index,
        batch_size: b.batch_size,
        received_at: b.received_at,
      },
    }));

    // Strictly ordered behind the session handshake: the worker must know this page before items arrive.
    delivery = delivery.then(() => deliver({
      type: 'DISCOVERED', v: 1, session_id: sessionId, items,
    }, { maxAttempts: 12 }));
    delivery = delivery.catch(() => {});
  });
})();
