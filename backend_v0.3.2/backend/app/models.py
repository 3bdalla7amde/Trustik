from __future__ import annotations

from datetime import date
from typing import Annotated, Literal
from pydantic import (BaseModel, ConfigDict, Field, StringConstraints, ValidationError, ValidationInfo,
                      field_validator, model_validator)

VERSION = "0.3.0-draft"
PREVIOUS = "0.2.0-draft"
LEGACY = "0.1.0-draft"
from pydantic import model_validator
WireVersion = Literal[VERSION, PREVIOUS, LEGACY]
Completeness = Literal["complete", "truncated", "unknown"]
AssertionStatus = Literal["asserted", "quoted", "rejected", "hypothetical", "ambiguous"]
ClaimType = Literal["factual", "attribution", "interpretive", "other"]
Importance = Literal["central", "secondary"]
ContentType = Literal["factual", "interpretive", "mixed", "non_checkable"]
EvidenceRole = Literal["support", "contradict", "background", "irrelevant", "uncertain"]
PassageStance = Literal["supports", "contradicts", "background", "irrelevant", "uncertain"]
InterpretationStance = Literal["support", "contradict", "mixed", "insufficient"]
ErrorCategory = Literal["validation", "transport", "rate_limit", "provider", "retrieval", "interpretation",
                        "http", "internal"]
NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

class Transcript(Strict):
    text: str = Field(min_length=1, max_length=20000)
    language: str = Field(min_length=1, max_length=64)
    source: Literal["native_captions", "asr", "ocr"]
    completeness: Completeness

class Context(Strict):
    description: str = Field(default="", max_length=4000)
    published_at_unix: int | None = Field(default=None, strict=True, ge=1, le=253402300799)
    # Reach metadata for prioritising videos. It never enters the claim assessment or the video verdict.
    view_count: int | None = Field(default=None, strict=True, ge=0, le=10**13)
    stats_captured_at_unix: int | None = Field(default=None, strict=True, ge=1, le=253402300799)

    @model_validator(mode="after")
    def view_count_needs_capture_time(self):
        if self.view_count is not None and self.stats_captured_at_unix is None:
            raise ValueError("view_count requires stats_captured_at_unix")
        return self

class Options(Strict):
    max_claims: int = Field(default=5, ge=1, le=20)
    deadline_ms: float = Field(default=45000, ge=0, le=120000)

class Client(Strict):
    extension_version: str | None = None
    time_to_transcript_ms: float | None = Field(default=None, ge=0)
    # Epoch milliseconds when the video became the active one in the feed, if it already had at request time.
    active_at_unix_ms: int | None = Field(default=None, strict=True, ge=1, le=253402300799999)

class AnalyzeRequest(Strict):
    model_config = ConfigDict(json_schema_extra={
        "allOf": [{
            "if": {"properties": {"contract_version": {"enum": [LEGACY, PREVIOUS]}}},
            "then": {"properties": {"context": {"not": {
                "type": "object", "anyOf": [{"required": ["published_at_unix"]}, {"required": ["view_count"]},
                                            {"required": ["stats_captured_at_unix"]}]
            }}}},
        }],
    })

    contract_version: WireVersion
    request_id: str = Field(min_length=8, max_length=64)
    video_id: str = Field(pattern=r"^[0-9]{8,}$")
    transcript: Transcript
    context: Context | None = None
    options: Options = Field(default_factory=Options)
    client: Client | None = None

    @field_validator("context")
    @classmethod
    def validate_context_version(cls, value: Context | None, info: ValidationInfo) -> Context | None:
        if (value is not None and info.data.get("contract_version") in (LEGACY, PREVIOUS)
                and value.model_fields_set & {"published_at_unix", "view_count", "stats_captured_at_unix"}):
            raise ValueError("published_at_unix, view_count and stats_captured_at_unix require contract version 0.3.0-draft")
        return value

class Span(Strict):
    start_char: int = Field(ge=0, strict=True)
    end_char: int = Field(ge=0, strict=True)


class TimeScope(Strict):
    """When the claim applies, resolved to calendar dates by the claim extractor."""
    kind: Literal['timeless', 'event', 'ongoing', 'unresolved']
    start: str | None = None
    end: str | None = None


