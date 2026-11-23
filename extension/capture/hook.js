// Main-world network observer. Forwards ONLY known feed-list responses for the
// currently active TikTok route. It does not inspect generic /api/ traffic.
(function () {
  'use strict';
  if (window.__tiktrustHooked) return;
  window.__tiktrustHooked = true;

  const core = window.TTFeedCore;
  if (!core) return;

  // ---- Delivery queue -------------------------------------------------------------------
  // Until the isolated-world bridge confirms the worker session, batches wait here. The queue
  // must NEVER evict its oldest entries: those are the first, pre-rendered videos of a page
  // load, which are exactly the ones a slow (cold) service worker would otherwise cost us.
  const MAX_QUEUED_ITEMS = 3000;
  let batchSeq = 0;
  let queuedItems = 0;
  const pendingBatches = [];
  let bridgeReady = false;
  window.addEventListener('message', event => {
    if (event.source === window && event.origin === location.origin && event.data?.__tiktrust === 'CAPTURE_PING') {
    window.postMessage({ __tiktrust: 'CAPTURE_STATUS', v: 1, status: {
      path: location.pathname, route: core.routeType(location.pathname),
      cards: document.querySelectorAll('[data-e2e="recommend-list-item-container"], [data-e2e="feed-item"]').length,
      captured: capturedItems, queued: queuedItems,
    } }, location.origin);
      return;
    }
    if (event.source !== window || event.origin !== location.origin || event.data?.__tiktrust !== 'BRIDGE_READY') return;
    if (bridgeReady) return;
    bridgeReady = true;
    queuedItems = 0;
    for (const message of pendingBatches.splice(0)) window.postMessage(message, location.origin);
  });

  let capturedItems = 0;


  function send(message) {
    capturedItems += message.items.length;
    if (bridgeReady) {
      window.postMessage(message, location.origin);
      return;
    }
    if (queuedItems + message.items.length > MAX_QUEUED_ITEMS) return; // newest is dropped, never the first videos
    queuedItems += message.items.length;
    pendingBatches.push(message);
  }

  function identify(url) {
    return core.identifyRequest(url, location.pathname, location.origin);
  }

  function emit(json, meta) {
    try {
      const items = core.extractPrimaryList(json);
      if (!items.length) return;
      const batch = {
        feed_type: meta.feed_type,
        endpoint: meta.endpoint,
        page_path: meta.page_path,
        batch_id: `${meta.feed_type}:${Date.now()}:${++batchSeq}`,
        batch_size: items.length,
        received_at: Date.now(),
      };
      send({ __tiktrust: 'FEED_BATCH', v: 1, batch, items });
    } catch (_) {
      // Malformed or changed response: ignore; never fall back to generic scraping.
    }
  }

  // ---- Embedded first batch -------------------------------------------------------------
  // On reload, the first For You list can be embedded in the document.
  // Both supported shapes must declare feed membership explicitly.
  if (core.routeType(location.pathname) === 'for_you') {
    const path = location.pathname;
    let initialCaptured = false;
    const readInitialFeed = () => {
      if (initialCaptured) return;
      if (location.pathname !== path) return;
      for (const id of ['__UNIVERSAL_DATA_FOR_REHYDRATION__', 'SIGI_STATE']) {
        const script = document.getElementById(id);
        if (script?.tagName !== 'SCRIPT' || !script.textContent) continue;
        try {
          const list = core.initialForYouItems(id, JSON.parse(script.textContent));
          if (!core.extractPrimaryList(list).length) continue;
          initialCaptured = true;
          emit(list, { feed_type: 'for_you', endpoint: `document:#${id}`, page_path: path });
          break;
        } catch { /* Ignore invalid bootstrap data. */ }
      }
    };
    let initialTimer = 0;
    const initialObserver = new MutationObserver(() => {
      if (initialCaptured) { initialObserver.disconnect(); return; }
      if (!initialTimer) initialTimer = setTimeout(() => { initialTimer = 0; readInitialFeed(); }, 250);
    });
    initialObserver.observe(document, { childList: true, subtree: true });
    setTimeout(() => initialObserver.disconnect(), 15000);
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', readInitialFeed, { once: true });
    else readInitialFeed();
  }

  // ---- Rendered cards -------------------------------------------------------------------
  // Signed-in feeds can omit the initial items from hydration JSON.
  // Recover their data only from React props attached to rendered feed cards.
  // React attaches those props AFTER the server-rendered cards are in the DOM and without any
  // DOM mutation, so a card that cannot be read yet is retried on a timer (bounded per card).
  const CARD_SELECTOR = '[data-e2e="recommend-list-item-container"], [data-e2e="feed-item"]';
  const MAX_CARD_ATTEMPTS = 40;
  const domSeen = new Map(); // video id -> signature
  const resolvedCards = new WeakMap(); // card -> data-scroll-index it was resolved for
  const attempts = new WeakMap(); // card -> { identity, n }
  let domTimer = 0;
  let scanRound = 0;

  function signatureOf(item) {
    let sig = item.id;
    for (const track of item.tracks || []) sig += '|' + track.url;
    return sig;
  }

  function authorOfCard(card) {
    const href = card.querySelector?.('a[href^="/@"]')?.getAttribute('href');
    const match = href && href.match(/^\/@([^/?#]+)/);
    if (!match) return null;
    try { return decodeURIComponent(match[1]); } catch { return match[1]; }
  }

  function readRenderedFeed() {
    domTimer = 0;
    const feedType = core.routeType(location.pathname);
    if (!core.itemsForCard || !feedType) return;
    const fresh = [];
    let unresolved = 0;
    for (const card of document.querySelectorAll(CARD_SELECTOR)) {
      const identity = card.getAttribute('data-scroll-index');
      if (resolvedCards.get(card) === identity) continue;
      let tries = attempts.get(card);
      if (!tries || tries.identity !== identity) attempts.set(card, tries = { identity, n: 0 });
      if (tries.n >= MAX_CARD_ATTEMPTS) continue;
      tries.n++;
      const primary = core.primaryItemsForCard?.(card) || [];
      let own = core.itemsForCard(card, core.unwrapItem);
      if (!own && primary.length) {
        // The ordered list is known but the strict cover/creator match failed (placeholder cover,
        // renamed creator link). Fall back to the list entry at this card's own scroll index, and
        // still require the creator to agree whenever the card shows one.
        const index = Number(identity);
        const candidate = Number.isInteger(index) ? primary.find(item => item.index === index) : null;
        const author = authorOfCard(card);
        if (candidate && (!author || author === candidate.author_unique_id)) own = candidate;
      }
      if (own) {
        if (card.getAttribute('data-tiktrust-video-id') !== own.id) card.setAttribute('data-tiktrust-video-id', own.id);
        resolvedCards.set(card, identity);
      } else {
        if (card.hasAttribute?.('data-tiktrust-video-id')) card.removeAttribute('data-tiktrust-video-id');
        unresolved++;
      }
      for (const item of primary.length ? primary : own ? [own] : []) {
        const signature = signatureOf(item);
        if (domSeen.get(item.id) === signature) continue;
        domSeen.set(item.id, signature);
        fresh.push(item);
      }
    }
    if (fresh.length) {
      // One message per scan, not one per video: each message costs a worker round trip.
      send({
        __tiktrust: 'FEED_BATCH', v: 1,
        batch: {
          feed_type: feedType, endpoint: 'dom:rendered-feed', page_path: location.pathname,
          batch_id: `dom:${Date.now()}:${++batchSeq}`, batch_size: fresh.length, received_at: Date.now(),
        },
        items: fresh,
      });
    }
    // Cards exist but React has not exposed their data yet: look again soon, then back off.
    if (unresolved) scheduleDOM(scanRound++ < 20 ? 500 : 2000);
    else scanRound = 0;
  }

  function scheduleDOM(delay = 250) {
    if (!domTimer) domTimer = setTimeout(readRenderedFeed, delay);
  }

  new MutationObserver(records => {
    // Banner updates and counters must not trigger feed traversal.
    for (const record of records) {
      if (record.attributeName === 'data-scroll-index' && record.target.matches?.(CARD_SELECTOR)) {
        if (record.target.hasAttribute('data-tiktrust-video-id')) record.target.removeAttribute('data-tiktrust-video-id');
        resolvedCards.delete(record.target);
        attempts.delete(record.target);
        scheduleDOM();
        continue;
      }
      for (const node of record.addedNodes || []) {
        if (node.nodeType !== 1 || node.hasAttribute?.('data-tiktrust-banner')) continue;
        if (node.matches?.(CARD_SELECTOR + ', video') || node.querySelector?.(CARD_SELECTOR + ', video')) {
          scheduleDOM();
          return;
        }
      }
    }
  }).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-scroll-index'] });
  document.addEventListener('DOMContentLoaded', () => scheduleDOM(), { once: true });
  window.addEventListener('load', () => scheduleDOM(), { once: true });
  scheduleDOM();

  window.postMessage({ __tiktrust: 'HOOK_READY', v: 1 }, location.origin);

  // ---- Network ----------------------------------------------------------------------------
  const originalFetch = window.fetch;
  window.fetch = function (...args) {
    const input = args[0];
    const requestUrl = String((input && input.url) || input || '');
    const meta = identify(requestUrl); // route snapshot at request start
    const promise = originalFetch.apply(this, args);
    if (meta) {
      promise
        .then((response) => response.clone().json().then((json) => emit(json, meta)).catch(() => {}))
        .catch(() => {});
    }
    return promise;
  };

  const originalOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__tiktrustMeta = identify(url);
    return originalOpen.apply(this, arguments);
  };

  const originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function () {
    const meta = this.__tiktrustMeta;
    if (meta) {
      this.addEventListener(
        'load',
        function () {
          try {
            let json = null;
            if (this.responseType === 'json') json = this.response;
            else if (this.responseType === '' || this.responseType === 'text') json = JSON.parse(this.responseText);
            if (json) emit(json, meta);
          } catch (_) {}
        },
        { once: true }
      );
    }
    return originalSend.apply(this, arguments);
  };
})();
