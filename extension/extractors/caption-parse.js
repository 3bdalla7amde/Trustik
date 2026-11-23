// Parse caption files (WebVTT or TikTok-style JSON) into cues. Ported from the v2.1.0 collector.
function tsToSec(s) {
  const parts = s.trim().replace(',', '.').split(':').map(Number);
  let sec = 0;
  for (const p of parts) sec = sec * 60 + (isNaN(p) ? 0 : p);
  return sec;
}

const VTT_TIME = /^(?:\d{2,}:)?[0-5]\d:[0-5]\d[.,]\d{3}$/;

export function parseVTT(text, inspection = { complete: true }) {
  const cues = [];
  const normalized = text.replace(/\r\n?/g, '\n');
  inspection.complete = /^WEBVTT(?:[ \t\n]|$)/.test(normalized);
  for (const block of normalized.split(/\n(?:[ \t]*\n)+/)) {
    const lines = block.split('\n');
    if (!block.trim() || /^(?:NOTE|STYLE|REGION)(?:[ \t]|$)/.test(lines[0])) continue;
    const i = lines.findIndex((l) => l.includes('-->'));
    const header = /^WEBVTT(?:[ \t]|$)/.test(lines[0]);
    if (header && i < 0) continue;
    if (i < 0) {
      inspection.complete = false;
      continue;
    }
    const [a, b] = lines[i].split('-->');
    const endTime = b.trim().split(/\s+/)[0];
    const t = lines
      .slice(i + 1)
      .join(' ')
      .replace(/<[^>]+>/g, '')
      .replace(/&amp;/g, '&')
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/\s+/g, ' ')
      .trim();
    const start = tsToSec(a);
    const end = tsToSec(endTime);
    if (header || i > 1 || !t || !VTT_TIME.test(a.trim()) || !VTT_TIME.test(endTime) || end <= start) {
      inspection.complete = false;
    }
    if (t) cues.push({ start, end, text: t });
  }
  return cues;
}

function cueMilliseconds(value) {
  if (typeof value !== 'number' && !(typeof value === 'string' && /^\d+(?:\.\d+)?$/.test(value))) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

export function parseJSONCaptions(obj, inspection = { complete: true }) {
  const arr = obj.utterances || obj.captions || obj.sentences || [];
  return arr.flatMap((u) => {
    const start = cueMilliseconds(u?.start_time ?? u?.startTime ?? u?.start);
    const end = cueMilliseconds(u?.end_time ?? u?.endTime ?? u?.end);
    const text = typeof u?.text === 'string' ? u.text.trim() : '';
    if (!text || start === null || end === null || end <= start) inspection.complete = false;
    return text ? [{ start: (start ?? 0) / 1000, end: (end ?? 0) / 1000, text }] : [];
  });
}

export function parseTranscript(raw, inspection = { complete: true }) {
  const trimmed = String(raw).trim().replace(/^\uFEFF/, '');
  let cues;
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    let obj = JSON.parse(trimmed);
    if (Array.isArray(obj)) obj = { utterances: obj };
    cues = parseJSONCaptions(obj, inspection);
  } else {
    cues = parseVTT(trimmed, inspection);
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
