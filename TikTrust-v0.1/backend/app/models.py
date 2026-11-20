from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

VERSION = "0.2.0-draft"
LEGACY = "0.1.0-draft"

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

class Transcript(Strict):
    text: str = Field(min_length=1, max_length=20000)
    language: str = Field(min_length=1, max_length=64)
    source: Literal["native_captions", "asr", "ocr"]
    completeness: Literal["complete", "truncated", "unknown"]

class Context(Strict):
    description: str = Field(default="", max_length=4000)

class Options(Strict):
    max_claims: int = Field(default=5, ge=1, le=20)
    deadline_ms: float = Field(default=45000, ge=0, le=120000)

class Client(Strict):
    extension_version: str | None = None
    time_to_transcript_ms: float | None = Field(default=None, ge=0)

class AnalyzeRequest(Strict):
    contract_version: Literal["0.1.0-draft", "0.2.0-draft"]
    request_id: str = Field(min_length=8, max_length=64)
    video_id: str = Field(pattern=r"^[0-9]{8,}$")
    transcript: Transcript
    context: Context | None = None
    options: Options = Field(default_factory=Options)
    client: Client | None = None

class Span(Strict):
    start_char: int = Field(ge=0)
    end_char: int = Field(ge=0)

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
    source_verified: bool = False  # Was the source itself fetched and independently checked? MVP: False.
    retrieval_attempt_id: str | None = None
    relevance: Literal["relevant", "partial", "unrelated"] | None = None  # Gemini interpretation, not source fact.
    stance: Literal["support", "contradict", "mixed", "unknown"] | None = None
    interpretation_note: str | None = None
    mock: bool = False

class ClaimAssessment(Strict):
    label: Literal["supported", "contradicted", "mixed", "inconclusive", "not_assessed"]
    rationale: str
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    rule_version: str = "gemini-grounded-v0.4"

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

class Attempt(Strict):
    attempt_id: str
    stage_id: str
    provider: str
    status: Literal["ok", "empty", "failed", "timeout", "skipped"]
    duration_ms: float = Field(ge=0)
    error_code: str | None = None
    result_count: int | None = Field(default=None, ge=0)
    mock: bool = False

class ServerTimings(Strict):
    total_ms: float = Field(ge=0)
    claim_extraction_ms: float | None = Field(default=None, ge=0)
    fact_check_ms: float | None = Field(default=None, ge=0)
    evidence_interpretation_ms: float | None = Field(default=None, ge=0)
    grounded_search_ms: float | None = Field(default=None, ge=0)
    assessment_ms: float | None = Field(default=None, ge=0)
    lookups: list[dict] = Field(default_factory=list)

class VideoAssessment(Strict):
    label: Literal["trusted", "needs_double_check", "misinformation", "disinformation", "unassessed"]
    rationale: str
    material_claim_ids: list[str] = Field(default_factory=list)
    assessed_claim_ids: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    coverage: float = Field(default=0.0, ge=0.0, le=1.0)  # Measured coverage, NOT truth score.
    rule_version: str = "gemini-grounded-v0.4"

class ErrorInfo(Strict):
    code: str
    message: str
    retryable: bool
    retry_after_ms: int | None = None

class AnalyzeResponse(Strict):
    contract_version: str
    request_id: str
    video_id: str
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

    def for_version(self, version: str) -> dict:
        if version == LEGACY:
            response = self.model_dump(exclude_none=True)
            response["contract_version"] = LEGACY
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
        return self.model_dump(exclude_none=True)
