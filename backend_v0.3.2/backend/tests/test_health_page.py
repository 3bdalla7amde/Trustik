"""The /health page for people and the JSON it is built from."""
import json
import time

import httpx
import pytest

import app.health as health
from app.main import create_app
from test_gemini_only import cfg


async def fetch(app, path='/health', **headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        return await client.get(path, headers=headers)


@pytest.mark.asyncio
async def test_browsers_get_a_page_and_every_other_client_keeps_json():
    app = create_app(cfg('live', gemini_api_key='secret-key', serper_api_key='secret-search'))
    page = await fetch(app, Accept='text/html,application/xhtml+xml')
    assert page.headers['content-type'].startswith('text/html') and 'Trustik backend' in page.text
    assert "default-src 'none'" in page.headers['content-security-policy'] and 'secret' not in page.text
    for kwargs in ({}, {'Accept': '*/*'}, {'Accept': 'application/json'}):
        assert (await fetch(app, **kwargs)).json()['status'] == 'ok'
    raw = await fetch(app, '/health?format=json', Accept='text/html')
    assert raw.json()['runtime']['required_sources'] == {'standard': 2, 'health': 3}
    assert 'secret' not in raw.text


@pytest.mark.asyncio
async def test_recent_calls_count_causes_and_ignore_cancelled_and_old_calls():
    app = create_app(cfg('live', gemini_api_key='k'))
    db, now = app.state.durable_jobs.db, time.time()
    rows = [('http_200', 10, 4), ('http_503', 20, 1), ('http_503', 30, 1), ('cancelled', 40, 1), ('http_200', 7200, 1)]
    for number, (outcome, age, seconds) in enumerate(rows):
        db.execute('INSERT INTO provider_attempts (id,provider,started,finished,outcome) VALUES (?,?,?,?,?)',
                   (str(number), 'gemini', now - age, now - age + seconds, outcome))
    gemini = (await fetch(app)).json()['recent_calls']['gemini']
    assert (gemini['succeeded'], gemini['failed'], gemini['cancelled']) == (1, 2, 1)
    assert gemini['failures'] == {'http_503': 2} and gemini['median_seconds'] == 4
    assert gemini['last_ten'] == ['http_503', 'http_503', 'ok']


def test_restart_is_reported_when_code_or_env_changed(monkeypatch, tmp_path):
    env = tmp_path / '.env'
    monkeypatch.setattr(health, 'ENV_PATH', env)
    runtime = health.Runtime(cfg())
    assert runtime.restart_needed() == []          # no .env is not a change
    env.write_text('A=1')
    runtime.source, runtime.started, runtime.checked = 'older', time.time() - 60, 0
    assert runtime.restart_needed() == ['the code', '.env']
    assert json.dumps(runtime.snapshot())
