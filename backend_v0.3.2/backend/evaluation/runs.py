"""Capture comparable checker outputs and bind them to the exact submitted inputs."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import AwareDatetime, Field, model_validator

from .annotations import (
    DECISIVE_BADGES, AnnotationDataset, AssertionStatus, Badge, Centrality, Digest, EvidenceStance,
    NonBlank, Record, VideoAnnotation, VideoId, fingerprint,
)


Checker = Literal["baseline", "redesigned", "llm_only"]
Status = Literal["completed", "partial", "no_checkable_claims", "failed"]
Verdict = Literal[Badge, "unverified", "unassessed", "disinformation", "trusted_with_minor_misinformation", "partly_verified"]
ErrorCategory = Literal["validation", "rate_limit", "transport", "provider", "retrieval",
                        "interpretation", "http", "internal", "unclassified"]
CATEGORIES = {"validation", "rate_limit", "transport", "provider", "retrieval", "interpretation", "http", "internal"}
WIRE_VERSIONS = {"baseline": "0.2.0-draft", "redesigned": "0.3.0-draft"}


class ErrorEvent(Record):
    category: ErrorCategory
    stage: NonBlank
    code: NonBlank


class ClaimPrediction(Record):
    claim_id: NonBlank
    text: NonBlank
    source_quote: str | None = None
    centrality: Centrality | None = None
    assertion_status: AssertionStatus | None = None
    evidence_stance: EvidenceStance | None = None


class VideoPrediction(Record):
    video_id: VideoId
    input_sha256: Digest
    status: Status
    verdict: Verdict | None = None
    badge: Badge | None = None
    mock: bool = Field(default=False, strict=True)
    policy_version: str | None = None
    cache_hit: bool = Field(default=False, strict=True)
    cached_at: AwareDatetime | None = None
    claims: list[ClaimPrediction] = Field(default_factory=list)
    errors: list[ErrorEvent] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_prediction(self) -> VideoPrediction:
        if len({claim.claim_id for claim in self.claims}) != len(self.claims):
            raise ValueError("predicted claim IDs must be unique within a video")
        if self.badge is not None and (self.mock or self.status not in {"completed", "partial"}):
            raise ValueError("a badge must match the verdict of a usable, real analysis")
        if self.status == "no_checkable_claims" and self.claims:
            raise ValueError("no_checkable_claims requires an empty claim list")
        return self


class PredictionRun(Record):
    schema_version: Literal["1"]
    checker: Checker
    backend_mode: Literal["live", "mock"] | None = None
    dataset_sha256: Digest
    started_at: AwareDatetime
    finished_at: AwareDatetime
    videos: list[VideoPrediction] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_run(self) -> PredictionRun:
        if self.finished_at < self.started_at:
            raise ValueError("the run must finish on or after its start time")
        if len({video.video_id for video in self.videos}) != len(self.videos):
            raise ValueError("prediction video IDs must be unique")
        if self.finished_at > datetime.now(timezone.utc):
            raise ValueError("the run cannot be dated in the future")
        return self


def common_input(dataset: AnnotationDataset, video: VideoAnnotation) -> dict:
    return {
        "video_id": video.video_id,
        "transcript": video.transcript.model_dump(),
        "context": {"description": video.description},
        "options": dataset.request_options.model_dump(),
    }


def verify_cohort(dataset: AnnotationDataset, run: PredictionRun) -> None:
    if run.dataset_sha256 != fingerprint(dataset):
        raise ValueError("prediction run uses a different frozen annotation file")
    if run.started_at < dataset.frozen_at:
        raise ValueError("predictions must be collected after the annotation freeze")
    expected = {video.video_id: fingerprint(common_input(dataset, video)) for video in dataset.videos}
    if {video.video_id: video.input_sha256 for video in run.videos} != expected:
        raise ValueError("the prediction run must cover the same videos and input hashes as the frozen cohort")


def _error_category(event: dict, stage: str) -> ErrorCategory:
    explicit = event.get("error_category", event.get("category"))
    if isinstance(explicit, str) and explicit in CATEGORIES:
        return explicit
    code = event.get("error_code", event.get("code", "unknown"))
    if code == "rate_limited" or code.endswith("_http_429"):
        return "rate_limit"
    if code in {"invalid_request", "payload_too_large", "invalid_response", "invalid_extraction_output"}:
        return "validation"
    if code in {"deadline_exceeded", "timeout", "transport_error"} or code.endswith(
        ("_timeout", "_network", "_connect", "_tls", "_proxy")
    ):
        return "transport"
    if code == "internal":
        return "internal"
    if "interpretation" in stage:
        return "interpretation"
    if stage.startswith(("fact_check", "grounded_search")) or code == "upstream_factcheck_failed":
        return "retrieval"
    if code == "upstream_llm_failed" or "claim_extraction" in stage:
        return "provider"
    return "unclassified"


def _errors(body: dict) -> list[ErrorEvent]:
    events = []
    for attempt in body.get("pipeline_stages", []):
        if attempt.get("error_code"):
            stage = attempt["stage_id"]
            events.append(ErrorEvent(category=_error_category(attempt, stage), stage=stage, code=attempt["error_code"]))
    error = body.get("error")
    if not events and error and error.get("code"):
        events.append(ErrorEvent(category=_error_category(error, "request"), stage="request", code=error["code"]))
    if not events and body["status"] in {"partial", "failed"}:
        events.append(ErrorEvent(category="unclassified", stage="request", code="missing_error_details"))
    return events


def _badge(checker: Checker, body: dict, claims: list[ClaimPrediction]) -> Badge | None:
    """Use the badge eligibility rules of the two existing extension versions."""
    assessment = body.get("video_assessment") or {}
    label = assessment.get("label")
    if "badge" in assessment:  # v0.5 backends decide the public badge themselves
        badge = assessment["badge"]
        usable = not body.get("mock", False) and body["status"] in {"completed", "partial"}
        return badge if usable and badge in DECISIVE_BADGES else None
    if body.get("mock", False) or body["status"] not in {"completed", "partial"} or label not in DECISIVE_BADGES:
        return None
    if checker == "baseline":
        return label
    material = assessment.get("material_claim_ids", [])
    trace = assessment.get("policy_trace") or {}
    labels = {claim.claim_id: claim.evidence_stance for claim in claims}
    if not material or not labels:
        return None
    if label == "trusted" and body["status"] == "completed" and trace.get("trusted_eligible") is True:
        if assessment.get("main_message_assessed") is True and all(labels.get(item) == "supported" for item in material):
            return "trusted"
    if label == "misinformation" and trace.get("misinformation_eligible") is True:
        if any(item in material and labels.get(item) == "contradicted"
               for item in trace.get("contradicted_central_claim_ids", [])):
            return "misinformation"
    return None


def _prediction(checker: Checker, body: dict, payload: dict, input_sha256: str) -> VideoPrediction:
    if any(body[key] != payload[key] for key in ("video_id", "request_id", "contract_version")):
        raise ValueError("response correlation or wire version mismatch")
    extraction = body.get("extraction") or {}
    extracted = {claim["claim_id"]: claim for claim in extraction.get("claims", [])}
    claims = []
    for claim in body["claims"]:
        source = extracted.get(claim["claim_id"], {})
        claims.append(ClaimPrediction(
            claim_id=claim["claim_id"], text=claim["text"], source_quote=claim.get("source_quote"),
            centrality=source.get("importance", claim.get("importance")),
            assertion_status=source.get("assertion_status"),
            evidence_stance=(claim.get("assessment") or {}).get("label"),
        ))
    assessment = body.get("video_assessment") or {}
    cache = (body.get("telemetry") or {}).get("cache") or {}
    return VideoPrediction(
        video_id=payload["video_id"], input_sha256=input_sha256, status=body["status"],
        verdict=assessment.get("label"), badge=_badge(checker, body, claims), claims=claims,
        policy_version=assessment.get("rule_version"), mock=body.get("mock", False), errors=_errors(body),
        cache_hit=cache.get("hit", False), cached_at=cache.get("saved_at"),
    )


def capture(dataset: AnnotationDataset, checker: Checker, endpoint: str, client: httpx.Client) -> PredictionRun:
    endpoint = endpoint.rstrip("/")
    try:
        response = client.get(endpoint + "/health")
        response.raise_for_status()
        health = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("could not read the checker’s health endpoint") from exc
    if (not isinstance(health, dict) or health.get("status") != "ok"
            or health.get("contract_version") != WIRE_VERSIONS[checker]):
        raise ValueError(f"the endpoint does not identify itself as the {checker} checker")

    started = datetime.now(timezone.utc)
    videos = []
    for video in dataset.videos:
        common = common_input(dataset, video)
        input_sha256 = fingerprint(common)
        payload = {
            **common, "contract_version": WIRE_VERSIONS[checker],
            "request_id": "eval_" + input_sha256[:32],
        }
        try:
            response = client.post(endpoint + "/v1/analyze", json=payload)
        except httpx.RequestError:
            error = ErrorEvent(category="transport", stage="request", code="connection_or_timeout")
        else:
            try:
                body = response.json()
                if response.is_error and body.get("status") != "failed":
                    raise ValueError("non-success HTTP responses require a failure envelope")
                videos.append(_prediction(checker, body, payload, input_sha256))
                continue
            except (ValueError, TypeError, KeyError, AttributeError):
                if response.status_code == 429:
                    error = ErrorEvent(category="rate_limit", stage="request", code="http_429")
                elif response.status_code in {400, 413, 422}:
                    error = ErrorEvent(category="validation", stage="request", code=f"http_{response.status_code}")
                elif response.is_error:
                    error = ErrorEvent(category="http", stage="request", code=f"http_{response.status_code}")
                else:
                    error = ErrorEvent(category="validation", stage="response", code="invalid_response")
        videos.append(VideoPrediction(video_id=video.video_id, input_sha256=input_sha256, status="failed", errors=[error]))
    return PredictionRun(
        schema_version="1", checker=checker, backend_mode=health.get("mode"),
        dataset_sha256=fingerprint(dataset), started_at=started,
        finished_at=datetime.now(timezone.utc), videos=videos,
    )
