// Isolated-world bridge: receives FEED_BATCH posted by hook.js (main world) and forwards
// normalised items to the background immediately (no debounce, no waiting for the batch to finish).
// NOTE: page scripts share `window`, so a page can post a fake FEED_BATCH. The background
// re-validates every field (core/sanitize.js). Accepted prototype risk.
(function () {
  'use strict';
  if (window.__tiktrustBridge) return;
  window.__tiktrustBridge = true;

  const sessionId = crypto.randomUUID();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  // A cold or restarting worker can take seconds to answer. Never give the first feed batch up
  // after a fixed number of tries: back off and keep going while this page's extension context lives.
  const alive = () => { try { return Boolean(chrome.runtime?.id); } catch { return false; } };
  async function deliver(message, { maxAttempts = Infinity } = {}) {
    for (let attempt = 0; attempt < maxAttempts && alive(); attempt++) {
      try {
        const response = await chrome.runtime.sendMessage(message);
        if (response?.ok) return response;
        if (response && response.retry !== true) return response; // refused on purpose, e.g. extension disabled
      } catch { /* Worker is starting or restarting. */ }
      await sleep(Math.min(5000, 300 * 2 ** Math.min(attempt, 5)));
    }
    throw new Error('TikTrust worker did not accept feed data');
  }
  let delivery = deliver({ type: 'PAGE_SESSION', v: 1, session_id: sessionId });
  let sessionReady = false;
  const announce = () => {
    if (sessionReady) window.postMessage({ __tiktrust: 'BRIDGE_READY', v: 1 }, location.origin);
  };
  delivery.then(() => { sessionReady = true; announce(); }).catch(() => {});
  // Re-announce so a late-injected main-world hook still hears readiness (silent once the extension is reloaded).
  setInterval(() => { if (alive()) announce(); }, 1000);

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const d = event.data;
    if (d?.__tiktrust === 'HOOK_READY' && d.v === 1) { announce(); return; }
    if (!d || d.__tiktrust !== 'FEED_BATCH' || d.v !== 1 || !d.batch || !Array.isArray(d.items)) return;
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
        caption_tracks: (it.tracks || []).map((t) => ({ language: t.language, source: t.source, format: t.format })),
      },
      track_urls: it.tracks || [],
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
