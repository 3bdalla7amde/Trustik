// Analyzer client: one video, one transcript, one request (contract #/$defs/AnalyzeRequest).
// Never throws: any failure becomes a status:"failed" response so the pipeline always ends in a defined state.
import { realClock } from '../core/clock.js';

export const CONTRACT_VERSION = '0.2.0-draft';
export const MAX_TRANSCRIPT_CHARS = 20000; // contract placeholder, to be measured
const STATUSES = ['completed', 'no_checkable_claims', 'partial', 'failed'];
export const FACT_CHECK_STATES = ['reviews_found', 'no_matching_review_found', 'lookup_failed', 'not_attempted'];

// Returns null if the response is acceptable for this request, else a short reason.
// Stops a response for another video/request ever being attached to this record.
export function checkResponse(res, req) {
  if (!res || typeof res !== 'object') return 'not_an_object';
  if (![CONTRACT_VERSION, '0.1.0-draft', '0.2.0-provisional'].includes(res.contract_version)) return 'unsupported_contract_version';
  if (res.request_id !== req.request_id) return 'request_id_mismatch';
  if (res.video_id !== req.video_id) return 'video_id_mismatch';
  if (!STATUSES.includes(res.status)) return 'bad_status';
  if (!Array.isArray(res.claims)) return 'bad_claims';
  if (!res.server_timings || typeof res.server_timings.total_ms !== 'number') return 'missing_server_timings';
  for (const c of res.claims) {
    if (!c || typeof c.claim_id !== 'string' || typeof c.text !== 'string') return 'bad_claim';
    const fc = c.fact_check;
    if (!fc || !FACT_CHECK_STATES.includes(fc.state) || !Array.isArray(fc.reviews)) return 'bad_fact_check_state';
  }
  return null;
}

const defaultId = () => globalThis.crypto?.randomUUID?.() ?? `req_${Date.now()}_${Math.random().toString(36).slice(2)}`;

