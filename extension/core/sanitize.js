// The background never trusts content-script messages (page scripts can spoof them).
// Returns a clean item or null.
const FEED_TYPES = ['for_you', 'following', 'profile'];

const str = (v, max) => (typeof v === 'string' ? v.slice(0, max) : '');
const nonNegInt = (v) => (Number.isInteger(v) && v >= 0 ? v : null);
export const publicationTime = (value, observedAt = Date.now()) =>
  Number.isSafeInteger(value) && value > 0 && value <= 253402300799 && value <= Math.floor(observedAt / 1000)
    ? value : null;

export function sanitizeDiscovered(item) {
  if (!item || typeof item !== 'object') return null;
  if (typeof item.video_id !== 'string' || !/^\d{8,}$/.test(item.video_id)) return null;

  const p = item.provenance;
  if (!p || typeof p !== 'object' || !FEED_TYPES.includes(p.feed_type)) return null;
  const itemIndex = nonNegInt(p.item_index);
  const batchSize = nonNegInt(p.batch_size);
  const receivedAt = nonNegInt(p.received_at);
  if (itemIndex == null || !batchSize || receivedAt == null) return null;

  const m = item.metadata && typeof item.metadata === 'object' ? item.metadata : {};
  const now = Date.now();
  const publishedAt = publicationTime(m.create_time, Math.min(receivedAt, now));
  const statsCapturedAt = Number.isSafeInteger(receivedAt) && receivedAt > 0 && receivedAt <= now
    ? receivedAt : null;
  const viewCount = statsCapturedAt !== null && Number.isSafeInteger(m.view_count) && m.view_count >= 0
    ? m.view_count : null;
  const hashtags = Array.isArray(m.hashtags) ? m.hashtags.filter((h) => typeof h === 'string').slice(0, 50).map((h) => h.slice(0, 100)) : [];
  const captionTracks = (Array.isArray(m.caption_tracks) ? m.caption_tracks : [])
    .filter((t) => t && typeof t === 'object')
    .slice(0, 20)
    .map((t) => ({ language: str(t.language, 40) || 'unknown', source: str(t.source, 40), format: str(t.format, 40) }));

  const trackUrls = (Array.isArray(item.track_urls) ? item.track_urls : [])
    .filter((t) => t && typeof t === 'object' && typeof t.url === 'string' && t.url.startsWith('https://'))
    .slice(0, 20)
    .map((t) => ({ language: str(t.language, 40) || 'unknown', source: str(t.source, 40), format: str(t.format, 40), url: t.url.slice(0, 4000) }));

  const author = str(m.author_unique_id, 100);
  return {
    video_id: item.video_id,
    url: `https://www.tiktok.com/@${author || '_'}/video/${item.video_id}`,
    metadata: {
      description: str(m.description, 4000),
      ...(str(m.title, 4000).trim() ? { title: str(m.title, 4000).trim() } : {}),
      author_unique_id: author,
      hashtags,
      create_time: publishedAt ?? 0,
      published_at: publishedAt,
      view_count: viewCount,
      stats_captured_at: viewCount === null ? null : statsCapturedAt,
      caption_tracks: captionTracks,
    },
    track_urls: trackUrls,
    provenance: {
      ...(nonNegInt(p.feed_index) != null ? { feed_index: p.feed_index } : {}),
      feed_type: p.feed_type,
      endpoint: str(p.endpoint, 200),
      batch_id: str(p.batch_id, 100),
      item_index: itemIndex,
      batch_size: batchSize,
      received_at: receivedAt,
    },
  };
}
