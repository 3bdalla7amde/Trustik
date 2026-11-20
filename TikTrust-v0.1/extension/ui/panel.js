// Detail-page-only display: URL identity is required; never infer feed identity.
(() => {
  if (window.__tiktrustPanel) return;
  window.__tiktrustPanel = true;
  let currentId = null;
  let generation = 0;
  let host = null;
  const activeId = () => location.pathname.match(/^\/@[^/]+\/video\/(\d{8,})(?:\/|$)/)?.[1] || null;
  const node = (tag, text) => { const n = document.createElement(tag); if (text != null) n.textContent = text; return n; };
  function remove() { if (host) host.remove(); host = null; }
  function render(record, id) {
    remove();
    if (!record || record.video_id !== id || activeId() !== id) return;
    host = node('aside');
    host.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:2147483646;width:min(340px,90vw)';
    const root = host.attachShadow({mode:'closed'});
    const style = node('style', ':host{all:initial}section{font:14px system-ui;background:#fff;color:#18202b;border:1px solid #8b98aa;border-radius:12px;padding:14px;box-shadow:0 4px 18px #0004;max-height:50vh;overflow:auto}h2{font-size:16px;margin:0 0 8px}p{margin:6px 0;overflow-wrap:anywhere}a{color:#174fa1}ul{padding-inline-start:20px}');
    const section = node('section');
    section.setAttribute('aria-label', 'TikTrust transcript assessment');
    section.setAttribute('dir', 'auto');
    section.append(node('h2','TikTrust'),node('p',`Video ${id}`),node('p',`Processing: ${record.analysis?.status || record.status}`));
    const analysis = record.analysis;
    if (analysis?.mock) section.append(node('p', 'Synthetic test result'));
    if (analysis?.video_assessment) {
      const assessment = analysis.video_assessment;
      section.append(node('p', `Transcript assessment: ${assessment.label}`),node('p', assessment.rationale ?? assessment.reason));
    }
    for (const note of analysis?.uncertainty_notes || []) section.append(node('p',note));
    for (const claim of analysis?.claims || []) {
      section.append(node('p',claim.text));
      const fc = claim.fact_check;
      if (fc) section.append(node('p',`Fact-check search: ${fc.state}`));
      for (const review of fc?.reviews || []) {
        try {
          const url = new URL(review.url);
          if (!['http:','https:'].includes(url.protocol)) continue;
          const a = node('a',`${review.publisher}: ${review.textual_rating}`);
          a.href = url.href; a.target = '_blank'; a.rel = 'noopener noreferrer';
          section.append(a);
        } catch { /* Invalid provider link is not displayed. */ }
      }
    }
    if (record.transcript) section.append(node('p',`Source: ${record.transcript.source}, ${record.transcript.language}; transcript ${record.transcript.completeness}.`));
    root.append(style,section);
    (document.body || document.documentElement).append(host);
  }
  async function refresh() {
    const id = activeId();
    if (id !== currentId) { currentId = id; generation++; remove(); }
    if (!id) return;
    const token = ++generation;
    try {
      const result = await chrome.runtime.sendMessage({type:'GET_VIDEO',v:1,video_id:id});
      if (token === generation && id === activeId()) render(result?.video,id);
    } catch { /* Extension reload or missing background; next refresh can recover. */ }
  }
  chrome.runtime.onMessage.addListener(msg => { if (msg?.type === 'VIDEOS_CHANGED' && msg.v === 1) refresh(); });
  setInterval(() => { if (document.visibilityState !== 'hidden') refresh(); }, 10000); // changes are pushed; this is a safety net
  refresh();
})();
