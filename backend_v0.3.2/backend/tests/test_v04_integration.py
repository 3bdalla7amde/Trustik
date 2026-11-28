import asyncio
from dataclasses import replace

import httpx
import pytest

from app.main import create_app
from app.models import AnalyzeResponse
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

@pytest.mark.asyncio
async def test_last_handle_skip_finishes_extraction_without_starting_evidence(tmp_path, monkeypatch):
    from app.providers import MockGemini
    from app.storage import AnalysisStorage

    entered = asyncio.Event()
    finish = asyncio.Event()
    original = MockGemini.extract_video
    original_evidence = MockGemini.evaluate_video
    extraction_calls = 0

    async def extraction(self, *args, **kwargs):
        nonlocal extraction_calls
        extraction_calls += 1
        entered.set()
        await finish.wait()
        return await original(self, *args, **kwargs)

    async def evidence(*args, **kwargs):
        pytest.fail('Evidence interpretation started after the final handle skipped')

    monkeypatch.setattr(MockGemini, 'extract_video', extraction)
    monkeypatch.setattr(MockGemini, 'evaluate_video', evidence)
    database = str(tmp_path / 'skip.db')
    app = create_app(replace(cfg(), database_path=database, event_log_path=None))
    session = {'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', 'X-TikTrust-Async': '1'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        pending = (await client.post('/v1/analyze', json=REQ, headers=session)).json()
        await asyncio.wait_for(entered.wait(), 1)
        url = f"/v1/jobs/{pending['job_id']}"
        params = {key: pending[key] for key in ('video_id', 'request_id')}
        assert (await client.post(url + '/skip', params=params, headers=session)).status_code == 200
        finish.set()
        from app.jobs import AnalysisJobs
        from app.models import AnalyzeRequest
        key = AnalysisJobs(cfg()).key(AnalyzeRequest.model_validate(REQ), (None, 0))
        storage = AnalysisStorage(database)
        for _ in range(100):
            row = storage.db.execute('SELECT result FROM analyses WHERE cache_key = ? ORDER BY id DESC LIMIT 1',
                                     (key + ':skipped',)).fetchone()
            if row:
                break
            await asyncio.sleep(.01)
        assert row is not None
        saved = AnalyzeResponse.model_validate_json(row[0])
        assert saved.status == 'partial'
        assert saved.extraction.claims
        assert all('extraction' in stage.stage_id for stage in saved.pipeline_stages)

        monkeypatch.setattr(MockGemini, 'evaluate_video', original_evidence)
        resumed = (await client.post('/v1/analyze', json={**REQ, 'request_id': 'revisited_video'}, headers=session)).json()
        for _ in range(100):
            result = await client.get('/v1/jobs/' + resumed['job_id'], headers=session)
            if result.status_code != 202:
                break
            await asyncio.sleep(.01)
        assert result.json()['status'] == 'completed', (result.json().get('pipeline_stages'), result.json().get('uncertainty_notes'))
        assert result.json()['request_id'] == 'revisited_video'
        assert extraction_calls == 1


@pytest.mark.asyncio
async def test_local_media_reserves_primary_slot_and_releases_slots(monkeypatch):
    from app import media

    origin = 'chrome-extension://' + 'a' * 32
    token = 'test-token-not-a-real-secret'
    monkeypatch.setenv('TIKTRUST_MEDIA_ORIGIN', origin)
    monkeypatch.setenv('TIKTRUST_MEDIA_TOKEN', token)
    headers = {'Origin': origin, 'Authorization': 'Bearer ' + token,
               'Content-Type': 'application/octet-stream'}
    entered = {mode: asyncio.Event() for mode in ('asr', 'frames')}
    finish = asyncio.Event()
    slides_started = []

    class Process:
        returncode = None

        async def communicate(self, source):
            entered[self.mode].set()
            await self.finished.wait()
            self.returncode = 0
            return b'{"status":"ok"}', b''

        def kill(self):
            self.returncode = -1
            self.finished.set()

        async def wait(self):
            return self.returncode

    async def spawn(*args, **kwargs):
        if args[-1] == 'slide':
            slides_started.append(True)
            raise OSError('worker unavailable')
        process = Process()
        process.mode = args[-1]
        process.finished = finish if process.mode == 'frames' else asyncio.Event()
        return process

    monkeypatch.setattr(media.asyncio, 'create_subprocess_exec', spawn)
    app = create_app(replace(cfg(), event_log_path=None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://127.0.0.1:8000') as client:
        async def post(mode):
            return await client.post('/v1/local-media/' + mode, headers=headers, content=b'x')

        optional = asyncio.create_task(post('frames'))
        primary = asyncio.create_task(post('asr'))
        try:
            await asyncio.wait_for(entered['frames'].wait(), 1)
            await asyncio.wait_for(entered['asr'].wait(), 1)
            assert (await post('frames')).status_code == 429
            assert (await post('visual-slide')).status_code == 429
            assert (await post('slide')).status_code == 429
            primary.cancel()
            with pytest.raises(asyncio.CancelledError):
                await primary
            assert (await post('slide')).json() == {'status': 'unavailable'}
            assert (await post('slide')).status_code == 200
            finish.set()
            await optional
            assert (await post('visual-slide')).status_code == 200
            assert len(slides_started) == 3

            async def broken_connection(scope, receive, send):
                async def disconnect(_message):
                    raise RuntimeError('connection closed before body')

                await app({**scope, 'asgi': {'version': '3.0', 'spec_version': '2.4'}}, receive, disconnect)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=broken_connection),
                                         base_url='http://127.0.0.1:8000') as broken:
                with pytest.raises(RuntimeError, match='connection closed before body'):
                    await broken.post('/v1/local-media/slide', headers=headers, content=b'x')
            assert (await post('slide')).status_code == 200
        finally:
            finish.set()
            if not primary.done():
                primary.cancel()
            await asyncio.gather(primary, optional, return_exceptions=True)

@pytest.mark.asyncio
async def test_dashboard_reads_paid_completion_after_skip_without_private_data(monkeypatch):
    from app.providers import MockGemini

    entered = asyncio.Event()
    finish = asyncio.Event()
    model = MockGemini('supported', 0)
    original = model.extract_video

    async def extraction(*args, **kwargs):
        entered.set()
        await finish.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(model, 'extract_video', extraction)
    monkeypatch.setattr('app.main.create_reasoner', lambda *args, **kwargs: model)
    app = create_app(cfg('live', gemini_api_key='test', event_log_path=None))
    headers = {'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
               'X-TikTrust-Async': '1', 'X-TikTrust-Dashboard': '1'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        pending = (await client.post('/v1/analyze', json=REQ, headers=headers)).json()
        await asyncio.wait_for(entered.wait(), 1)
        url = '/v1/jobs/' + pending['job_id']
        assert (await client.get(url + '/dashboard')).status_code == 404
        params = {key: pending[key] for key in ('video_id', 'request_id')}
        assert (await client.post(url + '/skip', params=params, headers=headers)).status_code == 200
        finish.set()
        for _ in range(100):
            batch = (await client.get(url + '/dashboard', headers=headers)).json()
            if batch['done']:
                break
            await asyncio.sleep(.01)
        assert batch['done'] is True
        assert batch['skip_cursor'] == 1
        started, ended = batch['events']
        assert set(started) == set(ended) == {'stage', 'state', 'at_ms'}
        assert (started['stage'], started['state']) == ('extract', 'running')
        assert (ended['stage'], ended['state']) == ('extract', 'done')
        assert started['at_ms'] < batch['skip_at_ms'] < ended['at_ms'] <= batch['server_at_ms']

@pytest.mark.asyncio
async def test_dashboard_records_policy_assessment_before_returning_result(monkeypatch):
    from app.providers import MockGemini

    model = MockGemini('no_claims', 0)
    monkeypatch.setattr('app.main.create_reasoner', lambda *args, **kwargs: model)
    app = create_app(cfg('live', gemini_api_key='test', event_log_path=None))
    headers = {'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
               'X-TikTrust-Async': '1', 'X-TikTrust-Dashboard': '1'}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        pending = await client.post('/v1/analyze', json=REQ, headers=headers)
        assert pending.status_code == 202
        url = '/v1/jobs/' + pending.json()['job_id']
        for _ in range(100):
            batch = (await client.get(url + '/dashboard', headers=headers)).json()
            if batch['done']:
                break
            await asyncio.sleep(.01)
        result = (await client.get(url, headers=headers)).json()
        assert result['status'] == 'no_checkable_claims'
        event = batch['events'][-1]
        assert event['stage'] == 'analysis'
        assert event['state'] == 'done'
        assert event['assessment'] == result['video_assessment']['label'] == 'unassessed'
        assert batch['events'][-2]['at_ms'] <= event['at_ms'] <= batch['server_at_ms']
