(() => {
  const { descriptions, owner, display, createCoverIndex, currentVideo, placementFor } = globalThis.TikTrustBannerPlacement;
  // v0.6: a visible build stamp, so anyone can check in DevTools which badge code Chrome is running
  // (an extension reload that did not take effect looks exactly like a bug otherwise).
  document.documentElement?.setAttribute?.('data-trustik-banner-build', '0.6.0-player-owner');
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
    host.style.cssText = 'display:block;position:relative;flex:none;max-width:100%;min-width:0;margin-top:5px;pointer-events:auto';
    const root = host.attachShadow({ mode: 'closed' });
    const style = document.createElement('style');
    style.textContent = `
      details,.status{max-inline-size:min(100%,23rem);color:#fff;font: .8125rem/1.45 system-ui,sans-serif}
      summary{cursor:pointer}
      :focus-visible{outline:2px solid #25f4ee;outline-offset:2px}
      .details{background:#161616;padding:.75rem;border:1px solid #525252;border-radius:.75rem;
        margin-block-start:.25rem;max-block-size:min(45vh,17rem);overflow:auto;overscroll-behavior:contain}
      .details p{margin:0 0 .375rem;overflow-wrap:break-word}
      .details li{margin-block-end:.375rem}
      .details a{color:#25f4ee;display:block;overflow-wrap:anywhere}
      .note{display:inline-flex;align-items:center;gap:.5rem;max-inline-size:100%;box-sizing:border-box;
        border:1px solid #525252;border-radius:.5rem;padding:.25rem .5rem;min-block-size:1.75rem;
        background:#161616;color:#fff;font-weight:650;overflow-wrap:break-word}
      summary.note::after{content:"";border:solid currentColor;border-width:0 1px 1px 0;inline-size:.35rem;
        block-size:.35rem;transform:rotate(45deg);flex:none;margin-inline:.125rem}
      details[open] .note::after{transform:rotate(225deg)}
      .dot{flex:none;inline-size:.5rem;block-size:.5rem;border-radius:50%;background:var(--dot)}
      .green{--dot:#20bd78}.orange{--dot:#ff9f1c}.red{--dot:#fe2c55}.neutral{--dot:#bdbdbd}
      @media(pointer:coarse){.note{min-block-size:2.75rem}}
    `;
    const neutral = result.color === 'neutral';
    const note = document.createElement(neutral ? 'span' : 'summary');
    note.className = neutral ? 'note status neutral' : `note ${result.color}`;
    note.dir = 'auto';
    const dot = document.createElement('span');
    dot.className = 'dot';
    dot.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = result.text;
    note.append(dot, label);
    if (neutral) {
      root.append(style, note);
      placement.after(host);
      mounted.set(anchor, { id, key, host });
      return;
    }
    const details = document.createElement('details');
    details.open = current?.id === id && Boolean(current.details?.open);
    const panel = document.createElement('div');
    panel.className = 'details';
    panel.dir = 'auto';
    const paragraph = (parent, text) => {
      if (!text) return;
      const p = document.createElement('p');
      p.textContent = text;
      parent.append(p);
    };
    const scope = globalThis.TikTrustAssessmentCopy.scope;
    paragraph(panel, scope);
    paragraph(panel, result.explanation);
    if (result.reasons?.length) {
      const list = document.createElement('ul');
      for (const reason of result.reasons) {
        const item = document.createElement('li');
        paragraph(item, reason.explanation);
        for (const claim of reason.claims) paragraph(item, claim);
        for (const source of reason.sources) {
          let url;
          try { url = new URL(source.url); } catch { continue; }
          if (url.protocol !== 'https:') continue;
          const link = document.createElement('a');
          link.textContent = source.title || url.hostname;
          link.href = url.href;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          item.append(link);
        }
        list.append(item);
      }
      panel.append(list);
    }
    if (result.limitations?.length) {
      const heading = document.createElement('p');
      heading.textContent = 'Limitations';
      const list = document.createElement('ul');
      for (const limitation of result.limitations) {
        const item = document.createElement('li');
        item.textContent = limitation;
        list.append(item);
      }
      panel.append(heading, list);
    }
    details.append(note, panel);
    root.append(style, details);
    placement.after(host);
    mounted.set(anchor, { id, key, host, details });
  }

  function lookup(id) {
    if (cache.has(id)) return cache.get(id);
    const request = chrome.runtime.sendMessage({ type: 'GET_VIDEO', v: 1, video_id: id })
      .then(reply => reply?.ok ? display({ ...reply.video, v04: true }, id) : null)
      .catch(() => {
        if (cache.get(id) === request) cache.delete(id);
        return null;
      });
    if (cache.size >= 256) cache.delete(cache.keys().next().value);
    cache.set(id, request);
    return request;
  }

  let observeVisits = false;
  let liveVisits = false;
  let lastVisit;
  const onVisitScroll = () => schedule();
  function updateVisitSettings(settings) {
    const enabled = settings?.enabled !== false &&
      (settings?.enableAdaptiveScheduler === true || settings?.enableDashboardEvents === true);
    liveVisits = enabled && settings.enableAdaptiveScheduler === true && settings.schedulerShadowMode === false;
    if (observeVisits === enabled) return;
    observeVisits = enabled;
    if (enabled) {
      addEventListener('scroll', onVisitScroll, { capture: true, passive: true });
      schedule();
    } else {
      removeEventListener('scroll', onVisitScroll, true);
      lastVisit = undefined;
    }
  }
  chrome.storage?.local?.get('settings').then(value => updateVisitSettings(value.settings)).catch(() => {});
  chrome.storage?.onChanged?.addListener((changes, area) => {
    if (area === 'local' && changes.settings) updateVisitSettings(changes.settings.newValue);
  });
  document.addEventListener?.('visibilitychange', () => { if (observeVisits) schedule(); });
  addEventListener('tiktrust-visit-session-ready', () => { if (observeVisits) schedule(); });
  function observeVisit() {
    if (!observeVisits) return;
    const session = globalThis.tikTrustVisitSession?.();
    if (!session) return;
    const id = document.visibilityState === 'hidden' ? null : currentVideo(document, location.href, innerHeight, covers)?.id ?? null;
    if (lastVisit?.id === id && lastVisit?.session === session) return;
    const player = [...document.querySelectorAll('video')].find(video => !video.paused && !video.ended &&
      (video.closest('[data-tiktrust-video-id]')?.getAttribute('data-tiktrust-video-id') === id));
    const visit = { id, session, pending: liveVisits };
    lastVisit = visit;
    if (liveVisits) {
      generation++;
      cache.clear();
      for (const anchor of mounted.keys()) remove(anchor);
    }
    chrome.runtime.sendMessage({ type: 'SHADOW_VISIT', v: 1, session_id: session, video_id: id,
      timestamp_ms: performance.now(), observed_at_ms: performance.timeOrigin + performance.now(),
      video_duration_ms: Number.isFinite(player?.duration) ? player.duration * 1000 : null
    }).then(reply => {
      if (lastVisit !== visit) return;
      if (!reply?.ok) lastVisit = undefined;
      else {
        visit.pending = false;
        if (liveVisits) schedule();
      }
    }).catch(() => {
      if (lastVisit === visit) lastVisit = undefined;
    });
  }

  function refresh() {
    frame = 0;
    if (!document.body) return;
    observeVisit();
    if (liveVisits && lastVisit?.pending) return;
    const active = new Set();
    const placements = new Set();
    for (const anchor of document.querySelectorAll(descriptions)) {
      const id = owner(anchor, location.origin, covers);
      const placement = placementFor(anchor);
      if (!id || placements.has(placement)) continue;
      placements.add(placement);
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
        if (record.attributeName === 'data-tiktrust-video-id') return schedule();
        if (record.target?.matches?.('a, img, [data-tiktrust-video-id]') && !record.target.closest('[data-tiktrust-banner]')) return schedule();
        continue;
      }
      if (record.target?.closest?.('[data-tiktrust-banner]')) continue;
      // v0.6: the shared "anchoring" caption layer is reused across videos; TikTok swaps its text in place.
      if (record.target?.closest?.(descriptions)) return schedule();
      for (const node of record.removedNodes || []) {
        if (node.nodeType === 1 && (node.matches?.(descriptions) || node.querySelector?.(descriptions))) return schedule();
      }
      for (const node of record.addedNodes || []) {
        if (node.nodeType === 1 && !node.hasAttribute?.('data-tiktrust-banner') &&
            (node.matches?.(descriptions) || node.querySelector?.(descriptions))) return schedule();
      }
    }
  }).observe(document, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['href', 'data-e2e', 'src', 'srcset', 'data-tiktrust-video-id'],
  });
  addEventListener('load', schedule, true);
  // v0.6: with one shared caption layer, a swipe changes which video owns it without adding a caption,
  // so re-check when playback changes the active video (each swipe starts the next player).
  addEventListener('play', schedule, true);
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
