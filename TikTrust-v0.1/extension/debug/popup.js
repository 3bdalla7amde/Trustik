// Debug popup. All TikTok-derived text is inserted with textContent, never innerHTML.
import { MSG, PROTOCOL_VERSION } from '../core/messages.js';
import { measure } from './stats.js';
import { orderVideos, resolveCurrent } from './video-order.js';

const send = (type, extra = {}) => chrome.runtime.sendMessage({ type, v: PROTOCOL_VERSION, ...extra });
const $ = (id) => document.getElementById(id);
const el = (tag, text, cls) => {
  const e = document.createElement(tag);
  if (text != null) e.textContent = text;
  if (cls) e.className = cls;
  return e;
};
const ms = d => d.n ? `${d.median.toFixed(1)} / ${d.p95.toFixed(1)} (n=${d.n})` : 'No samples';
const bytes = value => {
  if (!Number.isFinite(value)) return 'No samples';
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(2)} KiB`;
  return `${(value / (1024 * 1024)).toFixed(2)} MiB`;
};
const fraction = (n, total) => total ? `${n}/${total} (${(100 * n / total).toFixed(1)}%)` : '0/0';

let videos = [];
let session = null;
let backendConfigured = false;
let currentVideo = null;
let visibleLimit = 60;
let checkingCurrent = false;
const expandedAnalyses = new Set();

async function refreshCurrentVideo() {
  if (checkingCurrent || $('videoList').hidden) return;
  checkingCurrent = true;
  let next = null;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab?.id != null) {
      next = await chrome.tabs.sendMessage(tab.id, { type: MSG.GET_CURRENT_VIDEO, v: PROTOCOL_VERSION }, { frameId: 0 });
    }
  } catch {
    // The active tab may lack the TikTok content script.
  } finally {
    checkingCurrent = false;
  }
  const changed = ['id', 'state', 'creator', 'caption'].some(key => next?.[key] !== currentVideo?.[key]);
  currentVideo = next;
  if (changed && !$('videoList').hidden) renderRows();
}

function renderMeasurements() {
  const s = measure(videos);
  const box = $('measurementRows');
  box.replaceChildren();
  function section(title, rows) {
    const table = el('table');
    table.setAttribute('aria-label', title);
    for (const [label, value] of rows) {
      const row = table.insertRow();
      const heading = el('th', label);
      heading.scope = 'row';
      row.append(heading, el('td', String(value)));
    }
    box.append(el('h2', title), table);
  }
  const breakdown = (prefix, items) => Object.entries(items).map(([key, value]) => [`${prefix}: ${key}`, value]);
  if (session) {
    const usage = session.network ?? {};
    const sent = usage.sent_bytes ?? 0;
    const received = usage.received_bytes ?? 0;
    section('Current TikTok session', [
      ['Started', session.started_at ? new Date(session.started_at).toLocaleString() : 'Unavailable'],
      ['Videos delivered', session.video_count],
      ['Videos with data readings', session.measured_videos],
      ['Data sent', bytes(sent)],
      ['Data received', bytes(received)],
      ['Total session data', bytes(sent + received)],
      ['Average per measured video', session.measured_videos ? bytes((sent + received) / session.measured_videos) : 'No samples'],
      ['Analysis runs', usage.analysis_runs ?? 0],
      ['HTTP requests / polling', `${usage.requests ?? 0} / ${usage.poll_requests ?? 0}`],
      ['Incomplete requests', usage.incomplete_requests ?? 0],
    ]);
  }
  const net = s.network;
  section('Extension ↔ backend data', [
    ['Videos measured', net.videos],
    ['Request payloads sent', bytes(net.sent_bytes)],
    ['Response payloads received', bytes(net.received_bytes)],
    ['Combined payloads', bytes(net.total_bytes)],
    ['Average per video', bytes(net.average_bytes_per_video)],
    ['Sent median / p95', `${bytes(net.sent.median)} / ${bytes(net.sent.p95)}`],
    ['Received median / p95', `${bytes(net.received.median)} / ${bytes(net.received.p95)}`],
    ['Analysis runs / HTTP requests', `${net.analysis_runs} / ${net.requests}`],
    ['Polling requests', net.poll_requests],
    ['Incomplete requests or responses', net.incomplete_requests],
  ]);
  section('Capture and transcripts', [
    ['Retained videos', s.total], ['With transcript', fraction(s.withTranscript, s.total)],
    ['Finished without a transcript', s.byStatus.no_transcript ?? 0],
    ['Transcripts awaiting analysis response', s.pendingAnalysis],
    ...breakdown('Video status', s.byStatus), ...breakdown('Transcript source', s.acquisition),
    ...breakdown('Language tag', s.languages), ...breakdown('Completeness', s.completeness),
    ...breakdown('Native-caption attempts', s.captionOutcomes),
  ]);
  section('Capture timings', [
    ['Clean runs', fraction(s.cleanRuns, s.total)], ['Feed to worker', ms(s.bridgeLatencyMs)],
    ['Extraction queue wait', ms(s.queueWaitMs)], ['Successful caption attempt', ms(s.captionMs)],
    ['Time to transcript', ms(s.timeToTranscriptMs)],
  ]);
  for (const [mode, group] of Object.entries(s.groups)) {
    section(mode, [
      ['Videos with an analysis response', group.videos],
      ['Cache hits / misses', `${group.cacheHits} / ${group.cacheMisses}`],
      ['Automatic retries', group.retries],
      ['Storage lookup', ms(group.storageMs)],
      ['Backend response including retry wait', ms(group.responseMs)],
      ...Object.entries(group.providers).flatMap(([provider, stats]) => stats.calls || stats.stageFailures ? [
        [`${provider} HTTP success rate`, fraction(stats.success, stats.calls)],
        [`${provider} stage failure rate`, fraction(stats.stageFailures, stats.stages)],
        [`${provider} response latency`, ms(stats.latency)],
        [`${provider} reported tokens`, stats.tokenSamples ? `${stats.tokens} (n=${stats.tokenSamples})` : 'Not reported'],
        [`${provider} reported credits`, stats.creditSamples ? `${stats.credits} (n=${stats.creditSamples})` : 'Not reported'],
      ] : []), ['Extracted claims', group.claims],
      ['Claims with a relevant published review (model interpretation)', fraction(group.relevantClaims, group.claims)],
      ...breakdown('Processing status', group.processing), ...breakdown('Video assessment', group.labels),
      ...breakdown('Claim assessment', group.claimLabels), ...breakdown('Lookup outcome', group.lookups),
      ...Object.entries(group.timings).map(([label, value]) => [label, ms(value)]),
    ]);
  }
  $('measurementStatus').textContent = `Updated ${new Date().toLocaleTimeString()} · updates while the popup is open`;
}

function renderRows() {
  const body = $('rows');
  body.replaceChildren();
  const matched = resolveCurrent(videos, currentVideo);
  const currentId = matched?.id;
  const hasCurrent = currentId && videos.some(r => r.video_id === currentId);
  $('currentVideo').textContent = hasCurrent ? (matched.inferred
    ? 'Likely current video highlighted by creator and caption.' : 'Current TikTok video highlighted in the list.')
    : currentId ? 'The current video has not been captured yet.' : 'No current TikTok video could be identified.';
  const ordered = orderVideos(videos);
  const currentIndex = ordered.findIndex(record => record.video_id === currentId);
  const shown = Math.max(visibleLimit, currentIndex + 1);
  $('showMoreVideos').hidden = videos.length <= shown;
  for (const [index, r] of ordered.slice(0, shown).entries()) {
    const tr = el('tr');
    const title = r.metadata?.title?.trim() || r.metadata?.description?.trim();
    const creator = r.metadata?.author_unique_id?.trim();
    const idCell = el('td', null, 'video-info');
    const videoUrl = /^\d{8,}$/.test(r.video_id) && /^[\w.]+$/.test(creator ?? '')
      ? `https://www.tiktok.com/@${creator}/video/${r.video_id}` : null;
    const titleLine = el(videoUrl ? 'a' : 'div', title || (videoUrl ? 'Open video' : 'No title or caption'), 'video-title');
    if (videoUrl) {
      titleLine.href = videoUrl;
      titleLine.target = '_blank';
      titleLine.rel = 'noopener noreferrer';
    }
    titleLine.dir = 'auto';
    if (title) titleLine.title = title;
    idCell.append(titleLine, el('div', creator ? `@${creator}` : 'Creator unavailable', 'video-creator'),
      el('div', `…${r.video_id.slice(-8)}`, 'mono'));
    if (r.video_id === currentId) {
      tr.className = 'current-video';
      idCell.prepend(el('strong', matched.inferred ? 'Likely current video'
        : matched.state === 'playing' ? 'Playing now' : 'Current video'));
    }
    idCell.title = r.url;
    const tcell = el('td', r.transcript ? `${r.transcript.source}, ${r.transcript.language}, ${r.transcript.text.length} ch` : '–');
    const attempts = r.timings.attempts
      .filter((a) => a.reason !== 'not_registered' && !a.extractor_id.startsWith('_'))
      .map((a) => `${a.extractor_id}: ${a.outcome}${a.reason ? ` (${a.reason})` : ''} ${a.duration_ms}ms`)
      .join('\n');
    const acell = el('td', attempts || '–', 'mono');
    acell.style.whiteSpace = 'pre-wrap';
    const an = r.analysis;
    const anText = an ? `${an.status}${an.claims.length ? `, ${an.claims.length} claims` : ''}${an.error ? ` (${an.error.code})` : ''}${r.timings.analyze_round_trip_ms != null ? ` ${r.timings.analyze_round_trip_ms}ms` : ''}` : r.analysis_progress?.phase === 'retry_wait' ? 'Automatic retry in 20 seconds' : r.analysis_progress?.phase === 'retrying' ? 'Retrying…' : '–';
    const ancell = el('td', anText, 'analysis-cell');
    if (r.timings.backend_network) {
      const network = r.timings.backend_network;
      ancell.append(el('div', `↑ ${bytes(network.sent_bytes)} · ↓ ${bytes(network.received_bytes)}`, 'note'));
    }
    if (an?.telemetry) {
      ancell.append(el('div', `${an.telemetry.cache?.hit ? 'Cached' : 'Fresh analysis'} · ${(an.telemetry.retry_count ?? 0) + (an.client_retry_count ?? 0)} retries`, 'note'));
    }
    if (backendConfigured && r.status === 'transcript_ready' && !an) {
      const button = el('button', 'Analyze');
      button.addEventListener('click', async () => {
        button.disabled = true;
        try { await send(MSG.ANALYZE_VIDEO, { video_id: r.video_id }); await refresh(); }
        finally { button.disabled = false; }
      });
      ancell.append(button);
    }
    if (an?.mock) ancell.append(el('div', 'Synthetic test result'));
    if (an?.video_assessment) {
      const a = an.video_assessment;
      ancell.append(el('div', a.label.replaceAll('_', ' ')));
      ancell.title = a.rationale ?? a.reason ?? '';
    }
    const stages = (an?.pipeline_stages ?? []).filter(stage => stage.error_code);
    if (stages.length) {
      const errors = el('ul', null, 'analysis-errors');
      for (const stage of stages) errors.append(el('li', `${stage.provider}: ${stage.error_code}`));
      ancell.append(errors);
    }
    if (an?.claims?.length || an?.uncertainty_notes?.length) {
      const details = el('details');
      details.open = expandedAnalyses.has(r.video_id);
      details.addEventListener('toggle', () => {
        if (details.open) expandedAnalyses.add(r.video_id);
        else expandedAnalyses.delete(r.video_id);
      });
      details.append(el('summary', 'Claims and sources'));
      for (const claim of an.claims ?? []) {
        const block = el('div', null, 'claim-details');
        const statement = el('div', claim.text);
        statement.dir = 'auto';
        block.append(statement, el('small', claim.assessment?.label?.replaceAll('_', ' ')));
        for (const source of claim.evidence ?? []) {
          if (source.relevance !== 'relevant') continue;
          let url;
          try { url = new URL(source.url); } catch { continue; }
          if (url.protocol !== 'https:') continue;
          const link = el('a', source.title || url.hostname);
          link.href = url.href;
          link.rel = 'noopener noreferrer';
          link.target = '_blank';
          block.append(link);
        }
        details.append(block);
      }
      for (const note of an.uncertainty_notes ?? []) details.append(el('p', note, 'note'));
      ancell.append(details);
    }
    if (an && an.status === 'failed' && an.error?.retryable) {
      const b = el('button', 'Retry');
      b.addEventListener('click', async () => { await send(MSG.RETRY_ANALYSIS, { video_id: r.video_id }); refresh(); });
      ancell.append(' ', b);
    }
    tr.append(el('td', String(index + 1), 'mono'), idCell, el('td', r.status), tcell, acell, ancell);
    body.append(tr);
  }
}

