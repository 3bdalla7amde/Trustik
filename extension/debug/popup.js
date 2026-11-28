// Debug popup. All TikTok-derived text is inserted with textContent, never innerHTML.
import { MSG, PROTOCOL_VERSION } from '../core/messages.js';
import { CONTRACT_VERSION } from '../analysis/client.js';
import { measure, measureCrawl } from './stats.js';
import { orderVideos, resolveCurrent } from './video-order.js';
import { setupRuntimeSettings } from './runtime-settings.js';

const send = (type, extra = {}) => chrome.runtime.sendMessage({ type, v: PROTOCOL_VERSION, ...extra });
const copy = globalThis.TikTrustAssessmentCopy;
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
let recordsUnavailable = false;
let currentTabUnavailable = false;
let checkingCurrent = false;
let liveUpdates = true;
const params = new URL(location.href).searchParams;
const dashboardView = params.get('view') === 'dashboard';
let sourceTabId = Number(params.get('sourceTab')) || 0;
document.body.classList.toggle('toolbar-popup', !dashboardView);
$('viewTitle').textContent = dashboardView ? 'Trustik dashboard' : 'Trustik';
document.title = $('viewTitle').textContent;

// Toolbar popup uses the v0.1 layout: settings and feed controls on top, then the video table.
// The dashboard keeps Research measurements, Diagnostics and Backend settings.
if (!dashboardView) {
  const extras = $('popupExtras');
  const settings = $('settings');
  settings.open = false;  // connection settings start collapsed in the popup
  extras.append(settings, document.querySelector('.feed-controls'), $('videoList'));
  $('videoList').hidden = false;
}

async function openPage(path, extra = {}) {
  const tab = await getPopupTab().catch(() => null);
  const url = new URL(path, location.href);
  const source = dashboardView ? sourceTabId : tab?.id;
  if (source) url.searchParams.set('sourceTab', String(source));
  for (const [key, value] of Object.entries(extra)) url.searchParams.set(key, value);
  await chrome.tabs.create({ url: url.href });
}
$('openPipeline').addEventListener('click', () => openPage('pipeline-dashboard.html', { mode: 'live' }));

async function getPopupTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

$('openDashboard').addEventListener('click', async () => {
  const button = $('openDashboard');
  button.disabled = true;
  try {
    const tab = await getPopupTab();
    const url = new URL(location.href);
    url.searchParams.set('view', 'dashboard');
    if (tab?.id != null) url.searchParams.set('sourceTab', String(tab.id));
    await chrome.tabs.create({ url: url.href });
  } catch (error) {
    $('popupError').textContent = `Could not open the dashboard. ${error.message}`;
    $('popupError').hidden = false;
  } finally {
    button.disabled = false;
  }
});
async function captureStatus(tab) {
  const line = $('captureStatus');
  try {
    const state = await chrome.tabs.sendMessage(tab.id, { type: 'GET_CAPTURE_STATUS', v: 1 }, { frameId: 0 });
    if (!state?.build) throw new Error('old content script');
    const hook = state.hook;
    line.textContent = !hook
      ? 'Bridge loaded; main-world capture hook is not responding.'
      : 'Path ' + hook.path + ' · route ' + (hook.route || 'unsupported') + ' · cards ' + hook.cards +
        ' · captured ' + hook.captured + ' · received ' + state.received + ' · accepted ' + state.accepted;
    line.textContent += (state.error ? ' · Error: ' + state.error : '') +
      (!state.session ? ' · Capture session is not ready' : '');
  } catch {
    line.textContent = 'Trustik could not reach its capture script in this tab. Refresh TikTok and check that the extension has site access.';
  }
}
async function refreshCurrentVideo() {
  if (!liveUpdates || checkingCurrent || !sourceTabId) return;
  const inspectCapture = dashboardView && !$('diagnostics').hidden && $('captureDiagnostics').open;
  if (dashboardView && $('videoList').hidden && !inspectCapture) return;
  checkingCurrent = true;
  let next = null;
  try {
    if (inspectCapture) await captureStatus({ id: sourceTabId });
    else {
      next = await chrome.tabs.sendMessage(sourceTabId, { type: MSG.GET_CURRENT_VIDEO, v: PROTOCOL_VERSION }, { frameId: 0 });
      currentTabUnavailable = false;
    }
  } catch {
    currentTabUnavailable = true;
  } finally {
    checkingCurrent = false;
  }
  if (!liveUpdates || inspectCapture) return;
  const changed = ['id', 'state', 'creator', 'caption'].some(key => next?.[key] !== currentVideo?.[key]);
  currentVideo = next;
  if (!dashboardView) renderPopup();
  else if (changed && !$('videoList').hidden) renderRows();
}

