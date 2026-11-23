"""Synthetic fixtures for evaluation-tool tests. These are not pilot annotations."""
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from evaluation.__main__ import main
from evaluation.annotations import AnnotationDataset, fingerprint
from evaluation.metrics import Alignments, alignment_template, score
from evaluation.runs import PredictionRun, capture, common_input, verify_cohort


TOOLKIT = Path(__file__).resolve().parents[1] / "evaluation"
FIRST, SECOND, THIRD, FOURTH = (f"700000000000000000{i}" for i in range(1, 5))
FROZEN = "2024-05-03T12:30:00+03:00"
STARTED = "2024-05-03T10:00:00Z"
FINISHED = "2024-05-03T10:05:00Z"
REVIEWED = "2024-05-03T11:00:00Z"


def gold_claim(ident, quote, stance="supported", centrality="central"):
    role = {"supported": "supports", "contradicted": "contradicts"}.get(stance)
    return {
        "claim_id": ident, "text": quote, "source_quote": quote, "speaker_id": "speaker-1",
        "assertion_status": "asserted", "claim_type": "factual", "centrality": centrality,
        "centrality_reason": "Synthetic annotation for the test.",
        "expected_evidence_stance": stance, "uncertainty_notes": [],
        "evidence_sources": [{
            "title": "Synthetic fixture", "url": "https://fixture.invalid/evidence",
            "accessed_on": "2024-05-02", "stance": role, "excerpt": "Synthetic excerpt.",
        }] if role else [],
    }


def gold_video(video_id, text, claims, verdict="trusted", group="english"):
    return {
        "video_id": video_id, "transcript": {
            "text": text, "language": "eng-US" if group == "english" else "ara-SA",
            "source": "native_captions", "completeness": "complete",
        },
        "language_group": group, "provenance": "Synthetic evaluator unit test.", "annotator_id": "fixture-annotator",
        "annotated_at": "2024-05-03T11:00:00+03:00", "outputs_seen_before_annotation": False,
        "main_message": "Synthetic main message.", "claims_reviewed": True, "claims": claims,
        "expected_verdict": verdict, "uncertainty_notes": [],
    }


def make_dataset(*videos, **changes):
    return {
        "schema_version": "1", "dataset_id": "synthetic-unit-test", "purpose": "independent",
        "sampling_notes": "Synthetic examples for evaluator unit tests.", "frozen_at": FROZEN,
        "request_options": {"max_claims": 5, "deadline_ms": 16_000}, "videos": list(videos), **changes,
    }


def test_validator_preserves_code_switching_and_utf16_anchors():
    quote = "نسبة النجاح كانت 50 percent."
    claim = gold_claim("gold", quote)
    claim["span"] = {"start_char": 3, "end_char": 3 + len(quote)}
    document = make_dataset(gold_video(FIRST, f"📈 {quote}", [claim], group="code_switched"))
    schema = AnnotationDataset.model_json_schema()
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(document)
    result = AnnotationDataset.model_validate(document)
    assert result.videos[0].transcript.text == f"📈 {quote}"
    assert result.videos[0].language_group == "code_switched"
    claim["span"]["start_char"] = 2
    with pytest.raises(ValidationError, match="exact quote in UTF-16"):
        AnnotationDataset.model_validate(document)


@pytest.mark.parametrize("change, message", [
    ({"outputs_seen_before_annotation": True}, "without prior exposure"),
    ({"annotated_at": "2024-05-03T10:00:00"}, "timezone"),
    ({"annotated_at": "2024-05-03T13:00:00+03:00"}, "freeze timestamp"),
    ({"claims_reviewed": False}, "claims_reviewed"),
])
def test_validator_rejects_ineligible_or_incomplete_annotations(change, message):
    record = gold_video(FIRST, "Fact.", [gold_claim("gold", "Fact.")])
    record.update(change)
    with pytest.raises(ValidationError, match=message):
        AnnotationDataset.model_validate(make_dataset(record))


def test_validator_reserves_historical_trials_for_regression():
    excluded = json.loads((TOOLKIT / "regression_video_ids.json").read_text(encoding="utf-8"))["video_ids"]
    assert len(set(excluded)) == 68
    row = gold_video(excluded[0], "Hello.", [], verdict="unassessed")
    with pytest.raises(ValidationError, match="only for regression"):
        AnnotationDataset.model_validate(make_dataset(row))
    row["outputs_seen_before_annotation"] = True
    assert AnnotationDataset.model_validate(make_dataset(row, purpose="regression")).purpose == "regression"


