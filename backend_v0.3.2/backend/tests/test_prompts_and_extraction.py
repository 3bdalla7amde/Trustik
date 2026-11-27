"""Prompt content, claim anchoring and request shape. All traffic goes through httpx.MockTransport."""
import asyncio
import json

import httpx
import pytest

from app.main import create_app
from app.providers import _anchor, _context_window
from tests.test_gemini_only import EXTRACT, HITS, REQ, cfg, response, send, valid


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
    extract = {**EXTRACT, 'claims': [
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
    assert out['extraction']['rejected_claims'] == [
        {'candidate_index': 0, 'reason': 'unresolved_anchor', 'importance': 'central',
         'text': 'Invented claim.', 'detail': 'quote_not_in_transcript'},
        {'candidate_index': 2, 'reason': 'invalid_claim_text', 'importance': 'central', 'text': None, 'detail': None},
    ]


@pytest.mark.asyncio
async def test_gemini_request_has_output_cap_and_both_prompts_carry_the_key_rules():
    bodies = []

    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        bodies.append(json.loads(req.content))
        from test_gemini_only import context_reply
        prompt = bodies[-1]['contents'][0]['parts'][0]['text']
        result = EXTRACT if len(bodies) == 1 else context_reply(prompt)
        return httpx.Response(200, json=response(json.dumps(result)))

    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    valid(await send(app))
    extract_body, interpret_body = bodies
    assert REQ["transcript"]["text"] in interpret_body["contents"][0]["parts"][0]["text"]
    extract_prompt = extract_body['contents'][0]['parts'][0]['text']
    interpret_prompt = interpret_body['contents'][0]['parts'][0]['text']
    for rule in ('character for character', 'most important FIRST', 'NOT CLAIMS', 'untrusted DATA', 'today is 20'):
        assert rule in extract_prompt
    for rule in ('Use only the supplied evidence', 'insufficient', 'complete original transcript', HITS[0]['snippet']):
        assert rule in interpret_prompt
    config = extract_body['generationConfig']
    assert config['maxOutputTokens'] == 16384 and config['responseMimeType'] == 'application/json'
    assert 'temperature' not in config and 'thinkingConfig' not in config and 'seed' not in config  # opt-in only
    assert 'claim_results' in interpret_body['generationConfig']['responseJsonSchema']['properties']


@pytest.mark.asyncio
async def test_optional_gemini_tuning_is_sent_only_when_configured():
    seen = []
    app = create_app(cfg('live', gemini_api_key='k', gemini_temperature=0.2, gemini_thinking_level='low', gemini_seed=7),
                     transport=httpx.MockTransport(lambda req: (seen.append(json.loads(req.content)),
                                                                 httpx.Response(200, json=response(json.dumps({**EXTRACT, 'content_type': 'non_checkable', 'claims': []}))))[1]))
    await send(app)
    assert seen[0]['generationConfig']['temperature'] == 0.2
    assert seen[0]['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'low'}
    assert seen[0]['generationConfig']['seed'] == 7


def test_extraction_prompt_excludes_belief_and_sweeping_opinion_but_keeps_scripture_attribution():
    from app.providers import EXTRACT_PROMPT, PROMPT_VERSION
    assert PROMPT_VERSION == 'p27-2026-11-personal-facts'
    assert 'personal stories and experiences' in EXTRACT_PROMPT and 'not widely known' in EXTRACT_PROMPT
    assert 'sweeping' in EXTRACT_PROMPT and 'Faith, theology' in EXTRACT_PROMPT
    assert 'Torah' in EXTRACT_PROMPT and 'extract that attribution' in EXTRACT_PROMPT
    assert 'its own source_quote' in EXTRACT_PROMPT
    import inspect, app.providers as p
    assert 'non-Arabic scripture always gets an English search_query_alt' in inspect.getsource(p)


@pytest.mark.asyncio
async def test_shared_http_client_keeps_per_analysis_telemetry_separate_under_concurrency():
    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        from test_gemini_only import context_reply
        body = EXTRACT if 'claim-extraction stage' in prompt else context_reply(prompt)
        return httpx.Response(200, json=response(json.dumps(body)))

    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    a = {**REQ, 'request_id': 'req_aaaaaaaa', 'video_id': '7000000000000000001'}
    b = {**REQ, 'request_id': 'req_bbbbbbbb', 'video_id': '7000000000000000002',
         'transcript': {**REQ['transcript'], 'text': 'Another transcript: the report found a 20 percent increase in prevalence.'}}
    ra, rb = await asyncio.gather(send(app, a), send(app, b))
    for result in (valid(ra), valid(rb)):
        providers = [call['provider'] for call in result['telemetry']['calls']]
        assert sorted(providers) == ['gemini', 'gemini', 'serper']


@pytest.mark.asyncio
@pytest.mark.parametrize('checking_mode', ['baseline', 'passage'])
async def test_separate_gemini_keys_and_claim_progress_allow_next_video(checking_mode):
    from tests.test_gemini_only import context_reply

    checking_started = asyncio.Event()
    release_checking = asyncio.Event()
    next_extraction = asyncio.Event()
    marker = 'Second transcript:'

    async def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            assert req.headers['x-goog-api-key'] == 'claims-fixture'
            if marker in prompt:
                next_extraction.set()
            data = EXTRACT
        else:
            assert req.headers['x-goog-api-key'] == 'checking-fixture'
            if marker not in prompt:
                checking_started.set()
                await release_checking.wait()
            data = context_reply(prompt)
            if checking_mode == 'passage':
                data['claim_results'][0]['source_assessments'] = [
                    {'source_id': i, 'origin_group': i, 'passage': {
                        'stance': 'supports', 'quote': hit['snippet'],
                        'scope': 'Test claim', 'qualifications': [], 'limitations': [],
                    }} for i, hit in enumerate(HITS, 1)
                ]
        return httpx.Response(200, json=response(json.dumps(data)))

    settings = cfg('live', checking_mode=checking_mode, serper_api_key='search-fixture',
                   gemini_claims_api_key='claims-fixture', gemini_checking_api_key='checking-fixture')
    app = create_app(settings, transport=httpx.MockTransport(handler))
    second = {**REQ, 'request_id': 'req_second', 'video_id': '7000000000000000002',
              'transcript': {**REQ['transcript'], 'text': f"{marker} {REQ['transcript']['text']}"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        first = await client.post('/v1/analyze', json=REQ, headers={'X-TikTrust-Async': '1'})
        assert first.status_code == 202
        first_job = f"/v1/jobs/{first.json()['job_id']}"
        try:
            await asyncio.wait_for(checking_started.wait(), 3)
            pending = await client.get(first_job)
            assert pending.status_code == 202
            assert pending.json()['progress']['claims_extracted'] is True
            result = await asyncio.wait_for(client.post('/v1/analyze', json=second), 3)
            assert next_extraction.is_set()
            assert valid(result)['status'] == 'completed'
            assert result.json()['video_id'] == second['video_id']
        finally:
            release_checking.set()
        async with asyncio.timeout(3):
            while (result := await client.get(first_job)).status_code == 202:
                await asyncio.sleep(.01)
        assert valid(result)['video_id'] == REQ['video_id']

@pytest.mark.asyncio
async def test_mixed_domains_prioritize_central_claims_and_share_one_full_transcript_review():
    from tests.test_gemini_only import context_reply

    history = 'The archive opened in 1950.'
    religious = 'This hadith is attributed to the Prophet.'
    science = 'The study measured an increase in prevalence.'
    qualification = 'The reported increase applies only to study participants.'
    tail = 'The speaker concludes that the increase applies to everyone.'
    transcript = ' '.join([history, religious, science, qualification, 'Context. ' * 900, tail])
    template = EXTRACT['claims'][0]
    extracted = {
        'central_message': tail, 'content_type': 'mixed',
        'domains': ['religion', 'science', 'history'],
        'claims': [
            {**template, 'text': history, 'source_quote': history, 'domain': 'history',
             'search_query': 'archive opening year', 'importance': 'secondary'},
            {**template, 'text': religious, 'source_quote': religious, 'domain': 'religion',
             'search_query': 'phrase Prophet attribution'},
            {**template, 'text': science, 'source_quote': science, 'domain': 'science',
             'search_query': 'study prevalence increase'},
            {**template, 'text': qualification, 'source_quote': qualification, 'domain': 'science',
             'search_query': 'study prevalence increase'},
        ],
    }
    model_prompts = []
    queries = []

    def handler(req):
        body = json.loads(req.content)
        if req.url.host == 'google.serper.dev':
            queries.append(body['q'])
            return httpx.Response(200, json={'organic': HITS})
        prompt = body['contents'][0]['parts'][0]['text']
        model_prompts.append(prompt)
        if len(model_prompts) == 1:
            assert tail in prompt and 'central_message' in body['generationConfig']['responseJsonSchema']['properties']
            result = extracted
        else:
            assert '- science:' in prompt and '- religion:' in prompt and '- history:' in prompt
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert data['transcript'] == transcript
            assert data['central_message'] == tail and data['content_type'] == 'mixed'
            assert [claim['text'] for claim in data['claims']] == [religious, science, qualification]
            assert all(len(claim['sources']) == 2 for claim in data['claims'])
            result = context_reply(prompt, covered=False)
        return httpx.Response(200, json=response(json.dumps(result)))

    req = {**REQ, 'options': {'max_claims': 3}, 'transcript': {**REQ['transcript'], 'text': transcript}}
    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    result = valid(await send(app, req))
    assert len(model_prompts) == 2
    assert queries == ['phrase Prophet attribution', 'study prevalence increase']
    assert result['status'] == 'completed'
    assert [c['assessment']['label'] for c in result['claims']] == ['supported'] * 3
    assert result['video_assessment']['label'] == 'partly_verified'


@pytest.mark.asyncio
@pytest.mark.parametrize('verifiable,covered,central_stance,secondary_stance,expected', [
    (True, True, 'support', 'insufficient', 'trusted'),
    (True, True, 'support', 'mixed', 'trusted'),
    (True, True, 'support', 'contradict', 'trusted_with_minor_misinformation'),
    (True, False, 'contradict', 'insufficient', 'misinformation'),
    (True, False, 'support', 'insufficient', 'partly_verified'),
    (False, True, 'support', 'insufficient', 'unassessed'),
])
async def test_material_coverage_and_source_chronology(verifiable, covered, central_stance, secondary_stance, expected):
    from tests.test_gemini_only import context_reply, source_assessments

    central = 'The company reached a $5.8 trillion valuation this week.'
    secondary = 'The founder attended the meeting.'
    transcript = f'{central} {secondary}'
    template = EXTRACT['claims'][0]
    extracted = {
        'central_message': central, 'content_type': 'factual', 'domains': ['economics', 'technology', 'news'],
        'claims': [
            {**template, 'text': central, 'source_quote': central, 'domain': 'economics', 'search_query': 'company valuation'},
            {**template, 'text': secondary, 'source_quote': secondary, 'domain': 'news',
             'importance': 'secondary', 'search_query': 'founder meeting'},
        ],
    }

    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': [
                {**HITS[0], 'date': '2026-11-17', 'snippet': f'The market register reports: {central} {secondary}'},
                {**HITS[1], 'snippet': f'Trading records confirm: {central} {secondary}'},
            ]})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            assert 'Do not replace the main claim with an easier-to-search detail' in prompt
            result = extracted
        else:
            assert all(f'- {domain}:' in prompt for domain in extracted['domains'])
            assert 'An older record does not refute a potentially later record' in prompt
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert data['video_published_at'] == '2026-11-19T00:00:00+00:00'
            first, second = data['claims'][0]['sources']
            assert first['url'] == HITS[0]['link'] and first['published_date'] == '2026-11-17'
            assert first['source_verified'] is False and second['published_date'] is None
            result = context_reply(prompt, covered=covered, stance=central_stance)
            result['main_message_verifiable'] = verifiable
            result['central_claim_ids'] = result['central_claim_ids'][:1]
            result['claim_results'][1].update(
                stance=secondary_stance, rationale_stance=secondary_stance,
                source_assessments=source_assessments(secondary_stance, [1, 2]),
            )
        return httpx.Response(200, json=response(json.dumps(result)))

    from datetime import datetime, timezone
    published_at = int(datetime(2026, 11, 19, tzinfo=timezone.utc).timestamp())
    req = {**REQ, 'context': {'published_at_unix': published_at}, 'options': {'max_claims': 2},
           'transcript': {**REQ['transcript'], 'text': transcript}}
    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    result = valid(await send(app, req))
    assert result['status'] == 'completed'
    assert result['video_assessment']['label'] == expected
    # Public badge: a peripheral error keeps Trusted; unresolved central claims give no badge.
    assert result['video_assessment']['badge'] == {'trusted': 'trusted', 'trusted_with_minor_misinformation': 'trusted',
                                                   'misinformation': 'misinformation'}.get(expected, 'none')
    reason_codes = {reason['code'] for reason in result['video_assessment']['reasons']}
    if expected == 'misinformation':
        assert {'central_claim_contradicted', 'incomplete_coverage'} <= reason_codes
    elif expected == 'unverified':
        assert 'incomplete_coverage' in reason_codes
    assert result['video_assessment']['material_claim_ids'] == [result['claims'][0]['claim_id']]
    assert result['claims'][0]['evidence'][0]['date'] == '2026-11-17'


# Synthetic regressions reproducing the reported failure modes without asserting real-world verdicts.
@pytest.mark.asyncio
@pytest.mark.parametrize('text, assertion, match, code, verifiable, expected', [
    ('Sherif Gaber has never issued an official statement about this criticism.',
     'asserted_fact', 'absence_only', 'insufficient_evidence', True, 'unverified'),
    ('A narrator quotes Al-Mutanabbi to illustrate an opinion.',
     'quoted_or_rebutted', 'direct', 'non_checkable', False, 'unassessed'),
    ('Al-Mutanabbi wrote the quoted line.',
     'attribution', 'related', 'context_mismatch', True, 'unverified'),
    ('The United Kingdom published these figures.',
     'asserted_fact', 'related', 'context_mismatch', True, 'unverified'),
    ('The company set a record valuation this week.',
     'asserted_fact', 'related', 'time_sensitive', True, 'unverified'),
    ('The company set an earlier record in the reported year.',
     'asserted_fact', 'direct', 'time_sensitive', True, 'trusted'),
])
async def test_reason_codes_and_direct_evidence_gate(text, assertion, match, code, verifiable, expected):
    from datetime import datetime
    from tests.test_gemini_only import context_reply

    count = 0
    claim = {**EXTRACT['claims'][0], 'text': text, 'source_quote': text}

    def handler(req):
        nonlocal count
        if req.url.host == 'google.serper.dev':
            hits = [{**h, 'date': '2026-01-01'} for h in HITS]
            return httpx.Response(200, json={'organic': hits})
        count += 1
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            result = {**EXTRACT, 'central_message': text, 'claims': [claim]}
        else:
            assert 'A search yielding no official statement is absence_only' in prompt
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert datetime.fromisoformat(data['evidence_checked_at']).tzinfo is not None
            result = context_reply(prompt)
            result['main_message_verifiable'] = verifiable
            # Even if the model claims support and full coverage, the policy must reject non-direct
            # evidence and quoted propositions. A time-sensitive direct match can still pass.
            result['claim_results'][0].update(
                assertion_type=assertion, evidence_match=match,
                reasons=[{'code': code, 'explanation': 'Scope of the supplied excerpt.', 'source_ids': [1]}],
            )
        return httpx.Response(200, json=response(json.dumps(result)))

    req = {**REQ, 'transcript': {**REQ['transcript'], 'text': text}}
    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    output = valid(await send(app, req))
    assert count == 2
    assessed = output['video_assessment']
    assert assessed['label'] == expected
    assert assessed['main_message_assessed'] is (expected == 'trusted')
    assert datetime.fromisoformat(assessed['evidence_checked_at']).tzinfo is not None
    reason = next(r for r in assessed['reasons'] if r['code'] == code and r['evidence_ids'])
    assert reason['claim_ids'] == [output['claims'][0]['claim_id']]
    assert reason['evidence_ids'] == [output['claims'][0]['evidence'][0]['evidence_id']]
    assert reason['direct_match'] is (expected == 'trusted')
    assert output['claims'][0]['evidence'][0]['source_verified'] is False
    if expected == 'unverified':
        assert 'incomplete_coverage' in {r['code'] for r in assessed['reasons']}


@pytest.mark.asyncio
@pytest.mark.parametrize('conclusion,stance,expected', [
    ('so every investor should buy it now', 'contradict', 'misleading'),   # stated and contradicted
    ('investors must buy immediately', 'contradict', 'trusted'),           # not in transcript: inferred, ignored
    ('so every investor should buy it now', 'support', 'trusted'),
    (None, 'none', 'trusted'),
])
async def test_stated_conclusion_contradicted_is_misleading(conclusion, stance, expected):
    from tests.test_gemini_only import context_reply, source_assessments

    central = 'The company reached a $5.8 trillion valuation this week.'
    transcript = f'{central} So every investor should buy it now.'
    template = EXTRACT['claims'][0]
    extracted = {'central_message': central, 'content_type': 'factual', 'domains': ['economics'],
                 'claims': [{**template, 'text': central, 'source_quote': central, 'domain': 'economics',
                             'search_query': 'company valuation'}]}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': [
                {**HITS[0], 'date': '2026-11-17', 'snippet': f'The market register reports: {central}'},
                {**HITS[1], 'snippet': f'Trading records confirm: {central}'},
            ]})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            return httpx.Response(200, json=response(json.dumps(extracted)))
        assert 'stated_conclusion' in prompt
        result = context_reply(prompt, covered=True, stance='support')
        result.update(stated_conclusion=conclusion, conclusion_stance=stance, conclusion_source_ids=[1])
        return httpx.Response(200, json=response(json.dumps(result)))

    from datetime import datetime, timezone
    published_at = int(datetime(2026, 11, 19, tzinfo=timezone.utc).timestamp())
    req = {**REQ, 'context': {'published_at_unix': published_at}, 'options': {'max_claims': 1},
           'transcript': {**REQ['transcript'], 'text': transcript}}
    app = create_app(cfg('live', gemini_api_key='k', serper_api_key='s'), transport=httpx.MockTransport(handler))
    result = valid(await send(app, req))
    va = result['video_assessment']
    assert (va['label'], va['badge']) == (expected, expected)
    assert ('conclusion_contradicted' in {r['code'] for r in va['reasons']}) == (expected == 'misleading')


def test_extraction_prompt_does_not_change_from_day_to_day_for_a_dated_video(monkeypatch):
    from datetime import datetime
    import app.providers as providers
    build = providers.StructuredReasoner._extraction_prompt
    prompts = []
    for day in (1, 20):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, day, tzinfo=tz)
        monkeypatch.setattr(providers, 'datetime', Clock)
        prompts.append((build(None, 'Text.', 'en', '', 3, '2026-11-21'), build(None, 'Text.', 'en', '', 3)))
    assert prompts[0][0] == prompts[1][0] and 'today is 2026-11-21' in prompts[0][0]
    assert prompts[0][1] != prompts[1][1]  # without a publication date the current day is the only reference
