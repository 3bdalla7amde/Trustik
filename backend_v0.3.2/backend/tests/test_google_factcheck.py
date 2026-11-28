import json

import httpx
import pytest

from app.main import create_app
from test_gemini_only import EXTRACT, HITS, cfg, response, send, valid


GOOGLE_REVIEW = {
    'publisher': {'name': 'Example Checker', 'site': 'checker.example'},
    'url': 'https://checker.example/claim',
    'title': 'Published review',
    'textualRating': 'Partly true',
    'reviewDate': '2025-03-01T00:00:00Z',
    'languageCode': 'en',
}


@pytest.mark.asyncio
@pytest.mark.parametrize('status,google_payload,expected', [
    (200, {'claims': [{'text': EXTRACT['claims'][0]['text'], 'claimReview': [GOOGLE_REVIEW]}]}, 'reviews_found'),
    (200, {}, 'no_matching_review_found'),
    (403, {}, 'lookup_failed'),
    (200, {'claims': 'bad'}, 'lookup_failed'),
])
async def test_google_and_serper_share_one_interpretation(status, google_payload, expected):
    called = []
    def handler(request):
        called.append(request.url.host)
        if request.url.host == 'factchecktools.googleapis.com':
            assert request.method == 'GET' and request.url.path == '/v1alpha1/claims:search'
            assert request.headers['x-goog-api-key'] == 'factcheck-test'
            assert request.url.params['query'] == EXTRACT['claims'][0]['search_query']
            assert 'factcheck-test' not in str(request.url)
            return httpx.Response(status, json=google_payload)
        if request.url.host == 'google.serper.dev':
            assert 'x-goog-api-key' not in request.headers
            return httpx.Response(200, json={'organic': HITS})
        assert request.headers['x-goog-api-key'] == 'gemini-test'
        if len(called) == 1:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        from test_gemini_only import context_reply
        assert HITS[0]['snippet'] in prompt
        if expected == 'reviews_found':
            assert 'Partly true' in prompt
            result = context_reply(prompt, stance='mixed', source_ids=[1])
        else:
            result = context_reply(prompt)
        return httpx.Response(200, json=response(json.dumps(result)))

    app = create_app(cfg('live', gemini_api_key='gemini-test', serper_api_key='serper-test',
                         google_factcheck_api_key='factcheck-test'), transport=httpx.MockTransport(handler))
    output = valid(await send(app))
    claim = output['claims'][0]
    # HTTP 403 is permanent and is not retried; a malformed 200 payload may be transient and is.
    assert len(called) == (5 if expected == 'lookup_failed' and status != 403 else 4)
    assert claim['fact_check']['state'] == expected
    assert 'fact_check_ms' in output['server_timings']
    assert output['status'] == ('partial' if expected == 'lookup_failed' else 'completed')
    if expected == 'reviews_found':
        assert claim['fact_check']['reviews'][0]['textual_rating'] == 'Partly true'
        google_evidence = claim['evidence'][0]
        assert google_evidence['kind'] == 'published_review'
        assert google_evidence['original_rating'] == 'Partly true'
        assert google_evidence['relevance'] == 'relevant'
        assert google_evidence['retrieval_attempt_id'] == next(
            s['attempt_id'] for s in output['pipeline_stages'] if s['provider'] == 'google_factcheck'
        )
        assert claim['assessment']['label'] == 'mixed'
        assert output['video_assessment']['label'] == 'unverified'
    else:
        assert not claim['fact_check']['reviews']
        assert claim['assessment']['label'] == 'supported'
        assert all(source['provider'] == 'serper_search' for source in claim['evidence'])
