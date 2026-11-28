(() => {
  const findings = {
    trusted: 'Evidence supports the main transcript claims',
    misinformation: 'Evidence contradicts a main transcript claim',
    misleading: 'Claims check out, but the stated conclusion is contradicted',
    trusted_with_minor_misinformation: 'Main claims supported; a side detail is wrong',
    partly_verified: 'Some main claims could not be checked',
    unverified: 'No verdict: the main claims could not be confirmed',
    disinformation: 'Evidence contradicts a main transcript claim',
    needs_double_check: 'Assessment inconclusive',
    unassessed: 'Transcript not assessed',
  };
  const processing = {
    discovered: 'Video captured',
    extracting: 'Looking for a transcript…',
    no_transcript: 'Transcript unavailable',
    transcript_ready: 'Transcript ready for analysis',
    analysis_queued: 'Analysis queued',
    analyzing: 'Analyzing the transcript…',
    analysis_failed: 'Analysis failed',
    failed: 'Analysis failed',
    completed: 'Analysis complete',
    partial: 'Analysis incomplete',
    no_checkable_claims: 'No checkable claims found',
  };
  const blockers = {
    time_sensitive: 'the sources are about a different date',
    conflicting_evidence: 'sources disagree with each other',
    context_mismatch: 'search found related pages, but none about the exact claim',
    interpretive_disagreement: 'recognized views differ',
    insufficient_evidence: 'too few independent sources confirm it',
  };
  // Say what actually blocked a verdict instead of one generic line.
  function finding(label, assessment) {
    const text = Object.hasOwn(findings, label) ? findings[label] : 'Transcript not assessed';
    const trace = assessment?.policy_trace;
    if (label === 'unassessed' && trace?.analysis_usable && trace.interpretation_available === false) {
      return 'Not checked: the checking model was unavailable';
    }
    if (!['unverified', 'partly_verified'].includes(label) || !trace) return text;
    const total = assessment.material_claim_ids?.length ?? 0;
    const settled = (trace.supported_central_claim_ids?.length ?? 0) + (trace.contradicted_central_claim_ids?.length ?? 0);
    const open = new Set(trace.unresolved_central_claim_ids ?? []);
    const codes = (assessment.reasons ?? []).filter(r => r.claim_ids?.some(id => open.has(id))).map(r => r.code);
    const why = Object.keys(blockers).find(code => codes.includes(code));
    const lead = total ? `No verdict: ${settled} of ${total} main claims confirmed` : 'No verdict';
    if (open.size) return `${lead}; ${blockers[why ?? 'insufficient_evidence']}`;
    if (trace.extraction_candidates_valid === false) return `${lead}; a main claim could not be read reliably from the captions`;
    if (trace.transcript_complete === false) return `${lead}; the captions may be incomplete`;
    if (trace.centrality_agrees === false || trace.main_message_coverage_reported === false) {
      return `${lead}; the checker found another main point that was not confirmed`;
    }
    return text;
  }
  // v0.6: say in plain words why an analysis failed, instead of only "Analysis failed".
  const errors = {
    upstream_llm_failed: 'The AI model (Gemini) was busy or unavailable.',
    invalid_extraction_output: 'The AI model returned an answer Trustik could not use.',
    deadline_exceeded: 'The analysis took longer than the time limit.',
    timeout: 'The analysis took longer than the time limit.',
    rate_limited: 'Too many requests at once; Trustik is waiting before trying again.',
    upstream_factcheck_failed: 'The fact-check search service failed.',
    transport_error: 'The Trustik backend could not be reached. Is it running?',
    http_error: 'The Trustik backend returned an error.',
    job_unavailable: 'The Trustik backend lost this job (it may have restarted).',
    invalid_response: 'The Trustik backend sent a reply the extension could not read.',
    payload_too_large: 'The transcript is too long to analyze.',
    invalid_request: 'The backend rejected the request.',
    internal: 'Something went wrong inside Trustik.',
  };
  const stageNames = [
    [/extraction/, 'claim extraction'], [/search|fact_check/, 'web search'],
    [/interpretation|checking/, 'evidence check'], [/retriev|crawl|fetch/, 'page download'],
  ];
  function errorReason(error) {
    if (!error) return '';
    return errors[error.code] ?? (error.message ? String(error.message).replace(/^client:\s*/, '') : 'Unknown error.');
  }
  // Which parts of a partial analysis failed, e.g. "web search, evidence check".
  function partialReason(analysis) {
    const failed = new Set();
    for (const stage of analysis?.pipeline_stages ?? []) {
      if ((stage.status ?? stage.outcome) !== 'failed') continue;
      const name = stageNames.find(([pattern]) => pattern.test(stage.stage_id ?? ''))?.[1];
      if (name) failed.add(name);
    }
    return failed.size ? `Some steps failed: ${[...failed].join(', ')}.` : '';
  }
  // No countdown: the panel redraws only when the record changes, so a seconds count would go stale.
  function retryNote(record) {
    const retry = record?.auto_retry;
    if (!retry) return '';
    if (retry.exhausted) return `Retried automatically ${retry.count} times without success. Use Retry in the Trustik popup.`;
    return retry.at ? `Trustik will retry automatically (retry ${retry.count} of ${retry.limit}).` : '';
  }
  globalThis.TikTrustAssessmentCopy = Object.freeze({
    finding, errorReason, partialReason, retryNote,
    processing: status => Object.hasOwn(processing, status) ? processing[status] : 'Processing status unavailable',
    scope: 'This assessment covers the transcript. Visuals and on-screen text may contain other claims.',
  });
})();
