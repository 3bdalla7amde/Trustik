"""Evidence checks that fail must say so, keep their work, and never read as weak evidence."""
import asyncio
from dataclasses import replace
import json
import time
from types import SimpleNamespace as NS

import httpx
import pytest

from app.crawl import near_exact_quote
from app.main import create_app
from app.policy import NOT_CHECKED, _independent_web_sources
from app.providers import ProviderFailure
from app import reasoning
from app.config import ModelStageLimits
from app.reasoning import ManagedReasoner, ModelStage
from test_gemini_only import EXTRACT, HITS, REQ, cfg, response, send, valid

HEADERS = {'X-TikTrust-Async': '1', 'X-TikTrust-Session': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}


def failing_checker(check):
    async def handler(request):
        if request.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        return await check()
    return httpx.MockTransport(handler)


def assert_not_checked(output):
    assert output['status'] == 'partial'
    assert all(claim['assessment']['rationale'] == NOT_CHECKED and claim['evidence'] for claim in output['claims'])
    assert output['video_assessment']['rationale'] == NOT_CHECKED
    codes = {reason['code'] for reason in output['video_assessment']['reasons']}
    assert 'insufficient_evidence' not in codes and 'incomplete_coverage' in codes
    assert output['video_assessment']['badge'] == 'none'


@pytest.mark.asyncio
async def test_unavailable_checker_is_not_reported_as_weak_evidence():
    async def check():
        return httpx.Response(503, json={})

    settings = cfg('live', gemini_api_key='test', serper_api_key='test')
    assert_not_checked(valid(await send(create_app(settings, transport=failing_checker(check)))))


@pytest.mark.asyncio
async def test_deadline_during_the_check_returns_the_claims_and_sources(tmp_path):
    settings = replace(cfg('live', gemini_api_key='test', serper_api_key='test'),
                       database_path=str(tmp_path / 'deadline.sqlite'))
    app = create_app(settings, transport=failing_checker(asyncio.Event().wait))
    request = {**REQ, 'options': {**REQ.get('options', {}), 'deadline_ms': 5000}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            handle = (await client.post('/v1/analyze', json=request, headers=HEADERS)).json()['job_id']
            for _ in range(10):
                result = await client.get('/v1/jobs/' + handle, params={'wait_ms': 1000}, headers=HEADERS)
                if result.status_code != 202:
                    break
    assert result.status_code == 200
    assert_not_checked(result.json())


@pytest.mark.asyncio
@pytest.mark.parametrize('hedge', [0, 5])
async def test_exhausted_backups_report_the_first_failure_and_the_whole_chain(hedge):
    async def primary():
        raise ProviderFailure('gemini_http_503', True)

    async def run(reasoner):
        raise ProviderFailure(f'{reasoner.provider_id}_http_429', True)

    backups = tuple(NS(provider_id=name, model_id=name) for name in ('groq', 'mistral'))
    reasoner = ManagedReasoner(NS(provider_id='gemini', model_id='g'), backups, None,
                               NS(provider_timeout=5, hedge_seconds=hedge), True)
    with pytest.raises(ProviderFailure) as caught:
        await reasoner._with_fallback(primary, run)
    assert caught.value.code == 'gemini_http_503'
    assert caught.value.chain == ('gemini_http_503', 'groq_http_429', 'mistral_http_429')


@pytest.mark.asyncio
@pytest.mark.parametrize('checking', [True, False])
async def test_a_fully_unavailable_check_runs_once_more_from_the_primary(monkeypatch, checking):
    # Extraction gets the same second pass: a lost extraction loses the whole video.
    monkeypatch.setattr(reasoning, 'CHECK_AGAIN_SECONDS', 0)
    calls = []

    async def primary():
        calls.append('gemini')
        if len(calls) == 1:
            raise ProviderFailure('gemini_http_503', True)
        return 'checked'

    async def run(reasoner):
        calls.append(reasoner.provider_id)
        raise ProviderFailure('groq_http_429', True)

    managed = ManagedReasoner(NS(provider_id='gemini', model_id='g'), (NS(provider_id='groq', model_id='o'),), None,
                              NS(provider_timeout=5, hedge_seconds=0), checking)
    stage = ModelStage('checking', ModelStageLimits(max_attempts=2, retry_backoff_seconds=0))
    attempt = stage.call(managed, lambda: managed._with_fallback(primary, run), deadline=time.perf_counter() + 5,
                         attempt_timeout=5, on_attempt=lambda *_: None, on_retry=lambda *_: None)
    assert await attempt == 'checked' and calls == ['gemini', 'groq', 'gemini']


SOURCE = 'وتشغل روسيا محطة أكاديميك لومونوسوف منذ عام 2020. وتبني حاليا وحدات عائمة جديدة.'


@pytest.mark.parametrize('quote,found', [
    ('وتشغل روسيا محطة أكاديمك لومونوسوف منذ عام 2020.', 'وتشغل روسيا محطة أكاديميك لومونوسوف منذ عام 2020.'),
    ('وتشغل روسيا محطة أكاديمك لومونسوف منذ عام 2020.', None),   # two words differ
    ('وتشغل روسيا محطة أكاديميك لومونوسوف منذ عام 202.', None),  # a number never bends
    ('وتشغل اليابان محطة أكاديميك لومونوسوف منذ عام 2020.', None),
    ('محطة أكاديمك لومونوسوف منذ', None),                        # too short to identify the passage
    (None, None),
])
def test_one_letter_quote_typos_resolve_to_the_source_wording(quote, found):
    assert near_exact_quote(quote, SOURCE) == found


@pytest.mark.parametrize('right,wrong', [
    ('The treatment is typical of the early response.', 'The treatment is atypical of the early response.'),
    ('The office approved 12345 plans in the first year.', 'The office approved 1234 plans in the first year.'),
    ('The court called the new measure legal last year.', 'The court called the new measure illegal last year.'),
])
def test_meaning_changing_letters_are_never_treated_as_typos(right, wrong):
    assert near_exact_quote(wrong, right) is None


def snippet(domain):
    return domain, f'origin:{domain}', f'excerpt {domain}', NS(
        document_retrieval=None, source_provenance=NS(publisher_id=None))


def test_unopened_pages_need_one_more_independent_site():
    three = [snippet(name) for name in ('a.org', 'b.org', 'c.org')]
    assert not _independent_web_sources(three, 2, require_retrieved=True)
    assert len(_independent_web_sources(three, 3, separate_known_publishers=True)) == 3
    assert not _independent_web_sources(three[:2], 3, separate_known_publishers=True)
    copied = [*three[:2], (three[2][0], three[1][1], *three[2][2:])]
    assert not _independent_web_sources(copied, 3, separate_known_publishers=True)
