// Strict feed-response identification and extraction.
// Ported from the v2.1.0 collector and extended (item index, hashtags, track normalisation).
// Deliberately does NOT recursively search arbitrary response objects.
// UNVERIFIED: endpoint paths and item field names are as observed in the old build; TikTok can change them.
(function (root) {
  'use strict';

  const FEEDS = [
    { type: 'for_you', endpoint: /^\/api\/recommend\/item_list\/?$/i },
    { type: 'following', endpoint: /^\/api\/following\/item_list\/?$/i },
    { type: 'profile', endpoint: /^\/api\/post\/item_list\/?$/i },
  ];
  const LIST_KEYS = ['itemList', 'item_list', 'aweme_list'];
  function feedInteger(value) {
    const parsed = typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : value;
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  function routeType(pathname) {
    // TikTok also serves the feed at language-prefixed routes, e.g. /en.
    const p = String(pathname || '/').split('?')[0]
      .replace(/^\/(?:en|ar)(?=\/|$)/i, '') || '/';
    if (/^\/(?:foryou)?\/?$/i.test(p)) return 'for_you';
    if (/^\/following\/?$/i.test(p)) return 'following';
    if (/^\/@[^/]+\/?$/i.test(p)) return 'profile';
    return null;
  }

  // Returns {feed_type, endpoint, page_path} or null. The endpoint and the active
  // page route must agree, so e.g. a related-video request on a profile page is ignored.
  function identifyRequest(rawUrl, pathname, pageOrigin) {
    let url;
    try {
      url = new URL(String(rawUrl), pageOrigin || 'https://www.tiktok.com');
    } catch (_) {
      return null;
    }
    if (!/(^|\.)tiktok\.com$/i.test(url.hostname)) return null;
    const rule = FEEDS.find((r) => r.endpoint.test(url.pathname));
    if (!rule) return null;
    const pageType = routeType(pathname);
    if (!pageType || pageType !== rule.type) return null;
    return { feed_type: rule.type, endpoint: url.pathname, page_path: String(pathname || '/') };
  }

  // Caption-track metadata plus URL, from the two known locations. Returns [{language, source, format, url}].
  function normalizeTracks(video) {
    const tracks = [];
    for (const s of Array.isArray(video.subtitleInfos) ? video.subtitleInfos : []) {
      if (!s || !s.Url) continue;
      tracks.push({
        language: String(s.LanguageCodeName || s.LanguageID || 'unknown'),
        source: String(s.Source || ''),
        format: String(s.Format || ''),
        url: String(s.Url),
      });
    }
    const cla = video.claInfo && typeof video.claInfo === 'object' ? video.claInfo : {};
    for (const c of Array.isArray(cla.captionInfos) ? cla.captionInfos : []) {
      const url = c && (c.url || (Array.isArray(c.urlList) && c.urlList[0]));
      if (!url) continue;
      tracks.push({
        language: String(c.language || c.languageCode || 'unknown'),
        source: c.captionFormat ? '' : 'CLA',
        format: String(c.captionFormat || ''),
        url: String(url),
      });
    }
    const seen = new Set();
    return tracks.filter((t) => (seen.has(t.url) ? false : seen.add(t.url)));
  }

  function unwrapItem(raw, index) {
    if (!raw || typeof raw !== 'object') return null;
    // Known wrapper shapes only. Never descend into arbitrary nested objects.
    const item = raw.itemStruct || raw.awemeInfo || raw.aweme_info || raw.item || raw;
    if (!item || typeof item !== 'object') return null;

    const idValue = item.id ?? item.aweme_id ?? item.awemeId;
    const id = idValue == null ? '' : String(idValue);
    if (!/^\d{8,}$/.test(id)) return null;

    const author = item.author && typeof item.author === 'object' ? item.author : {};
    const video = item.video && typeof item.video === 'object' ? item.video : {};
    const hashtags = [];
    for (const t of Array.isArray(item.textExtra) ? item.textExtra : []) {
      if (t && t.hashtagName) hashtags.push(String(t.hashtagName));
    }
    return {
      id,
      index,
      description: String(item.desc ?? item.description ?? ''),
      ...(typeof item.title === 'string' && item.title.trim() ? { title: item.title } : {}),
      author_unique_id: String(author.uniqueId || author.unique_id || ''),
      hashtags,
      create_time: feedInteger(item.createTime) ?? feedInteger(item.create_time) ?? 0,
      view_count: feedInteger(item.statsV2?.playCount) ?? feedInteger(item.stats?.playCount)
        ?? feedInteger(item.statistics?.play_count) ?? feedInteger(item.view_count),
      cover_refs: [video.cover, video.originCover, video.dynamicCover].flatMap(cover =>
        typeof cover === 'string' ? [cover] : (cover?.urlList || cover?.url_list || []))
        .filter(url => typeof url === 'string').slice(0, 12).map(url => url.split(/[?#]/, 1)[0]),
      media: {
        videoUrl: typeof video.playAddr === 'string' ? video.playAddr : video.playAddr?.urlList?.[0],
        durationMs: typeof video.duration === 'number' && video.duration > 0 ? Math.round(video.duration * 1000) : null,
        slideCount: Array.isArray(item.imagePost?.images) ? item.imagePost.images.length : 0,
        slides: (Array.isArray(item.imagePost?.images) ? item.imagePost.images : []).slice(0, 30)
          .map((slide, index) => ({ index, url: slide?.imageURL?.urlList?.[0] })),
      },
      tracks: normalizeTracks(video),
    };
  }

  function findList(obj) {
    if (!obj || typeof obj !== 'object') return null;
    for (const k of LIST_KEYS) if (Array.isArray(obj[k])) return obj[k];
    return null;
  }

  // Primary list only (top level, or under `data`). An empty primary list does not fall through
  // to other keys. Original positions are kept; duplicates collapse to the first occurrence.
  function extractPrimaryList(resp) {
    const list = findList(resp) || findList(resp && resp.data);
    if (!list) return [];
    const seen = new Set();
    const out = [];
    list.forEach((raw, i) => {
      const it = unwrapItem(raw, i);
      if (!it || seen.has(it.id)) return;
      seen.add(it.id);
      out.push(it);
    });
    return out;
  }

  function initialForYouItems(scriptId, payload) {
    if (scriptId === '__UNIVERSAL_DATA_FOR_REHYDRATION__') {
      const scope = payload?.__DEFAULT_SCOPE__;
      if (scope?.['webapp.recommend']) return scope['webapp.recommend'];
      // v0.6: TikTok (live, 28 Nov 2026) no longer sends webapp.recommend. The first For You videos
      // (cards 0..n-1, in feed order) are embedded as webapp.updated-items, and the first
      // /api/recommend/item_list/ response starts at the next video, so without this they were never captured.
      // Only read on For You routes (hook.js checks the route), where this list is the feed's head.
      const updated = scope?.['webapp.updated-items'];
      return Array.isArray(updated) && updated.length ? { itemList: updated } : null;
    }
    if (scriptId === 'SIGI_STATE') {
      const ids = payload?.ItemList?.recommend?.list;
      const items = payload?.ItemModule;
      if (!Array.isArray(ids) || !items) return null;
      return { itemList: ids.map(id => typeof id === 'string' && Object.hasOwn(items, id) ? items[id] : null) };
    }
    return null;
  }

  function primaryItemsForCard(card) {
    const seen = new Set();
    const items = [];
    for (const key of Object.getOwnPropertyNames(card)) {
      if (!key.startsWith('__reactFiber$') && !key.startsWith('__reactProps$')) continue;
      let fiber = key.startsWith('__reactFiber$') ? card[key] : { memoizedProps: card[key] };
      for (let depth = 0; fiber && depth < 18; depth++, fiber = fiber.return) {
        const props = fiber.memoizedProps;
        for (const name of ['itemList', 'items', 'videoList']) {
          const list = props?.[name];
          if (!Array.isArray(list)) continue;
          list.slice(0, 100).forEach((raw, index) => {
            const value = raw?.video?.video && raw.video.id ? raw.video : raw;
            const owned = value?.itemStruct || value?.awemeInfo || value?.aweme_info || value?.item || value;
            if (!owned?.video || !owned?.author) return;
            const item = unwrapItem(value, index);
            if (!item?.author_unique_id || seen.has(item.id)) return;
            seen.add(item.id);
            items.push(item);
          });
          if (items.length) return items;
        }
      }
    }
    return items;
  }

  function itemsForCard(card, unwrap) {
    const index = Number(card.getAttribute('data-scroll-index'));
    const author = card.querySelector('a[href^="/@"]')?.getAttribute('href')?.match(/^\/@([^/?#]+)/)?.[1];
    function imageKey(url) {
      try { return new URL(url).pathname.split('~')[0].replace(/\.[^/.]+$/, ''); }
      catch { return null; }
    }
    const cover = imageKey(card.querySelector('img[alt]')?.getAttribute('src'));
    const candidates = [];
    function readProps(props) {
      if (!props || typeof props !== 'object') return;
      candidates.push(props);
      for (const key of ['item', 'itemInfo', 'itemData', 'itemStruct', 'video', 'videoData', 'videoInfo', 'awemeInfo', 'aweme', 'data']) {
        const value = props[key];
        if (value && typeof value === 'object' && !Array.isArray(value)) {
          candidates.push(value.itemStruct ?? value.item ?? value);
        }
      }
      // Some list components own the ordered data rather than the card component.
      for (const key of ['itemList', 'items', 'videoList']) {
        const list = props[key];
        if (Array.isArray(list) && Number.isInteger(index) && index >= 0 && index < list.length) candidates.push(list[index]);
      }
    }
    const nodes = [card, card.querySelector('[data-e2e="feed-video"]'), card.querySelector('video')].filter(Boolean);
    for (const node of nodes) {
      for (const key of Object.getOwnPropertyNames(node)) {
        if (key.startsWith('__reactProps$')) readProps(node[key]);
        if (!key.startsWith('__reactFiber$')) continue;
        let fiber = node[key];
        for (let depth = 0; fiber && depth < 18; depth++, fiber = fiber.return) {
          readProps(fiber.memoizedProps);
        }
      }
    }
    for (const raw of candidates) {
      const value = raw?.video?.video && raw.video.id ? raw.video : raw;
      const item = unwrap(value, Number.isInteger(index) ? index : 0);
      const owned = value?.itemStruct || value?.awemeInfo || value?.aweme_info || value?.item || value;
      if (!item || !owned?.video || !item.author_unique_id) continue;
      if (author && decodeURIComponent(author) !== item.author_unique_id) continue;
      if (cover && item.cover_refs.length && !item.cover_refs.some(url => imageKey(url) === cover)) continue;
      return item;
    }
    return null;
  }

  root.TTFeedCore = { identifyRequest, routeType, normalizeTracks, unwrapItem, extractPrimaryList, initialForYouItems, itemsForCard, primaryItemsForCard };
})(typeof globalThis !== 'undefined' ? globalThis : this);