def test_repeated_quote_requires_a_span_and_decisive_stance_requires_evidence():
    claim = gold_claim("gold", "Fact.")
    row = gold_video(FIRST, "Fact. Fact.", [claim])
    with pytest.raises(ValidationError, match="exact and unique"):
        AnnotationDataset.model_validate(make_dataset(row))
    claim["span"] = {"start_char": 6, "end_char": 11}
    assert AnnotationDataset.model_validate(make_dataset(row)).videos[0].claims[0].span.start_char == 6
    claim["evidence_sources"] = []
    with pytest.raises(ValidationError, match="matching evidence source"):
        AnnotationDataset.model_validate(make_dataset(row))


def test_no_claim_annotation_requires_an_explicit_review_and_cannot_expect_a_badge():
    with pytest.raises(ValidationError, match="empty claim list"):
        AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Hello.", [])))
    assert AnnotationDataset.model_validate(
        make_dataset(gold_video(FIRST, "Hello.", [], verdict="unassessed"))
    ).videos[0].claims == []


def prediction_run(dataset, cases, checker="redesigned"):
    return PredictionRun.model_validate({
        "schema_version": "1", "checker": checker, "dataset_sha256": fingerprint(dataset),
        "started_at": STARTED, "finished_at": FINISHED, "videos": [
            {"video_id": video.video_id, "input_sha256": fingerprint(common_input(dataset, video)), **case}
            for video, case in zip(dataset.videos, cases, strict=True)
        ],
    })


def matches_for(dataset, run, *matched):
    return Alignments.model_validate({
        "schema_version": "1", "run_sha256": fingerprint(run), "reviewer_id": "fixture-reviewer",
        "reviewed_at": REVIEWED, "videos": [
            {"video_id": video.video_id, "reviewed": True, "matches": [
                {"gold_claim_id": gold, "predicted_claim_id": prediction} for gold, prediction in pairs
            ]}
            for video, pairs in zip(dataset.videos, matched, strict=True)
        ],
    })


def test_metrics_include_misses_false_positives_incomplete_runs_and_video_error_counts():
    first = gold_video(FIRST, "First fact. Second fact.", [
        gold_claim("g1", "First fact."), gold_claim("g2", "Second fact.", "contradicted", "secondary"),
    ])
    second = gold_video(SECOND, "المجلس بدأ يوم التلات.", [
        gold_claim("g3", "المجلس بدأ يوم التلات.", "contradicted"),
    ], "misinformation", "egyptian_arabic")
    third = gold_video(THIRD, "المجلس فيه fifty members.", [
        gold_claim("g4", "المجلس فيه fifty members.", "contradicted"),
    ], "misinformation", "code_switched")
    fourth = gold_video(FOURTH, "Hello.", [], "unassessed")
    dataset = AnnotationDataset.model_validate(make_dataset(first, second, third, fourth))
    run = prediction_run(dataset, [
        {"status": "completed", "verdict": "trusted", "badge": "trusted", "claims": [
            {"claim_id": "p1", "text": "Paraphrase of first fact.", "centrality": "central",
             "assertion_status": "asserted", "evidence_stance": "supported"},
            {"claim_id": "extra", "text": "An extra prediction.", "centrality": "secondary"},
        ]},
        {"status": "partial", "verdict": "unverified", "claims": [
            {"claim_id": "p2", "text": "The council started on Tuesday.", "centrality": "secondary"},
        ], "errors": [
            {"category": "retrieval", "stage": "search_0", "code": "search_failed"},
            {"category": "retrieval", "stage": "search_1", "code": "search_failed"},
            {"category": "provider", "stage": "extraction", "code": "upstream_llm_failed"},
        ]},
        {"status": "failed", "errors": [{"category": "transport", "stage": "request", "code": "timeout"}]},
        {"status": "completed", "verdict": "misinformation", "badge": "misinformation", "claims": [
            {"claim_id": "extra", "text": "A spurious claim."},
        ]},
    ])
    aligned = matches_for(dataset, run, [("g1", "p1")], [("g3", "p2")], [], [])
    report = score(dataset, run, aligned)
    overall = report["overall"]
    assert overall["claim_precision"] == {"numerator": 2, "denominator": 4, "value": 0.5}
    assert overall["claim_recall"] == {"numerator": 2, "denominator": 4, "value": 0.5}
    assert overall["central_claim_recall"]["value"] == 2 / 3
    assert overall["central_claim_recall_as_central"]["value"] == 1 / 3
    assert overall["speaker_assertion_accuracy"]["denominator"] == 1
    assert overall["evidence_stance_accuracy"] == {"numerator": 1, "denominator": 2, "value": 0.5}
    assert overall["evidence_stance_confusion"] == {"supported": {"supported": 1}, "contradicted": {"unavailable": 1}}
    assert overall["badge_precision"]["value"] == 0.5
    assert overall["badge_precision_by_label"]["misinformation"]["value"] == 0
    assert overall["abstention_rate"]["value"] == 1 / 3
    assert overall["unnecessary_abstention_rate"]["value"] == 0.5
    assert overall["no_badge_rate_including_failures"]["value"] == 0.5
    assert overall["technical_errors"]["retrieval"] == {"events": 2, "videos": 1}
    assert overall["technical_errors"]["transport"] == {"events": 1, "videos": 1}
    assert overall["decision_errors"] == {
        "badge_lost_to_failure": 1, "centrality_mismatch": 1, "evidence_stance_unavailable": 1,
        "extra_claims": 2, "missed_badge": 1, "missed_claims": 2, "unexpected_badge": 1,
    }
    assert report["by_language"]["code_switched"]["abstention_rate"]["value"] is None
    assert report["by_language"]["egyptian_arabic"]["evidence_stance_accuracy"]["denominator"] == 1


