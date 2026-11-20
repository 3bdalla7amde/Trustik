import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.main import create_app
from app.models import Claim, Evidence, FactCheck
from app.policy import assess_claim
from test_gemini_only import cfg, send, valid, REQ


@pytest.mark.asyncio
async def test_persistent_cache_correlates_new_request_and_invalidates_changed_text(tmp_path):
    config = replace(cfg(), database_path=str(tmp_path / 'analyses.db'))
    first = valid(await send(create_app(config)))
    second_req = {**REQ, 'request_id': 'new_request_001'}
    second = valid(await send(create_app(config), second_req))
    assert first['telemetry']['cache']['hit'] is False
    assert second['telemetry']['cache']['hit'] is True
    assert second['request_id'] == 'new_request_001'
    assert second['analysis_id'] == first['analysis_id']
    third = valid(await send(create_app(config), {**second_req,
        'transcript': {**REQ['transcript'], 'text': 'A different transcript.'}}))
    assert third['telemetry']['cache']['hit'] is False


@pytest.mark.asyncio
async def test_once_only_retry_after_twenty_seconds_and_failure_history():
    config = replace(cfg(), retry_delay_seconds=20)
    app = create_app(config)
    with patch('app.jobs.asyncio.sleep', new_callable=AsyncMock) as sleep:
        result = valid(await send(app, headers={'X-Mock-Scenario': 'extraction_failure'}))
    assert sum(call.args == (20,) for call in sleep.await_args_list) == 1
    assert result['telemetry']['retry_count'] == 1
    assert len(result['telemetry']['attempts']) == 2
    assert result['status'] == 'failed'


@pytest.mark.asyncio
async def test_async_job_polling_and_single_flight():
    app = create_app(cfg())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        a = await client.post('/v1/analyze', json=REQ, headers={'X-TikTrust-Async':'1'})
        b = await client.post('/v1/analyze', json={**REQ, 'request_id':'second_request_1'}, headers={'X-TikTrust-Async':'1'})
        assert a.status_code == b.status_code == 202
        for _ in range(50):
            first = await client.get('/v1/jobs/' + a.json()['job_id'])
            if first.status_code != 202:
                break
            await asyncio.sleep(.001)
        second = await client.get('/v1/jobs/' + b.json()['job_id'])
        assert valid(first)['analysis_id'] == valid(second)['analysis_id']
        assert second.json()['request_id'] == 'second_request_1'


def test_one_reputable_fact_review_or_two_independent_websites():
    def evidence(url, provider='serper_search'):
        return Evidence(evidence_id=url, provider=provider, kind='published_review' if provider=='google_factcheck' else 'grounded_source',
                        title='Test', publisher='Test', url=url, relevance='relevant', stance='support')
    cl = Claim(claim_id='c1', text='Test', fact_check=FactCheck(state='not_attempted'))
    cl.evidence = [evidence('https://fullfact.org/a', 'google_factcheck')]
    assert assess_claim(cl, 'support', ('fullfact.org',)).label == 'supported'
    assert assess_claim(cl, 'support', ()).label == 'inconclusive'
    cl.evidence = [evidence('https://news.example.com/a'), evidence('https://blog.example.com/b')]
    assert assess_claim(cl, 'support').label == 'inconclusive'
    cl.evidence.append(evidence('https://independent.org/c'))
    assert assess_claim(cl, 'support').label == 'supported'
    assert assess_claim(cl, 'mixed').label == 'mixed'


@pytest.mark.asyncio
async def test_failure_then_success_is_cached_and_first_error_is_retained():
    from app.jobs import AnalysisJobs
    from app.models import AnalyzeRequest, AnalyzeResponse
    from unittest.mock import AsyncMock
    config = cfg()
    request = AnalyzeRequest.model_validate(REQ)
    success = AnalyzeResponse.model_validate(valid(await send(create_app(config))))
    failed = success.model_copy(deep=True)
    failed.status = 'failed'
    failed.claims = []
    jobs = AnalysisJobs(config)
    operation = AsyncMock(side_effect=[failed, success])
    handle, task = jobs.submit(request, None, operation)
    result = await task
    assert result.status == 'completed'
    assert result.telemetry['retry_count'] == 1
    assert [a['status'] for a in result.telemetry['attempts']] == ['failed', 'completed']
    _, task = jobs.submit(request, None, operation)
    assert (await task).telemetry['cache']['hit'] is True
    assert operation.await_count == 2


