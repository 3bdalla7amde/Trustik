// Per-tab page membership. Analysis history remains in the video store.
export function createFeedSessions(storage) {
  let sessions = {};
  // id -> rank, rebuilt lazily. Never persisted (it lives beside, not inside, the session object).
  const rankCache = new WeakMap();
  const ranks = session => {
    let map = rankCache.get(session);
    if (!map) {
      map = new Map();
      session.videos.forEach((id, index) => { if (!map.has(id)) map.set(id, index); });
      rankCache.set(session, map);
    }
    return map;
  };

  // Writes are coalesced: calls made while a write is in flight share ONE follow-up write that
  // carries the latest state, so a burst of feed batches costs two storage writes, not hundreds.
  let inflight = null;
  let again = false;
  function save() {
    if (inflight) {
      again = true;
      return inflight;
    }
    const run = (async () => {
      do {
        again = false;
        await storage.set({ feed_sessions: sessions }); // the storage API serialises synchronously
      } while (again);
    })();
    inflight = run.finally(() => { inflight = null; });
    return inflight;
  }

  return {
    async load() {
      const data = await storage.get('feed_sessions');
      sessions = data.feed_sessions ?? {};
    },
    async begin(tab, id) {
      sessions[tab] = { id, started_at: Date.now(), videos: [], network: {}, measured_videos: [] };
      await save();
    },
    async clear() {
      sessions = {};
      await save();
    },
    tabIds() {
      return Object.keys(sessions).map(Number).filter(Number.isInteger);
    },
    async shadow(tab, update) {
      const session = sessions[tab];
      if (!session) return;
      const previous = session.shadow_visits?.at(-1);
      const snapshot = update(previous);
      if (!snapshot || snapshot === previous) return;
      session.shadow_visits = [...(session.shadow_visits ?? []).slice(-63), snapshot];
      await save();
    },
    latest() {
      const [entry] = Object.entries(sessions).sort((a, b) => (b[1].started_at ?? 0) - (a[1].started_at ?? 0));
      return entry ? Number(entry[0]) : null;
    },
    summary(tab) {
      const session = sessions[tab];
      if (!session) return null;
      return {
        id: session.id, started_at: session.started_at ?? null,
        video_count: session.videos.length,
        measured_videos: session.measured_videos?.length ?? 0,
        network: { ...session.network },
        ...(session.shadow_visits ? { shadow_visits: session.shadow_visits } : {}),
      };
    },
    networkSession(videoId) {
      const entry = Object.entries(sessions)
        .filter(([, session]) => ranks(session).has(videoId))
        .sort((a, b) => (b[1].started_at ?? 0) - (a[1].started_at ?? 0))[0];
      return entry ? { tab: entry[0], id: entry[1].id, video_id: videoId } : null;
    },
    async recordNetwork(token, network) {
      const session = token && sessions[token.tab];
      if (!session || session.id !== token.id) return;
      session.network ??= {};
      for (const [key, value] of Object.entries(network)) {
        if (Number.isFinite(value)) session.network[key] = (session.network[key] ?? 0) + value;
      }
      session.network.analysis_runs = (session.network.analysis_runs ?? 0) + 1;
      if (!(session.measured_videos ?? []).includes(token.video_id)) {
        session.measured_videos = [...(session.measured_videos ?? []), token.video_id];
      }
      await save();
    },
    accepts(tab, id) { return !id || sessions[tab]?.id === id; },
    async add(tab, ids, positions = {}) {
      const session = sessions[tab];
      if (!session) return;
      session.positions = { ...session.positions, ...positions };
      session.videos = [...new Set([...session.videos, ...ids])].slice(-1000);
      session.videos.sort((a, b) => (session.positions[a] ?? Number.MAX_SAFE_INTEGER) - (session.positions[b] ?? Number.MAX_SAFE_INTEGER));
      // Positions of videos that fell out of the window are dead weight.
      const kept = new Set(session.videos);
      for (const id of Object.keys(session.positions)) if (!kept.has(id)) delete session.positions[id];
      rankCache.delete(session);
      await save();
    },
    order(tab) { return sessions[tab]?.videos ?? []; },
    includes(id) {
      const pages = Object.values(sessions);
      return !pages.length || pages.some(page => ranks(page).has(id));
    },
    rank(id) {
      let best = Number.MAX_SAFE_INTEGER;
      for (const page of Object.values(sessions)) {
        const rank = ranks(page).get(id);
        if (rank !== undefined && rank < best) best = rank;
      }
      return best;
    },
    filter(tab, records) {
      const session = sessions[tab];
      if (!session) return records;
      const map = ranks(session);
      return records.filter(record => map.has(record.video_id))
        .map(record => ({ ...record, feed_rank: map.get(record.video_id) + 1 }));
    },
  };
}
