// Settings with an in-memory cache so hot paths read them synchronously.
// Defaults for deadlines and concurrency are PLACEHOLDERS, not measured values.
export const DEFAULT_SETTINGS = {
  enabled: true,
  enableDashboardEvents: false,
  enableMultimodalFallback: false,
  enableAdaptiveScheduler: false,
  schedulerShadowMode: true,
  enableVisualEnrichment: false,
  enableSpeculativeGemini: false,
  backendUrl: '', // empty = analysis disabled; the pipeline stops at "transcript_ready"
  preferredLanguages: [],
  maxClaims: 5,
  analyzeDeadlineMs: 45000, // Async jobs use short polling requests.
  videoConcurrency: 4, // bounded parallel feed jobs; configurable for slower environments
  analysisConcurrency: 1, // concurrent backend claim extractions, with up to twice as many total jobs in flight
};

const clamp = (v, lo, hi, d) => (Number.isFinite(v) ? Math.min(hi, Math.max(lo, v)) : d);

export function sanitizeSettings(s) {
  const out = { ...DEFAULT_SETTINGS, ...(s || {}) };
  out.enabled = out.enabled !== false;
  for (const key of ['enableDashboardEvents', 'enableMultimodalFallback', 'enableAdaptiveScheduler', 'enableVisualEnrichment', 'enableSpeculativeGemini']) {
    out[key] = out[key] === true;
  }
  out.schedulerShadowMode = out.schedulerShadowMode !== false;
  out.backendUrl = typeof out.backendUrl === 'string' && /^https?:\/\//i.test(out.backendUrl.trim()) ? out.backendUrl.trim() : '';
  out.preferredLanguages = Array.isArray(out.preferredLanguages)
    ? out.preferredLanguages.filter((x) => typeof x === 'string' && x.trim()).map((x) => x.trim()).slice(0, 10)
    : [];
  out.maxClaims = Math.round(clamp(out.maxClaims, 1, 20, DEFAULT_SETTINGS.maxClaims));
  out.analyzeDeadlineMs = Math.round(clamp(out.analyzeDeadlineMs, 500, 60000, DEFAULT_SETTINGS.analyzeDeadlineMs));
  out.videoConcurrency = Math.round(clamp(out.videoConcurrency, 1, 16, DEFAULT_SETTINGS.videoConcurrency));
  out.analysisConcurrency = Math.round(clamp(out.analysisConcurrency, 1, 4, DEFAULT_SETTINGS.analysisConcurrency));
  return out;
}

export function createSettings(storage) {
  let cache = sanitizeSettings();
  return {
    async load() {
      const { settings } = await storage.get('settings');
      // Older versions persisted earlier deadline defaults with other settings.
      if ([6000, 20000, 28000].includes(settings?.analyzeDeadlineMs)) {
        settings.analyzeDeadlineMs = DEFAULT_SETTINGS.analyzeDeadlineMs;
        await storage.set({ settings });
      }
      cache = sanitizeSettings(settings);
      return cache;
    },
    get: () => cache,
    async set(patch) {
      cache = sanitizeSettings({ ...cache, ...(patch || {}) });
      await storage.set({ settings: cache });
      return cache;
    },
  };
}