@pytest.mark.asyncio
async def test_provider_usage_and_cache_hits_do_not_duplicate_usage():
    from test_gemini_only import EXTRACT, HITS, INTERPRET, response
    import json
    seen = []
    def handler(request):
        seen.append(request.url.host)
        if request.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS, 'credits': 1})
        payload = response(json.dumps(EXTRACT if len(seen) == 1 else INTERPRET))
        payload['usageMetadata'] = {'promptTokenCount': 100, 'candidatesTokenCount': 20, 'totalTokenCount': 120}
        return httpx.Response(200, json=payload)
    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    first = valid(await send(app))
    assert len(first['telemetry']['calls']) == 3
    assert sum(c.get('credits', 0) for c in first['telemetry']['calls']) == 1
    assert sum(c['usage'].get('totalTokenCount', 0) for c in first['telemetry']['calls']) == 240
    second = valid(await send(app))
    assert second['telemetry']['cache']['hit'] is True
    assert second['telemetry']['calls'] == []
    assert len(seen) == 3


@pytest.mark.asyncio
async def test_invalid_contract_version_returns_structured_error():
    response = await send(create_app(cfg()), {**REQ, 'contract_version': []})
    assert response.status_code == 422
    assert response.json()['status'] == 'failed'
    assert response.json()['error']['code'] == 'invalid_request'


@pytest.mark.asyncio
async def test_poll_exposes_retry_wait_and_original_attempt_limit():
    app = create_app(replace(cfg(), retry_delay_seconds=.05))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/v1/analyze', json=REQ,
            headers={'X-TikTrust-Async':'1','X-Mock-Scenario':'extraction_failure'})
        url = '/v1/jobs/' + response.json()['job_id']
        for _ in range(50):
            pending = await client.get(url)
            if pending.status_code == 202 and pending.json().get('progress', {}).get('phase') == 'retry_wait':
                break
            await asyncio.sleep(.001)
        assert pending.json()['progress']['retry_count'] == 1
        assert pending.json()['progress']['phase'] == 'retry_wait'
        # Bounded polling: wait for the retry to finish, but fail loudly (not flakily) if it never does.
        for _ in range(400):
            result = await client.get(url)
            if result.status_code != 202:
                break
            await asyncio.sleep(.005)
        assert result.status_code == 502
        assert result.json()['telemetry']['retry_count'] == 1


@pytest.mark.asyncio
async def test_permanent_failures_are_not_retried_after_the_delay():
    from app.jobs import worth_retrying

    class Stage:  # only error_code is read
        def __init__(self, code): self.error_code = code

    class Result:
        error = None
        def __init__(self, *codes): self.pipeline_stages = [Stage(c) for c in codes]

    assert not worth_retrying(Result('gemini_key_missing'))
    assert not worth_retrying(Result('gemini_http_403', 'serper_key_missing'))
    assert worth_retrying(Result('gemini_timeout'))
    assert worth_retrying(Result('gemini_http_429'))
    assert worth_retrying(Result('gemini_http_403', 'serper_timeout'))
    assert worth_retrying(Result())


def test_cache_key_changes_with_the_prompt_version_so_old_results_are_not_reused():
    from unittest.mock import patch
    from app.jobs import AnalysisJobs
    from app.models import AnalyzeRequest
    jobs = AnalysisJobs(cfg())
    request = AnalyzeRequest.model_validate(REQ)
    before = jobs.key(request, None)
    with patch('app.jobs.PROMPT_VERSION', 'p-next'):
        assert jobs.key(request, None) != before
    assert jobs.key(request, None) == before


def test_unproven_fact_check_ratings_are_not_treated_as_contradiction():
    from app.providers import INTERPRET_PROMPT
    contradict = INTERPRET_PROMPT.split('- contradict:')[1].split('- mixed:')[0]
    assert 'false or misleading' in contradict and 'insufficient' in contradict
    assert 'false, misleading or unproven' not in INTERPRET_PROMPT