class SearchPart(Strict):
    """One separately searchable fact inside a claim. Steers retrieval only; the claim keeps one verdict."""
    part: Annotated[NonBlank, Field(max_length=300)]
    search_query: Annotated[NonBlank, Field(max_length=300)]


class ClaimDraft(Strict):
    """Provider fields. The backend supplies the identity and resolves the quote to an exact span."""
    model_config = ConfigDict(strict=True)

    text: str
    source_quote: str
    domain: Annotated[NonBlank, Field(max_length=60)]
    importance: Importance
    asserted_evidence: list[Annotated[NonBlank, Field(max_length=300)]] = Field(max_length=5)
    search_query: str
    search_query_alt: Annotated[NonBlank, Field(max_length=300)] | None = None  # same query, other language
    search_parts: list[SearchPart] = Field(default_factory=list, max_length=3)  # extra searches, one per fact
    assertion_status: AssertionStatus
    centrality_reason: Annotated[NonBlank, Field(max_length=500)]
    claim_type: ClaimType
    time_reference: Annotated[NonBlank, Field(max_length=300)] | None
    time_scope: TimeScope | None = None

    @field_validator('search_query_alt', mode='before')
    @classmethod
    def tolerate_bad_alt_query(cls, value):
        # The second query is a bonus: a bad one is dropped and never costs the claim.
        value = ' '.join(value.split()) if isinstance(value, str) else ''
        return value if 0 < len(value) <= 300 else None

    @field_validator('search_parts', mode='before')
    @classmethod
    def tolerate_bad_parts(cls, value):
        # Parts are a bonus like the second query: malformed ones are dropped and never cost the claim.
        parts = []
        for item in value if isinstance(value, list) else ():
            if isinstance(item, SearchPart):
                item = item.model_dump()
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ('part', 'search_query')):
                continue
            part, query = ' '.join(item['part'].split()), ' '.join(item['search_query'].split())
            if 0 < len(part) <= 300 and 0 < len(query) <= 300:
                parts.append({'part': part, 'search_query': query})
        return parts[:3]

    @field_validator('time_scope', mode='before')
    @classmethod
    def tolerate_bad_time_scope(cls, value):
        # A malformed time must not discard the claim. Without a scope the spoken phrase is parsed instead.
        if not isinstance(value, dict) or value.get('kind') not in {'timeless', 'event', 'ongoing', 'unresolved'}:
            return value if isinstance(value, TimeScope) else None
        start, end = value.get('start'), value.get('end')
        try:
            valid = date.fromisoformat(start or end) <= date.fromisoformat(end or start)
        except (TypeError, ValueError):
            valid = False
        if value['kind'] in {'event', 'ongoing'} and valid:
            return {'kind': value['kind'], 'start': start or end, 'end': end or start}
        return {'kind': 'unresolved' if value['kind'] == 'event' else value['kind']}


class VisualSignal(Strict):
    needs_visual_context: bool
    visual_reason: Literal['references_graph', 'references_on_screen_text',
                           'caption_insufficient', 'visual_claim_possible'] | None
    visual_targets: list[Literal['keyframes', 'ocr_slides', 'ocr_frames']] = Field(max_length=3)
    claim_extraction_version: Literal['visual-1'] = 'visual-1'

    @model_validator(mode='after')
    def validate_targets(self):
        if (self.needs_visual_context != bool(self.visual_reason) or
                self.needs_visual_context != bool(self.visual_targets) or
                len(set(self.visual_targets)) != len(self.visual_targets)):
            raise ValueError('Visual context signal is inconsistent')
        return self


class ExtractionDraft(Strict):
    model_config = ConfigDict(strict=True)

    central_message: Annotated[NonBlank, Field(max_length=800)]
    content_type: ContentType
    domains: list[Annotated[NonBlank, Field(max_length=60)]]
    claims: list[ClaimDraft]
    visual_context: VisualSignal | None = None


