// Detail-page-only display: URL identity is required; never infer feed identity.
(() => {
  if (window.__tiktrustPanel) return;
  window.__tiktrustPanel = true;
  const copy = globalThis.TikTrustAssessmentCopy;
  let currentId = null;
  let generation = 0;
  let host = null;
  let disclosure = null;
  let snapshot = '';
  const activeId = () => location.pathname.match(/^\/@[^/]+\/video\/(\d{8,})(?:\/|$)/)?.[1] || null;
  const node = (tag, text, className) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (className) n.className = className;
    return n;
  };
  const searchStatus = {
    reviews_found: 'Published reviews found',
    no_matching_review_found: 'No matching published review found',
    lookup_failed: 'Published review search failed',
    not_attempted: 'Published review search skipped',
  };

  function remove() {
    host?.remove();
    host = null;
    disclosure = null;
    snapshot = '';
  }

  function appendSource(list, address, title) {
    let url;
    try { url = new URL(address); } catch { return; }
    if (!['http:', 'https:'].includes(url.protocol)) return;
    const a = node('a', title || url.hostname);
    a.href = url.href;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    a.dir = 'auto';
    const item = node('li');
    item.append(a);
    list.append(item);
  }

  function render(record, id) {
    if (!record || record.video_id !== id || activeId() !== id) {
      remove();
      return;
    }
    const analysis = record.analysis?.video_id === id ? record.analysis : null;
    const transcript = record.transcript;
    const nextSnapshot = JSON.stringify([record.status, analysis, transcript?.source, transcript?.language, transcript?.completeness,
      record.auto_retry]);
    if (snapshot === nextSnapshot && host?.isConnected) return;
    const open = disclosure?.open ?? true;
    const focused = Boolean(host?.matches(':focus-within'));
    remove();
    snapshot = nextSnapshot;

    host = node('aside');
    host.setAttribute('aria-label', 'Trustik transcript assessment');
    host.style.cssText = 'position:fixed;inset-inline-end:12px;inset-block-end:12px;z-index:2147483646;inline-size:min(23rem,calc(100vw - 24px))';
    const root = host.attachShadow({ mode: 'closed' });
    const style = node('style', `
      :host{all:initial}
      details{box-sizing:border-box;font:.875rem/1.45 system-ui,sans-serif;background:#161616;color:#fff;
        border:1px solid #525252;border-radius:.75rem;max-block-size:min(55vh,28rem);overflow:auto;overscroll-behavior:contain}
      summary{cursor:pointer;padding:.75rem;font-weight:650}
      details[open] summary{border-block-end:1px solid #434343}
      section{padding:.75rem}
      h2,h3,p{margin:0;overflow-wrap:break-word}
      h2{font-size:1.0625rem;text-wrap:balance}
      h3{font-size:.875rem;margin-block-start:.75rem}
      p + p,h2 + p,h3 + p{margin-block-start:.375rem}
      .note{color:#bdbdbd}
      ul,ol{padding-inline-start:1.25rem;margin-block:.5rem}
      .claims > li + li{border-block-start:1px solid #434343;margin-block-start:.75rem;padding-block-start:.75rem}
      a{color:#25f4ee;overflow-wrap:anywhere;text-underline-offset:.15em}
      :focus-visible{outline:2px solid #25f4ee;outline-offset:-2px}
    `);
    disclosure = node('details');
    disclosure.open = open;
    const summary = node('summary', 'Trustik transcript assessment');
    const section = node('section');
    const assessment = analysis?.video_assessment;
    section.append(node('h2', assessment ? copy.finding(assessment.label, assessment) : copy.processing(record.status)));
    if (assessment) section.append(node('p', copy.scope, 'note'));
    if (analysis?.status === 'partial' && assessment) {
      section.append(node('p', ['Analysis incomplete.', copy.partialReason(analysis)].filter(Boolean).join(' '), 'note'));
    }
    // v0.6: a failed analysis says why, and whether Trustik will retry it by itself.
    if (analysis?.status === 'failed') {
      const why = node('p', copy.errorReason(analysis.error));
      why.dir = 'auto';
      section.append(why);
    }
    const retrying = copy.retryNote(record);
    if (retrying && analysis?.status === 'failed') section.append(node('p', retrying, 'note'));
    if (analysis?.mock) section.append(node('p', 'Synthetic test result.', 'note'));
    const rationale = assessment?.rationale ?? assessment?.reason;
    if (rationale) {
      const reason = node('p', rationale);
      reason.dir = 'auto';
      section.append(reason);
    }
    if (analysis?.claims?.length) {
      section.append(node('h3', 'Claims and sources'));
      const claims = node('ol', null, 'claims');
      for (const claim of analysis.claims) {
        const item = node('li');
        const statement = node('p', claim.text);
        statement.dir = 'auto';
        item.append(statement);
        if (claim.assessment?.label) item.append(node('p', claim.assessment.label.replaceAll('_', ' '), 'note'));
        if (claim.assessment?.rationale) {
          const explanation = node('p', claim.assessment.rationale);
          explanation.dir = 'auto';
          item.append(explanation);
        }
        const search = searchStatus[claim.fact_check?.state];
        if (search) item.append(node('p', search, 'note'));
        const sources = node('ul');
        for (const review of claim.fact_check?.reviews ?? []) {
          appendSource(sources, review.url, [review.publisher, review.textual_rating].filter(Boolean).join(' · '));
        }
        for (const source of claim.evidence ?? []) {
          if (source.relevance === 'relevant') appendSource(sources, source.url, source.title);
        }
        if (sources.childElementCount) item.append(sources);
        claims.append(item);
      }
      section.append(claims);
    }
    const limitations = new Set([...(analysis?.uncertainty_notes ?? []), ...(assessment?.limitations ?? [])]);
    if (limitations.size) {
      const list = node('ul');
      for (const text of limitations) {
        const item = node('li', text);
        item.dir = 'auto';
        list.append(item);
      }
      section.append(node('h3', 'Limitations'), list);
    }
    if (transcript) {
      section.append(node('p', `Transcript source · ${transcript.source.replaceAll('_', ' ')} · ${transcript.language} · ${transcript.completeness}`, 'note'));
    }
    disclosure.append(summary, section);
    root.append(style, disclosure);
    (document.body || document.documentElement).append(host);
    if (focused) summary.focus({ preventScroll: true });
  }

  async function refresh() {
    const id = activeId();
    if (id !== currentId) {
      currentId = id;
      generation++;
      remove();
    }
    if (!id) return;
    const token = ++generation;
    try {
      const result = await chrome.runtime.sendMessage({ type: 'GET_VIDEO', v: 1, video_id: id });
      if (token === generation && id === activeId()) render(result?.video, id);
    } catch { /* Extension reload or missing background; next refresh can recover. */ }
  }

  chrome.runtime.onMessage.addListener(msg => { if (msg?.type === 'VIDEOS_CHANGED' && msg.v === 1) refresh(); });
  setInterval(() => { if (document.visibilityState !== 'hidden') refresh(); }, 10000);
  refresh();
})();
