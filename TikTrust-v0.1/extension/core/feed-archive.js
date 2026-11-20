function waitForDownload(downloads, id) {
  return new Promise((resolve, reject) => {
    function finish(error) {
      clearTimeout(timer);
      downloads.onChanged.removeListener(onChanged);
      if (error) reject(error);
      else resolve();
    }
    function observe(state) {
      if (state === 'complete') finish();
      if (state === 'interrupted') finish(new Error('The feed download was interrupted.'));
    }
    function onChanged(delta) {
      if (delta.id === id) observe(delta.state?.current);
    }
    const timer = setTimeout(() => finish(new Error('The feed download did not finish.')), 30000);
    downloads.onChanged.addListener(onChanged);
    // Small downloads may finish before the listener is attached.
    downloads.search({ id }).then(([item]) => observe(item?.state), finish);
  });
}

async function saveJson(downloads, filename, records) {
  const url = 'data:application/json;charset=utf-8,' + encodeURIComponent(JSON.stringify(records, null, 2));
  const id = await downloads.download({ url, filename, conflictAction: 'uniquify', saveAs: false });
  await waitForDownload(downloads, id);
}

// Work still in flight after this long is archived as it stands. Waiting for a full analysis round
// trip (minutes, with retries) kept the whole feed frozen and the Refresh button hanging.
export const IDLE_WAIT_MS = 8000;

export async function refreshFeed({ pipeline, store, downloads, sessions = null, idleWaitMs = IDLE_WAIT_MS }) {
  await pipeline.idle(idleWaitMs);
  await store.flush();
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  const oldFeed = `TikTrust/Archive/feed-${stamp}.json`;
  const newFeed = `TikTrust/Feeds/feed-${stamp}.json`;
  await saveJson(downloads, oldFeed, store.all());
  await saveJson(downloads, newFeed, []);
  pipeline.reset?.(); // abandon in-flight work before the store is wiped
  await store.clearAll();
  await sessions?.clear(); // old tabs' membership must not leak into the new feed
  return { oldFeed, newFeed };
}
