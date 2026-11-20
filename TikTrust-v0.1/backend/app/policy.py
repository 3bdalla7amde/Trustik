"""Deterministic gate over Gemini search-grounded evidence (NOT a truth probability).

Search snippets and Gemini synthesis are fallible. A single cited link is not proof.
Assessments are provisional; user can inspect source links and limitations.
"""
from __future__ import annotations
from .models import Claim, ClaimAssessment, VideoAssessment

RULE_VERSION='v0.1-evidence-policy'


def assess_claim(claim: Claim, stance: str | None, reputable_sites: tuple[str, ...] = ()) -> ClaimAssessment:
    evidence=[e for e in claim.evidence if e.relevance=='relevant' and e.url and not e.mock]
    # Independent domains are imperfect; Gemini's grounding chunks sometimes
    # use redirect URLs, in which case we abstain instead of manufacturing support.
    domains={e.url.split('/')[2].lower() for e in evidence}
    from urllib.parse import urlparse
    reputable = [e for e in evidence if e.provider == 'google_factcheck'
                 and any((urlparse(e.url).hostname or '').lower() == site
                         or (urlparse(e.url).hostname or '').lower().endswith('.' + site)
                         for site in reputable_sites)]
    # Count organizational domains, folding subdomains and common country suffixes.
    def domain(url):
        host = (urlparse(url).hostname or '').lower().removeprefix('www.')
        parts = host.split('.')
        count = 3 if len(parts) > 2 and parts[-2] in {'co', 'com', 'org', 'gov', 'ac'} and len(parts[-1]) == 2 else 2
        return '.'.join(parts[-count:])
    domains = {domain(e.url) for e in evidence if e.provider == 'serper_search'}
    if stance in {'support','contradict'} and (reputable or len(domains)>=2):
        label='supported' if stance=='support' else 'contradicted'
        ids=[e.evidence_id for e in evidence]
        return ClaimAssessment(label=label,
            rationale='Provisional: The model cited the required reputable review or distinct web domains and interpreted their stance. Sources are not independently retrieved/verified.',
            supporting_evidence_ids=ids if stance=='support' else [],
            contradicting_evidence_ids=ids if stance=='contradict' else [],
            rule_version=RULE_VERSION)
    if stance=='mixed':
        return ClaimAssessment(label='mixed',rationale='The model reported conflicting evidence; no decisive claim conclusion.',rule_version=RULE_VERSION)
    return ClaimAssessment(label='inconclusive',rationale='Insufficient directly cited, independent evidence for a provisional determination.',rule_version=RULE_VERSION)


def assess_video(claims: list[Claim], status: str, *, transcript_complete: bool, limited: bool, mock: bool) -> VideoAssessment:
    material=[c for c in claims if c.importance=='central']
    if not material: material=list(claims)
    material_ids=[c.claim_id for c in material]
    assessed=[c for c in material if c.assessment and c.assessment.label in {'supported','contradicted'}]
    coverage=len(assessed)/len(material) if material else 0
    limitations=['Grounded sources were not independently downloaded or checked; conclusions are provisional.']
    if not transcript_complete: limitations.append('Caption track may be incomplete or inaccurate.')
    if limited: limitations.append('Claim extraction reached max_claims; other claims may have been omitted.')
    if status=='partial': limitations.append('One or more analysis stages failed or timed out.')
    if mock: limitations.append('Synthetic test data, not a real assessment.')
    if status=='no_checkable_claims' and not claims and not mock:
        label='trusted'
        why='No checkable claims detected in the transcript. Temporary default.'
        limitations=['No factual claims were verified.']
        if not transcript_complete: limitations.append('Caption track may be incomplete or inaccurate.')
    elif not claims or (status=='partial' and not assessed):
        label='unassessed'; why='No usable fact-check assessment was obtained.'
    elif mock:
        label='unassessed';why='Synthetic mode cannot establish real-world reliability.'
    elif any(c.assessment and c.assessment.label=='contradicted' for c in material):
        label='misinformation';why='Provisional: at least one central checkable claim has multiple source-grounded contradictions; inspect references.'
    elif assessed and coverage>=0.75 and all(c.assessment and c.assessment.label=='supported' for c in assessed) and transcript_complete and status=='completed' and not limited and not any(c.assessment and c.assessment.label == 'mixed' for c in material):
        label='trusted';why='Provisional: materially important claims are covered by multiple grounded sources; this is not a guarantee.'
    else:
        label='needs_double_check';why='Available evidence does not support a sufficiently complete and consistent video-level conclusion.'
    return VideoAssessment(label=label,rationale=why,material_claim_ids=material_ids,
        assessed_claim_ids=[c.claim_id for c in assessed],coverage=round(coverage,4),
        limitations=limitations,rule_version=RULE_VERSION)
