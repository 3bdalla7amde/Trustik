"""v0.6: an unsettled main claim gets one more search and one more check (owner decision 2026-11-28)."""
import json

import httpx
import pytest

from app.config import CrawlSettings, Settings
from app.main import create_app
from test_gemini_only import EXTRACT, context_reply, response, send, valid
from test_passage_checker import CLAIM, FIXTURE, config, request
from test_task1_contract import synthetic_claim

FOLLOW_UP = 'council budget vote minutes november'


def app_for(second_look):
    seen = {'web': [], 'checks': 0}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            query = json.loads(req.content)['q']
            seen['web'].append(query)
            keys = ['minutes', 'monitor'] if query == FOLLOW_UP else ['background', 'irrelevant']
            return httpx.Response(200, json={'organic': [FIXTURE[key] for key in keys]})
        if req.url.host != 'generativelanguage.googleapis.com':
            return httpx.Response(403, text='blocked')  # page downloads blocked, as many real sites do
        body = json.loads(req.content)
        prompt = body['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            claim = synthetic_claim(CLAIM)
            return httpx.Response(200, json=response(json.dumps({**EXTRACT, 'central_message': CLAIM, 'claims': [claim]})))
        seen['checks'] += 1
        contents = json.loads(prompt.split('INPUT:' + chr(10), 1)[1].split(chr(10) + 'Return only a JSON object matching this schema:', 1)[0])
        sources = contents['claims'][0]['sources']
        first = seen['checks'] == 1
        reply = context_reply(prompt, stance='insufficient' if first else 'support')
        items = []
        for number, source in enumerate(sources, 1):
            key = next((k for k, v in FIXTURE.items() if v['link'] == source.get('url')), None)
            supports = not first and key in {'minutes', 'monitor'}
            items.append({'source_id': number, 'origin_group': number if supports else None, 'passage': {
                'stance': 'supports' if supports else 'uncertain',
                'quote': FIXTURE[key].get('quote') if supports else None,
                'scope': 'The fictional November council budget vote.',
                'qualifications': [], 'limitations': ['The review has the supplied excerpt only.']}})
        result = reply['claim_results'][0]
        result['source_assessments'] = items
        if first:
            result.update(stance='insufficient', rationale_stance='insufficient', evidence_match='none',
                          follow_up_query=FOLLOW_UP)
        return httpx.Response(200, json=response(json.dumps(reply, ensure_ascii=False)))

    crawl = CrawlSettings(enabled=True, second_look_enabled=second_look)
    return create_app(config(checking_mode='passage', crawl=crawl), transport=httpx.MockTransport(handler)), seen


@pytest.mark.asyncio
async def test_an_insufficient_main_claim_is_searched_again_and_rechecked():
    app, seen = app_for(second_look=True)
    output = (await send(app, request(options={'deadline_ms': 60000}))).json()
    stages = {stage['stage_id'] for stage in output['pipeline_stages']}
    assert FOLLOW_UP in seen['web']                        # the checker's follow-up search ran
    assert {'grounded_search_second_look_0', 'evidence_interpretation_second_look'} <= stages
    assert seen['checks'] == 2                             # exactly one re-check, never a loop
    # The re-check read the follow-up sources (the verdict rules for them are tested elsewhere).
    evidence = output['claims'][0]['evidence']
    assert [e['passage_assessment']['stance'] for e in evidence if 'invalid/budget' in e['url']] == ['supports', 'supports']


@pytest.mark.asyncio
async def test_without_the_switch_there_is_no_second_look():
    app, seen = app_for(second_look=False)
    output = (await send(app, request(options={'deadline_ms': 60000}))).json()
    assert FOLLOW_UP not in seen['web'] and seen['checks'] == 1
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'


def test_second_look_is_off_unless_enabled(monkeypatch):
    assert Settings().crawl.second_look_enabled is False
    monkeypatch.setenv('SECOND_LOOK_ENABLED', 'true')
    assert Settings.from_env().crawl.second_look_enabled is True


def app_with_one_supporting_source():
    seen = {'web': [], 'checks': 0}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            seen['web'].append(json.loads(req.content)['q'])
            keys = ['minutes', 'background'] if len(seen['web']) == 1 else ['monitor']
            return httpx.Response(200, json={'organic': [FIXTURE[key] for key in keys]})
        if req.url.host != 'generativelanguage.googleapis.com':
            return httpx.Response(403, text='blocked')
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            return httpx.Response(200, json=response(json.dumps({**EXTRACT, 'central_message': CLAIM,
                                                                 'claims': [synthetic_claim(CLAIM)]})))
        seen['checks'] += 1
        contents = json.loads(prompt.split('INPUT:' + chr(10), 1)[1].split(chr(10) + 'Return only a JSON object matching this schema:', 1)[0])
        reply = context_reply(prompt, stance='support')
        items = []
        for number, source in enumerate(contents['claims'][0]['sources'], 1):
            key = next((k for k, v in FIXTURE.items() if v['link'] == source.get('url')), None)
            supports = key in {'minutes', 'monitor'}
            items.append({'source_id': number, 'origin_group': number if supports else None, 'passage': {
                'stance': 'supports' if supports else 'uncertain',
                'quote': FIXTURE[key].get('quote') if supports else None,
                'scope': 'The fictional November council budget vote.',
                'qualifications': [], 'limitations': ['The review has the supplied excerpt only.']}})
        reply['claim_results'][0]['source_assessments'] = items
        return httpx.Response(200, json=response(json.dumps(reply, ensure_ascii=False)))

    crawl = CrawlSettings(enabled=True, second_look_enabled=True)
    return create_app(config(checking_mode='passage', crawl=crawl), transport=httpx.MockTransport(handler)), seen


@pytest.mark.asyncio
async def test_a_main_claim_backed_by_too_few_independent_sources_gets_a_second_look():
    """v0.6: the checker took a side, but one source is below the policy's two, so Trustik searches for more."""
    app, seen = app_with_one_supporting_source()
    output = (await send(app, request(options={'deadline_ms': 60000}))).json()
    stages = {stage['stage_id'] for stage in output['pipeline_stages']}
    assert {'grounded_search_second_look_0', 'evidence_interpretation_second_look'} <= stages
    assert seen['checks'] == 2
    evidence = output['claims'][0]['evidence']
    assert sum(e['passage_assessment']['stance'] == 'supports' for e in evidence) == 2  # the new source was re-checked


@pytest.mark.asyncio
async def test_a_second_look_that_finds_an_already_dropped_source_does_not_crash():
    """Live 28 Nov (video 074): the follow-up search returned a URL that ranking had already dropped, and the
    analysis failed with StopIteration. It must finish instead."""
    seen = {'web': [], 'checks': 0}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            query = json.loads(req.content)['q']
            seen['web'].append(query)
            keys = list(FIXTURE) if query == FOLLOW_UP else ['background', 'irrelevant', 'uncertain', 'register']
            return httpx.Response(200, json={'organic': [FIXTURE[key] for key in keys]})
        if req.url.host != 'generativelanguage.googleapis.com':
            return httpx.Response(403, text='blocked')
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            return httpx.Response(200, json=response(json.dumps({**EXTRACT, 'central_message': CLAIM,
                                                                 'claims': [synthetic_claim(CLAIM)]})))
        seen['checks'] += 1
        contents = json.loads(prompt.split('INPUT:' + chr(10), 1)[1].split(chr(10) + 'Return only a JSON object matching this schema:', 1)[0])
        reply = context_reply(prompt, stance='insufficient')
        reply['claim_results'][0]['source_assessments'] = [
            {'source_id': number, 'origin_group': None, 'passage': {
                'stance': 'uncertain', 'quote': None, 'scope': 'The fictional November council budget vote.',
                'qualifications': [], 'limitations': ['The review has the supplied excerpt only.']}}
            for number, _ in enumerate(contents['claims'][0]['sources'], 1)]
        reply['claim_results'][0].update(stance='insufficient', rationale_stance='insufficient', evidence_match='none',
                                         follow_up_query=FOLLOW_UP)
        return httpx.Response(200, json=response(json.dumps(reply, ensure_ascii=False)))

    crawl = CrawlSettings(enabled=True, second_look_enabled=True)
    app = create_app(config(checking_mode='passage', crawl=crawl, max_sources_per_claim=2),
                     transport=httpx.MockTransport(handler))
    output = (await send(app, request(options={'deadline_ms': 60000}))).json()
    assert output['status'] == 'completed', output.get('error')
    assert FOLLOW_UP in seen['web'] and seen['checks'] == 2