function renderPopup() {
  const record = currentVideo?.id && videos.find(video => video.video_id === currentVideo.id);
  const analysis = record?.analysis?.video_id === currentVideo?.id ? record?.analysis : null;
  const assessment = analysis?.video_assessment;
  const title = record?.metadata?.title?.trim() || record?.metadata?.description?.trim() || '';
  const finding = recordsUnavailable ? 'Saved records are unavailable'
    : assessment ? copy.finding(assessment.badge && assessment.badge !== 'none' ? assessment.badge : assessment.label, assessment)
    : record ? copy.processing(record.status)
    : currentVideo?.id ? 'Waiting for this video to be captured'
    : 'Open a video on TikTok to see its assessment';
  const note = assessment ? [
    analysis.mock && 'Synthetic test result.',
    analysis.status === 'partial' && 'Analysis incomplete.',
    copy.scope,
  ].filter(Boolean).join(' ') : currentTabUnavailable
    ? 'If TikTok is already open, refresh that tab.'
    : '';
  $('popupVideoTitle').hidden = !title;
  $('popupVideoTitle').textContent = title;
  if ($('popupFinding').textContent !== finding) $('popupFinding').textContent = finding;
  $('popupNote').hidden = !note || recordsUnavailable;
  $('popupNote').textContent = note;
}

