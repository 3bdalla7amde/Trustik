"""Validated human labels for a frozen evaluation cohort."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, model_validator


NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]
VideoId = Annotated[str, StringConstraints(pattern=r"^[0-9]{8,}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
AssertionStatus = Literal["asserted", "quoted", "rejected", "hypothetical", "ambiguous"]
Centrality = Literal["central", "secondary"]
EvidenceStance = Literal["supported", "contradicted", "mixed", "inconclusive", "not_assessed"]
Badge = Literal["trusted", "misleading", "misinformation"]
ExpectedVerdict = Literal[Badge, "unverified", "unassessed", "unknown"]
DECISIVE_BADGES = {"trusted", "misleading", "misinformation"}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Transcript(Record):
    text: Annotated[NonBlank, Field(max_length=20_000)]
    language: Annotated[NonBlank, Field(max_length=64)]
    source: Literal["native_captions", "asr", "ocr"]
    completeness: Literal["complete", "truncated", "unknown"]


class Span(Record):
    start_char: int = Field(ge=0, strict=True)
    end_char: int = Field(gt=0, strict=True)


class EvidenceSource(Record):
    title: NonBlank
    url: HttpUrl
    accessed_on: date
    stance: Literal["supports", "contradicts", "background", "irrelevant", "uncertain"]
    excerpt: NonBlank | None
    published_on: date | None = None

    @model_validator(mode="after")
    def require_decisive_excerpt(self) -> EvidenceSource:
        if self.stance in {"supports", "contradicts"} and self.excerpt is None:
            raise ValueError("a supporting or contradicting source needs an excerpt")
        if self.published_on is not None and self.published_on > self.accessed_on:
            raise ValueError("source publication date must be on or before its access date")
        return self


class HumanClaim(Record):
    claim_id: NonBlank
    text: NonBlank
    source_quote: NonBlank
    span: Span | None = None
    speaker_id: NonBlank | None
    assertion_status: AssertionStatus
    claim_type: Literal["factual", "attribution"]
    centrality: Centrality
    centrality_reason: NonBlank
    time_reference: NonBlank | None = None
    expected_evidence_stance: Literal[EvidenceStance, "unknown"]
    evidence_sources: list[EvidenceSource]
    uncertainty_notes: list[NonBlank]

    @model_validator(mode="after")
    def validate_stance_references(self) -> HumanClaim:
        required_role = {"supported": "supports", "contradicted": "contradicts"}.get(self.expected_evidence_stance)
        if required_role and not any(source.stance == required_role for source in self.evidence_sources):
            raise ValueError("decisive claim stances require at least one matching evidence source")
        return self


class VideoAnnotation(Record):
    video_id: VideoId
    transcript: Transcript
    language_group: Literal["egyptian_arabic", "english", "code_switched", "other"]
    description: str = Field(default="", max_length=4000)
    provenance: NonBlank
    annotator_id: NonBlank
    annotated_at: AwareDatetime
    outputs_seen_before_annotation: bool = Field(strict=True)
    main_message: NonBlank
    claims_reviewed: Literal[True]
    claims: list[HumanClaim]
    expected_verdict: ExpectedVerdict
    uncertainty_notes: list[NonBlank]

    @model_validator(mode="after")
    def validate_claims(self) -> VideoAnnotation:
        if len({claim.claim_id for claim in self.claims}) != len(self.claims):
            raise ValueError("claim IDs must be unique within each video")
        transcript = self.transcript.text
        encoded = transcript.encode("utf-16-le")
        for claim in self.claims:
            if claim.span is None:
                first = transcript.find(claim.source_quote)
                if first < 0 or first != transcript.rfind(claim.source_quote):
                    raise ValueError(f"claim {claim.claim_id}: quote must be exact and unique or have a valid span")
            else:
                start, end = 2 * claim.span.start_char, 2 * claim.span.end_char
                if not 0 <= start < end <= len(encoded) or encoded[start:end] != claim.source_quote.encode("utf-16-le"):
                    raise ValueError(f"claim {claim.claim_id}: span must select the exact quote in UTF-16")
            if any(source.accessed_on > self.annotated_at.date() for source in claim.evidence_sources):
                raise ValueError(f"claim {claim.claim_id}: evidence must be accessed by the annotation date")
        if not self.claims and self.expected_verdict in DECISIVE_BADGES:
            raise ValueError("a verified empty claim list cannot have an expected badge")
        return self


class RequestOptions(Record):
    max_claims: int = Field(ge=1, le=20, strict=True)
    deadline_ms: int = Field(gt=0, le=120_000, strict=True)


class AnnotationDataset(Record):
    schema_version: Literal["1"]
    dataset_id: NonBlank
    purpose: Literal["independent", "regression"]
    sampling_notes: NonBlank
    frozen_at: AwareDatetime
    request_options: RequestOptions
    videos: list[VideoAnnotation] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_cohort(self) -> AnnotationDataset:
        ids = {video.video_id for video in self.videos}
        if len(ids) != len(self.videos):
            raise ValueError("video IDs must be unique")
        if self.frozen_at > datetime.now(timezone.utc):
            raise ValueError("freeze timestamp must be in the past or present")
        if any(video.annotated_at > self.frozen_at for video in self.videos):
            raise ValueError("annotation timestamps must precede or equal the freeze timestamp")
        if self.purpose == "independent":
            if any(video.outputs_seen_before_annotation for video in self.videos):
                raise ValueError("independent annotations require annotators without prior exposure to checker results")
            exclusions = read_json(Path(__file__).with_name("regression_video_ids.json"))
            if ids.intersection(exclusions["video_ids"]):
                raise ValueError("saved trial videos are eligible only for regression use")
        return self


def read_json(path: Path):
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("JSON objects must not contain duplicate keys")
        return result

    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)


def load_annotations(path: Path) -> AnnotationDataset:
    return AnnotationDataset.model_validate(read_json(path))


def fingerprint(value) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