class ExtractedClaim(ClaimDraft):
    text: Annotated[NonBlank, Field(max_length=500)]
    source_quote: NonBlank
    search_query: Annotated[NonBlank, Field(max_length=300)]
    claim_id: NonBlank
    span: Span

    @property
    def search_terms(self) -> str:
        """Every query, for matching pages written in either language or found for one part."""
        queries = [self.search_query, self.search_query_alt, *(part.search_query for part in self.search_parts)]
        return ' '.join(query for query in queries if query)


class RejectedClaim(Strict):
    candidate_index: int = Field(ge=0)
    reason: Literal["invalid_claim_text", "unresolved_anchor", "ambiguous_scope"]
    importance: Importance = "secondary"
    text: str | None = None
    detail: str | None = None


class ExtractionResult(ExtractionDraft):
    schema_version: Literal["1"]
    video_id: str = Field(pattern=r"^[0-9]{8,}$")
    transcript_completeness: Completeness
    claims: list[ExtractedClaim] = Field(max_length=20)
    rejected_claims: list[RejectedClaim]

    @model_validator(mode="after")
    def validate_claim_links(self, info: ValidationInfo) -> ExtractionResult:
        if len({claim.claim_id for claim in self.claims}) != len(self.claims):
            raise ValueError("extracted claim IDs must be unique")
        transcript = (info.context or {}).get("transcript")
        if transcript is not None:
            encoded = transcript.encode("utf-16-le")
            for claim in self.claims:
                start, end = 2 * claim.span.start_char, 2 * claim.span.end_char
                if not 0 <= start < end <= len(encoded) or encoded[start:end] != claim.source_quote.encode("utf-16-le"):
                    raise ValueError("extracted claim span must select its exact transcript quote")
        return self


class CentralityConflict(Strict):
    extracted_claim_ids: list[str]
    proposed_claim_ids: list[str]
    explanation: str

class FactCheckReview(Strict):
    review_id: str | None = None  # v0.2; removed for original v0.1 callers.
    publisher: str
    url: str
    textual_rating: str
    publisher_site: str | None = None
    title: str | None = None
    claim_reviewed: str | None = None
    review_date: str | None = None
    language: str | None = None

class FactCheck(Strict):
    state: Literal["reviews_found", "no_matching_review_found", "lookup_failed", "not_attempted"]
    reviews: list[FactCheckReview] = Field(default_factory=list)
    query_used: str | None = None
    error_code: str | None = None


class PassageAssessment(Strict):
    model_config = ConfigDict(strict=True)

    stance: PassageStance
    # A decisive quote is validated against the exact supplied passage by the checker.
    quote: Annotated[NonBlank, Field(max_length=2000)] | None
    scope: Annotated[NonBlank, Field(max_length=500)]
    qualifications: list[Annotated[NonBlank, Field(max_length=300)]] = Field(max_length=5)
    limitations: list[Annotated[NonBlank, Field(max_length=300)]] = Field(max_length=5)
    quote_found_in_page: bool | None = None
    quote_normalization: Literal['literal', 'arabic_whitespace_v1', 'near_exact_v1'] | None = None


class DocumentRetrieval(Strict):
    status: Literal['retrieved', 'not_selected', 'unsafe_destination', 'timeout', 'blocked',
                    'inaccessible', 'unsupported_content', 'too_large', 'extraction_failed', 'network_error',
                    'unavailable']
    error_code: str | None = None
    document_id: str | None = None
    final_url: str | None = None
    primary_reference_url: str | None = None
    published_on: str | None = None
    retrieved_at: str | None = None
    passage: str | None = None
    cache: Literal['fresh', 'stored', 'coalesced'] | None = None
    duration_ms: float = Field(default=0.0, ge=0)
    http_requests: int = Field(default=0, ge=0)
    bytes_received: int = Field(default=0, ge=0)
    attempted: bool | None = None
    extractor: str | None = None
    body_truncated: bool | None = None


class DatePeriod(Strict):
    start: str
    end: str


class EvidenceTiming(Strict):
    status: Literal['aligned', 'different_period', 'insufficient_precision',
                    'unknown_claim_period', 'unknown_event_period']
    claim_period: DatePeriod | None = None
    event_period: DatePeriod | None = None
    event_reference: str | None = None
    video_published_at: str | None = None
    source_published_on: str | None = None
    source_reviewed_on: str | None = None
    evidence_retrieved_at: str | None = None
    accepted: bool | None = None  # whether the source's date lets it count; null in older results

    @property
    def counts(self) -> bool:
        return self.accepted if self.accepted is not None else self.status == 'aligned'


