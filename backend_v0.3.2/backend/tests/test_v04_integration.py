import asyncio
from dataclasses import replace

import httpx
import pytest

from app.main import create_app
from test_gemini_only import REQ, cfg


@pytest.mark.asyncio
async def test_skip_is_idempotent_and_does_not_cancel_a_joined_handle():
    app = create_app(replace(cfg(), event_log_path=None))
    session = {'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
               'X-TikTrust-Async': '1', 'X-Mock-Delay-Ms': '50'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        a = (await client.post('/v1/analyze', json=REQ, headers=session)).json()
        b = (await client.post('/v1/analyze', json={**REQ, 'request_id': 'second_request_1'}, headers=session)).json()
        url = f"/v1/jobs/{a['job_id']}"
        params = {key: a[key] for key in ('video_id', 'request_id')}
        assert (await client.post(url + '/skip', params=params)).status_code == 404
        assert (await client.post(url + '/skip', params={**params, 'video_id': '99999999'},
                                  headers=session)).status_code == 404
        for _ in range(2):
            assert (await client.post(url + '/skip', params=params, headers=session)).json()['status'] == 'skipped'
        assert (await client.get(url, headers=session)).status_code == 410
        for _ in range(100):
            result = await client.get('/v1/jobs/' + b['job_id'], headers=session)
            if result.status_code != 202:
                break
            await asyncio.sleep(.01)
        assert result.json()['request_id'] == 'second_request_1'
        assert result.json()['status'] == 'completed'


@pytest.mark.asyncio
async def test_local_media_rejects_wrong_origin_and_degrades_without_valid_input(monkeypatch):
    origin = 'chrome-extension://' + 'a' * 32
    token = 'test-token-not-a-real-secret'
    monkeypatch.setenv('TIKTRUST_MEDIA_ORIGIN', origin)
    monkeypatch.setenv('TIKTRUST_MEDIA_TOKEN', token)
    headers = {'Origin': origin, 'Authorization': 'Bearer ' + token,
               'Content-Type': 'application/octet-stream'}
    app = create_app(replace(cfg(), event_log_path=None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://127.0.0.1:8000') as client:
        url = '/v1/local-media/slide'
        assert (await client.post(url, headers={**headers, 'Origin': 'https://example.org'})).status_code == 403
        assert (await client.post(url, headers=headers)).status_code == 422
        assert (await client.post(url, headers=headers, content=b'x' * (3 * 1024 * 1024 + 1))).status_code == 413
        assert (await client.post(url, headers=headers, content=b'unsupported input')).json() == {'status': 'unavailable'}