function renderMeasurements() {
  const s = measure(videos);
  const box = $('measurementRows');
  const open = new Map([...box.querySelectorAll('details')].map(item => [item.dataset.section, item.open]));
  const active = document.activeElement;
  const focusedSection = active?.matches('summary') && box.contains(active) ? active.parentElement.dataset.section : null;
  let restoredFocus;
  const sections = document.createDocumentFragment();
  function section(title, rows, initiallyOpen = false) {
    const details = el('details');
    details.dataset.section = title;
    details.open = open.get(title) ?? initiallyOpen;
    const summary = el('summary', title);
    details.append(summary);
    if (title === focusedSection) restoredFocus = summary;
    const table = el('table');
    table.setAttribute('aria-label', title);
    const body = table.createTBody();
    for (const [label, value] of rows) {
      const row = body.insertRow();
      const heading = el('th', label);
      heading.scope = 'row';
      row.append(heading, el('td', String(value)));
    }
    details.append(table);
    sections.append(details);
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
    ], true);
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
    ['Polling share of HTTP requests', fraction(net.poll_requests, net.requests)],
    ['HTTP responses received', net.responses],
    ['Incomplete requests or responses', net.incomplete_requests],
  ]);
  section('Capture and transcripts', [
    ['Retained videos', s.total], ['With transcript', fraction(s.withTranscript, s.total)],
    ['Finished without a transcript', s.byStatus.no_transcript ?? 0],
    ['Transcripts awaiting analysis response', s.pendingAnalysis],
    ...breakdown('Video status', s.byStatus), ...breakdown('Transcript source', s.acquisition),
    ...breakdown('Language tag', s.languages), ...breakdown('Completeness', s.completeness),
    ...breakdown('Native-caption attempts', s.captionOutcomes),
  ], true);
  section('Capture timings', [
    ['Clean runs', fraction(s.cleanRuns, s.total)], ['Feed to worker', ms(s.bridgeLatencyMs)],
    ['Extraction queue wait', ms(s.queueWaitMs)], ['Successful caption attempt', ms(s.captionMs)],
    ['Time to transcript', ms(s.timeToTranscriptMs)],
  ]);
  if (!Object.values(s.groups).some(group => group.crawl.runs)) {
    section('Page retrieval', [['Recorded page-fetch runs', 'No samples in retained results']], true);
  }
  for (const [mode, group] of Object.entries(s.groups)) {
    if (!group.videos) continue;
    const label = mode === 'Live backend' ? 'Live' : mode;
    const crawl = group.crawl;
    if (crawl.runs) section(label + ' page retrieval', [
      ['Analyses with crawl timings', crawl.runs],
      ['Crawl stage median / p95', ms(crawl.stageMs)],
      ['Page attempts median / p95', ms(crawl.pageMs)],
      ['Serper results / snippets sent to checker', `${crawl.results} / ${crawl.snippets}`],
      ['Page attempts', crawl.attempted],
      ['Retrieved by fresh attempts', fraction(crawl.freshPages, crawl.attempted)],
      ['Retrieved results including cache and shared reads', crawl.retrieved],
      ['Stored / shared page hits', `${crawl.stored} / ${crawl.coalesced}`],
      ['Retrieval failures / budget skips', `${crawl.failures} / ${crawl.skipped}`],
      ['Web HTTP requests', crawl.requests],
      ['HTML body bytes received', bytes(crawl.received)],
      ...breakdown('Failure', crawl.causes),
    ], true);
    section(label + ' analysis outcomes', [
      ['Videos with an analysis response', group.videos],
      ['Cache hits / misses', `${group.cacheHits} / ${group.cacheMisses}`],
      ['Fresh analyses stopped after no claims', group.review.noClaims],
      ['Combined evidence reviews attempted', group.review.attempted],
      ['Combined evidence reviews skipped', group.review.skipped],
      ['Automatic retries', group.retries],
      ['Extracted claims', group.claims],
      ['Claims with relevant evidence', fraction(group.claimEvidence, group.claims)],
      ['Claims with a relevant published review', fraction(group.relevantClaims, group.claims)],
      ...breakdown('Processing status', group.processing), ...breakdown('Public badge', group.badges),
      ['Misleading (stated conclusion contradicted)', group.verdict.misleadingConclusion],
      ['Trusted kept despite a wrong side detail', group.verdict.trustedWithSideError],
      ['Outdated / time-sensitive claims flagged', group.verdict.outdated],
      ['Google Scholar lookups (failed)', `${group.verdict.scholarLookups} (${group.verdict.scholarFailures})`],
      ...breakdown('Independent sources required', group.verdict.requiredSources),
      ...breakdown('Analysis failure cause', group.verdict.llmFailures),
      ...breakdown('Video assessment', group.labels),
      ...breakdown('Claim assessment', group.claimLabels), ...breakdown('Claim domain', group.domains),
      ...breakdown('Lookup outcome', group.lookups),
    ], mode === 'Live backend');
    section(label + ' analysis timings', [
      ...Object.entries(group.timings).map(([name, value]) =>
        [name === 'Time to result' ? 'Discovery to result' : name, ms(value)]),
      ['Backend response including retries', ms(group.responseMs)],
      ['Scheduled backend retry wait', ms(group.retryWaitMs)],
      ['Storage lookup', ms(group.storageMs)],
      ['Storage write', ms(group.storageWriteMs)],
    ]);
    for (const [provider, stats] of Object.entries(group.providers)) {
      if (!stats.calls && !stats.stageFailures) continue;
      section(label + ' provider · ' + provider, [
        ['HTTP success rate', fraction(stats.success, stats.calls)],
        ['Stage failure rate', fraction(stats.stageFailures, stats.stages)],
        ['Response latency', ms(stats.latency)],
        ['Reported tokens', stats.tokenSamples ? `${stats.tokens} (n=${stats.tokenSamples})` : 'Not reported'],
        ['Reported credits', stats.creditSamples ? `${stats.credits} (n=${stats.creditSamples})` : 'Not reported'],
      ]);
    }
  }
  box.replaceChildren(sections);
  restoredFocus?.focus({ preventScroll: true });
  $('measurementStatus').textContent = `Snapshot updated at ${new Date().toLocaleTimeString()}`;
}