class SourceProvenance(Strict):
    source_id: str
    canonical_url: str | None = None
    publisher_id: str | None = None
    tier: Literal["tier_1", "tier_2", "unverified"]
    authentication_rule: Literal["allowlisted_https_host", "registered_primary_url", "untrusted_publisher",
                                 "unregistered_source", "invalid_url"]
    primary_acceptance_rule: Literal["registered_official_record", "registered_originating_publication"] | None = None
    primary_claim_match: bool | None = None
    verification_reference: str | None = None
    registered_publication_date: str | None = None
    independence_state: Literal["reviewed_origin", "shared_unverified", "conflicting_origins", "unknown"] = "unknown"
    independence_group: str | None = None
    independence_reasons: list[str] = Field(default_factory=list)


class Evidence(Strict):
    evidence_id: str
    provider: Literal["google_factcheck", "gemini_grounded_search", "tavily_search", "serper_search"]
    kind: Literal["published_review", "grounded_source"]
    title: str
    url: str
    publisher: str
    quote_or_summary: str | None = None
    original_rating: str | None = None
    date: str | None = None
    source_class: Literal["fact_checker", "authoritative", "unknown"] = "unknown"
    source_verified: bool = False  # Independent source verification, separate from page retrieval.
    evidence_checked_at: str | None = None  # Time the model assessed the cited excerpt.
    retrieval_attempt_id: str | None = None
    retrieved_at: str | None = None
    source_provenance: SourceProvenance | None = None
    document_retrieval: DocumentRetrieval | None = None
    search_snippet: str | None = None
    search_query: str | None = None
    evidence_basis: Literal['search_snippet', 'retrieved_page', 'published_review'] | None = None
    temporal_assessment: EvidenceTiming | None = None
    relevance: Literal["relevant", "partial", "unrelated"] | None = None  # Gemini interpretation, not source fact.
    stance: Literal["support", "contradict", "mixed", "unknown"] | None = None
    role: EvidenceRole | None = None
    passage_assessment: PassageAssessment | None = None
    model_origin_group: int | None = Field(default=None, ge=1)
    interpretation_note: str | None = None
    downgrade_reason: str | None = Field(default=None, max_length=80)  # why the model's support/contradict was withdrawn
    mock: bool = False

class ClaimPolicyTrace(Strict):
    interpretation_available: bool
    asserted_in_extraction: bool
    endorsement_confirmed: bool
    factual_proposition: bool
    direct_match: bool
    structured_stance: InterpretationStance | None = None
    explanation_stance: InterpretationStance | None = None
    structured_stance_consistent: bool
    explanation_stance_consistent: bool | None = None
    direct_support_ids: list[str]
    direct_contradiction_ids: list[str]
    conflicting_direct_evidence: bool
    reputable_review_threshold_met: bool
    independent_web_threshold_met: bool
    reputable_review_ids: list[str]
    independent_web_ids: list[str]
    min_independent_web_sources: int
    source_policy_version: str | None = None
    source_verification_enabled: bool | None = None
    policy_mode: str | None = None
    public_evidence_verified: bool | None = None
    primary_record_ids: list[str] | None = None
    primary_record_threshold_met: bool | None = None


class ClaimAssessment(Strict):
    label: Literal["supported", "contradicted", "mixed", "inconclusive", "not_assessed"]
    rationale: str
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    rule_version: str = "gemini-grounded-v0.4"
    policy_trace: ClaimPolicyTrace | None = None

class Claim(Strict):
    claim_id: str
    text: str
    fact_check: FactCheck
    domain: str = "other"
    importance: Literal["central", "secondary"] = "secondary"
    source_quote: str | None = None
    span: Span | None = None
    asserted_evidence: list[str] = Field(default_factory=list)  # Video says this, NOT external verification.
    evidence: list[Evidence] = Field(default_factory=list)
    assessment: ClaimAssessment | None = None
    interpretation_rationale: str | None = None

