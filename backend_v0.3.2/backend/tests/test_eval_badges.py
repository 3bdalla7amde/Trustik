from evaluation.metrics import wilson_interval
from evaluation.runs import _badge


def test_wilson_matches_reference_values():
    assert wilson_interval(95, 100) == [0.8882, 0.9785]
    assert wilson_interval(0, 0) is None


def test_backend_badge_field_is_used_for_scoring():
    body = {'status': 'completed', 'video_assessment': {'label': 'trusted_with_minor_misinformation', 'badge': 'trusted'}}
    assert _badge('passage', body, []) == 'trusted'
    body['video_assessment'] = {'label': 'misleading', 'badge': 'misleading'}
    assert _badge('passage', body, []) == 'misleading'
    body['video_assessment']['badge'] = 'none'
    assert _badge('passage', body, []) is None


def test_llm_only_baseline_builds_a_valid_run(monkeypatch):
    import json as _json
    import httpx
    from datetime import datetime, timedelta, timezone
    from evaluation import llm_only

    dataset = type('D', (), {})()
    video = type('V', (), {'video_id': '7000000000000000001',
                           'transcript': type('T', (), {'text': 'Lemon water cures cancer.'})()})()
    dataset.videos = [video]
    monkeypatch.setattr(llm_only, 'common_input', lambda d, v: {'video_id': v.video_id})
    monkeypatch.setattr(llm_only, 'fingerprint', lambda obj: 'a' * 64)

    def handler(req):
        text = _json.dumps({'badge': 'misinformation'})
        return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': text}]}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        run = llm_only.capture_llm_only(dataset, 'm', 'k', client)
    assert run.checker == 'llm_only' and run.videos[0].badge == 'misinformation'
