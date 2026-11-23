"""Deterministic assessment over structured interpretations of retrieved evidence."""
from __future__ import annotations

from itertools import combinations
from urllib.parse import urlparse

from .crawl import quote_normalization
from .models import (AssessmentReason, Claim, ClaimAssessment, ClaimPolicyTrace, ExtractedClaim,
                     ExtractionResult, VideoAssessment, VideoPolicyTrace)
from .providers import ClaimReview, TranscriptEvaluation
from .sources import SOURCE_POLICY_VERSION, SourceRegistry, classify_sources, default_registry, source_domain

RULE_VERSION = 'v0.9-verdict-policy'
PASSAGE_RULE_VERSION = 'v0.10-source-reliability-policy'
MODEL_RULE_VERSION = 'v0.11-model-stance-policy'
MODEL_RATIONALE = "Gemini's reading of the retrieved sources. Not independently verified."
FACTUAL_TYPES = {'factual', 'attribution'}
DIRECTIONS = {'support', 'contradict'}


def _independent_web_sources(candidates, minimum, *, separate_known_publishers=False, require_retrieved=False):
    for group in combinations(candidates, minimum):
        domains, origins, excerpts, evidence = zip(*group)
        if require_retrieved and not any(item.document_retrieval and item.document_retrieval.status == 'retrieved'
                                         for item in evidence):
            continue  # snippets may corroborate a fetched page but cannot settle a claim alone
        if len(set(domains)) == len(set(origins)) == len(set(excerpts)) == minimum:
            if separate_known_publishers:
                publishers = [item.source_provenance.publisher_id for item in evidence
                              if item.source_provenance.publisher_id is not None]
                if len(publishers) != len(set(publishers)):
                    continue
            return evidence
    return ()


def _reputable_review(evidence, host, reputable_sites):
    return (evidence.provider == 'google_factcheck' and evidence.original_rating
            and any(host == site or host.endswith('.' + site) for site in reputable_sites))


def _reviewed_web_source(evidence):
    source = evidence.source_provenance
    return (evidence.provider == 'serper_search' and source.tier == 'tier_1'
            and source.independence_state == 'reviewed_origin')


def _eligible_source(evidence, host, reputable_sites):
    source = evidence.source_provenance
    return (bool(source.primary_claim_match) or _reviewed_web_source(evidence)
            or (source.tier == 'tier_1' and _reputable_review(evidence, host, reputable_sites)))


def _model_citations(claim: Claim, review: ClaimReview, stance: str) -> list[str]:
    passage_stance = 'supports' if stance == 'support' else 'contradicts'
    cited = []
    for source in review.sources:
        if source.timing is not None and source.timing.status != 'aligned':
            continue
        evidence = claim.evidence[source.source_id - 1]
        passage = source.passage or evidence.passage_assessment
        role_matches = source.role == stance
        if not role_matches and not (passage and passage.stance == passage_stance):
            continue
        document = evidence.document_retrieval
        retrieved = document is not None and document.status == 'retrieved'
        snippet_only = evidence.kind == 'grounded_source' and not retrieved
        if not role_matches or snippet_only:
            text = document.passage if retrieved else evidence.search_snippet
            if not passage or not quote_normalization(passage.quote, text or ''):
                continue
        cited.append(evidence.evidence_id)
    return cited