def test_empty_denominators_and_unknown_verdicts_are_not_treated_as_correct():
    dataset = AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Hello.", [], "unknown")))
    run = prediction_run(dataset, [{"status": "no_checkable_claims", "verdict": "trusted"}], "baseline")
    report = score(dataset, run, matches_for(dataset, run, []))["overall"]
    assert report["claim_precision"]["value"] is None
    assert report["claim_recall"]["value"] is None
    assert report["badge_precision"]["value"] is None
    assert report["abstention_rate"]["value"] == 1


def test_score_rejects_nonindependent_runs_and_invalid_alignments():
    row = gold_video(FIRST, "Fact.", [gold_claim("g1", "Fact.")])
    dataset = AnnotationDataset.model_validate(make_dataset(row))
    case = {"status": "completed", "claims": [{"claim_id": "p1", "text": "Fact."}]}
    run = prediction_run(dataset, [case])
    with pytest.raises(ValidationError, match="one-to-one"):
        matches_for(dataset, run, [("g1", "p1"), ("g1", "p2")])
    with pytest.raises(ValueError, match="outside this video"):
        score(dataset, run, matches_for(dataset, run, [("g1", "unknown")]))
    with pytest.raises(ValueError, match="after the corresponding prediction run"):
        score(dataset, run, matches_for(dataset, run, []).model_copy(update={"run_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="after the annotation freeze"):
        verify_cohort(dataset, run.model_copy(update={"started_at": dataset.videos[0].annotated_at}))
    with pytest.raises(ValueError, match="same videos and input hashes"):
        verify_cohort(dataset, run.model_copy(update={
            "videos": [run.videos[0].model_copy(update={"input_sha256": "0" * 64})],
        }))

    regression = AnnotationDataset.model_validate(make_dataset(row, purpose="regression"))
    historical_run = prediction_run(regression, [case], "baseline")
    with pytest.raises(ValueError, match="independently annotated"):
        score(regression, historical_run, matches_for(regression, historical_run, []))
    mock = prediction_run(dataset, [{**case, "mock": True}])
    with pytest.raises(ValueError, match="synthetic backend responses"):
        score(dataset, mock, matches_for(dataset, mock, []))
    cached = prediction_run(dataset, [{**case, "cache_hit": True, "cached_at": "2024-05-01T10:00:00Z"}])
    with pytest.raises(ValueError, match="cached predictions"):
        score(dataset, cached, matches_for(dataset, cached, []))


def test_capture_pairs_exact_inputs_and_distinguishes_status_from_badge():
    dataset = AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Hello.", [], "unassessed")))
    payloads = []

    def handler(request):
        if request.url.path == "/health":
            version = "0.2.0-draft" if request.url.host == "baseline.test" else "0.3.0-draft"
            return httpx.Response(200, json={"status": "ok", "contract_version": version})
        assert request.url.path == "/v1/analyze"
        payload = json.loads(request.content)
        payloads.append(payload)
        return httpx.Response(200, json={
            "video_id": payload["video_id"], "request_id": payload["request_id"],
            "contract_version": payload["contract_version"], "status": "no_checkable_claims", "claims": [],
            "video_assessment": {"label": "trusted", "rule_version": "synthetic-test"},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        baseline = capture(dataset, "baseline", "http://baseline.test", client)
        redesigned = capture(dataset, "redesigned", "http://redesigned.test", client)
        with pytest.raises(ValueError, match="identify itself as the baseline"):
            capture(dataset, "baseline", "http://redesigned.test", client)
    assert [payload.pop("contract_version") for payload in payloads] == ["0.2.0-draft", "0.3.0-draft"]
    assert payloads[0] == payloads[1]
    assert set(payloads[0]) == {"video_id", "request_id", "transcript", "context", "options"}
    assert baseline.videos[0].input_sha256 == redesigned.videos[0].input_sha256
    assert baseline.videos[0].verdict == "trusted" and baseline.videos[0].badge is None
    assert alignment_template(dataset, redesigned)["videos"] == [{"video_id": FIRST, "reviewed": False, "matches": []}]
    verify_cohort(dataset, baseline)
    verify_cohort(dataset, redesigned)


@pytest.mark.parametrize("failure,category", [("429", "rate_limit"), ("connection", "transport"), ("wrong_id", "validation")])
def test_capture_distinguishes_transport_rate_limits_and_invalid_responses(failure, category):
    dataset = AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Hello.", [], "unassessed")))

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "contract_version": "0.2.0-draft"})
        if failure == "connection":
            raise httpx.ConnectError("fixture connection failure", request=request)
        if failure == "429":
            return httpx.Response(429, text="Try again later.")
        payload = json.loads(request.content)
        return httpx.Response(200, json={
            "request_id": "wrong-request", "video_id": FIRST,
            "contract_version": payload["contract_version"], "claims": [], "status": "completed",
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        captured = capture(dataset, "baseline", "http://baseline.test", client).videos[0]
    assert captured.status == "failed"
    assert captured.errors[0].category == category


def test_cli_refuses_to_score_the_unfilled_template(capsys):
    assert main(["score", str(TOOLKIT / "annotation_template.json"), "--run", "missing.json", "missing.json"]) == 2
    result = capsys.readouterr()
    assert "annotator_id" in result.err and result.out == ""


@pytest.mark.parametrize("status,verdict,trace,expected", [
    ("completed", "trusted", {"trusted_eligible": True}, "trusted"),
    ("completed", "trusted", {}, None),
    ("partial", "trusted", {"trusted_eligible": True}, None),
    ("partial", "misinformation", {"misinformation_eligible": True, "contradicted_central_claim_ids": ["p"]},
     "misinformation"),
])
def test_capture_scores_redesigned_badge_eligibility(status, verdict, trace, expected):
    dataset = AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Fact.", [gold_claim("g", "Fact.")])))

    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "contract_version": "0.3.0-draft", "mode": "live"})
        payload = json.loads(request.content)
        stance = "supported" if verdict == "trusted" else "contradicted"
        return httpx.Response(200, json={
            "request_id": payload["request_id"], "video_id": FIRST, "contract_version": "0.3.0-draft",
            "status": status, "claims": [{"claim_id": "p", "text": "Fact.", "assessment": {"label": stance}}],
            "extraction": {"claims": [{"claim_id": "p", "importance": "central", "assertion_status": "asserted"}]},
            "video_assessment": {
                "label": verdict, "material_claim_ids": ["p"], "main_message_assessed": True, "policy_trace": trace,
            },
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        run = capture(dataset, "redesigned", "http://redesigned.test", client)
    assert run.videos[0].badge == expected
    assert run.videos[0].claims[0].assertion_status == "asserted"
    assert run.videos[0].claims[0].centrality == "central"


def test_cli_can_score_two_runs_on_the_same_cohort(tmp_path):
    dataset = AnnotationDataset.model_validate(make_dataset(gold_video(FIRST, "Hello.", [], "unassessed")))
    annotation_path = tmp_path / "annotations.json"
    annotation_path.write_text(dataset.model_dump_json(), encoding="utf-8")
    flags = []
    for checker in ["baseline", "redesigned"]:
        run = prediction_run(dataset, [{"status": "no_checkable_claims"}], checker)
        predictions_path = tmp_path / f"{checker}.json"
        matches_path = tmp_path / f"{checker}-matches.json"
        predictions_path.write_text(run.model_dump_json(), encoding="utf-8")
        matches_path.write_text(matches_for(dataset, run, []).model_dump_json(), encoding="utf-8")
        flags.extend(["--run", str(predictions_path), str(matches_path)])
    output_path = tmp_path / "report.json"
    assert main(["score", str(annotation_path), *flags, "--out", str(output_path)]) == 0
    result = json.loads(output_path.read_text(encoding="utf-8"))
    assert result["paired_videos"] == 1
    assert [report["checker"] for report in result["reports"]] == ["baseline", "redesigned"]
    assert all(report["overall"]["badge_precision"]["value"] is None for report in result["reports"])