let refreshGeneration = 0;
async function refresh() {
  const generation = ++refreshGeneration;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const res = await send(MSG.LIST_VIDEOS, { limit: 1000, tab_id: tab?.id });
    if (generation !== refreshGeneration) return;
    if (!res?.ok || !Array.isArray(res.videos)) throw new Error('Records unavailable');
    videos = res.videos;
    session = res.session ?? null;
    if (!$('measurements').hidden) renderMeasurements();
    if (!$('videoList').hidden) renderRows();
  } catch {
    if (generation === refreshGeneration) $('measurementStatus').textContent = 'Could not refresh measurements. Displayed values may be stale.';
  }
}

function selectView(showMeasurements) {
  $('measurements').hidden = !showMeasurements;
  $('videoList').hidden = showMeasurements;
  $('measurementsTab').setAttribute('aria-pressed', String(showMeasurements));
  $('videosTab').setAttribute('aria-pressed', String(!showMeasurements));
  refresh();
}

$('videosTab').addEventListener('click', () => selectView(false));
$('measurementsTab').addEventListener('click', () => selectView(true));
$('showMoreVideos').addEventListener('click', () => {
  visibleLimit += 60;
  renderRows();
});

async function init() {
  try {
    let response;
    try {
      response = await send(MSG.GET_SETTINGS);
    } catch (error) {
      if (!/No SW|receiving end does not exist|message port closed/i.test(error.message)) throw error;
    }
    if (!response || /No SW/i.test(response.error || '')) {
      await new Promise(resolve => setTimeout(resolve, 250));
      response = await send(MSG.GET_SETTINGS);
    }
    if (!response?.ok || !response.settings) throw new Error(response?.error || 'TikTrust settings are unavailable.');
    const s = response.settings;
    backendConfigured = Boolean(s.enabled && s.backendUrl);
    $('backendUrl').value = s.backendUrl;
    $('languages').value = s.preferredLanguages.join(', ');
    $('concurrency').value = s.analysisConcurrency ?? 1;
    await refresh();
    return true;
  } catch (error) {
    $('connectionStatus').textContent = error.message;
    return false;
  }
}

