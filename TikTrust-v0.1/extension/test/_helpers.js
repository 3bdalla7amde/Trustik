// Shared test helpers. All data here is SYNTHETIC.
import { createStore } from '../core/store.js';
import { createRegistry } from '../core/registry.js';
import { createPipeline } from '../core/pipeline.js';
import { createSettings } from '../core/settings.js';
import { sanitizeDiscovered } from '../core/sanitize.js';
import { metadataExtractor } from '../extractors/metadata.js';
import { createNativeCaptions } from '../extractors/native-captions.js';
import { createAnalyzer } from '../analysis/client.js';

export class FakeStorage {
  constructor() { this.data = {}; }
  async get(keys) {
    if (keys == null) return structuredClone(this.data);
    const list = Array.isArray(keys) ? keys : [keys];
    const out = {};
    for (const k of list) if (k in this.data) out[k] = structuredClone(this.data[k]);
    return out;
  }
  async set(obj) { for (const [k, v] of Object.entries(obj)) this.data[k] = structuredClone(v); }
  async remove(keys) { for (const k of Array.isArray(keys) ? keys : [keys]) delete this.data[k]; }
}

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export const VTT = 'WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello example world.\n\n00:00:02.000 --> 00:00:04.000\nSecond line here.\n';

export function rawItem(n, { tracks = true, author = 'example_user', wrapper = false } = {}) {
  const id = String(7000000000000000000n + BigInt(n));
  const item = {
    id,
    desc: `synthetic video ${n} #example`,
    createTime: 1760000000 + n,
    author: { uniqueId: author, nickname: 'Example' },
    video: { subtitleInfos: tracks ? [{ LanguageCodeName: 'eng-US', Source: 'ASR', Format: 'webvtt', Url: `https://v16.tiktokcdn.com/cap/${id}.vtt` }] : [] },
    textExtra: [{ hashtagName: 'example' }],
  };
  return wrapper ? { itemStruct: item } : item;
}

// A feed response with `n` primary items plus decoys that must NOT be collected.
export function feedResponse(n, { start = 1 } = {}) {
  const itemList = [];
  for (let i = 0; i < n; i++) itemList.push(rawItem(start + i));
  return {
    itemList,
    related: [rawItem(900), rawItem(901)], // sibling list that must be ignored
    extra: { nested: { itemList: [rawItem(902)] } }, // nested list that must be ignored
    cursor: '1',
  };
}

export function discovered(items, { feed_type = 'for_you', batch_id = 'for_you:1:1', receivedAt = Date.now() } = {}) {
  return items
    .map((it, i) =>
      sanitizeDiscovered({
        video_id: it.id,
        url: 'x',
        metadata: { description: it.description, author_unique_id: it.author_unique_id, hashtags: it.hashtags, create_time: it.create_time, caption_tracks: it.tracks.map((t) => ({ language: t.language, source: t.source, format: t.format })) },
        track_urls: it.tracks,
        provenance: { feed_type, endpoint: '/api/recommend/item_list/', batch_id, item_index: it.index ?? i, batch_size: items.length, received_at: receivedAt },
      })
    )
    .filter(Boolean);
}

// A contract-shaped analyze response for `req` (synthetic).
export function mockResponse(req, over = {}) {
  return {
    contract_version: '0.1.0-draft',
    request_id: req.request_id,
    video_id: req.video_id,
    status: 'completed',
    claims: [],
    server_timings: { total_ms: 5 },
    ...over,
  };
}

export async function makeStack({ fetchImpl, analyzerFetch, backendUrl = '', storage = new FakeStorage(), extraExtractors = [], plan, captionOpts = {}, settingsPatch = {}, resume = false } = {}) {
  const settings = createSettings(storage);
  await settings.load();
  if (backendUrl || Object.keys(settingsPatch).length) await settings.set({ backendUrl, ...settingsPatch });
  const store = createStore({ storage, flushMs: 5 });
  await store.load();
  const registry = createRegistry()
    .register(metadataExtractor)
    .register(createNativeCaptions({ fetchImpl: fetchImpl || (async () => new Response(VTT)), sleepImpl: async () => {}, baseBackoffMs: 1, ...captionOpts }));
  for (const e of extraExtractors) registry.register(e);
  const analyzer = createAnalyzer({
    sleepImpl: async () => {},
    getSettings: settings.get,
    fetchImpl: analyzerFetch || (async (_u, i) => new Response(JSON.stringify(mockResponse(JSON.parse(i.body))), { status: 200 })),
  });
  const pipeline = createPipeline({ store, registry, plan, analyzer, getSettings: settings.get });
  if (resume) pipeline.resume();
  return { pipeline, store, storage, settings, registry };
}
