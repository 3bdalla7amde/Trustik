import '../ui/assessment-copy.js';
// Analyzer client: one video, one transcript, one request (contract #/$defs/AnalyzeRequest).
// Never throws: any failure becomes a status:"failed" response so the pipeline always ends in a defined state.
import { realClock } from '../core/clock.js';
import { publicationTime } from '../core/sanitize.js';

export const CONTRACT_VERSION = '0.3.0-draft';
export const MAX_TRANSCRIPT_CHARS = 20000; // contract placeholder, to be measured
const STATUSES = ['completed', 'no_checkable_claims', 'partial', 'failed'];
export const FACT_CHECK_STATES = ['reviews_found', 'no_matching_review_found', 'lookup_failed', 'not_attempted'];

// Returns null if the response is acceptable for this request, else a short reason.
// Stops a response for another video/request ever being attached to this record.
export function checkResponse(res, req) {
  if (!res || typeof res !== 'object') return 'not_an_object';
  if (res.contract_version !== (req.contract_version ?? CONTRACT_VERSION)) return 'unsupported_contract_version';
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

function sleep(ms, signal) {
  return new Promise(resolve => {
    const finish = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', finish);
      resolve();
    };
    const timer = setTimeout(finish, ms);
    if (signal?.aborted) finish();
    else signal?.addEventListener('abort', finish, { once: true });
  });
}

