// Content scripts share an isolated world. Keep ownership and label rules testable.
(() => {
  const descriptions = '[data-e2e="video-desc"], [data-e2e="browse-video-desc"]';
  const cardSelector = 'article, [data-e2e="recommend-list-item"], [data-e2e="recommend-list-item-container"], [data-e2e="feed-item"], [data-e2e="video-detail"]';
  const labels = new Map([
    ['trusted', ['green', 'Main transcript claims supported']],
    ['needs_double_check', ['yellow', 'Assessment inconclusive']],
    ['misinformation', ['red', 'Evidence contradicts a main claim']],
    ['unassessed', ['orange', 'Transcript could not be assessed']],
  ]);

  function idFromUrl(href, origin) {
    try {
      const url = new URL(href, origin);
      if (url.origin !== origin) return null;
      return url.pathname.match(/^\/@[^/]+\/video\/(\d{8,})\/?$/)?.[1] ?? null;
    } catch { return null; }
  }

  function coverKey(raw) {
    try {
      const url = new URL(raw);
      if (url.protocol !== 'https:' || !/(^|\.)tiktokcdn(?:-us)?\.com$/i.test(url.hostname)) return null;
      // Host, signature, and rendition can differ for the same CDN object.
      return url.pathname.match(/^\/(tos-[\w-]+-p-\w+\/[\w-]{12,})(?:~[^/]+|\.[\w]+)?$/)?.[1] ?? null;
    } catch { return null; }
  }

  function createCoverIndex() {
    const index = new Map();
    return {
      add(items) {
        for (const item of items.slice(0, 200)) {
          if (typeof item?.id !== 'string' || !/^\d{8,}$/.test(item.id) || !Array.isArray(item.cover_refs)) continue;
          for (const ref of item.cover_refs.slice(0, 12)) {
            if (typeof ref !== 'string') continue;
            const key = coverKey(ref);
            if (!key) continue;
            if (index.has(key) && index.get(key) !== item.id) index.set(key, null);
            else if (index.size < 4000) index.set(key, item.id);
          }
        }
      },
      match(urls) {
        const ids = new Set();
        for (const url of urls) {
          const key = coverKey(url);
          if (index.has(key)) ids.add(index.get(key));
        }
        return ids.size === 1 ? ids.values().next().value : null;
      },
    };
  }

  function owner(description, origin, covers) {
    const card = description.closest(cardSelector);
    if (!card || card.querySelectorAll(descriptions).length !== 1) return null;
    const declared = card.getAttribute?.('data-tiktrust-video-id');
    if (/^\d{8,}$/.test(declared ?? '')) return declared;
    const ids = new Set();
    for (const link of card.querySelectorAll('a[href*="/video/"]')) {
      const id = idFromUrl(link.getAttribute('href'), origin);
      if (id) ids.add(id);
    }
    if (ids.size) return ids.size === 1 ? ids.values().next().value : null;
    if (!covers) return null;
    const images = card.querySelectorAll('[data-e2e="feed-video"] img[data-fmp]');
    return covers.match(Array.from(images, image => image.currentSrc || image.getAttribute('src')));
  }

  function placementFor(anchor) {
    // Mount after the complete caption panel, outside every nested "more" clamp.
    return anchor.closest('[class*="DivMediaCardDescriptionContainer"]')
      ?? anchor.closest('[data-e2e="multiline-text-content"]')?.parentElement
      ?? anchor;
  }

  function display(record, videoId) {
    if (record?.video_id !== videoId) return null;
    const analysis = record.analysis;
    const status = record.status;
    if (!analysis) {
      if (record.analysis_progress?.phase === 'retry_wait') {
        return { color: 'orange', text: 'Retrying automatically after 20 seconds' };
      }
      if (record.analysis_progress?.phase === 'retrying') return { color: 'orange', text: 'Retrying analysis' };
      if (status === 'no_transcript') {
        const attempt = record.timings?.attempts?.findLast(entry => entry.extractor_id === 'native_captions');
        const text = attempt?.reason === 'no_caption_track' ? 'No TikTok captions available'
          : ['failed', 'timeout'].includes(attempt?.outcome) ? 'Could not load TikTok captions'
          : 'No transcript available';
        return { color: 'orange', text };
      }
      if (status === 'discovered' || status === 'extracting') return { color: 'orange', text: 'Checking for captions' };
      if (status === 'transcript_ready') return { color: 'orange', text: 'Transcript ready' };
      if (status === 'analysis_queued') return { color: 'orange', text: 'Waiting for analysis' };
      if (status === 'analyzing') return { color: 'orange', text: 'Analyzing transcript' };
      return null;
    }
    if (analysis.video_id !== videoId && !(analysis.video_id == null && analysis.status === 'failed')) return null;
    const mock = analysis.mock === true;
    if (analysis.status === 'no_checkable_claims') {
      return { color: mock ? 'orange' : 'green', text: 'No checkable claims found', mock };
    }
    const failure = analysis.pipeline_stages?.find(stage => stage.error_code);
    const code = failure?.error_code ?? analysis.error?.code;
    const provider = failure?.provider === 'gemini' ? 'Gemini' : failure?.provider === 'serper' ? 'Serper' : 'Analysis';
    let issue;
    if (code?.endsWith('_http_429')) issue = `${provider} rate limit reached`;
    else if (code === 'deadline_exceeded' || code === 'timeout' || code?.endsWith('_timeout')) issue = `${provider} timed out`;
    else if (failure) issue = `${provider} failed`;
    if (analysis.status === 'failed') return { color: 'orange', text: issue ?? 'Analysis failed', mock };
    const assessment = analysis.video_assessment;
    const label = labels.get(assessment?.label);
    if (analysis.status === 'partial') {
      const decisive = label && ['trusted', 'misinformation'].includes(assessment.label);
      const detail = issue ?? 'Some checks could not finish';
      return { color: decisive ? label[0] : 'orange', text: decisive ? `${label[1]} · ${detail}` : detail, mock };
    }
    if (!label) return null;
    return {
      color: label[0], text: label[1], mock,
      explanation: assessment.rationale ?? assessment.reason ?? '',
    };
  }

  function currentVideo(doc, pageUrl, viewportHeight, covers) {
    const url = new URL(pageUrl);
    const detailId = idFromUrl(pageUrl, url.origin);
    if (detailId) return { id: detailId, state: 'open' };
    const candidates = [];
    for (const card of doc.querySelectorAll('[data-e2e="recommend-list-item-container"], [data-e2e="feed-item"]')) {
      const player = card.querySelector('video');
      const rect = (player || card).getBoundingClientRect();
      const visible = Math.min(rect.bottom, viewportHeight) - Math.max(rect.top, 0);
      if (visible <= 0 || !rect.height) continue;
      candidates.push({ card, visible, playing: Boolean(player && !player.paused && !player.ended) });
    }
    const playing = candidates.filter(candidate => candidate.playing);
    const visible = candidates.sort((a, b) => b.visible - a.visible);
    const current = playing.length === 1 ? playing[0]
      : playing.length === 0 && visible[0]?.visible !== visible[1]?.visible ? visible[0] : null;
    const description = current?.card.querySelector(descriptions);
    if (!current) return null;
    const state = current.playing ? 'playing' : 'in_view';
    const id = description && owner(description, url.origin, covers);
    if (id) return { id, state };
    // The player can replace the cover URL with a placeholder while preserving its alt text.
    const caption = current.card.querySelector('[data-e2e="feed-video"] img[data-fmp]')?.getAttribute('alt')?.trim();
    const authors = new Set();
    for (const link of current.card.querySelectorAll('[data-e2e="feed-video"] a[href^="/@"]')) {
      if (description?.contains(link)) continue;
      const author = link.getAttribute('href').match(/^\/@([\w.]+)\/?$/)?.[1];
      if (author) authors.add(author.toLowerCase());
    }
    return caption && authors.size === 1
      ? { id: null, state, caption, creator: authors.values().next().value }
      : { id: null, state };
  }

  globalThis.TikTrustBannerPlacement = { descriptions, owner, display, createCoverIndex, currentVideo, placementFor };
})();
