"""General claims are searched in Arabic and English; local claims keep one query."""
from dataclasses import replace
import json

import httpx
import pytest

from app.config import CrawlSettings, Settings
from app.crawl import select_pages
from app.main import create_app
from app.models import ClaimDraft
from test_gemini_only import EXTRACT, REQ, cfg, context_reply, response, send, valid

QUOTE = 'القهوة بتقلل امتصاص الحديد مع الاكل'
TEXT = 'القهوة تقلل امتصاص الحديد مع الأكل'
ARABIC = 'القهوة امتصاص الحديد الأكل'
ENGLISH = 'coffee iron absorption meal'
CLAIM = {**EXTRACT['claims'][0], 'text': TEXT, 'source_quote': QUOTE, 'domain': 'economics',
         'search_query': ARABIC, 'search_query_alt': ENGLISH}
ARABIC_HIT = {'link': 'https://arabic.example/a', 'title': 'القهوة والحديد', 'snippet': 'القهوة تقلل امتصاص الحديد.'}
ENGLISH_HIT = {'link': 'https://english.example/b', 'title': 'Coffee and iron', 'snippet': 'Coffee lowers iron absorption from a meal.'}
REVIEW = {'publisher': {'name': 'Checker', 'site': 'checker.example'}, 'url': 'https://checker.example/coffee',
          'textualRating': 'True', 'languageCode': 'en'}


async def run(claim, *, enabled=True, review=False, alt_review_status=200, **options):
    seen = {'web': [], 'reviews': [], 'prompts': [], 'schemas': []}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            query = json.loads(req.content)['q']
            seen['web'].append(query)
            return httpx.Response(200, json={'organic': [ENGLISH_HIT if query.isascii() else ARABIC_HIT]})
        if req.url.host == 'factchecktools.googleapis.com':
            query, language = req.url.params['query'], req.url.params['languageCode']
            seen['reviews'].append((query, language))
            if language == 'en' and alt_review_status != 200:
                return httpx.Response(alt_review_status, json={})
            found = review and language == 'en'
            return httpx.Response(200, json={'claims': [{'text': 'Coffee cuts iron absorption', 'claimReview': [REVIEW]}]}
                                  if found else {})
        body = json.loads(req.content)
        prompt = body['contents'][0]['parts'][0]['text']
        seen['prompts'].append(prompt)
        seen['schemas'].append(body['generationConfig']['responseJsonSchema'])
        extract = {**EXTRACT, 'domains': ['economics'], 'central_message': TEXT, 'claims': [claim]}
        return httpx.Response(200, json=response(json.dumps(
            extract if 'claim-extraction stage' in prompt else context_reply(prompt))))

    settings = cfg('live', gemini_api_key='k', serper_api_key='s', google_factcheck_api_key='f', **options)
    app = create_app(replace(settings, bilingual_search_enabled=enabled), transport=httpx.MockTransport(handler))
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': QUOTE, 'language': 'ara-SA'}}
    return valid(await send(app, request)), seen


@pytest.mark.asyncio
async def test_general_claim_is_searched_in_both_languages():
    output, seen = await run(CLAIM, review=True)
    claim = output['claims'][0]
    assert sorted(seen['web']) == sorted([ARABIC, ENGLISH])
    assert sorted(seen['reviews']) == sorted([(ARABIC, 'ar'), (ENGLISH, 'en')])
    stages = {stage['stage_id']: stage['attempt_id'] for stage in output['pipeline_stages']}
    assert {'grounded_search_0', 'grounded_search_alt_0', 'fact_check_0', 'fact_check_alt_0'} <= set(stages)
    by_url = {item['url']: item for item in claim['evidence']}
    # Each source keeps the query and the attempt that found it.
    assert by_url[ARABIC_HIT['link']]['search_query'] == ARABIC
    assert by_url[ENGLISH_HIT['link']]['search_query'] == ENGLISH
    assert by_url[ENGLISH_HIT['link']]['retrieval_attempt_id'] == stages['grounded_search_alt_0']
    # An English review for an Arabic claim is matched on the English query.
    assert by_url[REVIEW['url']]['retrieval_attempt_id'] == stages['fact_check_alt_0']
    assert len({item['evidence_id'] for item in claim['evidence']}) == 3
    assert claim['fact_check']['state'] == 'reviews_found'
    assert claim['fact_check']['query_used'] == f'{ARABIC} | {ENGLISH}'
    assert output['extraction']['claims'][0]['search_query_alt'] == ENGLISH
    assert 'search_query_alt' not in seen['prompts'][1]  # the checker never sees the queries


