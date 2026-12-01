import asyncio
import sys
import time

import httpx
import pytest

from app.config import CrawlSettings
from app.crawl import PageRetriever
from app.durable import Checkpoint, DurableJobs
from app.main import create_app
from app.models import AnalyzeRequest
from app.capacity import ProviderCapacity
from app.storage import AnalysisStorage
from test_gemini_only import REQ, cfg


def test_reclaimed_lease_fences_stale_state_and_checkpoint_writes(tmp_path):
    path = str(tmp_path / 'jobs.db')
    first = DurableJobs(AnalysisStorage(path))
    second = DurableJobs(AnalysisStorage(path))
    request = AnalyzeRequest.model_validate(REQ)
    handle = first.submit(request, 'input', None, [], 1, {})
    original = first.claim()
    job_id, generation = original['id'], original['lease_generation']
    assert second.claim() is None
    first.update(job_id, generation, checkpoint='{"stage":"complete"}')
    with first.db:
        first.db.execute('UPDATE analysis_jobs SET lease_until=0 WHERE id=?', (job_id,))
        first.db.execute("""INSERT INTO provider_attempts (id,job_id,provider,started,outcome)
            VALUES ('pending',?,'gemini',?,'started')""", (job_id, time.time()))
    recovered = second.claim()
    assert recovered['lease_generation'] > generation
    assert not first.update(job_id, generation, state='failed')
    Checkpoint(first, job_id, {'stage': 'stale'}, original['deadline'], generation).persist()
    assert second.get(handle)['checkpoint'] == '{"stage":"complete"}'
    assert second.db.execute("SELECT outcome FROM provider_attempts WHERE id='pending'").fetchone()[0] == 'interrupted_unknown'


@pytest.mark.asyncio
async def test_diagnostics_show_effective_configuration_without_secrets():
    app = create_app(cfg(bearer_token='fixture-private-token', stage_cache_categories=('search', 'checking'),
                         stage_cache_ttls=(('search', 0), ('checking', 90))))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/health')
        assert response.json()['authentication_required']
        assert response.json()['cache']['stages'] == {'checking': 90}
        assert response.json()['queue']['capacity'] == 4
        assert 'fixture-private-token' not in response.text
        assert (await client.post('/v1/analyze', json=REQ)).status_code == 401


@pytest.mark.asyncio
async def test_rate_limited_circuit_preserves_quota_status_and_retry_hint():
    capacity = ProviderCapacity()
    request = httpx.Request('POST', 'https://generativelanguage.googleapis.com/')
    async with capacity.slot(request) as outcome:
        outcome.extend((True, 429, 60))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        async with capacity.slot(request):
            pytest.fail('Open quota circuit admitted traffic')
    assert caught.value.response.status_code == 429
    assert int(caught.value.response.headers['Retry-After']) >= 59


@pytest.mark.asyncio
async def test_cancelled_document_parser_is_terminated(monkeypatch):
    original = asyncio.create_subprocess_exec
    spawned = asyncio.Event()
    child = None

    async def slow_parser(*_args, **kwargs):
        nonlocal child
        child = await original(sys.executable, '-c', 'import time; time.sleep(60)', **kwargs)
        spawned.set()
        return child

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', slow_parser)
    retriever = PageRetriever(CrawlSettings())
    try:
        parsing = asyncio.create_task(retriever.parse('<p>Example</p>', 'https://example.org'))
        await asyncio.wait_for(spawned.wait(), 5)
        parsing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(parsing, 5)
        assert child.returncode is not None
    finally:
        await retriever.close()


@pytest.mark.asyncio
async def test_document_parser_process_is_reused_and_closed():
    page = '<html><body><article>' + '<p>The council approved twelve appointments on Monday.</p>' * 30 + '</article></body></html>'
    retriever = PageRetriever(CrawlSettings())
    try:
        first = await retriever.parse(page, 'https://example.org/a')
        (process, served), = retriever.parsers
        second = await retriever.parse(page.replace('twelve', '\u0639\u0634\u0631\u0629'), 'https://example.org/b')
        assert retriever.parsers == [(process, 2)] and served == 1
        assert 'twelve' in first[0] and '\u0639\u0634\u0631\u0629' in second[0] and 'twelve' not in second[0]
        process.kill()
        await process.wait()
        assert 'twelve' in (await retriever.parse(page, 'https://example.org/c'))[0]
        (process, _), = retriever.parsers
    finally:
        await retriever.close()
    assert process.returncode is not None and not retriever.parsers
