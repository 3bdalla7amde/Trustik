// Content scripts share an isolated world. Keep ownership and label rules testable.
(() => {
  const descriptions = '[data-e2e="video-desc"], [data-e2e="browse-video-desc"]';
  const cardSelector = 'article, [data-e2e="recommend-list-item"], [data-e2e="recommend-list-item-container"], [data-e2e="feed-item"], [data-e2e="video-detail"]';
  function idFromUrl(href, origin) {
    try {
      const url = new URL(href, origin);
      if (url.origin !== origin) return null;
      return url.pathname.match(/^\/(?:en\/|ar\/)?@[^/]+\/video\/(\d{8,})\/?$/)?.[1] ?? null;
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
    // v0.6: the feed hook tags the list-item container, which can sit ABOVE the nearest <article>.
    // closest(cardSelector) stops at the article, so look for the tagged ancestor first.
    const tagged = description.closest?.('[data-tiktrust-video-id]');
    const taggedId = tagged?.getAttribute?.('data-tiktrust-video-id');
    if (/^\d{8,}$/.test(taggedId ?? '') && tagged.querySelectorAll(descriptions).length === 1) return taggedId;
    const card = description.closest(cardSelector);
    if (!card) return sharedOwner(description, covers);
    const declared = card.getAttribute?.('data-tiktrust-video-id');
    if (/^\d{8,}$/.test(declared ?? '')) return declared;
    if (card.querySelectorAll(descriptions).length !== 1) return null;
    const ids = new Set();
    for (const link of card.querySelectorAll('a[href*="/video/"]')) {
      const id = idFromUrl(link.getAttribute('href'), origin);
      if (id) ids.add(id);
    }
    if (ids.size) return ids.size === 1 ? ids.values().next().value : null;
    // v0.6: TikTok's current cards (live, 28 Nov 2026) carry no /video/ link and are not tagged by the
    // hook, but each holds its own player whose wrapper id ends in the video ID. Use it when the card
    // has exactly one player and the card's cover text appears in its caption.
    const players = new Set();
    for (const wrapper of card.querySelectorAll('[id^="xgwrapper-"]')) {
      const id = wrapper.id?.match(/^xgwrapper-\d+-(\d{8,})$/)?.[1];
      if (id) players.add(id);
    }
    if (players.size === 1 && coverMatches(card, description)) return players.values().next().value;
    if (!covers) return null;
    const images = card.querySelectorAll('[data-e2e="feed-video"] img[data-fmp]');
    return covers.match(Array.from(images, image => image.currentSrc || image.getAttribute('src')));
  }

  // v0.6: TikTok's "anchoring" feed layout (seen live on 28 Nov 2026) renders ONE caption layer
  // (data-e2e="anchoring-chrome-host") over the active card instead of a caption inside each card.
  // That caption belongs to the video being played. During a swipe the layer can still show the
  // previous caption, so the active card's cover text must appear in it; otherwise no owner (no badge).
  const sharedLayer = '[data-e2e="anchoring-chrome-host"], [data-e2e="anchoring-description-layer"]';
  function sharedOwner(description, covers) {
    if (!description.closest?.(sharedLayer)) return null;
    const doc = description.ownerDocument;
    const win = doc?.defaultView;
    if (!doc || !win) return null;
    const current = currentVideo(doc, win.location.href, win.innerHeight, covers);
    if (!/^\d{8,}$/.test(current?.id ?? '')) return null;
    const card = doc.querySelector(`[id^="xgwrapper-"][id$="-${current.id}"]`)?.closest?.(cardSelector)
      ?? doc.querySelector(`[data-tiktrust-video-id="${current.id}"]`);
    return coverMatches(card, description) ? current.id : null;
  }

  // The card's cover alt text is the start of its caption. A mismatch means the caption and the
  // player belong to different videos (e.g. mid-swipe), so no owner is safer than a wrong one.
  function coverMatches(card, description) {
    const squash = text => (text ?? '').replace(/\s+/g, '');
    const cover = squash(card?.querySelector?.('img[alt]')?.getAttribute?.('alt')).slice(0, 20);
    return cover.length < 6 || squash(description.textContent).includes(cover);
  }

  function placementFor(anchor) {
    // Mount after the complete caption panel, outside every nested "more" clamp.
    return anchor.closest('[class*="DivMediaCardDescriptionContainer"]')
      ?? anchor.closest('[data-e2e="multiline-text-content"]')?.parentElement
      ?? anchor;
  }

  function display(record, videoId) {
    if (record?.video_id !== videoId) return null;
    const analysis = record?.analysis;
    if (analysis && analysis.video_id !== videoId) return null;
    if (record.status === 'no_checkable_claims' || analysis?.status === 'no_checkable_claims') return null;
    const strictBadges = record.v04 === true;
    // v0.6: a failed analysis says why on the video (grey, never a verdict colour) instead of showing nothing.
    if (strictBadges && analysis?.status === 'failed' && !analysis.mock && analysis.error?.code !== 'visit_skipped') {
      const copy = globalThis.TikTrustAssessmentCopy;
      const retry = record.auto_retry?.at && !record.auto_retry.exhausted ? ' Retrying automatically.' : '';
      return { color: 'neutral', text: `Not checked: ${copy.errorReason(analysis.error)}${retry}` };
    }
    // v0.6: a partial analysis can still carry the backend's warning badge (the backend policy issues
    // Misinformation/Misleading for completed OR partial runs). Trusted still requires 'completed' below.
    if (strictBadges && !['completed', 'partial'].includes(analysis?.status)) return null;
    const copy = globalThis.TikTrustAssessmentCopy;
    const neutral = text => strictBadges ? null : ({ color: 'neutral', text });
    if (!analysis) {
      if (record.analysis_progress?.phase === 'retry_wait') return neutral('Waiting to retry analysis');
      if (record.analysis_progress?.phase === 'retrying') return neutral('Retrying analysis');
      if (record.status === 'no_transcript') {
        const captions = record.timings?.attempts?.findLast(attempt => attempt.extractor_id === 'native_captions');
        if (captions?.reason === 'no_caption_track') return neutral('No TikTok captions available');
        if (['failed', 'timeout'].includes(captions?.outcome)) return neutral('Could not load TikTok captions');
      }
      return record.status ? neutral(copy.processing(record.status)) : null;
    }
    if (analysis.mock) return neutral('Synthetic test result');
    if (analysis.status === 'failed') return neutral(copy.processing(analysis.status));
    const inconclusive = () => neutral(analysis.status === 'partial'
      ? copy.processing('partial')
      : copy.finding(record.analysis.video_assessment?.label === 'unassessed' ? 'unassessed' : 'needs_double_check'));
    const assessment = analysis.video_assessment;
    const trace = assessment?.policy_trace;
    const materialIds = assessment?.material_claim_ids ?? [];
    if (!trace || !materialIds.length || !analysis.claims?.length) return inconclusive();
    const claimsById = new Map(analysis.claims.map(claim => [claim.claim_id, claim]));
    const publicEvidence = id => {
      const proof = claimsById.get(id)?.assessment?.policy_trace;
      return !strictBadges || !proof || proof.public_evidence_verified === true ||
        (proof.public_evidence_verified == null && proof.policy_mode !== 'model' && proof.source_verification_enabled !== false);
    };
    // v0.6: the extension's visual_coverage flag is set when a progress update asks for visual context
    // and is never cleared, so a later re-analysis that no longer needs visuals stayed hidden forever.
    // The current analysis's own extraction decides when it reports visual context.
    const visualContext = analysis.extraction?.visual_context;
    const missingVisual = visualContext ? visualContext.needs_visual_context === true
      : record.visual_coverage?.material_missing === true;
    // v0.5: the backend's public badge decides; older responses fall back to the label.
    const badge = assessment.badge ?? ({ trusted: 'trusted', misinformation: 'misinformation' }[assessment.label] ?? 'none');
    // When the backend sends a badge, its code-owned verdict policy has already applied every gate
    // (source count, evidence mode, strictness). Re-checking public_evidence_verified here hid every
    // badge whenever source verification was off or POLICY_MODE=model.
    const backendBadge = typeof assessment.badge === 'string';
    const trusted = !missingVisual && badge === 'trusted' && analysis.status === 'completed' && (backendBadge ||
      (trace.trusted_eligible === true && assessment.main_message_assessed === true &&
      materialIds.every(id => claimsById.get(id)?.assessment?.label === 'supported' && publicEvidence(id))));
    const warning = ['misinformation', 'misleading'].includes(badge) && ['completed', 'partial'].includes(analysis.status) &&
      (backendBadge || (trace.misinformation_eligible === true && trace.contradicted_central_claim_ids?.some(id =>
        materialIds.includes(id) && claimsById.get(id)?.assessment?.label === 'contradicted' && publicEvidence(id))));
    if (!trusted && !warning) return inconclusive();
    const reasonCode = trusted ? 'central_claim_supported' : 'central_claim_contradicted';
    const extraCode = badge === 'misleading' ? 'conclusion_contradicted' : null;
    // Peripheral errors, outdated or unchecked claims stay visible in the details panel.
    const detailCodes = new Set([reasonCode, extraCode, 'secondary_claim_contradicted', 'time_sensitive'].filter(Boolean));
    const reasons = (assessment.reasons ?? []).filter(reason => detailCodes.has(reason.code) &&
      (reason.code !== reasonCode || reason.direct_match === true));
    const claimText = new Map(analysis.claims.map(claim => [claim.claim_id, claim.text]));
    const evidence = new Map(analysis.claims.flatMap(claim =>
      (claim.evidence ?? []).map(source => [source.evidence_id, source])));
    return {
      reasons: reasons.map(reason => ({
        explanation: reason.explanation,
        claims: (reason.claim_ids ?? []).map(id => claimText.get(id)).filter(Boolean),
        sources: (reason.evidence_ids ?? []).map(id => evidence.get(id)).filter(Boolean)
          .map(({ title, url }) => ({ title, url })),
      })),
      limitations: assessment.limitations ?? [],
      color: trusted ? 'green' : badge === 'misleading' ? 'orange' : 'red',
      text: strictBadges ? (trusted ? 'Trusted' : badge === 'misleading' ? 'Misleading' : 'Misinformation detected')
        : copy.finding(trusted ? 'trusted' : badge),
      explanation: assessment.rationale ?? assessment.reason ?? '',
    };
  }

  function currentVideo(doc, pageUrl, viewportHeight, covers) {
    const url = new URL(pageUrl);
    const detailId = idFromUrl(pageUrl, url.origin);
    if (detailId) return { id: detailId, state: 'open' };
    const candidates = [];
    const seenPlayers = new Set();
    for (const card of doc.querySelectorAll('[data-tiktrust-video-id], [data-e2e="recommend-list-item-container"], [data-e2e="feed-item"], [data-e2e="feed-video"]')) {
      const player = card.querySelector('video');
      if (player && seenPlayers.has(player)) continue;
      if (player) seenPlayers.add(player);
      const rect = (player || card).getBoundingClientRect();
      const visible = Math.min(rect.bottom, viewportHeight) - Math.max(rect.top, 0);
      if (visible <= 0 || !rect.height) continue;
      candidates.push({ card, player, visible, playing: Boolean(player && !player.paused && !player.ended) });
    }
    const playing = candidates.filter(candidate => candidate.playing);
    const visible = candidates.sort((a, b) => b.visible - a.visible);
    const current = playing.length === 1 ? playing[0]
      : playing.length === 0 && visible[0]?.visible !== visible[1]?.visible ? visible[0] : null;
    const description = current?.card.querySelector(descriptions);
    if (!current) return null;
    const state = current.playing ? 'playing' : 'in_view';
    const playerId = current.player?.closest?.('[id^="xgwrapper-"]')?.id?.match(/^xgwrapper-\d+-(\d{8,})$/)?.[1];
    if (playerId) return { id: playerId, state };
    const tagged = current.player?.closest?.('[data-tiktrust-video-id]')
      ?? current.card;
    const declared = tagged.getAttribute?.('data-tiktrust-video-id');
    const id = /^\d{8,}$/.test(declared ?? '') ? declared : description && owner(description, url.origin, covers);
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