def assess_claim(claim: Claim, extracted: ExtractedClaim, review: ClaimReview | None, *,
                 reputable_sites: tuple[str, ...] = (), min_independent_web_sources: int = 2,
                 source_registry: SourceRegistry | None = None, source_verification_enabled: bool = True,
                 policy_mode: str = 'strict') -> ClaimAssessment:
    diagnostic_registry = source_registry
    if diagnostic_registry is None and not source_verification_enabled:
        diagnostic_registry = default_registry(reputable_sites)
    if diagnostic_registry is not None:
        classify_sources(claim.evidence, extracted, diagnostic_registry)
    asserted = extracted.assertion_status == 'asserted'
    endorsed = bool(review and review.asserted)
    exact = bool(review and review.evidence_match == 'direct')
    stance = review.interpretation.stance if review else None
    direct = {'support': [], 'contradict': []}
    if exact:
        for source in review.sources:
            evidence = claim.evidence[source.source_id - 1]
            excerpt = ' '.join((evidence.quote_or_summary or '').casefold().split())
            url = evidence.url if source_registry is None else evidence.source_provenance.canonical_url
            if not source_verification_enabled:
                document = evidence.document_retrieval
                url = evidence.source_provenance.canonical_url or (document and document.final_url) or evidence.url
            host = (urlparse(url).hostname or '').lower() if url else ''
            if (source.role in DIRECTIONS and not evidence.mock and excerpt and host
                    and (not source_verification_enabled or source_registry is None
                         or _eligible_source(evidence, host, reputable_sites))):
                direct[source.role].append((evidence, host, excerpt, source.origin_group))
    support_ids = sorted(e.evidence_id for e, *_ in direct['support'])
    contradiction_ids = sorted(e.evidence_id for e, *_ in direct['contradict'])
    conflict = bool(support_ids and contradiction_ids)
    stance_consistent = bool(review and (stance not in DIRECTIONS or (direct[stance] and not conflict)))
    candidates = sorted(direct.get(stance, ()), key=lambda item: item[0].evidence_id)
    reputable = [
        evidence for evidence, host, _, _ in candidates
        if _reputable_review(evidence, host, reputable_sites)
        and (source_registry is None or evidence.source_provenance.tier == 'tier_1')
    ]
    primary = ([evidence for evidence, *_ in candidates if evidence.source_provenance.primary_claim_match]
               if diagnostic_registry is not None else [])
    if not source_verification_enabled:
        # Reuse the copy groups without requiring verified publishers or reviewed origins.
        web = []
        for evidence, host, excerpt, origin in candidates:
            provenance = evidence.source_provenance
            # A source without a model origin is its own group unless code already grouped it as a copy.
            group = provenance.independence_group or (
                f'model:{origin}' if origin is not None else f'solo:{provenance.source_id}')
            web.append((source_domain(host), group, excerpt, evidence))
    elif source_registry is None:
        web = [
            (source_domain(host), origin, excerpt, evidence)
            for evidence, host, excerpt, origin in candidates
            if evidence.provider == 'serper_search' and origin is not None
        ]
    else:
        web = [
            (evidence.source_provenance.publisher_id, evidence.source_provenance.independence_group, excerpt, evidence)
            for evidence, _, excerpt, _ in candidates if _reviewed_web_source(evidence)
        ]
    independent = _independent_web_sources(web, min_independent_web_sources,
                                           separate_known_publishers=not source_verification_enabled,
                                           require_retrieved=(not source_verification_enabled and any(
                                               e.document_retrieval is not None for e in claim.evidence)))
    qualifying = (reputable or primary or independent) if source_verification_enabled else independent
    trace = ClaimPolicyTrace(
        interpretation_available=review is not None,
        asserted_in_extraction=asserted, endorsement_confirmed=endorsed,
        factual_proposition=extracted.claim_type in FACTUAL_TYPES, direct_match=exact,
        structured_stance=stance, explanation_stance=review.rationale_stance if review else None,
        structured_stance_consistent=stance_consistent,
        explanation_stance_consistent=(review.rationale_stance == stance
                                       if review and review.rationale_stance is not None else None),
        direct_support_ids=support_ids, direct_contradiction_ids=contradiction_ids,
        conflicting_direct_evidence=conflict, reputable_review_threshold_met=bool(reputable),
        independent_web_threshold_met=bool(independent),
        reputable_review_ids=[e.evidence_id for e in reputable],
        independent_web_ids=[e.evidence_id for e in independent],
        min_independent_web_sources=min_independent_web_sources,
        source_policy_version=SOURCE_POLICY_VERSION if diagnostic_registry is not None else None,
        source_verification_enabled=source_verification_enabled,
        policy_mode=policy_mode,
        primary_record_ids=[e.evidence_id for e in primary] if diagnostic_registry is not None else None,
        primary_record_threshold_met=bool(primary) if diagnostic_registry is not None else None,
    )
    fields = {'policy_trace': trace, 'rule_version': PASSAGE_RULE_VERSION if source_registry is not None else RULE_VERSION}
    if policy_mode == 'model':
        fields['rule_version'] = MODEL_RULE_VERSION
    if not asserted or (review is not None and not endorsed):
        return ClaimAssessment(label='not_assessed', **fields,
                               rationale='The transcript does not establish this proposition as the speaker’s assertion.')
    if policy_mode == 'model':
        if stance == 'mixed':
            return ClaimAssessment(label='mixed', **fields, rationale=MODEL_RATIONALE)
        if exact and stance in DIRECTIONS:
            cited = _model_citations(claim, review, stance)
            if cited:
                if stance == 'support':
                    return ClaimAssessment(label='supported', **fields, supporting_evidence_ids=cited,
                                           rationale=MODEL_RATIONALE)
                return ClaimAssessment(label='contradicted', **fields, contradicting_evidence_ids=cited,
                                       rationale=MODEL_RATIONALE)
    elif endorsed and (conflict or (stance == 'mixed' and
                                   (source_registry is None or support_ids or contradiction_ids))):
        return ClaimAssessment(label='mixed', **fields,
                               rationale='The assessment found conflicting or qualified evidence.',
                               supporting_evidence_ids=support_ids, contradicting_evidence_ids=contradiction_ids)
    elif endorsed and stance in DIRECTIONS and stance_consistent and qualifying:
        ids = [item.evidence_id for item in qualifying]
        if stance == 'support':
            return ClaimAssessment(label='supported', **fields, supporting_evidence_ids=ids,
                                   rationale='Direct supporting evidence met the provisional source threshold.')
        return ClaimAssessment(label='contradicted', **fields, contradicting_evidence_ids=ids,
                               rationale='Direct contradicting evidence met the provisional source threshold.')
    why = 'The available direct evidence fell below the provisional source threshold.'
    if review and exact and not stance_consistent:
        why = 'The overall evidence stance disagreed with the eligible source roles.'
    return ClaimAssessment(label='inconclusive', **fields, rationale=why)


