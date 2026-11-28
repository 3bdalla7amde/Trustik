"""A compound claim stays one claim; each of its facts gets its own web search (SEARCH_PARTS_ENABLED)."""
from dataclasses import replace
import json

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import ClaimDraft
from test_gemini_only import EXTRACT, REQ, cfg, context_reply, response, send, valid

QUOTE = 'الخميني أفتى بجواز الموسيقى بعد الثورة عشان تخدم الجمهورية'
TEXT = 'أفتى الخميني بجواز سماع الموسيقى بعد الثورة الإيرانية لأنها تخدم الجمهورية الإسلامية'
MAIN = 'الخميني فتوى جواز الموسيقى بعد الثورة'
PART_A = 'الخميني فتوى الموسيقى حلال'
PART_B = 'الخميني الموسيقى خدمة الجمهورية الإسلامية'
PARTS = [{'part': 'الخميني أفتى بجواز الموسيقى', 'search_query': PART_A},
         {'part': 'السبب: خدمة الجمهورية الإسلامية', 'search_query': PART_B}]
CLAIM = {**EXTRACT['claims'][0], 'text': TEXT, 'source_quote': QUOTE, 'domain': 'religion',
         'search_query': MAIN, 'search_parts': PARTS}


def hit(query):
    return {'link': f'https://example.org/{abs(hash(query)) % 10**8}', 'title': query, 'snippet': f'{query}.'}


async def run(claim, *, enabled=True):
    seen = {'web': [], 'prompts': [], 'schemas': []}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            query = json.loads(req.content)['q']
            seen['web'].append(query)
            return httpx.Response(200, json={'organic': [hit(query)]})
        if req.url.host == 'factchecktools.googleapis.com':
            return httpx.Response(200, json={})
        body = json.loads(req.content)
        prompt = body['contents'][0]['parts'][0]['text']
        seen['prompts'].append(prompt)
        seen['schemas'].append(body['generationConfig']['responseJsonSchema'])
        extract = {**EXTRACT, 'domains': ['religion'], 'central_message': TEXT, 'claims': [claim]}
        return httpx.Response(200, json=response(json.dumps(
            extract if 'claim-extraction stage' in prompt else context_reply(prompt))))

    settings = cfg('live', gemini_api_key='k', serper_api_key='s', google_factcheck_api_key='f')
    app = create_app(replace(settings, search_parts_enabled=enabled), transport=httpx.MockTransport(handler))
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': QUOTE, 'language': 'ara-EG'}}
    return valid(await send(app, request)), seen


def main_searches(seen):
    return [query for query in seen['web'] if query.startswith(MAIN)]


@pytest.mark.asyncio
async def test_each_part_is_searched_and_the_claim_stays_whole():
    output, seen = await run(CLAIM)
    assert len(output['claims']) == 1  # parts never become claims of their own
    claim = output['claims'][0]
    assert len(main_searches(seen)) == 1 and PART_A in seen['web'] and PART_B in seen['web']
    stages = {stage['stage_id']: stage['attempt_id'] for stage in output['pipeline_stages']}
    assert {'grounded_search_0', 'grounded_search_part1_0', 'grounded_search_part2_0'} <= set(stages)
    by_query = {item['search_query']: item for item in claim['evidence'] if item['kind'] == 'grounded_source'}
    # Each source keeps the part query and the attempt that found it.
    assert by_query[PART_A]['retrieval_attempt_id'] == stages['grounded_search_part1_0']
    assert by_query[PART_B]['retrieval_attempt_id'] == stages['grounded_search_part2_0']
    assert len({item['evidence_id'] for item in claim['evidence']}) == len(claim['evidence'])
    assert output['extraction']['claims'][0]['search_parts'] == PARTS
    assert 'search_parts' in seen['prompts'][0] and 'search_parts' in json.dumps(seen['schemas'][0])
    assert '"search_parts"' not in seen['prompts'][1]  # the checker never sees the part queries


@pytest.mark.asyncio
async def test_disabled_setting_searches_the_claim_once():
    output, seen = await run(CLAIM, enabled=False)
    assert seen['web'] == main_searches(seen) and len(seen['web']) == 1
    assert 'search_parts' not in seen['prompts'][0] and 'search_parts' not in json.dumps(seen['schemas'][0])
    assert not any(stage['stage_id'].startswith('grounded_search_part') for stage in output['pipeline_stages'])


@pytest.mark.asyncio
@pytest.mark.parametrize('parts', [
    [PARTS[0]],  # one part is just the claim again
    [PARTS[0], {'part': 'نفس البحث', 'search_query': MAIN}],  # repeats the main query
    [PARTS[0], {'part': 'رقم', 'search_query': 'الخميني فتوى 1988'}],  # a year the speaker never said
    [PARTS[0], {'part': '   ', 'search_query': PART_B}], 'not a list', [7, None],
])
async def test_unusable_parts_are_dropped_without_losing_the_claim(parts):
    output, seen = await run({**CLAIM, 'search_parts': parts})
    assert len(output['claims']) == 1
    assert output['extraction']['claims'][0]['search_parts'] == []
    assert seen['web'] == main_searches(seen)


def test_model_tolerates_bad_parts_and_caps_them():
    base = {key: value for key, value in CLAIM.items() if key != 'search_parts'}
    assert ClaimDraft.model_validate(base).search_parts == []
    many = [{'part': f'p{n}', 'search_query': f'q{n}'} for n in range(5)]
    assert len(ClaimDraft.model_validate({**base, 'search_parts': many}).search_parts) == 3


def test_setting_reads_from_env(monkeypatch):
    assert Settings().search_parts_enabled is False
    monkeypatch.setenv('SEARCH_PARTS_ENABLED', 'true')
    assert Settings.from_env().search_parts_enabled is True
