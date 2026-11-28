import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from app.main import create_app
from app.storage import AnalysisStorage
from scripts.reconcile_usage import reconcile
from test_gemini_only import REQ, EXTRACT, cfg, context_reply, response


@pytest.mark.asyncio
async def test_restart_uses_extraction_checkpoint_and_original_scoped_handle(tmp_path):
    config = replace(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     database_path=str(tmp_path / 'durable.sqlite'))
    searching = asyncio.Event()
    starts = []

    async def mocked(request):
        if request.url.host == 'google.serper.dev':
            starts.append('search')
            if starts.count('search') == 1:
                searching.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={'organic': []})
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            starts.append('extract')
            result = EXTRACT
        else:
            result = context_reply(prompt, covered=False, stance='insufficient')
        return httpx.Response(200, json=response(json.dumps(result)))

    headers = {'X-TikTrust-Async': '1', 'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}
    first = create_app(config, transport=httpx.MockTransport(mocked))
    async with first.router.lifespan_context(first):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=first), base_url='http://test') as client:
            accepted = await client.post('/v1/analyze', json=REQ, headers=headers)
            handle = accepted.json()['job_id']
            await asyncio.wait_for(searching.wait(), 1)
            assert first.state.durable_jobs.get(handle)['state'] == 'running'
    restarted = create_app(config, transport=httpx.MockTransport(mocked))
    async with restarted.router.lifespan_context(restarted):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url='http://test') as client:
            url = '/v1/jobs/' + handle
            assert (await client.get(url)).status_code == 404
            for _ in range(6):
                result = await client.get(url, params={'wait_ms': 1000}, headers=headers)
                if result.status_code != 202:
                    break
            assert result.json()['request_id'] == REQ['request_id']
            assert result.json()['status'] in {'completed', 'partial'}
            assert starts.count('extract') == 1 and starts.count('search') == 2
            replay = await client.post('/v1/analyze', json=REQ, headers=headers)
            assert replay.json()['job_id'] == handle


def test_closed_window_reconciliation_keeps_interrupted_and_zero_usage_distinct():
    storage = AnalysisStorage(':memory:')
    values = [
        ('started', None, 15, 'pilot'),
        ('http_200', '{"totalTokenCount":0}', 16, 'pilot'),
        ('http_200', '{"totalTokenCount":2}', 19, 'pilot'),
        ('http_200', '{"totalTokenCount":700}', 20, 'pilot'),
        ('http_200', '{"totalTokenCount":500}', 14, None),
    ]
    with storage.db:
        storage.db.executemany("""INSERT INTO provider_attempts (id,provider,outcome,usage,started,project)
            VALUES (?, 'gemini',?,?,?,?)""", [(str(index), *row) for index, row in enumerate(values)])
    report = reconcile(storage.db, provider='gemini', project='pilot', start=10, end=20, external=5)
    assert report['started'] == 3
    assert report['outcomes']['reported_total'] == 2
    assert report['outcomes']['unknown_billing'] == 1
    assert report['unassigned_provider_attempts'] == 1 and report['dashboard_minus_reported'] == 3


@pytest.mark.asyncio
async def test_cancellation_before_a_delayed_submission_survives_service_restart(tmp_path):
    settings = replace(cfg(), database_path=str(tmp_path / 'cancel.sqlite'))
    headers = {'X-TikTrust-Async': '1', 'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        result = await client.post('/v1/jobs/cancel', headers=headers,
                                   params={key: REQ[key] for key in ('request_id', 'video_id')})
        assert result.json()['status'] == 'cancelled'
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        accepted = await client.post('/v1/analyze', headers=headers, json=REQ)
        handle = accepted.json()['job_id']
        assert (await client.get('/v1/jobs/' + handle, headers=headers)).status_code == 410
        assert app.state.durable_jobs.get(handle)['state'] == 'cancelled'