export function createAnalyzer({ getSettings, fetchImpl = (...a) => fetch(...a), clock = realClock, extensionVersion = '0.1.1', newId = defaultId, getNetworkSession = () => null, onNetwork = async () => {}, onProgress = () => {}, retryDelayMs = 20000, sleepImpl = ms => new Promise(resolve => setTimeout(resolve, ms)) }) {
  const enabled = () => {
    const s = getSettings();
    return !!(s.enabled && s.backendUrl);
  };

  function buildRequest(rec) {
    const s = getSettings();
    let text = rec.transcript.text;
    let completeness = rec.transcript.completeness;
    if (text.length > MAX_TRANSCRIPT_CHARS) {
      text = text.slice(0, MAX_TRANSCRIPT_CHARS);
      completeness = 'truncated';
    }
    const req = {
      contract_version: CONTRACT_VERSION,
      request_id: newId(),
      video_id: rec.video_id,
      transcript: { text, language: rec.transcript.language, source: rec.transcript.source, completeness },
      options: { max_claims: s.maxClaims, deadline_ms: s.analyzeDeadlineMs },
      client: { extension_version: extensionVersion },
    };
    if (rec.metadata?.description) req.context = { description: rec.metadata.description.slice(0, 4000) };
    if (rec.timings.marks.transcript_ready != null) req.client.time_to_transcript_ms = rec.timings.marks.transcript_ready;
    return req;
  }

  const failure = (req, message, retryable, code = 'internal', retryAfterMs) => ({
    contract_version: CONTRACT_VERSION,
    request_id: req.request_id,
    video_id: req.video_id,
    status: 'failed',
    claims: [],
    // total_ms 0: this failure was produced by the client, not the server.
    server_timings: { total_ms: 0 },
    error: { code, message: `client: ${message}`, retryable, ...(retryAfterMs != null ? { retry_after_ms: retryAfterMs } : {}) },
  });

  async function analyzeOnce(rec) {
    const s = getSettings();
    const req = buildRequest(rec);
    const session = getNetworkSession(rec.video_id);
    const url = s.backendUrl.replace(/\/+$/, '') + '/v1/analyze';
    const network = {
      sent_bytes: 0, received_bytes: 0, requests: 0, responses: 0,
      poll_requests: 0, incomplete_requests: 0,
    };
    const encoder = new TextEncoder();
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), s.analyzeDeadlineMs * 2 + 35000);
    async function fetchTimed(endpoint, init) {
      const call = new AbortController();
      const abort = () => call.abort();
      ac.signal.addEventListener('abort', abort, { once: true });
      if (ac.signal.aborted) call.abort();
      const timeout = setTimeout(() => call.abort(), 25000);
      network.requests++;
      if (endpoint.includes('/v1/jobs/')) network.poll_requests++;
      network.sent_bytes += encoder.encode(init.body ?? '').byteLength;
      try {
        const response = await fetchImpl(endpoint, { ...init, signal: call.signal });
        const bytes = await response.arrayBuffer();
        network.received_bytes += bytes.byteLength;
        network.responses++;
        const text = new TextDecoder().decode(bytes);
        return {
          status: response.status, ok: response.ok,
          text: async () => text,
          json: async () => JSON.parse(text),
        };
      } catch (error) {
        network.incomplete_requests++;
        throw error;
      }
      finally {
        clearTimeout(timeout);
        ac.signal.removeEventListener('abort', abort);
      }
    }
    try {
      let res = await fetchTimed(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-TikTrust-Async': '1' },
        body: JSON.stringify(req),
        credentials: 'omit',
        signal: ac.signal,
      });
      if (res.status === 202) {
        const pending = await res.json();
        if (!/^[a-f0-9]{32}$/.test(pending.job_id ?? '') || pending.video_id !== req.video_id || pending.request_id !== req.request_id) {
          return failure(req, 'invalid analysis job', false);
        }
        let pollDelay = Math.min(5000, Math.max(250, Number(pending.poll_after_ms) || 1000));
        let pollFailures = 0;
        for (;;) {
          await sleepImpl(pollDelay);
          if (ac.signal.aborted) return failure(req, 'analysis job timed out', true, 'timeout');
          try {
            res = await fetchTimed(s.backendUrl.replace(/\/+$/, '') + '/v1/jobs/' + pending.job_id, { credentials: 'omit' });
            pollFailures = 0;
          } catch (error) {
            // One dropped poll must not throw away a job the backend is still working on.
            if (ac.signal.aborted || ++pollFailures > 2) throw error;
            continue;
          }
          if (res.status !== 202) break;
          const update = await res.json();
          pollDelay = Math.min(5000, Math.max(250, Number(update.poll_after_ms) || pollDelay));
          if (update.progress) onProgress(rec, update.progress);
        }
      }
      const raw = await res.text();
      let body = null;
      try { body = JSON.parse(raw); } catch (_) { /* handled below */ }
      // A contract-shaped body is passed through, including backend errors on non-2xx statuses.
      if (body && typeof body === 'object' && checkResponse(body, req) === null) return body;
      if (!res.ok) return failure(req, `HTTP ${res.status}`, res.status === 429 || res.status >= 500);
      return failure(req, `contract violation: ${body ? checkResponse(body, req) : 'invalid_json'}`, false);
    } catch (e) {
      if (e && e.name === 'AbortError') return failure(req, 'request timed out', true, 'timeout');
      return failure(req, String((e && e.message) || e), true);
    } finally {
      clearTimeout(timer);
      const previous = rec.timings.backend_network ?? {};
      rec.timings.backend_network = Object.fromEntries(
        Object.entries(network).map(([key, value]) => [key, (previous[key] ?? 0) + value]),
      );
      rec.timings.backend_network.analysis_runs = (previous.analysis_runs ?? 0) + 1;
      try { await onNetwork(session, network); } catch { /* The analysis result remains available if telemetry persistence fails. */ }
    }
  }

  async function analyze(rec) {
    try {
      let result = await analyzeOnce(rec);
      const backendRetried = (result.telemetry?.retry_count ?? 0) > 0;
      if (result.status === 'failed' && result.error?.retryable && !backendRetried && enabled()) {
        onProgress(rec, { phase: 'retry_wait', retry_at: Date.now() + retryDelayMs, retry_count: 1 });
        await sleepImpl(retryDelayMs);
        if (enabled()) {
          onProgress(rec, { phase: 'retrying', retry_count: 1 });
          result = await analyzeOnce(rec);
          result.client_retry_count = 1;
        }
      }
      return result;
    } finally {
      onProgress(rec, null);
    }
  }

  return { analyze, buildRequest, enabled };
}
