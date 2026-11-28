// Media URLs live in worker memory only. The allowed CDN suffixes already appear in the manifest.
const CDN_SUFFIXES = ['tiktokcdn.com', 'tiktokcdn-us.com', 'tiktokv.com'];
const MAX_SLIDES = 30;
const MAX_IMAGE_BYTES = 3 * 1024 * 1024;
const MAX_TEXT = 20000;

function permittedUrl(raw) {
  if (typeof raw !== 'string' || raw.length > 4000) return null;
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      CDN_SUFFIXES.some(domain => url.hostname === domain || url.hostname.endsWith('.' + domain)) ? url.href : null;
  } catch { return null; }
}

export function createMediaRefs(now = Date.now) {
  const entries = new Map();
  return {
    remember(videoId, raw) {
      if (!raw || !/^\d{8,32}$/.test(videoId)) return null;
      const slideCount = Number.isSafeInteger(raw.slideCount) && raw.slideCount > 0 ? raw.slideCount : 0;
      const videoUrl = permittedUrl(raw.videoUrl);
      if (!slideCount && !videoUrl) return null;
      const slides = (Array.isArray(raw.slides) ? raw.slides : []).slice(0, Math.min(slideCount, MAX_SLIDES))
        .map((s, index) => ({ index, url: s?.index === index ? permittedUrl(s?.url) : null }));
      const refs = { videoId, kind: slideCount ? 'photo_carousel' : 'video', videoUrl, slides, slideCount,
        durationMs: Number.isSafeInteger(raw.durationMs) && raw.durationMs > 0 ? raw.durationMs : null };
      entries.delete(videoId);
      if (entries.size >= 64) entries.delete(entries.keys().next().value);
      entries.set(videoId, { refs, expires: now() + 120000 });
      return refs;
    },
    get(videoId) {
      const entry = entries.get(videoId);
      if (entry?.expires > now()) return entry.refs;
      entries.delete(videoId);
      return null;
    },
    clear: () => entries.clear(),
  };
}

