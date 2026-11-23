import test from 'node:test';
import assert from 'node:assert/strict';
import { shadowVisit } from '../core/shadow-scheduler.js';
import { FakeStorage } from './_helpers.js';
const settings = { analysisConcurrency: 1, videoConcurrency: 2, enableSpeculativeGemini: false };
const records = ['11111111','22222222','33333333','44444444'].map((video_id, i) => ({
  video_id,
  status: ['completed', 'discovered', 'analysis_queued', 'no_transcript'][i],
  analysis: i === 0 ? { status: 'completed' } : null,
  timings: i === 0 ? { analyze_round_trip_ms: 6000 } : {},
}));
const arrive = (state, index, timestamp, options = settings, busy = 0) => shadowVisit(state, records,
  { video_id: records[index]?.video_id ?? null, timestamp_ms: timestamp, video_duration_ms: null }, options, busy);

test('cold start, duplicate arrival, skip, revisit and quota-limited speculation', () => {
  const first = arrive(null, 0, 100);
  assert.deepEqual(first.shadow_analysis_ids, []);
  assert.equal(arrive(first, 0, 120), first);
  const second = arrive(first, 1, 600);
  assert.deepEqual(second.dwell_ms, [500]);
  assert.deepEqual(second.shadow_extraction_ids, ['22222222']);
  assert.deepEqual(second.shadow_analysis_ids, []);
  const speculative = { ...settings, enableSpeculativeGemini: true };
  assert.deepEqual(arrive(first, 1, 600, speculative).shadow_analysis_ids, ['33333333']);
  assert.deepEqual(arrive(first, 1, 600, speculative, 1).shadow_analysis_ids, []);
  assert.equal(arrive(second, 0, 500), second);
  const hidden = arrive(second, -1, 900);
  assert.deepEqual(hidden.shadow_extraction_ids, []);
  assert.deepEqual(arrive(hidden, 0, 15000).dwell_ms, [500,300]);
});

test('worker gates observations, keeps bounded snapshots, and isolates replacement sessions', async t => {
  const storage = new FakeStorage();
  let listener;
  t.mock.method(globalThis, 'fetch', async () => assert.fail('shadow mode must not call a provider'));
  globalThis.chrome = {
    storage: { local: storage },
    runtime: {
      getManifest: () => ({ version: '0.1.0' }),
      onMessage: { addListener(fn) { listener = fn; } },
      sendMessage: async () => {},
    },
  };
  t.after(async () => {
    await new Promise(resolve => setTimeout(resolve, 160));
    delete globalThis.chrome;
  });
  await import('../background.js');
  const call = (type, fields, id = 7) => new Promise(resolve =>
    listener({ type, v: 1, ...fields }, { tab: { id } }, resolve));
  const visit = (timestamp_ms, video_id = null, session_id = 'first', tab) =>
    call('SHADOW_VISIT', { session_id, video_id, timestamp_ms }, tab);

  await call('PAGE_SESSION', { session_id: 'first' });
  assert.equal((await visit(1)).ok, false);
  await call('SET_SETTINGS', { patch: { enableAdaptiveScheduler: true } });
  assert.equal((await visit(1, '11111111')).ok, false);
  assert.equal((await visit(1, null, 'first', 8)).ok, false);
  const item = {
    video_id: '11111111',
    provenance: { feed_type: 'for_you', item_index: 0, batch_size: 1, received_at: Date.now() },
  };
  assert.equal((await call('DISCOVERED', { session_id: 'first', items: [item] })).created, 1);
  for (let i = 1; i <= 65; i++) {
    assert.equal((await visit(i, i % 2 ? item.video_id : null)).ok, true);
  }
  const { session } = await call('LIST_VIDEOS');
  assert.equal(session.shadow_visits.length, 64);
  assert.equal(session.shadow_visits.at(-1).visit_generation, 65);
  assert.deepEqual(storage.data.feed_sessions[7].shadow_visits, session.shadow_visits);

  await call('PAGE_SESSION', { session_id: 'replacement' });
  assert.equal((await visit(66)).ok, false);
  assert.equal((await call('LIST_VIDEOS')).session.shadow_visits, undefined);
  await call('SET_SETTINGS', { patch: { schedulerShadowMode: false } });
  assert.equal((await visit(1, null, 'replacement')).ok, false);
});
