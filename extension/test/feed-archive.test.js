import test from 'node:test';
import assert from 'node:assert/strict';
import { refreshFeed } from '../core/feed-archive.js';

function setup(states) {
  const operations = [];
  const records = [{ video_id: '7000000000000000001' }];
  let nextId = 0;
  return {
    operations,
    pipeline: { async idle() { operations.push('idle'); } },
    store: {
      async flush() { operations.push('flush'); },
      all: () => records,
      async clearAll() { operations.push('clear'); },
    },
    downloads: {
      onChanged: { addListener() {}, removeListener() {} },
      async download({ filename, url }) {
        operations.push({ filename, data: JSON.parse(decodeURIComponent(url.split(',', 2)[1])) });
        return nextId++;
      },
      async search({ id }) { return [{ state: states[id] }]; },
    },
  };
}

test('Refresh archives the saved feed and creates a fresh file before clearing records', async () => {
  const setupData = setup(['complete', 'complete']);
  await refreshFeed(setupData);
  const [idle, flush, archive, fresh, clear] = setupData.operations;
  assert.equal(idle, 'idle');
  assert.equal(flush, 'flush');
  assert.match(archive.filename, /^TikTrust\/Archive\//);
  assert.deepEqual(archive.data, [{ video_id: '7000000000000000001' }]);
  assert.match(fresh.filename, /^TikTrust\/Feeds\//);
  assert.deepEqual(fresh.data, []);
  assert.equal(clear, 'clear');
});

test('Refresh preserves active records if either download is interrupted', async () => {
  for (const states of [['interrupted'], ['complete', 'interrupted']]) {
    const setupData = setup(states);
    await assert.rejects(refreshFeed(setupData), /interrupted/);
    assert.equal(setupData.operations.includes('clear'), false);
  }
});
