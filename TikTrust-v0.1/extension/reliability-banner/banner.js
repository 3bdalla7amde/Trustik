(() => {
  const { descriptions, owner, display, createCoverIndex, currentVideo, placementFor } = globalThis.TikTrustBannerPlacement;
  const covers = createCoverIndex();
  const mounted = new Map();
  const cache = new Map();
  let generation = 0;
  let frame = 0;

  function remove(anchor) {
    mounted.get(anchor)?.host.remove();
    mounted.delete(anchor);
  }

  function render(anchor, id, result) {
    const key = JSON.stringify(result);
    const current = mounted.get(anchor);
    const placement = placementFor(anchor);
    if (current?.id === id && current.key === key && placement.nextElementSibling === current.host) return;
    remove(anchor);
    const host = document.createElement('div');
    host.dataset.tiktrustBanner = id;
    host.style.cssText = 'display:block;position:relative;flex:none;max-width:100%;min-width:0;margin-top:5px;pointer-events:none';
    const root = host.attachShadow({ mode: 'closed' });
    const style = document.createElement('style');
    style.textContent = `
      .note{display:inline-grid;grid-template-columns:7px minmax(0,1fr);align-items:start;
        gap:7px;max-width:min(100%,340px);box-sizing:border-box;border-radius:4px;
        padding:5px 8px;background:rgba(22,22,22,.86);color:#fff;
        font:600 12px/1.35 system-ui,sans-serif;overflow-wrap:anywhere}
      .dot{margin-top:5px}
      .dot{flex:none;width:7px;height:7px;border-radius:50%;background:var(--dot)}
      .green{--dot:#20bd78}.yellow{--dot:#e8b52e}.orange{--dot:#f18032}.red{--dot:#fe2c55}
    `;
    const note = document.createElement('span');
    note.className = `note ${result.color}`;
    note.dir = 'auto';
    note.setAttribute('role', 'status');
    if (result.explanation) note.title = result.explanation;
    const dot = document.createElement('span');
    dot.className = 'dot';
    dot.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = `${result.mock ? 'TikTrust test · ' : 'TikTrust · '}${result.text}`;
    note.append(dot, label);
    root.append(style, note);
    placement.after(host);
    mounted.set(anchor, { id, key, host });
  }

  function lookup(id) {
    if (cache.has(id)) return cache.get(id);
    const request = chrome.runtime.sendMessage({ type: 'GET_VIDEO', v: 1, video_id: id })
      .then(reply => reply?.ok ? display(reply.video, id) : null)
      .catch(() => {
        if (cache.get(id) === request) cache.delete(id);
        return null;
      });
    if (cache.size >= 256) cache.delete(cache.keys().next().value);
    cache.set(id, request);
    return request;
  }

  function refresh() {
    frame = 0;
    if (!document.body) return;
    const active = new Set();
    for (const anchor of document.querySelectorAll(descriptions)) {
      const id = owner(anchor, location.origin, covers);
      if (!id) continue;
      active.add(anchor);
      if (mounted.has(anchor) && mounted.get(anchor).id !== id) remove(anchor);
      const version = generation;
      lookup(id).then(result => {
        if (version !== generation || !anchor.isConnected || owner(anchor, location.origin, covers) !== id) return;
        if (result) render(anchor, id, result);
        else remove(anchor);
      });
    }
    for (const anchor of mounted.keys()) if (!active.has(anchor)) remove(anchor);
  }

  function schedule() {
    if (!frame) frame = setTimeout(refresh, 150);
  }

  new MutationObserver(records => {
    // Runs for every attribute flip TikTok makes (players swap src constantly), so keep it cheap:
    // test the node itself first and only then walk up for the ownership check.
    if (frame) return; // a refresh is already queued
    for (const record of records) {
      if (record.type === 'attributes') {
        if (record.target?.matches?.('a, img, [data-tiktrust-video-id]') && !record.target.closest('[data-tiktrust-banner]')) return schedule();
        continue;
      }
      if (record.target?.closest?.('[data-tiktrust-banner]')) continue;
      for (const node of record.addedNodes || []) {
        if (node.nodeType === 1 && !node.hasAttribute?.('data-tiktrust-banner') &&
            (node.matches?.(descriptions) || node.querySelector?.(descriptions))) return schedule();
      }
    }
  }).observe(document, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['href', 'data-e2e', 'src', 'srcset', 'data-tiktrust-video-id'],
  });
  addEventListener('load', schedule, true);
  addEventListener('message', event => {
    if (event.source !== window || event.origin !== location.origin) return;
    if (event.data?.__tiktrust !== 'FEED_BATCH' || event.data.v !== 1 || !Array.isArray(event.data.items)) return;
    covers.add(event.data.items);
    schedule();
  });
  addEventListener('resize', schedule);
  chrome.runtime.onMessage.addListener((message, _sender, respond) => {
    if (message?.type === 'GET_CURRENT_VIDEO' && message.v === 1) {
      respond(currentVideo(document, location.href, innerHeight, covers));
      return;
    }
    if (message?.type !== 'VIDEOS_CHANGED' || message.v !== 1) return;
    generation++;
    cache.clear();
    schedule();
  });
  // Safety net only. The background pushes VIDEOS_CHANGED to this tab on every change, so polling
  // every 2 s (re-querying the worker for every visible card) was pure overhead.
  setInterval(() => {
    if (document.visibilityState === 'hidden') return;
    cache.clear();
    schedule();
  }, 10000);
  schedule();
})();