class Attempt(Strict):
    attempt_id: str
    stage_id: str
    provider: str
    model: str | None = None
    attempt_number: int | None = Field(default=None, ge=1)
    validation_check: str | None = None
    status: Literal["ok", "empty", "failed", "timeout", "skipped"]
    duration_ms: float = Field(ge=0)
    error_code: str | None = None
    error_category: ErrorCategory | None = None
    result_count: int | None = Field(default=None, ge=0)
    mock: bool = False

class EvidenceRetrievalStats(Strict):
    serper_results_found: int
    snippets_provided: int
    webpages_attempted: int
    webpages_retrieved: int
    retrieval_failures: int
    failure_causes: dict[str, int]
    webpages_skipped_due_to_budget: int


class ServerTimings(Strict):
    total_ms: float = Field(ge=0)
    document_retrieval_ms: float | None = Field(default=None, ge=0)
    evidence_retrieval: EvidenceRetrievalStats | None = None
    claim_extraction_ms: float | None = Field(default=None, ge=0)
    fact_check_ms: float | None = Field(default=None, ge=0)
    evidence_interpretation_ms: float | None = Field(default=None, ge=0)
    grounded_search_ms: float | None = Field(default=None, ge=0)
    assessment_ms: float | None = Field(default=None, ge=0)
    lookups: list[dict] = Field(default_factory=list)

UncertaintyCode = Literal["insufficient_evidence", "context_mismatch", "time_sensitive", "conflicting_evidence",
                          "incomplete_coverage", "interpretive_disagreement", "non_checkable", "misleading_context"]
ReasonCode = Literal[UncertaintyCode, "central_claim_supported", "central_claim_contradicted", "secondary_claim_contradicted",
                     "conclusion_contradicted"]


class AssessmentReason(Strict):
    code: ReasonCode
    explanation: str
    claim_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    direct_match: bool = False


class VideoPolicyTrace(Strict):
    real_analysis: bool
    analysis_completed: bool
    analysis_usable: bool
    interpretation_available: bool
    transcript_complete: bool
    main_message_verifiable: bool
    main_message_coverage_reported: bool
    centrality_agrees: bool
    extraction_candidates_valid: bool
    checkable_central_claims_present: bool
    all_central_claims_supported: bool
    supported_central_claim_ids: list[str]
    contradicted_central_claim_ids: list[str]
    unresolved_central_claim_ids: list[str]
    trusted_eligible: bool
    misinformation_eligible: bool


class VideoAssessment(Strict):
    label: Literal["trusted", "misinformation", "misleading", "trusted_with_minor_misinformation",
                   "disinformation", "partly_verified", "unverified", "unassessed"]
    # Public badge: the only verdict the extension shows. Everything else goes in reasons/details.
    badge: Literal["trusted", "misleading", "misinformation", "none"] = "none"
    rationale: str
    reasons: list[AssessmentReason] = Field(default_factory=list)
    main_message_assessed: bool = False
    evidence_checked_at: str | None = None
    material_claim_ids: list[str] = Field(default_factory=list)
    assessed_claim_ids: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    coverage: float = Field(default=0.0, ge=0.0, le=1.0)  # Measured coverage, NOT truth score.
    rule_version: str = "gemini-grounded-v0.4"
    policy_trace: VideoPolicyTrace | None = None

class ValidationIssue(Strict):
    path: list[str | int]
    type: str


def validation_issues(error: ValidationError) -> list[ValidationIssue]:
    issues = []
    for detail in error.errors(include_input=False, include_context=False, include_url=False)[:20]:
        path = list(detail["loc"])
        if detail["type"] == "extra_forbidden":
            path[-1] = "<extra>"
        issues.append(ValidationIssue(path=path, type=detail["type"]))
    return issues


class ErrorInfo(Strict):
    code: str
    message: str
    retryable: bool
    retry_after_ms: int | None = None
    category: ErrorCategory | None = None
    validation_issues: list[ValidationIssue] | None = None