export async function readMediaBytes(url, signal, limit, fetchImpl = fetch) {
  if (!permittedUrl(url)) throw new Error('media_host_unavailable');
  const response = await fetchImpl(url, { signal, credentials: 'omit', redirect: 'error', referrerPolicy: 'no-referrer' });
  const reader = response.body?.getReader();
  if (!reader) throw new Error('media_unavailable');
  let done = false;
  try {
    if (!response.ok || response.status === 206 || Number(response.headers.get('Content-Length')) > limit) {
      throw new Error('media_unavailable');
    }
    const chunks = [];
    let total = 0;
    while (true) {
      signal.throwIfAborted();
      const part = await reader.read();
      if (part.done) { done = true; break; }
      total += part.value.byteLength;
      if (total > limit) throw new Error('media_too_large');
      chunks.push(part.value);
    }
    if (!total) throw new Error('media_empty');
    return new Blob(chunks, { type: response.headers.get('Content-Type') || '' });
  } finally {
    if (!done) await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

// Inspect dimensions before decoding a remote image. Unsupported encodings degrade per slide.
export function imageDimensions(bytes) {
  const view = new DataView(bytes);
  if (view.byteLength < 24) return null;
  if (view.getUint32(0) === 0x89504e47 && view.getUint32(4) === 0x0d0a1a0a && view.getUint32(12) === 0x49484452) {
    return [view.getUint32(16), view.getUint32(20)];
  }
  if (view.getUint16(0) !== 0xffd8) return null;
  for (let p = 2; p + 9 < view.byteLength && view.getUint8(p) === 255;) {
    const tag = view.getUint8(p + 1);
    if ([0xc0, 0xc1, 0xc2].includes(tag)) return [view.getUint16(p + 7), view.getUint16(p + 5)];
    if (tag === 0xda || tag === 0xd9) break;
    const size = view.getUint16(p + 2);
    if (size < 2) break;
    p += size + 2;
  }
  return null;
}

async function browserDetect(blob) {
  const size = imageDimensions(await blob.arrayBuffer());
  if (!size || !size.every(n => n > 0 && n <= 8192) || size[0] * size[1] > 8000000) throw new Error('image_bounds');
  const bitmap = await createImageBitmap(blob);
  try { return (await new TextDetector().detect(bitmap)).map(row => row.rawValue).join('\n'); }
  finally { bitmap.close(); }
}

export async function readOrderedSlides({ videoId, refs, signal, detect, fetchImpl = fetch }) {
  if (!refs || refs.videoId !== videoId || refs.kind !== 'photo_carousel') return { outcome: 'none', reason: 'ocr_frames_unavailable' };
  if (!detect) return { outcome: 'none', reason: 'ocr_engine_unavailable' };
  const pages = [];
  const seen = new Map();
  const parts = [];
  let chars = 0;
  let truncated = false;
  for (const { index, url } of refs.slides) {
    signal.throwIfAborted();
    if (chars >= MAX_TEXT) { truncated = true; break; }
    if (url && seen.has(url)) { pages.push({ index, status: 'duplicate', first_index: seen.get(url) }); continue; }
    try {
      const blob = await readMediaBytes(url, signal, MAX_IMAGE_BYTES, fetchImpl);
      const result = await detect(blob, signal);
      const raw = typeof result === "string" ? result : result?.text;
      signal.throwIfAborted();
      if (typeof raw !== 'string') throw new Error('bad_ocr_output');
      const text = raw.trim();
      const limit = MAX_TEXT - chars - (parts.length ? 1 : 0);
      if (text) {
        if (text.length > limit || result?.completeness === 'truncated') truncated = true;
        const line = text.slice(0, limit);
        if (line) { chars += line.length + (parts.length ? 1 : 0); parts.push(line); }
      }
      seen.set(url, index);
      pages.push({ index, status: text ? 'ok' : 'empty', ...(text ? { text: text.slice(0, limit) } : {}), ...(result?.model ? { model: result.model } : {}) });
    } catch {
      signal.throwIfAborted();
      pages.push({ index, status: 'unavailable' });
    }
  }
  if (!parts.length) return { outcome: 'none', reason: 'ocr_no_usable_text' };
  const incomplete = truncated || pages.length !== refs.slideCount || pages.some(p => p.status === 'unavailable');
  return { outcome: 'ok', transcript: { text: parts.join('\n'), source: 'ocr', language: 'und', completeness: incomplete ? 'truncated' : 'complete' },
    payload: { method: 'ordered_original_slides', slide_count: refs.slideCount, pages } };
}

export function createLocalMediaProviders({ getRefs, transcribe = null,
  detect = typeof globalThis.TextDetector === 'function' && typeof globalThis.createImageBitmap === 'function' ? browserDetect : null,
  fetchImpl = fetch, extractMedia = null }) {
  const readVideo = (refs, signal) => readMediaBytes(refs.videoUrl, signal, 16 * 1024 * 1024, fetchImpl);
  const localDetect = mode => extractMedia ? async (blob, signal) => {
    const result = await extractMedia(mode, blob, signal);
    if (result.status !== 'ok') throw new Error('ocr_unavailable');
    return result;
  } : detect;
  const asr = transcribe ?? (extractMedia && (async (refs, signal) =>
    extractMedia('asr', await readVideo(refs, signal), signal)));
  return [
    { id: 'local_asr', capability: 'transcript', runtime: 'worker', version: '1', maxConcurrent: 1,
      async run(video, ctx) {
        const refs = getRefs(video.video_id);
        if (!refs || refs.videoId !== video.video_id || !refs.videoUrl) return { outcome: 'none', reason: 'audio_unavailable' };
        if (refs.kind === 'photo_carousel') return { outcome: 'none', reason: 'no_audio' };
        if (!asr) return { outcome: 'none', reason: 'local_asr_unavailable' };
        let result;
        try { result = await asr(refs, ctx.signal); }
        catch {
          ctx.signal.throwIfAborted();
          return { outcome: 'none', reason: 'audio_unavailable' };
        }
        if (result?.status === 'unavailable') return { outcome: 'none', reason: 'local_asr_unavailable' };
        if (typeof result?.text !== 'string' || !result.text.trim()) return { outcome: 'none', reason: 'no_usable_speech' };
        const text = result.text.trim();
        const { detected_language, language_probability, routed_model, model_dir, routing_fallback, quality_flags } = result;
        const routing = routed_model === 'en' || routed_model === 'ar'
          ? { detected_language, language_probability, routed_model, model_dir, routing_fallback, quality_flags } : {};
        return { outcome: 'ok', transcript: { text: text.slice(0, MAX_TEXT), source: 'asr',
          language: /^[A-Za-z0-9-]{1,64}$/.test(result.language || '') ? result.language : 'und',
          completeness: text.length > MAX_TEXT || result.completeness === 'truncated' ? 'truncated'
            : result.completeness === 'complete' ? 'complete' : 'unknown',
          ...routing }, payload: { method: 'local_asr', model: result.model, segments: result.segments } };
      } },
    { id: 'local_ocr', capability: 'transcript', runtime: 'worker', version: '1', maxConcurrent: 1,
      async run(video, ctx) {
        const refs = getRefs(video.video_id);
        if (!refs?.videoUrl || refs.kind === 'photo_carousel') {
          return readOrderedSlides({ videoId: video.video_id, refs, signal: ctx.signal,
            detect: localDetect(ctx.optionalVisual ? 'visual-slide' : 'slide'), fetchImpl });
        }
        if (!extractMedia) return { outcome: 'none', reason: 'ocr_engine_unavailable' };
        try {
          const result = await extractMedia('frames', await readVideo(refs, ctx.signal), ctx.signal);
          if (!result.text?.trim()) return { outcome: 'none', reason: 'ocr_no_usable_text' };
          return { outcome: 'ok', transcript: { text: result.text, source: 'ocr', language: 'und',
            completeness: 'unknown' }, payload: { method: 'sampled_frames', model: result.model, frames: result.frames } };
        } catch {
          ctx.signal.throwIfAborted();
          return { outcome: 'none', reason: 'ocr_frames_unavailable' };
        }
      },
    },
  ];
}
