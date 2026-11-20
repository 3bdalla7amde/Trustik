// Parse caption files (WebVTT or TikTok-style JSON) into cues. Ported from the v2.1.0 collector.
function tsToSec(s) {
  const parts = s.trim().replace(',', '.').split(':').map(Number);
  let sec = 0;
  for (const p of parts) sec = sec * 60 + (isNaN(p) ? 0 : p);
  return sec;
}

export function parseVTT(text) {
  const cues = [];
  for (const block of text.replace(/\r/g, '').split(/\n{2,}/)) {
    const lines = block.split('\n');
    const i = lines.findIndex((l) => l.includes('-->'));
    if (i < 0) continue;
    const [a, b] = lines[i].split('-->');
    const t = lines
      .slice(i + 1)
      .join(' ')
      .replace(/<[^>]+>/g, '')
      .replace(/&amp;/g, '&')
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/\s+/g, ' ')
      .trim();
    if (t) cues.push({ start: tsToSec(a), end: tsToSec(b.trim().split(/\s+/)[0]), text: t });
  }
  return cues;
}

export function parseJSONCaptions(obj) {
  const arr = obj.utterances || obj.captions || obj.sentences || [];
  return arr
    .map((u) => ({
      start: (u.start_time ?? u.startTime ?? u.start ?? 0) / 1000,
      end: (u.end_time ?? u.endTime ?? u.end ?? 0) / 1000,
      text: String(u.text || '').trim(),
    }))
    .filter((c) => c.text);
}

export function parseTranscript(raw) {
  const trimmed = String(raw).trim().replace(/^\uFEFF/, '');
  let cues;
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    let obj = JSON.parse(trimmed);
    if (Array.isArray(obj)) obj = { utterances: obj };
    cues = parseJSONCaptions(obj);
  } else {
    cues = parseVTT(trimmed);
  }
  // Collapse consecutive duplicates (rolling captions).
  const out = [];
  for (const c of cues) {
    const prev = out[out.length - 1];
    if (prev && prev.text === c.text) {
      prev.end = c.end;
      continue;
    }
    out.push(c);
  }
  return out;
}
