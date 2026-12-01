"""Google Scholar through Serper for health and science claims."""
import json

import httpx
import pytest

from app.config import Settings
from app.providers import SerperSearch


@pytest.mark.asyncio
async def test_scholar_uses_serper_scholar_endpoint_and_year():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={'organic': [
            {'title': 'Lemon intake and cancer outcomes', 'link': 'https://journal.example/paper',
             'snippet': 'No association was found.', 'year': 2021},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        hits = await SerperSearch(Settings(serper_api_key='s'), http).scholar('lemon water cancer')
    assert seen == ['/scholar']
    assert hits[0].published_date == '2021' and hits[0].host == 'journal.example'


def test_scholar_flag_reads_env(monkeypatch):
    monkeypatch.setenv('SCHOLAR_ENABLED', 'false')
    assert Settings.from_env().scholar_enabled is False


@pytest.mark.asyncio
async def test_scholar_results_survive_the_durable_checkpoint():
    """The async job path saves every stage as JSON; Scholar hits used to break that for the whole job."""
    from app.main import create_app
    from test_gemini_only import EXTRACT, HITS, REQ, cfg, context_reply, response

    def handler(req):
        if req.url.host == 'google.serper.dev':
            if req.url.path == '/scholar':
                return httpx.Response(200, json={'organic': [
                    {'title': 'Prevalence report', 'link': 'https://journal.example/paper',
                     'snippet': 'A 20 percent increase in prevalence was measured.', 'year': 2021}]})
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        reply = EXTRACT if 'claim-extraction stage' in prompt else context_reply(prompt)
        return httpx.Response(200, json=response(json.dumps(reply)))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test', scholar_enabled=True,
                         checking_mode='passage'),
                     transport=httpx.MockTransport(handler))
    headers = {'X-TikTrust-Async': '1'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        job = (await client.post('/v1/analyze', json=REQ, headers=headers)).json()['job_id']
        for _ in range(20):
            result = await client.get(f'/v1/jobs/{job}?wait_ms=500', headers=headers)
            if result.status_code != 202:
                break
    stages = {stage['stage_id']: stage['status'] for stage in result.json()['pipeline_stages']}
    assert stages['scholar_search_0'] == 'ok'
    assert any(item['url'] == 'https://journal.example/paper' for item in result.json()['claims'][0]['evidence'])