$('save').addEventListener('click', async () => {
  await send(MSG.SET_SETTINGS, {
    patch: {
      backendUrl: $('backendUrl').value,
      preferredLanguages: $('languages').value.split(',').map((x) => x.trim()).filter(Boolean),
      analysisConcurrency: Number($('concurrency').value) || 1,
    },
  });
  await init();
});

$('connectLocal').addEventListener('click', async () => {
  const button = $('connectLocal');
  const status = $('connectionStatus');
  const input = $('backendUrl');
  const address = input.value.trim() || 'http://127.0.0.1:8000';
  let backendUrl;
  try {
    const url = new URL(address);
    if (url.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(url.hostname) ||
        url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
      throw new Error('Invalid local backend URL');
    }
    backendUrl = url.origin;
  } catch {
    status.textContent = 'Enter a local backend URL such as http://127.0.0.1:8001.';
    input.focus();
    return;
  }
  button.disabled = true;
  status.textContent = 'Checking backend…';
  try {
    const response = await fetch(backendUrl + '/health', {
      credentials: 'omit', signal: AbortSignal.timeout(3000),
    });
    if (!response.ok) throw new Error('Health check failed');
    const health = await response.json();
    if (health.status !== 'ok' || health.contract_version !== '0.2.0-draft') {
      throw new Error('Unexpected backend');
    }
    const result = await send(MSG.SET_SETTINGS, { patch: { backendUrl } });
    if (!result?.ok) throw new Error(result?.error || 'Could not save backend URL');
    if (!await init()) return;
    status.textContent = `Connected to ${backendUrl} (${health.mode} mode)`;
  } catch (error) {
    status.textContent = `Could not connect to TikTrust at ${backendUrl}. ${error.message}`;
  } finally {
    button.disabled = false;
  }
});

