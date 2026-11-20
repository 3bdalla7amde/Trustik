import test from 'node:test';
import assert from 'node:assert/strict';
import { createFeedSessions } from '../core/feed-session.js';
import { FakeStorage } from './_helpers.js';

test('page refresh resets only the refreshed tab and survives worker restart', async () => {
  const storage = new FakeStorage();
  const pages = createFeedSessions(storage);
  await pages.load();
  await pages.begin(1, 'first');
  await pages.add(1, ['a', 'b']);
  await pages.begin(2, 'other');
  await pages.add(2, ['c']);
  await pages.begin(1, 'refreshed');
  assert.equal(pages.accepts(1, 'first'), false);
  assert.equal(pages.includes('a'), false);
  assert.equal(pages.includes('c'), true);
  await pages.add(1, ['d']);
  const loaded = createFeedSessions(storage);
  await loaded.load();
  assert.deepEqual(loaded.filter(1, ['a','c','d'].map(video_id => ({ video_id }))), [{video_id:'d',feed_rank:1}]);
});


test('session data persists, resets on page refresh, and ignores an old run finishing late', async () => {
  const storage = new FakeStorage();
  const pages = createFeedSessions(storage);
  await pages.load();
  await pages.begin(1, 'first');
  await pages.add(1, ['a']);
  const first = pages.networkSession('a');
  await pages.recordNetwork(first, { sent_bytes: 100, received_bytes: 200, requests: 2, poll_requests: 1 });
  await pages.recordNetwork(first, { sent_bytes: 50, received_bytes: 80, requests: 1 });
  const restarted = createFeedSessions(storage);
  await restarted.load();
  assert.equal(restarted.summary(1).network.sent_bytes, 150);
  assert.equal(restarted.summary(1).network.analysis_runs, 2);
  assert.equal(restarted.summary(1).measured_videos, 1);
  await restarted.begin(1, 'second');
  await restarted.add(1, ['a']);
  await restarted.recordNetwork(first, { sent_bytes: 999 });
  assert.deepEqual(restarted.summary(1).network, {});
  await restarted.recordNetwork(restarted.networkSession('a'), { sent_bytes: 20, received_bytes: 30 });
  assert.equal(restarted.summary(1).network.sent_bytes, 20);
  assert.equal(restarted.summary(1).network.received_bytes, 30);
});