export function createAnalyzer({ getSettings, fetchImpl = (...a) => fetch(...a), clock = realClock, extensionVersion = '0.1.1', newId = defaultId, getNetworkSession = () => null, onNetwork = async () => {}, onProgress = () => {}, retryDelayMs = 10000, sleepImpl = sleep }) {
  const enabled = () => {
    const s = getSettings();
    return !!(s.enabled && s.backendUrl);
  };

  function buildRequest(rec) {
    const s = getSettings();
    let text = rec.transcript.text;
    let completeness = ['complete', 'truncated', 'unknown'].includes(rec.transcript.completeness)
      ? rec.transcript.completeness : 'unknown';
    if (text.length > MAX_TRANSCRIPT_CHARS) {
      const cut = text.codePointAt(MAX_TRANSCRIPT_CHARS - 1) > 0xFFFF ? MAX_TRANSCRIPT_CHARS - 1 : MAX_TRANSCRIPT_CHARS;
      text = text.slice(0, cut);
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
    const publishedAt = publicationTime(rec.metadata?.published_at) ?? publicationTime(rec.metadata?.create_time);
    if (publishedAt !== null) {
      req.context ??= {};
      req.context.published_at_unix = publishedAt;
    }
    if (rec.timings.marks.transcript_ready != null) req.client.time_to_transcript_ms = rec.timings.marks.transcript_ready;
    return req;
  }

  const failure = (req, message, retryable, code, category) => ({
    contract_version: CONTRACT_VERSION,
    request_id: req.request_id,
    video_id: req.video_id,
    status: 'failed',
    claims: [],
    // total_ms 0: this failure was produced by the client, not the server.
    server_timings: { total_ms: 0 },
    error: { code, category, message: `client: ${message}`, retryable },
  });

  async function analyzeOnce(rec, session, reportProgress, visitSignal, onDashboardStage) {
    const s = getSettings();
    const req = buildRequest(rec);
    const url = s.backendUrl.replace(/\/+$/, '') + '/v1/analyze';
    const network = {
      sent_bytes: 0, received_bytes: 0, requests: 0, responses: 0,
      poll_requests: 0, incomplete_requests: 0,
    };
    const encoder = new TextEncoder();
    const decoder = new TextDecoder('utf-8', { fatal: true });
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), s.analyzeDeadlineMs * 2 + 35000);
    let skipRequest;
    let observingDashboard = false;
    async function fetchTimed(endpoint, init, pollSignal) {
      const call = new AbortController();
      const abort = () => call.abort();
      ac.signal.addEventListener('abort', abort, { once: true });
      pollSignal?.addEventListener('abort', abort, { once: true });
      if (ac.signal.aborted || pollSignal?.aborted) call.abort();
      const timeout = setTimeout(() => call.abort(), 25000);
      network.requests++;
      if (endpoint.includes('/v1/jobs/')) network.poll_requests++;
      network.sent_bytes += encoder.encode(init.body ?? '').byteLength;
      try {
        const headers = { ...init.headers };
        if (session?.id) headers['X-TikTrust-Session'] = session.id;
        const response = await fetchImpl(endpoint, { ...init, headers, signal: call.signal });
        const bytes = await response.arrayBuffer();
        network.received_bytes += bytes.byteLength;
        network.responses++;
        return {
          status: response.status, ok: response.ok,
          json() {
            try {
              return JSON.parse(decoder.decode(bytes));
            } catch {
              return null;
            }
          },
        };
      } catch (error) {
        network.incomplete_requests++;
        throw error;
      }
      finally {
        clearTimeout(timeout);
        ac.signal.removeEventListener('abort', abort);
        pollSignal?.removeEventListener('abort', abort);
      }
    }
    try {
      let res = await fetchTimed(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-TikTrust-Async': '1',
          ...(onDashboardStage ? { 'X-TikTrust-Dashboard': '1' } : {}),
          ...(s.enableVisualEnrichment && rec.transcript.source !== 'ocr' ? { 'X-TikTrust-Visual': '1' } : {}) },
        body: JSON.stringify(req),
        credentials: 'omit',
        signal: ac.signal,
      });
      if (res.status === 202) {
        const pending = res.json();
        if (!/^[a-f0-9]{32}$/.test(pending?.job_id ?? '') || pending.video_id !== req.video_id || pending.request_id !== req.request_id) {
          return failure(req, 'invalid analysis job', false, 'invalid_response', 'validation');
        }
        const jobUrl = s.backendUrl.replace(/\/+$/, '') + '/v1/jobs/' + pending.job_id;
        if (onDashboardStage) {
          // Observation continues independently when the normal poll is cancelled by a visit change.
          observingDashboard = true;
          void observeDashboard(jobUrl, session, onDashboardStage, s.analyzeDeadlineMs);
        }
        let wake;
        const abort = () => {
          if (session?.id) {
            const query = new URLSearchParams({ video_id: req.video_id, request_id: req.request_id });
            skipRequest = fetchTimed(jobUrl + '/skip?' + query, { method: 'POST', credentials: 'omit' }).catch(() => {});
          }
          wake?.();
        };
        if (visitSignal?.aborted) abort();
        else visitSignal?.addEventListener('abort', abort, { once: true });
        const duringVisit = async work => {
          if (!visitSignal) return work();
          if (visitSignal.aborted) return;
          try {
            return await Promise.race([new Promise(resolve => { wake = resolve; }), work()]);
          } finally {
            wake = undefined;
          }
        };
        const skipped = () => failure(req, 'visit ended', false, 'visit_skipped', 'transport');
        try {
          let pollDelay = Math.min(5000, Math.max(250, Number(pending.poll_after_ms) || 1000));
          if (pending.progress && !visitSignal?.aborted) reportProgress(pending.progress);
          let pollFailures = 0;
          for (;;) {
            await duringVisit(() => sleepImpl(pollDelay, visitSignal));
            if (visitSignal?.aborted) return skipped();
            if (ac.signal.aborted) return failure(req, 'analysis job timed out', true, 'timeout', 'transport');
            try {
              res = await duringVisit(() => fetchTimed(jobUrl, { credentials: 'omit' }, visitSignal));
              if (visitSignal?.aborted) return skipped();
              pollFailures = 0;
            } catch (error) {
              // One dropped poll must not throw away a job the backend is still working on.
              if (ac.signal.aborted || ++pollFailures > 2) throw error;
              continue;
            }
            if (res.status !== 202) break;
            const update = res.json();
            if (update?.job_id !== pending.job_id) {
              return failure(req, 'invalid analysis job update', false, 'invalid_response', 'validation');
            }
            pollDelay = Math.min(5000, Math.max(250, Number(update.poll_after_ms) || pollDelay));
            if (update.progress) reportProgress(update.progress);
          }
        } finally {
          visitSignal?.removeEventListener('abort', abort);
        }
      }
      const body = res.json();
      // A contract-shaped body is passed through, including backend errors on non-2xx statuses.
      if (body && (res.ok || body.status === 'failed') && checkResponse(body, req) === null) return body;
      if (res.status === 429) return failure(req, 'HTTP 429', true, 'rate_limited', 'rate_limit');
      if (!res.ok) return failure(req, `HTTP ${res.status}`, res.status >= 500, 'http_error', 'http');
      return failure(req, `contract violation: ${body === null ? 'invalid_json' : checkResponse(body, req)}`,
        false, 'invalid_response', 'validation');
    } catch (e) {
      if (e?.name === 'AbortError' || e?.name === 'TimeoutError') {
        return failure(req, 'request timed out', true, 'timeout', 'transport');
      }
      return failure(req, String(e?.message || e), true, 'transport_error', 'transport');
    } finally {
      clearTimeout(timer);
      const finishNetwork = async () => {
        const previous = rec.timings.backend_network ?? {};
        rec.timings.backend_network = Object.fromEntries(
          Object.entries(network).map(([key, value]) => [key, (previous[key] ?? 0) + value]),
        );
        rec.timings.backend_network.analysis_runs = (previous.analysis_runs ?? 0) + 1;
        try { await onNetwork(session, network); } catch { /* The analysis result remains available if telemetry persistence fails. */ }
      };
      if (!observingDashboard) onDashboardStage?.(null, null);
      if (skipRequest) void skipRequest.then(finishNetwork);
      else await finishNetwork();
    }
  }

  async function observeDashboard(jobUrl, session, report, deadline) {
    const signal = AbortSignal.timeout(deadline * 2 + 35000);
    let cursor = 0;
    let clockOffsetMs;
    const epoch = () => performance.timeOrigin + performance.now();
    try {
      while (!signal.aborted && getSettings().enableDashboardEvents) {
        const sent = epoch();
        const response = await fetchImpl(jobUrl + '/dashboard?cursor=' + cursor, {
          credentials: 'omit', signal,
          headers: session?.id ? { 'X-TikTrust-Session': session.id } : {},
        });
        const received = epoch();
        if (!response.ok) return;
        const batch = await response.json();
        if (!Array.isArray(batch.events) || !Number.isFinite(batch.server_at_ms)) return;
        // A fixed midpoint offset preserves all server-side intervals within this job.
        clockOffsetMs ??= (sent + received) / 2 - batch.server_at_ms;
        const localTime = ms => (ms + clockOffsetMs) / 1000;
        const reportSkip = () => {
          if (cursor === batch.skip_cursor && Number.isFinite(batch.skip_at_ms)) {
            report('visit', 'skipped', localTime(batch.skip_at_ms));
          }
        };
        for (const event of batch.events) {
          reportSkip();
          cursor++;
          if (['extract', 'serper', 'fetch', 'crawl', 'analysis'].includes(event?.stage) &&
              ['running', 'done', 'failed', 'skipped', 'na'].includes(event.state) &&
              Number.isFinite(event.at_ms)) {
            const note = event.stage === 'analysis' &&
                ['trusted', 'misinformation', 'needs_double_check', 'unassessed'].includes(event.assessment)
              ? 'Assessment: ' + globalThis.TikTrustAssessmentCopy.finding(event.assessment)
              : undefined;
            report(event.stage, event.state, localTime(event.at_ms), note);
          }
        }
        reportSkip();
        if (batch.done) return;
        await sleepImpl(400, signal);
      }
    } catch {
      // Dashboard observation is optional and cannot fail the analysis.
    } finally {
      report(null, null);
    }
  }

  async function analyze(rec, { onDashboardStage, onClaimsExtracted, visitSignal, visit, canPublishProgress = () => true, retryTransport = true } = {}) {
    const session = visit?.session_id ? { id: visit.session_id, tab: visit.tab, video_id: rec.video_id }
      : getNetworkSession(rec.video_id);
    let extractionReported = false;
    function reportProgress(progress) {
      if (progress.claims_extracted === true && !extractionReported) {
        extractionReported = true;
        onClaimsExtracted?.();
      }
      if (canPublishProgress()) onProgress(rec, progress);
    }
    try {
      let result = await analyzeOnce(rec, session, reportProgress, visitSignal, onDashboardStage);
      const backendRetried = (result.telemetry?.retry_count ?? 0) > 0;
      if (retryTransport && result.status === 'failed' && result.error?.retryable && !backendRetried && !visitSignal && enabled()) {
        onProgress(rec, { phase: 'retry_wait', retry_at: Date.now() + retryDelayMs, retry_count: 1 });
        await sleepImpl(retryDelayMs);
        if (enabled()) {
          onProgress(rec, { phase: 'retrying', retry_count: 1 });
          result = await analyzeOnce(rec, session, reportProgress, visitSignal, onDashboardStage);
          result.client_retry_count = 1;
        }
      }
      return result;
    } finally {
      if (canPublishProgress()) onProgress(rec, null);
    }
  }

  return { analyze, buildRequest, enabled };
}