$('export').addEventListener('click', () => {
  const blob = new Blob([JSON.stringify(videos, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'tiktrust-export.json';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
});

$('refreshFeed').addEventListener('click', async () => {
  const button = $('refreshFeed');
  const status = $('feedRefreshStatus');
  button.disabled = true;
  status.hidden = false;
  status.textContent = 'Saving the old feed to Downloads…';
  try {
    const response = await send(MSG.REFRESH_FEED);
    if (!response?.ok) throw new Error(response?.error || 'Feed refresh failed.');
    // The worker has already cleared the old feed and reloaded the TikTok tabs. Reloading the
    // whole extension here would orphan those tabs' scripts and race the new page's first videos.
    status.textContent = `Old feed saved to Downloads/${response.oldFeed}. TikTok was reloaded for a fresh feed.`;
    button.disabled = false;
    await refresh();
  } catch (error) {
    status.textContent = `Feed refresh failed. ${error.message}`;
    button.disabled = false;
  }
});

$('clear').addEventListener('click', async () => {
  if (!confirm('Delete all stored videos?')) return;
  await send(MSG.CLEAR_ALL);
  await refresh();
});

let refreshTimer = null;
chrome.runtime.onMessage.addListener((m) => {
  if (m && m.type === MSG.VIDEOS_CHANGED && !refreshTimer) {
    refreshTimer = setTimeout(() => { refreshTimer = null; refresh(); }, 300);
  }
});

init();
refreshCurrentVideo();
setInterval(refreshCurrentVideo, 750);