function renderRows() {
  const body = $('rows');
  const expanded = new Map([...body.querySelectorAll('details[data-key]')].map(d => [d.dataset.key, d.open]));
  const active = document.activeElement;
  const focused = active?.matches('summary') ? active.parentElement.dataset.key : null;
  let restoredFocus;
  const fragment = document.createDocumentFragment();
  function disclosure(id, title, key = title) {
    const details = el('details');
    details.dataset.key = `${id}:${key}`;
    details.open = expanded.get(details.dataset.key) ?? false;
    const summary = el('summary', title);
    if (details.dataset.key === focused) restoredFocus = summary;
    details.append(summary);
    return details;
  }
  const matched = resolveCurrent(videos, currentVideo);
  const currentId = matched?.id;
  const hasCurrent = currentId && videos.some(r => r.video_id === currentId);
  $('currentVideo').textContent = hasCurrent ? (matched.inferred
    ? 'Likely current video highlighted by creator and caption.' : 'Current TikTok video highlighted in the list.')
    : currentId ? 'The current video has not been captured yet.'
    : sourceTabId ? 'No current TikTok video could be identified.'
    : 'Open the dashboard from a TikTok tab to follow its current video.';
  const ordered = orderVideos(videos);
  const currentIndex = ordered.findIndex(record => record.video_id === currentId);
  const shown = Math.max(visibleLimit, currentIndex + 1);
  $('showMoreVideos').hidden = videos.length <= shown;
  $('videoTable').hidden = !videos.length;
  $('videoEmpty').hidden = Boolean(videos.length);
  $('videoEmpty').textContent = recordsUnavailable
    ? 'Saved video records could not be loaded.'
    : 'No videos captured yet. Open the TikTok feed to start capturing videos.';
  for (const [index, r] of ordered.slice(0, shown).entries()) {
    const tr = el('tr', null, 'video-row');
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
      tr.classList.add('current-video');
      idCell.prepend(el('strong', matched.inferred ? 'Likely current video'
        : matched.state === 'playing' ? 'Playing now' : 'Current video'));
    }
    idCell.title = r.url;
    const statusText = copy.processing(r.status);
    const transcriptCell = el('td', r.transcript ? null : 'Unavailable');
    if (r.transcript) {
      const details = disclosure(r.video_id, 'View transcript');
      const transcript = el('p', r.transcript.text, 'transcript-text');
      transcript.dir = 'auto';
      details.append(el('p', `${r.transcript.source.replaceAll('_', ' ')} · ${r.transcript.language} · ${r.transcript.completeness}`, 'note'), transcript);
      transcriptCell.append(details);
    }
    const attempts = r.timings.attempts
      .filter((a) => a.reason !== 'not_registered' && !a.extractor_id.startsWith('_'))
      .map((a) => `${a.extractor_id}: ${a.outcome}${a.reason ? ` (${a.reason})` : ''} ${a.duration_ms}ms`)
      .join('\n');
    const capture = el('td');
    if (attempts) {
      const details = disclosure(r.video_id, 'Capture attempts');
      details.append(el('div', attempts, 'mono capture-log'));
      capture.append(details);
    } else capture.textContent = '—';
    const an = r.analysis;
    let anText = '—';
    if (an) {
      const elapsed = r.timings.analyze_round_trip_ms;
      anText = `${copy.processing(an.status)} · ${an.claims.length} claims${elapsed != null ? ` · ${elapsed} ms` : ''}`;
      if (an.error) anText += ` (${an.error.code})`;
    } else if (r.analysis_progress?.phase === 'retry_wait') anText = 'Waiting for automatic retry';
    else if (r.analysis_progress?.phase === 'retrying') anText = 'Retrying…';
    else if (r.status === 'analyzing') anText = 'Analyzing…';
    else if (r.status === 'analysis_queued') anText = 'Queued for analysis';
    const ancell = el('td', null, 'analysis-cell');
    ancell.colSpan = 5;
    ancell.append(el('strong', an?.video_assessment ? copy.finding(an.video_assessment.badge && an.video_assessment.badge !== 'none'
      ? an.video_assessment.badge : an.video_assessment.label, an.video_assessment) : copy.processing(r.status)));
    if (anText !== '—') ancell.append(el('div', anText, 'note'));
    const crawl = measureCrawl(an ? [an] : []);
    if (crawl.runs) ancell.append(el('div', `Page retrieval · ${crawl.stageMs.median.toFixed(1)} ms · ${crawl.retrieved} retrieved · ${crawl.failures} failed`, 'note'));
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
      ancell.append(el('p', copy.scope, 'note'));
      const reason = el('div', a.rationale ?? a.reason ?? '', 'note');
      reason.dir = 'auto';
      ancell.append(reason);
      if (a.reasons?.length) {
        const details = disclosure(r.video_id, 'Assessment reasons');
        const list = el('ul');
        for (const item of a.reasons) {
          const line = el('li');
          line.dir = 'auto';
          line.append(el('strong', item.code.replaceAll('_', ' ')), el('div', item.explanation));
          list.append(line);
        }
        details.append(list);
        ancell.append(details);
      }
    }
    const stages = (an?.pipeline_stages ?? []).filter(stage => stage.error_code);
    if (stages.length) {
      const errors = el('ul', null, 'analysis-errors');
      for (const stage of stages) errors.append(el('li', `${stage.provider}: ${stage.error_code}`));
      ancell.append(errors);
    }
    if (an?.claims?.length || an?.uncertainty_notes?.length || an?.video_assessment?.limitations?.length) {
      const details = disclosure(r.video_id, 'Claims and sources');
      for (const [index, claim] of (an.claims ?? []).entries()) {
        const block = el('div', null, 'claim-details');
        const statement = el('div', claim.text);
        statement.dir = 'auto';
        block.append(statement, el('small', claim.assessment?.label?.replaceAll('_', ' ')));
        if (claim.assessment?.rationale) {
          const reason = el('div', claim.assessment.rationale, 'note');
          reason.dir = 'auto';
          block.append(reason);
        }
        for (const source of claim.evidence ?? []) {
          const document = source.document_retrieval;
          if (source.relevance !== 'relevant' && !document) continue;
          let url;
          try { url = new URL(source.url); } catch { continue; }
          if (url.protocol !== 'https:') continue;
          const link = el('a', source.title || url.hostname);
          link.href = url.href;
          link.rel = 'noopener noreferrer';
          link.target = '_blank';
          if (!document) {
            block.append(link);
            continue;
          }
          const label = `${source.title || url.hostname} · ${document.status.replaceAll('_', ' ')}`;
          const sourceDetails = disclosure(r.video_id, label, `${index}:${source.evidence_id ?? url.href}`);
          sourceDetails.append(link);
          if (document.error_code) sourceDetails.append(el('div', document.error_code, 'note'));
          if (document.cache) sourceDetails.append(el('div', `Page cache · ${document.cache}`, 'note'));
          if (document.passage) {
            const passage = el('blockquote', document.passage);
            passage.dir = 'auto';
            sourceDetails.append(passage);
          }
          block.append(sourceDetails);
        }
        details.append(block);
      }
      for (const note of new Set([...(an.uncertainty_notes ?? []), ...(an.video_assessment?.limitations ?? [])])) {
        const limitation = el('p', note, 'note');
        limitation.dir = 'auto';
        details.append(limitation);
      }
      ancell.append(details);
    }
    if (an && an.status === 'failed' && an.error?.retryable) {
      const b = el('button', 'Retry');
      b.addEventListener('click', async () => { await send(MSG.RETRY_ANALYSIS, { video_id: r.video_id }); refresh(); });
      ancell.append(' ', b);
    }
    tr.append(el('td', String(index + 1), 'mono'), idCell, el('td', statusText), transcriptCell, capture);
    const analysisRow = el('tr', null, 'analysis-row');
    analysisRow.append(ancell);
    fragment.append(tr, analysisRow);
  }
  body.replaceChildren(fragment);
  restoredFocus?.focus({ preventScroll: true });
}

