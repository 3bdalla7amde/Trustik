import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[3]
SCHEMA = json.loads((ROOT / "shared/contracts/v0.4.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)
ID = dict(schema_version="0.4", session_id="session-a", video_id="12345678", visit_generation=1)
VISIT = dict(ID, feed_position=1, video_type="video", video_duration_ms=None, discovered_at_ms=2, active=True)
JOB = dict(ID, job_generation=1, stage_id="asr", attempt_id="a1", state="queued")
ARTIFACT = dict(ID, artifact_type="native_captions", status="ok", source="tiktok_native_captions",
                created_at_ms=3, source_timestamps_ms=[], language="ara-SA", content_ref="a123",
                extractor_version="1", quality_flags=[], error_code=None)
VISUAL = dict(needs_visual_context=False, visual_reason=None, visual_targets=[], claim_extraction_version="1")
EVENT = dict(ID, stage_id="claim_extraction", attempt_id="a1", event="completed", timestamp_ms=100, duration_ms=50)


def test_schema_and_named_entrypoints():
    Draft202012Validator.check_schema(SCHEMA)
    for name, record in zip(["Visit", "Job", "Artifact", "VisualRequest", "Measurement"],
                            [VISIT, JOB, ARTIFACT, VISUAL, EVENT]):
        VALIDATOR.validate(record)
        VALIDATOR.evolve(schema={"$ref": "#/$defs/" + name, "$defs": SCHEMA["$defs"]}).validate(record)


@pytest.mark.parametrize("record", [
    {}, dict(VISIT, video_id="unknown"), dict(VISIT, video_duration_ms=0),
    dict(JOB, state="finished"), dict(EVENT, value=1), dict(EVENT, raw_transcript="private"),
    dict(ARTIFACT, content_ref="https://example.org/?signed=secret"),
    dict(VISUAL, needs_visual_context=True), dict(VISUAL, visual_targets=["ocr_frames"]),
    dict(VISUAL, needs_visual_context=True, visual_reason="caption_insufficient", visual_targets=["run shell"]),
])
def test_rejects_invalid_events_or_unstructured_requests(record):
    assert not VALIDATOR.is_valid(record)


def test_bounded_visual_request_and_resource_measurement():
    VALIDATOR.validate(dict(VISUAL, needs_visual_context=True, visual_reason="references_graph", visual_targets=["keyframes"]))
    VALIDATOR.validate(dict(EVENT, event="resource_sample", value=2, unit="requests"))
