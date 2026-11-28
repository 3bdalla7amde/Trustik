"""Human-reviewed matching and reproducible micro-averaged pilot metrics."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Literal

from pydantic import AwareDatetime, model_validator

from .annotations import DECISIVE_BADGES, AnnotationDataset, Digest, NonBlank, Record, VideoId, fingerprint
from .runs import PredictionRun, verify_cohort


class ClaimMatch(Record):
    gold_claim_id: NonBlank
    predicted_claim_id: NonBlank


class VideoAlignment(Record):
    video_id: VideoId
    reviewed: Literal[True]
    matches: list[ClaimMatch]

    @model_validator(mode="after")
    def require_one_to_one_matches(self) -> VideoAlignment:
        if (len({match.gold_claim_id for match in self.matches}) != len(self.matches)
                or len({match.predicted_claim_id for match in self.matches}) != len(self.matches)):
            raise ValueError("claim matches must be one-to-one")
        return self


class Alignments(Record):
    schema_version: Literal["1"]
    run_sha256: Digest
    reviewer_id: NonBlank
    reviewed_at: AwareDatetime
    videos: list[VideoAlignment]


def alignment_template(dataset: AnnotationDataset, run: PredictionRun) -> dict:
    verify_cohort(dataset, run)
    return {
        "schema_version": "1",
        "run_sha256": fingerprint(run),
        "reviewer_id": None,
        "reviewed_at": None,
        "videos": [{"video_id": video.video_id, "reviewed": False, "matches": []} for video in dataset.videos],
    }


def _paired_rows(dataset: AnnotationDataset, run: PredictionRun, alignments: Alignments):
    if dataset.purpose != "independent":
        raise ValueError("accuracy reports require independently annotated evaluation videos")
    verify_cohort(dataset, run)
    if run.backend_mode == "mock" or any(video.mock for video in run.videos):
        raise ValueError("synthetic backend responses cannot be used in an accuracy report")
    if any(video.cache_hit and (video.cached_at is None or video.cached_at < dataset.frozen_at)
           for video in run.videos):
        raise ValueError("cached predictions must have been produced after the annotation freeze")
    if (alignments.run_sha256 != fingerprint(run)
            or not run.finished_at <= alignments.reviewed_at <= datetime.now(timezone.utc)):
        raise ValueError("matches must be reviewed after the corresponding prediction run")
    by_video = {item.video_id: item for item in alignments.videos}
    if len(by_video) != len(alignments.videos) or set(by_video) != {video.video_id for video in dataset.videos}:
        raise ValueError("every cohort video must have exactly one reviewed alignment")
    predictions = {video.video_id: video for video in run.videos}
    for gold in dataset.videos:
        prediction = predictions[gold.video_id]
        expected = {claim.claim_id: claim for claim in gold.claims}
        observed = {claim.claim_id: claim for claim in prediction.claims}
        pairs = []
        for match in by_video[gold.video_id].matches:
            if match.gold_claim_id not in expected or match.predicted_claim_id not in observed:
                raise ValueError(f"video {gold.video_id}: match references a claim outside this video and run")
            pairs.append((expected[match.gold_claim_id], observed[match.predicted_claim_id]))
        yield gold, prediction, pairs


def wilson_interval(numerator: int, denominator: int, z: float = 1.96) -> list[float] | None:
    """95% Wilson score interval; honest for the small samples a demo benchmark has."""
    if not denominator:
        return None
    p = numerator / denominator
    centre = (p + z * z / (2 * denominator)) / (1 + z * z / denominator)
    half = z * ((p * (1 - p) / denominator + z * z / (4 * denominator ** 2)) ** 0.5) / (1 + z * z / denominator)
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def _ratio(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
    }


def _measure(rows) -> dict:
    counts = Counter()
    statuses = Counter()
    technical_events = Counter()
    technical_videos = Counter()
    decision_errors = Counter()
    stance_confusion: dict[str, Counter] = {}
    badge_correct = Counter()
    badge_scored = Counter()

    for gold, prediction, pairs in rows:
        statuses[prediction.status] += 1
        technical_events.update(event.category for event in prediction.errors)
        technical_videos.update({event.category for event in prediction.errors})
        counts.update(gold_claims=len(gold.claims), predicted_claims=len(prediction.claims), matched=len(pairs),
                      central_gold=sum(claim.centrality == "central" for claim in gold.claims))
        decision_errors.update(missed_claims=len(gold.claims) - len(pairs),
                               extra_claims=len(prediction.claims) - len(pairs))
        for expected, actual in pairs:
            if expected.centrality == "central":
                counts["central_matched"] += 1
                counts["central_classified"] += actual.centrality == "central"
            if actual.centrality != expected.centrality:
                decision_errors["centrality_mismatch"] += 1
            if actual.assertion_status is not None:
                counts["assertion_available"] += 1
                counts["assertion_correct"] += actual.assertion_status == expected.assertion_status
            if expected.expected_evidence_stance != "unknown":
                observed = actual.evidence_stance or "unavailable"
                stance_confusion.setdefault(expected.expected_evidence_stance, Counter())[observed] += 1
                counts["stance_labeled_matches"] += 1
                if expected.expected_evidence_stance == observed:
                    counts["stance_correct"] += 1
                else:
                    category = "evidence_stance_unavailable" if observed == "unavailable" else "evidence_stance_mismatch"
                    decision_errors[category] += 1

        expected_badge = gold.expected_verdict if gold.expected_verdict in DECISIVE_BADGES else None
        actual_badge = prediction.badge
        if prediction.status != "failed":
            counts["usable_videos"] += 1
            counts["abstained"] += actual_badge is None
            if expected_badge:
                counts["usable_gold_badges"] += 1
                counts["unnecessary_abstentions"] += actual_badge is None
        counts["without_badge"] += actual_badge is None
        if gold.expected_verdict == "unknown":
            counts["unscorable_badges"] += actual_badge is not None
        elif actual_badge:
            badge_scored[actual_badge] += 1
            if actual_badge == expected_badge:
                badge_correct[actual_badge] += 1
            else:
                decision_errors["wrong_badge" if expected_badge else "unexpected_badge"] += 1
        elif expected_badge:
            decision_errors["badge_lost_to_failure" if prediction.status == "failed" else "missed_badge"] += 1

    return {
        "videos": len(rows),
        "processing_statuses": dict(statuses),
        "claim_precision": _ratio(counts["matched"], counts["predicted_claims"]),
        "claim_recall": _ratio(counts["matched"], counts["gold_claims"]),
        "central_claim_recall": _ratio(counts["central_matched"], counts["central_gold"]),
        "central_claim_recall_as_central": _ratio(counts["central_classified"], counts["central_gold"]),
        "speaker_assertion_accuracy": _ratio(counts["assertion_correct"], counts["assertion_available"]),
        "evidence_stance_accuracy": _ratio(counts["stance_correct"], counts["stance_labeled_matches"]),
        "evidence_stance_confusion": {key: dict(values) for key, values in stance_confusion.items()},
        "badge_precision": _ratio(badge_correct.total(), badge_scored.total()),
        "badge_precision_by_label": {
            label: _ratio(badge_correct[label], badge_scored[label]) for label in sorted(DECISIVE_BADGES)
        },
        "badge_precision_wilson_95": {
            "all": wilson_interval(badge_correct.total(), badge_scored.total()),
            **{label: wilson_interval(badge_correct[label], badge_scored[label]) for label in sorted(DECISIVE_BADGES)},
        },
        "badges_with_unknown_gold": counts["unscorable_badges"],
        "abstention_rate": _ratio(counts["abstained"], counts["usable_videos"]),
        "unnecessary_abstention_rate": _ratio(counts["unnecessary_abstentions"], counts["usable_gold_badges"]),
        "no_badge_rate_including_failures": _ratio(counts["without_badge"], len(rows)),
        "technical_errors": {
            key: {"events": technical_events[key], "videos": technical_videos[key]} for key in sorted(technical_events)
        },
        "decision_errors": {key: count for key, count in sorted(decision_errors.items()) if count},
    }


def score(dataset: AnnotationDataset, run: PredictionRun, alignments: Alignments) -> dict:
    rows = list(_paired_rows(dataset, run, alignments))
    groups = sorted({video.language_group for video, _, _ in rows})
    return {
        "checker": run.checker,
        "run_sha256": fingerprint(run),
        "policy_versions": dict(Counter(video.policy_version or "unavailable" for video in run.videos)),
        "overall": _measure(rows),
        "by_language": {group: _measure([row for row in rows if row[0].language_group == group]) for group in groups},
    }