let refreshGeneration = 0;
async function refresh() {
  const generation = ++refreshGeneration;
  try {
    const res = await send(MSG.LIST_VIDEOS, { limit: 1000, tab_id: sourceTabId, follow: dashboardView });
    if (generation !== refreshGeneration) return;
    if (!res?.ok || !Array.isArray(res.videos)) throw new Error('Records unavailable');
    recordsUnavailable = false;
    videos = res.videos;
    if (dashboardView && res.tab_id) sourceTabId = res.tab_id;
    session = res.session ?? null;
    $('sessionNumber').textContent = session?.id ? 'Session ' + session.id : 'Session number unavailable';
    if (!dashboardView) { renderPopup(); renderRows(); }
    else if (!$('measurements').hidden) renderMeasurements();
    else if (!$('videoList').hidden) renderRows();
  } catch {
    if (generation !== refreshGeneration) return;
    recordsUnavailable = true;
    $('measurementStatus').textContent = 'Could not refresh measurements. Displayed values may be stale.';
    if (!dashboardView) renderPopup();
    else if (!$('videoList').hidden && !videos.length) renderRows();
  }
}

const openRuntimeSettings = setupRuntimeSettings(update => send(MSG.BACKEND_SETTINGS, { update }));
const views = { measurementsTab: 'measurements', videosTab: 'videoList', diagnosticsTab: 'diagnostics',
  runtimeSettingsTab: 'runtimeSettings', pipelineTab: 'pipelineView' };