class AnalyzeResponse(Strict):
    contract_version: str
    request_id: str | None
    video_id: str | None
    status: Literal["completed", "no_checkable_claims", "partial", "failed"]
    claims: list[Claim] = Field(default_factory=list)
    server_timings: ServerTimings
    uncertainty_notes: list[str] = Field(default_factory=list)
    models: dict[str,str] = Field(default_factory=dict)
    telemetry: dict = Field(default_factory=dict)
    error: ErrorInfo | None = None
    # v0.2 extensions; removed from wire serialization for legacy v0.1 callers.
    analysis_id: str | None = None
    video_assessment: VideoAssessment | None = None
    pipeline_stages: list[Attempt] = Field(default_factory=list)
    mock: bool = False
    extraction: ExtractionResult | None = None
    centrality_conflict: CentralityConflict | None = None

    def for_version(self, version: str) -> dict:
        response = self.model_dump(exclude_none=True)
        response["contract_version"] = version
        if version == VERSION:
            if self.extraction is not None:
                # A null reference is an explicit absence of time information.
                response["extraction"] = self.extraction.model_dump(exclude={"visual_context"} if self.extraction.visual_context is None else None)
            # Preserve explicit null for passages without a quotation.
            for claim, encoded in zip(self.claims, response["claims"], strict=True):
                for evidence, item in zip(claim.evidence, encoded["evidence"], strict=True):
                    if evidence.passage_assessment is not None:
                        item["passage_assessment"]["quote"] = evidence.passage_assessment.quote
                    if evidence.document_retrieval and evidence.document_retrieval.status == 'retrieved':
                        item["document_retrieval"]["published_on"] = evidence.document_retrieval.published_on
                    if evidence.temporal_assessment is not None:
                        item["temporal_assessment"] = evidence.temporal_assessment.model_dump()
            return response
        response.pop("extraction", None)
        response.pop("centrality_conflict", None)
        if "video_assessment" in response:
            assessment = response["video_assessment"]
            assessment.pop("policy_trace", None)
            assessment["label"] = {
                "misleading": "misinformation",
                "trusted_with_minor_misinformation": "partly_verified",
            }.get(assessment["label"], assessment["label"])
            for reason in assessment["reasons"]:
                reason["code"] = {
                    "misleading_context": "context_mismatch",
                    "secondary_claim_contradicted": "incomplete_coverage",
                }.get(reason["code"], reason["code"])
        for claim in response["claims"]:
            claim.pop("interpretation_rationale", None)
            if "assessment" in claim:
                claim["assessment"].pop("policy_trace", None)
            for source in claim["evidence"]:
                source.pop("role", None)
                source.pop("model_origin_group", None)
                source.pop("passage_assessment", None)
                source.pop("source_provenance", None)
                source.pop("retrieved_at", None)
                source.pop("document_retrieval", None)
                source.pop("search_snippet", None)
                source.pop("search_query", None)
                source.pop("evidence_basis", None)
                source.pop("temporal_assessment", None)
        response["server_timings"].pop("document_retrieval_ms", None)
        response["server_timings"].pop("evidence_retrieval", None)
        if "error" in response:
            for key in ("category", "validation_issues"):
                response["error"].pop(key, None)
        for stage in response.get("pipeline_stages", []):
            stage.pop("error_category", None)
            stage.pop("model", None)
            stage.pop("attempt_number", None)
            stage.pop("validation_check", None)
        if version == LEGACY:
            for key in ("analysis_id", "video_assessment", "pipeline_stages", "mock", "telemetry"):
                response.pop(key, None)
            for claim in response.get("claims", []):
                for key in ("domain", "importance", "source_quote", "asserted_evidence", "evidence", "assessment"):
                    claim.pop(key, None)
                for review in claim.get("fact_check", {}).get("reviews", []):
                    review.pop("review_id", None)
            response.get("models", {}).pop("evidence_interpreter", None)
            for key in ("evidence_interpretation_ms", "grounded_search_ms", "assessment_ms"):
                response["server_timings"].pop(key, None)
            # v0.1 lookups must only contain claim_id and duration_ms.
            response["server_timings"]["lookups"] = [
                {"claim_id": x["claim_id"], "duration_ms": x["duration_ms"]}
                for x in response["server_timings"].get("lookups", [])
            ]
        return response
