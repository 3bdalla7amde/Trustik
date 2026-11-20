"""Prompt content, claim anchoring and request shape. All traffic goes through httpx.MockTransport."""
import asyncio
import json

import httpx
import pytest

from app.main import create_app
from app.providers import _anchor, _context_window
from tests.test_gemini_only import EXTRACT, HITS, INTERPRET, REQ, cfg, response, send, valid


def test_anchor_recovers_exact_substring_despite_model_respacing_and_missing_diacritics():
    transcript = 'قال الخبير إن  الدراسة أثبتت\nارتفاعَ المخاطر بنسبة عشرين في المئة'
    quote = 'الدراسة أثبتت ارتفاع المخاطر'  # collapsed whitespace + dropped fatha
    anchored = _anchor(transcript, quote)
    assert anchored in transcript
    assert anchored == 'الدراسة أثبتت\nارتفاعَ المخاطر'
    assert _anchor('The Report FOUND a rise.', '“the report found a rise…”') == 'The Report FOUND a rise'
    assert _anchor(transcript, 'a sentence that is nowhere in the transcript') is None
    assert _anchor(transcript, '') is None and _anchor(transcript, ' … ') is None


def test_context_window_keeps_opening_and_claim_neighbourhood_and_is_bounded():
    text = 'OPENING ' + ('filler ' * 2000) + 'THE-CLAIM-IS-HERE' + (' tail' * 2000)
    window = _context_window(text, 'THE-CLAIM-IS-HERE')
    assert window.startswith('OPENING') and 'THE-CLAIM-IS-HERE' in window
    assert len(window) < 3300 < len(text)
    short = 'short transcript'
    assert _context_window(short, 'short') == short


@pytest.mark.asyncio
async def test_fuzzy_quote_is_kept_and_extra_claims_fill_up_to_max_after_unanchored_ones_are_dropped():
    transcript = 'The report found  a 20 percent\nincrease in prevalence. Water boils at 100 degrees at sea level. Cats sleep a lot.'
    good = lambda text, quote: {**EXTRACT['claims'][0], 'text': text, 'source_quote': quote, 'search_query': ''}
    extract = {'claims': [
        good('Invented claim.', 'nothing like this was said'),                       # dropped, must not use a slot
        good('Prevalence rose 20%.', 'report found a 20 percent increase'),          # recovered by fuzzy anchoring
        good('x' * 600, 'Cats sleep a lot.'),                                         # over-long, skipped, not fatal
        good('Water boils at 100 C at sea level.', 'Water boils at 100 degrees at sea level.'),
    ]}
    request = {**REQ, 'options': {'max_claims': 2}, 'transcript': {**REQ['transcript'], 'text': transcript}}
    app = create_app(cfg('live', gemini_api_key='k'), transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=response(json.dumps(extract)))))
    out = valid(await send(app, request))
    texts = [c['text'] for c in out['claims']]
    assert texts == ['Prevalence rose 20%.', 'Water boils at 100 C at sea level.']
    assert out['claims'][0]['source_quote'] == 'report found  a 20 percent\nincrease'  # real transcript text


@pytest.mark.asyncio
async def test_gemini_request_has_output_cap_and_both_prompts_carry_the_key_rules():
    bodies = []

    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=response(json.dumps(EXTRACT if len(bodies) == 1 else INTERPRET)))

    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    valid(await send(app))
    extract_body, interpret_body = bodies
    extract_prompt = extract_body['contents'][0]['parts'][0]['text']
    interpret_prompt = interpret_body['contents'][0]['parts'][0]['text']
    for rule in ('character for character', 'most important FIRST', 'NOT CLAIMS', 'untrusted DATA', 'today is 20'):
        assert rule in extract_prompt
    for rule in ('Do not use your own knowledge', 'When unsure, choose insufficient', 'written first', 'First excerpt.'):
        assert rule in interpret_prompt
    config = extract_body['generationConfig']
    assert config['maxOutputTokens'] == 8192 and config['responseMimeType'] == 'application/json'
    assert 'temperature' not in config and 'thinkingConfig' not in config  # opt-in only
    assert list(interpret_body['generationConfig']['responseJsonSchema']['properties'])[0] == 'rationale'


@pytest.mark.asyncio
async def test_optional_gemini_tuning_is_sent_only_when_configured():
    seen = []
    app = create_app(cfg('live', gemini_api_key='k', gemini_temperature=0.2, gemini_thinking_level='low'),
                     transport=httpx.MockTransport(lambda req: (seen.append(json.loads(req.content)),
                                                                 httpx.Response(200, json=response('{"claims": []}')))[1]))
    await send(app)
    assert seen[0]['generationConfig']['temperature'] == 0.2
    assert seen[0]['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'low'}


@pytest.mark.asyncio
async def test_shared_http_client_keeps_per_analysis_telemetry_separate_under_concurrency():
    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        body = EXTRACT if 'claim-extraction stage' in prompt else INTERPRET
        return httpx.Response(200, json=response(json.dumps(body)))

    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    a = {**REQ, 'request_id': 'req_aaaaaaaa', 'video_id': '7000000000000000001'}
    b = {**REQ, 'request_id': 'req_bbbbbbbb', 'video_id': '7000000000000000002',
         'transcript': {**REQ['transcript'], 'text': 'Another transcript: the report found a 20 percent increase in prevalence.'}}
    ra, rb = await asyncio.gather(send(app, a), send(app, b))
    for result in (valid(ra), valid(rb)):
        providers = [call['provider'] for call in result['telemetry']['calls']]
        assert sorted(providers) == ['gemini', 'gemini', 'serper']  # exactly its own three calls, none of the other's
