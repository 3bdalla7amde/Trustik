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
  globalThis.TikTrustAssessmentCopy = Object.freeze({
    finding,
    processing: status => Object.hasOwn(processing, status) ? processing[status] : 'Processing status unavailable',
    scope: 'This assessment covers the transcript. Visuals and on-screen text may contain other claims.',
  });
})();
