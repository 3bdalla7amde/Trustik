export { orderVideos } from '../core/video-order.js';

export function resolveCurrent(records, current) {
  if (!current || current.id || !current.creator || !current.caption) return current;
  const matches = records.filter(record =>
    record.metadata?.author_unique_id?.toLowerCase() === current.creator &&
    record.metadata?.description?.trim() === current.caption);
  return matches.length === 1 ? { ...current, id: matches[0].video_id, inferred: true } : current;
}