@pytest.mark.asyncio
async def test_local_claim_and_disabled_setting_search_once():
    _, local = await run({**CLAIM, 'search_query_alt': None})
    assert local['web'] == [ARABIC] and local['reviews'] == [(ARABIC, 'ar')]
    _, disabled = await run(CLAIM, enabled=False)
    assert disabled['web'] == [ARABIC] and disabled['reviews'] == [(ARABIC, 'ar')]
    assert 'search_query_alt' not in disabled['prompts'][0] and 'search_query_alt' not in json.dumps(disabled['schemas'][0])
    assert 'search_query_alt' in local['prompts'][0] and 'search_query_alt' in json.dumps(local['schemas'][0])


@pytest.mark.asyncio
@pytest.mark.parametrize('alt', ['القهوة والحديد', 'coffee lowers iron absorption by 39 percent', '   ', 'x' * 301, 7])
async def test_bad_second_query_is_dropped_without_losing_the_claim(alt):
    output, seen = await run({**CLAIM, 'search_query_alt': alt})
    assert seen['web'] == [ARABIC] and len(output['claims']) == 1
    assert output['extraction']['claims'][0]['search_query_alt'] is None


def test_a_missing_second_query_is_none():
    assert ClaimDraft.model_validate(EXTRACT['claims'][0]).search_query_alt is None


@pytest.mark.asyncio
async def test_failed_second_lookup_is_not_reported_as_no_match():
    output, _ = await run(CLAIM, alt_review_status=403)
    fact_check = output['claims'][0]['fact_check']
    assert fact_check['state'] == 'lookup_failed' and fact_check['error_code'] == 'google_factcheck_http_403'
    assert len(output['claims'][0]['evidence']) == 2  # the completed searches are kept


def source(host, text):
    return {'url': f'https://{host}.example/a', 'title': '', 'snippet': text}


def test_page_selection_keeps_one_place_for_each_language():
    arabic = [source(f'ar{i}', 'القهوة تقلل امتصاص الحديد مع الأكل') for i in range(3)]
    rows = [*arabic, source('en', 'Coffee lowers iron absorption'), source('off', 'Tickets for the football match')]
    assert select_pages(rows, TEXT, None, 2, search_query=ARABIC) == [0, 1]
    exclusions = {}
    chosen = select_pages(rows, TEXT, None, 2, search_query=ARABIC, alt_query=ENGLISH, exclusions=exclusions)
    assert sorted(chosen) == [0, 3] and exclusions[4] == 'insufficient_term_match'
    assert select_pages(rows, TEXT, None, 1, search_query=ARABIC, alt_query=ENGLISH) == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,searches', [(True, 3), (False, 2)])
async def test_reworded_retry_runs_when_neither_language_states_the_claim(enabled, searches):
    """An unhelpful other-language search no longer cancels the reworded retry (owner decision 2026-11-27)."""
    crawl = CrawlSettings(enabled=True, reformulation_enabled=True)
    claim = {**CLAIM, 'text': 'القهوة تقلل امتصاص الحديد بشكل كبير مع الأكل النباتي', 'search_query': 'حديد نباتي قهوة'}
    output, seen = await run(claim, enabled=enabled, checking_mode='passage', crawl=crawl)
    stages = {stage['stage_id'] for stage in output['pipeline_stages']}
    assert len(seen['web']) == searches
    assert ('grounded_search_alt_0' in stages) is enabled
    assert 'grounded_search_reformulated_0' in stages


def test_setting_is_off_unless_enabled(monkeypatch):
    assert Settings().bilingual_search_enabled is False
    monkeypatch.setenv('BILINGUAL_SEARCH_ENABLED', 'true')
    assert Settings.from_env().bilingual_search_enabled is True
