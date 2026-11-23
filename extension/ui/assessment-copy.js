(() => {
  const findings = {
    trusted: 'Evidence supports the main transcript claims',
    misinformation: 'Evidence contradicts a main transcript claim',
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
  globalThis.TikTrustAssessmentCopy = Object.freeze({
    finding: label => Object.hasOwn(findings, label) ? findings[label] : 'Transcript not assessed',
    processing: status => Object.hasOwn(processing, status) ? processing[status] : 'Processing status unavailable',
    scope: 'This assessment covers the transcript. Visuals and on-screen text may contain other claims.',
  });
})();