def assess_video(claims: list[Claim], status: str, *, transcript_complete: bool, limited: bool, mock: bool,
                 extraction: ExtractionResult | None = None, context: TranscriptEvaluation | None = None,
                 reasons: list[AssessmentReason] | None = None, evidence_checked_at: str | None = None,
                 rule_version: str = RULE_VERSION) -> VideoAssessment:
    material_ids = [claim.claim_id for claim in extraction.claims if claim.importance == 'central'] if extraction else []
    central_ids = set(material_ids)
    material = [claim for claim in claims if claim.claim_id in central_ids]
    checkable = [claim for claim in material if claim.assessment and claim.assessment.policy_trace
                 and claim.assessment.policy_trace.asserted_in_extraction
                 and claim.assessment.policy_trace.endorsement_confirmed
                 and claim.assessment.policy_trace.factual_proposition]
    supported = [c.claim_id for c in checkable if c.assessment.label == 'supported' and c.assessment.supporting_evidence_ids]
    contradicted = [c.claim_id for c in checkable if c.assessment.label == 'contradicted' and c.assessment.contradicting_evidence_ids]
    assessed_ids = set(supported + contradicted)
    unresolved = [claim_id for claim_id in material_ids if claim_id not in assessed_ids]
    coverage = len(assessed_ids) / len(material_ids) if material_ids else 0

    completed = status == 'completed'
    usable = status in {'completed', 'partial'}
    # Blocks only when checking invents a central claim; dropping one is tolerated.
    centrality_agrees = bool(context and set(context.central_claim_ids) <= central_ids)
    candidates_valid = extraction is not None and not any(r.importance == 'central' for r in extraction.rejected_claims)
    coverage_reported = bool(context and context.main_message_covered)
    verifiable = bool(context and context.main_message_verifiable)
    missing_visual = bool(extraction and extraction.visual_context and
                          extraction.visual_context.needs_visual_context)
    adequately_assessed = (not missing_visual and completed and not mock and transcript_complete and verifiable and coverage_reported
                           and centrality_agrees and candidates_valid and bool(material_ids) and not unresolved)
    all_supported = bool(material_ids) and len(supported) == len(material_ids)
    # A truncated caption track may hide the speaker rejecting the claim, so it cannot support a public warning.
    warning = usable and not mock and context is not None and bool(contradicted) and transcript_complete
    central_contradictions = {
        claim.claim_id: set(claim.assessment.contradicting_evidence_ids)
        for claim in checkable if claim.claim_id in contradicted
    }
    misleading_ids = {
        claim_id for reason in (reasons or []) if reason.code == 'misleading_context' and reason.direct_match
        for claim_id in reason.claim_ids if set(reason.evidence_ids) & central_contradictions.get(claim_id, set())
    }
    secondary_ids = {item.claim_id for item in extraction.claims
                     if item.importance == 'secondary' and item.assertion_status == 'asserted'
                     and item.claim_type in FACTUAL_TYPES} if extraction else set()
    secondary_errors = [
        claim for claim in claims if claim.claim_id in secondary_ids and claim.assessment
        and claim.assessment.label == 'contradicted' and claim.assessment.contradicting_evidence_ids
    ]
    central_supported = adequately_assessed and all_supported
    trusted = central_supported and not secondary_errors
    trace = VideoPolicyTrace(
        real_analysis=not mock, analysis_completed=completed, analysis_usable=usable,
        interpretation_available=context is not None, transcript_complete=transcript_complete,
        main_message_verifiable=verifiable, main_message_coverage_reported=coverage_reported,
        centrality_agrees=centrality_agrees, extraction_candidates_valid=candidates_valid,
        checkable_central_claims_present=bool(checkable), all_central_claims_supported=all_supported,
        supported_central_claim_ids=supported, contradicted_central_claim_ids=contradicted,
        unresolved_central_claim_ids=unresolved, trusted_eligible=trusted, misinformation_eligible=warning,
    )
    if warning and set(contradicted) == misleading_ids:
        label, why = 'misleading', 'Retrieved evidence directly challenges the transcript’s central framing or implication.'
    elif warning:
        label, why = 'misinformation', 'Direct evidence contradicts a central factual claim the speaker endorses.'
    elif central_supported and len(secondary_errors) == 1:
        label, why = ('trusted_with_minor_misinformation',
                      'Evidence supports all central claims and contradicts one secondary factual claim.')
    elif central_supported and secondary_errors:
        label, why = 'partly_verified', 'Evidence supports all central claims and contradicts multiple secondary claims.'
    elif trusted:
        label, why = 'trusted', 'Direct evidence supports every central claim in the complete transcript.'
    elif usable and not mock and context is not None and contradicted:
        label, why = ('unverified', 'Evidence contradicts a central claim, but the caption track may be incomplete, '
                      'so the speaker’s full position is uncertain.')
    elif status == 'no_checkable_claims':
        label, why = 'unassessed', 'No checkable claims were detected in the transcript.'
    elif mock:
        label, why = 'unassessed', 'Synthetic mode cannot establish real-world reliability.'
    elif not claims or not usable or (status == 'partial' and not assessed_ids):
        label, why = 'unassessed', 'No usable fact-check assessment was obtained.'
    elif context and not verifiable:
        label, why = 'unassessed', 'The central message is not a fact-checkable conclusion.'
    else:
        label, why = (('partly_verified', 'Some central claims were directly checked; others could not be resolved.')
                      if assessed_ids else ('unverified', 'Available evidence does not resolve the transcript’s main message.'))

    if any(e.document_retrieval and e.document_retrieval.status == 'retrieved' for claim in claims for e in claim.evidence):
        limitations = ['Quotation presence was checked in downloaded excerpts. Conclusions remain provisional.']
    else:
        limitations = ['Grounded sources were not independently downloaded or checked; conclusions are provisional.']
    if not transcript_complete:
        limitations.append('Caption track may be incomplete or inaccurate.')
    if missing_visual:
        limitations.append('Material visual context has not been assessed.')
    if limited:
        limitations.append('Claim extraction reached max_claims; other claims may have been omitted.')
    if status == 'partial':
        limitations.append('One or more analysis stages failed or timed out.')
    if mock:
        limitations.append('Synthetic test data, not a real assessment.')
    if any(claim.assessment and claim.assessment.rule_version == MODEL_RULE_VERSION for claim in claims):
        limitations.append("Claim labels are Gemini's unverified reading of search results.")

    details = list(reasons or [])
    if central_supported:
        for claim in secondary_errors:
            details.append(AssessmentReason(
                code='secondary_claim_contradicted', explanation=claim.assessment.rationale,
                claim_ids=[claim.claim_id], evidence_ids=claim.assessment.contradicting_evidence_ids, direct_match=True,
            ))
    if status == 'no_checkable_claims' or (context and not verifiable and not warning):
        details.insert(0, AssessmentReason(code='non_checkable', explanation=why, claim_ids=material_ids))
    elif not mock:
        for claim in material:
            assessment = claim.assessment
            if not assessment:
                continue
            directional = claim.claim_id in assessed_ids
            code = {
                'supported': 'central_claim_supported', 'contradicted': 'central_claim_contradicted',
                'mixed': 'conflicting_evidence', 'inconclusive': 'insufficient_evidence',
                'not_assessed': 'non_checkable',
            }[assessment.label]
            if assessment.label in {'supported', 'contradicted'} and not directional:
                continue
            if any(reason.code == code and claim.claim_id in reason.claim_ids for reason in details):
                continue
            cited = assessment.supporting_evidence_ids + assessment.contradicting_evidence_ids
            details.append(AssessmentReason(code=code, explanation=assessment.rationale, claim_ids=[claim.claim_id],
                                            evidence_ids=cited, direct_match=directional))
        if not adequately_assessed:
            missing = [text for ok, text in [
                (completed, 'analysis did not finish'), (transcript_complete, 'caption track may be incomplete'),
                (verifiable, 'central message is not fact-checkable'), (coverage_reported, 'checker reported the central message as not covered'),
                (centrality_agrees, 'checker found a central claim the extractor did not'),
                (candidates_valid, 'a central claim candidate was rejected'), (not unresolved, 'some central claims lack direct evidence'),
            ] if not ok]
            details.append(AssessmentReason(
                code='incomplete_coverage', explanation='Not fully assessed: ' + '; '.join(missing or ['unknown']) + '.',
                claim_ids=unresolved or material_ids,
            ))
    return VideoAssessment(
        label=label, rationale=why, material_claim_ids=material_ids,
        assessed_claim_ids=[claim_id for claim_id in material_ids if claim_id in assessed_ids],
        coverage=round(coverage, 4), reasons=details, main_message_assessed=adequately_assessed,
        evidence_checked_at=evidence_checked_at, limitations=limitations, rule_version=rule_version, policy_trace=trace,
    )
