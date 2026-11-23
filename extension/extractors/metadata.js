// Metadata extractor. Most metadata arrives with the feed item and is stored at discovery.
// This extractor normalises it (adds hashtags found in the description when the feed gave none)
// and marks metadata_ready. It exists as the simplest example of the extractor interface.
export const metadataExtractor = {
  id: 'metadata',
  version: '1',
  capability: 'metadata',
  runtime: 'worker',
  maxConcurrent: 50,
  async run(video) {
    const m = video.metadata || {};
    const hashtags = Array.isArray(m.hashtags) ? [...m.hashtags] : [];
    for (const match of String(m.description || '').matchAll(/#([\p{L}\p{N}_]+)/gu)) {
      if (!hashtags.includes(match[1])) hashtags.push(match[1]);
    }
    return { outcome: 'ok', metadata: { hashtags: hashtags.slice(0, 50) } };
  },
};