for (const [buttonId, sectionId] of Object.entries(views)) {
  $(buttonId).addEventListener('click', () => {
    for (const [id, section] of Object.entries(views)) {
      $(section).hidden = section !== sectionId;
      $(id).setAttribute('aria-pressed', String(id === buttonId));
    }
    if (sectionId === 'measurements' && !recordsUnavailable) renderMeasurements();
    if (sectionId === 'videoList') renderRows();
    if (sectionId === 'pipelineView') {
      const frame = $('pipelineFrame');
      if (!frame.src) frame.src = 'pipeline-dashboard.html?embed=1&mode=live';
      return;
    }
    if (sectionId === 'runtimeSettings') {
      openRuntimeSettings();
      return;
    }
    if (liveUpdates) {
      refresh();
      refreshCurrentVideo();
    }
  });
}

$('captureDiagnostics').addEventListener('toggle', refreshCurrentVideo);
$('liveUpdates').addEventListener('click', () => {
  liveUpdates = !liveUpdates;
  $('liveUpdates').setAttribute('aria-pressed', String(liveUpdates));
  $('liveStatus').textContent = liveUpdates ? 'Updating automatically' : 'Paused on this snapshot';
  if (liveUpdates) {
    refresh();
    refreshCurrentVideo();
  } else {
    ++refreshGeneration;
  }
});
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
    if (!response?.ok || !response.settings) throw new Error(response?.error || 'Trustik settings are unavailable.');
    const s = response.settings;
    backendConfigured = Boolean(s.enabled && s.backendUrl);
    $('backendUrl').value = s.backendUrl;
    $('languages').value = s.preferredLanguages.join(', ');
    $('concurrency').value = s.analysisConcurrency ?? 1;
    $('adaptiveScheduler').checked = s.enableAdaptiveScheduler && !s.schedulerShadowMode;
    await refresh();
    return true;
  } catch (error) {
    $('connectionStatus').textContent = error.message;
    if (!dashboardView) {
      recordsUnavailable = true;
      renderPopup();
    }
    return false;
  }
}

