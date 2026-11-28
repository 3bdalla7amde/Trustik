// native_captions: fetches the creator/platform caption file TikTok exposes for the video.
// This is the cheap first provider of the transcript capability.
import { parseTranscript } from './caption-parse.js';

// UNVERIFIED host list: caption CDN hostnames were not confirmed against live traffic.
// A caption URL on any other host fails fast with reason host_not_allowed:<host>, so the real
// hosts show up in the debug popup. Add them here AND to manifest host_permissions.
export const ALLOWED_CAPTION_HOST_SUFFIXES = ['tiktok.com', 'tiktokcdn.com', 'tiktokcdn-us.com', 'tiktokv.com'];

export function hostAllowed(hostname, suffixes = ALLOWED_CAPTION_HOST_SUFFIXES) {
  const h = String(hostname).toLowerCase();
  return suffixes.some((s) => h === s || h.endsWith('.' + s));
}

// Policy: if preferredLanguages is set, only a matching track is acceptable (otherwise null,
// never a silent wrong-language pick). With no preference, prefer a track whose source is not
// machine translation. ASSUMPTION: TikTok marks machine translations with source 'MT'.
export function pickTrack(tracks, preferredLanguages = []) {
  if (!tracks.length) return null;
  if (preferredLanguages.length) {
    for (const p of preferredLanguages) {
      const m = tracks.find((t) => String(t.language).toLowerCase().includes(String(p).toLowerCase()));
      if (m) return m;
    }
    return null;
  }
  return tracks.find((t) => !/^mt$/i.test(t.source || '')) || tracks[0];
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException('aborted', 'AbortError'));
    const t = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => { clearTimeout(t); reject(new DOMException('aborted', 'AbortError')); }, { once: true });
  });
}

export function createNativeCaptions({ fetchImpl = (...a) => fetch(...a), sleepImpl = sleep, hostSuffixes = ALLOWED_CAPTION_HOST_SUFFIXES, maxAttempts = 3, baseBackoffMs = 500 } = {}) {
  // Shared across videos so a 429 slows every worker down, not just one.
  let cooldownUntil = 0;
  const now = () => Date.now();

  async function download(url, signal) {
    let lastErr = null;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const wait = cooldownUntil - now();
      if (wait > 0) await sleepImpl(wait, signal);
      try {
        const res = await fetchImpl(url, { credentials: 'omit', redirect: 'follow', signal });
        if (res.status === 403) return { error: 'http_403' }; // often an expired URL; never retried
        if (res.status === 429 || res.status >= 500) {
          const ra = Number(res.headers?.get?.('Retry-After'));
          const delay = Math.max(baseBackoffMs * 2 ** attempt, Number.isFinite(ra) && ra >= 0 ? ra * 1000 : 0);
          cooldownUntil = Math.max(cooldownUntil, now() + delay);
          lastErr = `http_${res.status}`;
          continue;
        }
        if (!res.ok) return { error: `http_${res.status}` };
        return { text: await res.text(), partial: res.status === 206 || Boolean(res.headers?.get?.('Content-Range')) };
      } catch (e) {
        if (e && e.name === 'AbortError') throw e;
        lastErr = 'network_error';
        cooldownUntil = Math.max(cooldownUntil, now() + baseBackoffMs * 2 ** attempt);
      }
    }
    return { error: lastErr || 'failed' };
  }

  return {
    id: 'native_captions',
    version: '2',
    capability: 'transcript',
    runtime: 'worker',
    maxConcurrent: 6,
    async run(video, ctx) {
      if (!(video.metadata?.caption_tracks || []).length) return { outcome: 'none', reason: 'no_caption_track' };
      const urls = ctx.getUrls();
      if (!urls.length) return { outcome: 'none', reason: 'caption_urls_unavailable' };
      const track = pickTrack(urls, ctx.getSettings().preferredLanguages || []);
      if (!track) return { outcome: 'none', reason: 'unsupported_language' };

      let host;
      try {
        host = new URL(track.url).hostname;
      } catch (_) {
        return { outcome: 'failed', reason: 'bad_url' };
      }
      if (!hostAllowed(host, hostSuffixes)) return { outcome: 'failed', reason: `host_not_allowed:${host}` };

      const dl = await download(track.url, ctx.signal);
      if (dl.error) return { outcome: 'failed', reason: dl.error };
      const inspection = { complete: true };
      let cues;
      try {
        cues = parseTranscript(dl.text, inspection);
      } catch (_) {
        return { outcome: 'failed', reason: 'caption_parse_error' };
      }
      if (!cues.length) return { outcome: 'none', reason: 'caption_empty' };
      const completeness = dl.partial ? 'truncated' : inspection.complete ? 'complete' : 'unknown';
      return {
        outcome: 'ok',
        transcript: { text: cues.map((c) => c.text).join(' '), language: track.language, source: 'native_captions', completeness },
      };
    },
  };
}
