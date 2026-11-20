export function orderVideos(records) {
  return [...records].sort((a, b) => {
    if (Number.isFinite(a.feed_rank) && Number.isFinite(b.feed_rank)) return a.feed_rank - b.feed_rank;
    const ap = a.provenance?.[0];
    const bp = b.provenance?.[0];
    const time = (ap?.received_at ?? a.timings.discovered_at) - (bp?.received_at ?? b.timings.discovered_at);
    if (time) return time;
    const batch = (ap?.batch_id ?? '').localeCompare(bp?.batch_id ?? '', undefined, { numeric: true });
    return batch || (ap?.item_index ?? 0) - (bp?.item_index ?? 0);
  });
}
