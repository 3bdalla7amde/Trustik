export function createMediaClient(getSettings) {
  return async function extract(mode, blob, signal) {
    const { mediaUrl, mediaToken } = getSettings();
    const unavailable = { status: 'unavailable' };
    try {
      const base = new URL(mediaUrl);
      if (base.protocol !== 'http:' || base.hostname !== '127.0.0.1' ||
          base.username || base.password || !base.port || typeof mediaToken !== 'string' || mediaToken.length < 24) return unavailable;
      const response = await fetch(new URL('/v1/local-media/' + mode, base), {
        method: 'POST', body: blob, signal, credentials: 'omit', redirect: 'error',
        headers: { 'Content-Type': 'application/octet-stream', Authorization: 'Bearer ' + mediaToken },
      });
      if (!response.ok) return unavailable;
      const result = await response.json();
      return result?.status === 'ok' && typeof result.text === 'string' ? result : unavailable;
    } catch {
      signal.throwIfAborted();
      return unavailable;
    }
  };
}
