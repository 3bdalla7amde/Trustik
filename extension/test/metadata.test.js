import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { sanitizeDiscovered } from '../core/sanitize.js';
import { createAnalyzer, MAX_TRANSCRIPT_CHARS } from '../analysis/client.js';
import { makeStack, rawItem } from './_helpers.js';

const published = 1600000000;
const received = 1600001234000;
const { unwrapItem } = globalThis.TTFeedCore;

function discovery(fields, receivedAt = received, batch = 'fixture') {
  const item = unwrapItem({ ...rawItem(1, { tracks: false }), createTime: undefined, ...fields }, 0);
  return sanitizeDiscovered({
    video_id: item.id, metadata: item,
    provenance: { feed_type: 'for_you', batch_id: batch, batch_size: 1, item_index: 0, received_at: receivedAt },
  });
}

test('feed metadata captures UTC seconds and a measured zero view count', () => {
  const record = discovery({ createTime: String(published), statsV2: { playCount: '0' } });
  assert.equal(record.metadata.create_time, published);
  assert.equal(record.metadata.published_at, published);
  assert.equal(record.metadata.view_count, 0);
  assert.equal(record.metadata.stats_captured_at, received);
  assert.equal(discovery({ create_time: published, statistics: { play_count: 24 } }).metadata.view_count, 24);
  assert.equal(discovery({ stats: { playCount: 8 } }).metadata.view_count, 8);
});

test('missing and invalid feed values are explicitly unknown', () => {
  for (const fields of [
    {}, { createTime: 0, stats: { diggCount: 99 } },
    { createTime: published * 1000, stats: { playCount: '1.4M' } },
    { createTime: true, stats: { playCount: true } },
    { createTime: -1, stats: { playCount: -1 } },
    { createTime: received / 1000 + 5, statsV2: { playCount: '9007199254740993' } },
  ]) {
    const { metadata } = discovery(fields);
    assert.equal(metadata.create_time, 0);
    assert.equal(metadata.published_at, null);
    assert.equal(metadata.view_count, null);
    assert.equal(metadata.stats_captured_at, null);
  }
  assert.equal(discovery({ stats: { playCount: 21 } }, 0).metadata.stats_captured_at, null);
  const future = Date.now() + 60_000;
  const forged = discovery({ createTime: Math.floor(future / 1000), stats: { playCount: 5 } }, future).metadata;
  assert.equal(forged.published_at, null);
  assert.equal(forged.view_count, null);
});

test('repeat delivery keeps the latest observed stats without duplicating the job', async () => {
  const stack = await makeStack();
  const original = discovery({});
  assert.deepEqual(stack.pipeline.ingest([original]), { created: 1, merged: 0 });
  for (const [seconds, count, batch] of [[20, 5, 'new'], [10, 3, 'late-old'], [30, undefined, 'missing']]) {
    const next = discovery({ createTime: published, stats: { playCount: count } }, received + seconds * 1000, batch);
    assert.deepEqual(stack.pipeline.ingest([next]), { created: 0, merged: 1 });
  }
  await stack.pipeline.idle();
  const record = stack.pipeline.getVideo(original.video_id);
  assert.equal(record.metadata.published_at, published);
  assert.equal(record.metadata.view_count, 5);
  assert.equal(record.metadata.stats_captured_at, received + 20_000);
  assert.equal(record.provenance.length, 4);
});

test('analysis uses old or new publication metadata and keeps views out of the request', () => {
  const client = createAnalyzer({ getSettings: () => ({}) });
  const record = {
    video_id: rawItem(1).id, timings: { marks: {} },
    metadata: { create_time: published - 1, published_at: published, view_count: 8, stats_captured_at: received },
    transcript: { text: 'Caption text.', language: 'en', source: 'native_captions' },
  };
  const modern = client.buildRequest(record);
  assert.deepEqual(modern.context, { published_at_unix: published });
  assert.equal(modern.transcript.completeness, 'unknown');
  record.metadata.published_at = null;
  assert.equal(client.buildRequest(record).context.published_at_unix, published - 1);
  record.metadata.create_time = published * 1000;
  assert.equal(client.buildRequest(record).context, undefined);
  record.transcript.text = 'a'.repeat(MAX_TRANSCRIPT_CHARS - 1) + '🎬rest';
  const truncated = client.buildRequest(record);
  assert.equal(truncated.transcript.completeness, 'truncated');
  assert.equal(truncated.transcript.text, 'a'.repeat(MAX_TRANSCRIPT_CHARS - 1));
});