$('save').addEventListener('click', async () => {
  const status = $('connectionStatus');
  try {
    const response = await send(MSG.SET_SETTINGS, {
      patch: {
        backendUrl: $('backendUrl').value,
        preferredLanguages: $('languages').value.split(',').map((x) => x.trim()).filter(Boolean),
        analysisConcurrency: Number($('concurrency').value) || 1,
        enableAdaptiveScheduler: $('adaptiveScheduler').checked,
        schedulerShadowMode: !$('adaptiveScheduler').checked,
        ...($('clearServerToken').checked ? { serverToken: '' } :
          $('serverToken').value ? { serverToken: $('serverToken').value } : {}),
      },
    });
    if (!response?.ok) throw new Error(response?.error || 'Settings are unavailable.');
    $('serverToken').value = '';
    $('clearServerToken').checked = false;
    if (await init()) status.textContent = 'Settings saved.';
  } catch (error) {
    status.textContent = `Could not save settings. ${error.message}`;
  }
});

$('inspectBackend').addEventListener('click', async () => {
  const button = $('inspectBackend');
  const status = $('backendDiagnosticsStatus');
  const list = $('backendDiagnostics');
  button.disabled = true;
  list.replaceChildren();
  status.textContent = 'Checking effective configuration…';
  try {
    const { settings } = await send(MSG.GET_SETTINGS);
    if (!settings?.backendUrl) throw new Error('Save a backend URL first.');
    const response = await fetch(settings.backendUrl + '/health', {
      credentials: 'omit', redirect: 'error', signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) throw new Error('The backend did not return diagnostics.');
    const health = await response.json();
    if (health.contract_version !== CONTRACT_VERSION) throw new Error('The backend wire version does not match.');
    const fields = {
      'Analysis mode': health.mode,
      'Extraction routes': health.reasoning_routes,
      'Checking routes': health.checking_routes,
      'Assessment policy': health.policy_mode,
      'Verdict switches': health.verdict_switches,
      'Source verification': health.source_verification_enabled,
      'Published fact checks': health.google_factcheck_api_enabled,
      'Retrieval': health.retrieval,
      'Backend queue and durable jobs': health.queue,
      'Provider circuit breakers': health.provider_capacity,
      'Caches': health.cache,
      'Build': health.build,
      'Extension scheduler': settings.enableAdaptiveScheduler && !settings.schedulerShadowMode ? 'Priority scheduling' : 'Feed order',
    };
    for (const [label, value] of Object.entries(fields)) {
      const term = document.createElement('dt');
      const detail = document.createElement('dd');
      term.textContent = label;
      detail.textContent = typeof value === 'object' ? JSON.stringify(value) : String(value ?? 'Unavailable');
      list.append(term, detail);
    }
    status.textContent = health.authentication_required && !settings.serverTokenConfigured
      ? 'The backend is reachable. Save an access token before submitting analyses.'
      : 'Backend settings loaded. Provider credentials have not been tested.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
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
    if (health.status !== 'ok' || health.contract_version !== CONTRACT_VERSION) {
      throw new Error('Unexpected backend');
    }
    const result = await send(MSG.SET_SETTINGS, { patch: { backendUrl } });
    if (!result?.ok) throw new Error(result?.error || 'Could not save backend URL');
    if (!await init()) return;
    status.textContent = `Connected to ${backendUrl} (${health.mode} mode)`;
  } catch (error) {
    status.textContent = `Could not connect to Trustik at ${backendUrl}. ${error.message}`;
  } finally {
    button.disabled = false;
  }
});

$('export').addEventListener('click', async () => {
  let result;
  try {
    result = await send(MSG.EXPORT_DASHBOARD, { tab_id: sourceTabId, limit: 1000, follow: dashboardView });
    if (!result?.ok) throw new Error('Export unavailable.');
  } catch {
    $('measurementStatus').textContent = 'Could not export records and pipeline events.';
    return;
  }
  const blob = new Blob([JSON.stringify(result.file, null, 2)], { type: 'application/json' });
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
  if (liveUpdates && m?.type === MSG.VIDEOS_CHANGED && !refreshTimer) {
    refreshTimer = setTimeout(() => {
      refreshTimer = null;
      if (liveUpdates) refresh();
    }, 300);
  }
});

if (!dashboardView) {
  try {
    sourceTabId = (await getPopupTab())?.id ?? 0;
  } catch {
    // Without a source tab, the popup shows how to start.
  }
  renderPopup();
}
init();
refreshCurrentVideo();
setInterval(refreshCurrentVideo, 750);
