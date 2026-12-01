"""All tests use mock Gemini responses / ASGI transport. No live API usage."""
import json
from pathlib import Path
import httpx
import pytest
from jsonschema import Draft202012Validator
from app.config import Settings
from app.main import create_app
from app.models import VERSION, AnalyzeResponse
from app.service import verified_span
from scripts.from_export import convert

ROOT=Path(__file__).resolve().parents[1]
REQ={"contract_version":VERSION,"request_id":"req_123456789", "video_id":"7000000000000000001",
     "transcript":{"text":"The report found a 20 percent increase in prevalence.",
                   "language":"en","source":"native_captions","completeness":"complete"}}

def cfg(mode='mock',**kw):return Settings(mode=mode,database_path=':memory:',retry_delay_seconds=0,**kw)
async def send(app,payload=None,headers=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        return await c.post('/v1/analyze',json=payload or REQ,headers=headers)

def valid(r):
    data=r.json()
    AnalyzeResponse.model_validate(data)
    Draft202012Validator(json.loads((ROOT/'schemas/analyze-response.json').read_text())).validate(data)
    return data

def response(text):
    return {'candidates': [{'content': {'parts': [{'text': text}]}}]}

EXTRACT={'central_message': 'A report found an increase in prevalence.', 'content_type': 'factual',
         'domains': ['science'], 'claims':[{'text':'A report found a 20% increase in prevalence.',
        'source_quote':'The report found a 20 percent increase in prevalence.',
        'search_query':'report prevalence increase 20 percent', 'domain':'science','importance':'central','asserted_evidence':[],
        'assertion_status':'asserted', 'centrality_reason':'The prevalence finding is the main point.',
        'claim_type':'factual', 'time_reference':None}]}
def source_assessments(stance, source_ids):
    return [
        {'source_id': i, 'role': 'contradict' if stance == 'contradict' else 'support',
         'origin_group': i}
        for i in source_ids if stance != 'insufficient'
    ]


def context_reply(prompt, *, covered=True, stance='support', source_ids=None):
    data = json.loads(prompt.split('INPUT:\n', 1)[1].split('\nReturn only a JSON object matching this schema:', 1)[0])
    assert data['transcript'] and data['claims']
    return {
        'central_claim_ids': [c['claim_id'] for c in data['claims'] if c['importance'] == 'central'],
        'main_message_covered': covered and any(c['importance'] == 'central' for c in data['claims']),
        'main_message_verifiable': True,
        'rationale': 'The supplied evidence was compared with the transcript.',
        'claim_results': [
            {'claim_id': c['claim_id'], 'rationale': INTERPRET['rationale'],
             'stance': stance if c['sources'] else 'insufficient',
             'rationale_stance': stance if c['sources'] else 'insufficient',
             'assertion_type': 'asserted_fact', 'evidence_match': 'direct' if c['sources'] else 'none', 'reasons': [],
             'source_assessments': source_assessments(
                 stance, source_ids if source_ids is not None else [s['id'] for s in c['sources']])}
            for c in data['claims']
        ],
    }


INTERPRET = {'stance': 'support', 'rationale': 'Two snippets support the claim.', 'source_ids': [1, 2]}
HITS = [
    {'link': 'https://example-one.org/a', 'title': 'Example One', 'snippet': 'The report measured a 20 percent increase in prevalence.'},
    {'link': 'https://example-two.org/b', 'title': 'Example Two', 'snippet': 'An independent survey found prevalence rose by 20 percent.'},
]


@pytest.mark.asyncio
@pytest.mark.parametrize('roles,origins,excerpts,claim_label,video_label', [
    (('support', 'background'), (1, None), ('Local census records 20%.', 'The census office opened.'),
     'inconclusive', 'unverified'),
    (('support', 'irrelevant'), (1, None), ('Local census records 20%.', 'Foreign imports rose.'),
     'inconclusive', 'unverified'),
    (('support', 'support'), (1, 2), ('Local census records 20%.', 'Independent survey found 20%.'),
     'supported', 'trusted'),
    (('support', 'support', 'contradict'), (1, 2, 3),
     ('Local census records 20%.', 'Independent survey found 20%.', 'Audited census records 2%.'),
     'mixed', 'unverified'),
    (('support', 'support'), (1, 1), ('Citing the census: 20%.', 'The same census reports 20%.'),
     'inconclusive', 'unverified'),
    (('support', 'support'), (1, 2), ('Local census records 20%.', 'LOCAL census records 20%.'),
     'inconclusive', 'unverified'),
    (('support', 'support'), (1, None), ('Local census records 20%.', 'The result was 20%.'),
     'inconclusive', 'unverified'),
])
async def test_production_counts_direct_evidence_from_separate_origins(roles, origins, excerpts, claim_label, video_label):
    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': [
                {'link': f'https://news{i}.example/page', 'snippet': excerpt}
                for i, excerpt in enumerate(excerpts, 1)
            ]})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            result = EXTRACT
        else:
            result = context_reply(prompt)
            result['claim_results'][0]['source_assessments'] = [
                {'source_id': i, 'role': role, 'origin_group': origin}
                for i, (role, origin) in enumerate(zip(roles, origins, strict=True), 1)
            ]
        return httpx.Response(200, json=response(json.dumps(result)))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    output = valid(await send(app))
    claim = output['claims'][0]
    assert claim['assessment']['label'] == claim_label
    assert output['video_assessment']['label'] == video_label
    assert [item['stance'] for item in claim['evidence']] == [
        role if role in {'support', 'contradict'} else 'unknown' for role in roles
    ]
    relevance = {'support': 'relevant', 'contradict': 'relevant',
                 'background': 'partial', 'irrelevant': 'unrelated'}
    assert [item['relevance'] for item in claim['evidence']] == [relevance[role] for role in roles]
    if claim_label == 'mixed':
        assert claim['assessment']['supporting_evidence_ids'] == [
            item['evidence_id'] for item in claim['evidence'][:2]
        ]
        assert claim['assessment']['contradicting_evidence_ids'] == [claim['evidence'][2]['evidence_id']]
    if claim_label == 'inconclusive':
        assert not claim['assessment']['supporting_evidence_ids']

@pytest.mark.asyncio
@pytest.mark.parametrize('match,eligible', [
    ('direct', 1),
    ('related', 0),
])
async def test_matthew_passage_does_not_gain_independent_support_from_social_excerpts(match, eligible):
    # Excerpts from stored analysis 591. The model's source groups were not stored.
    hits = [
        {'link': 'https://www.reddit.com/r/TrueChristian/comments/xhqqe9/matthew_72223_many_will_say_to_me_in_that_day/?tl=ar',
         'snippet': 'متى 7:22-23 ناس كتير هيقولوا لي في اليوم ده: يا رب، يا رب، ألم نتنبأ باسمك؟ وباسمك أخرجنا شياطين؟ وباسمك عملنا معجزات كتير؟ وحينئذٍ أقول لهم: ...'},
        {'link': 'https://www.facebook.com/AnbaDavid/posts/1523589472467878/',
         'snippet': 'قال السيد المسيح في نهاية العظة على الجبل: "كثيرون سيقولون لي في ذلك اليوم: يا رب يا رب: أليس باسمك تنبأنا؟! وباسمك أخرجنا شياطين؟! وبإسمك صنعنا ...'},
        {'link': 'https://st-takla.org/Bibles/BibleSearch/showVerses.php?book=50&chapter=7&vmin=22&vmax=22',
         'snippet': 'آية (مت 7: 22): كثيرون سيقولون لي في ذلك اليوم: يا رب يا رب! أليس باسمك تنبأنا وباسمك أخرجنا شياطين وباسمك صنعنا قوات كثيرة: عرض الشاهد: نص الكتاب المقدس: ...'},
    ]
    quote = 'اليس كم باسمك تنبئنا وباسمك اخرجنا شياطين وباسمك صنعنا قوات كثيرة فحين اذن اصرح لهم اني لم اعرفكم قطر اذهبوا عني'
    claim = {**EXTRACT['claims'][0], 'domain': 'religion', 'source_quote': quote,
             'text': "The passage mentioning people who prophesied and cast out demons in Jesus' name, "
                     "only to be rejected as 'workers of iniquity', is found in the Bible.",
             'search_query': 'متى 7:22-23 باسمك تنبئنا وباسمك اخرجنا شياطين'}
    calls = []

    def handler(req):
        calls.append(req.url.host)
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': hits})
        if req.url.host == 'factchecktools.googleapis.com':
            return httpx.Response(200, json={'claims': []})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            result = {**EXTRACT, 'central_message': claim['text'], 'domains': ['religion'], 'claims': [claim]}
        else:
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert [s['snippet'] for s in data['claims'][0]['sources']] == [hits[-1]['snippet']]
            result = context_reply(prompt)
            result['claim_results'][0].update(
                assertion_type='attribution', evidence_match=match,
                source_assessments=[{'source_id': 1, 'role': 'support', 'origin_group': 1}],
            )
        return httpx.Response(200, json=response(json.dumps(result)))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test', google_factcheck_api_key='test'),
                     transport=httpx.MockTransport(handler))
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': quote, 'language': 'ara-SA'}}
    output = valid(await send(app, request))
    assessed = output['claims'][0]
    assert calls.count('generativelanguage.googleapis.com') == 2
    assert output['status'] == 'completed'
    assert assessed['fact_check']['state'] == 'no_matching_review_found'
    source, = assessed['evidence']
    assert source['url'] == hits[-1]['link'] and source['evidence_id'].endswith(':source3')
    assert (source['stance'] == 'support' and source['relevance'] == 'relevant') == bool(eligible)
    assert assessed['assessment']['label'] == 'inconclusive'
    assert assessed['assessment']['supporting_evidence_ids'] == []
    assert output['video_assessment']['label'] == 'unverified'


@pytest.mark.asyncio
async def test_mock_is_offline_synthetic_and_traceable():
    o=valid(await send(create_app(cfg())))
    assert o['mock'] is True and o['status']=='completed'
    assert o['video_id']==REQ['video_id'] and o['request_id']==REQ['request_id']
    assert o['pipeline_stages'][0]['stage_id']=='gemini_claim_extraction'
    assert o['pipeline_stages'][1]['stage_id']=='grounded_search_0'
    assert o['video_assessment']['label']=='unassessed'  # Never call mock reality trustworthy.
    assert o['claims'][0]['fact_check']['state']=='not_attempted'
    assert all(e['mock'] for e in o['claims'][0]['evidence'])
    assert 'grounded_search_ms' in o['server_timings']

@pytest.mark.asyncio
async def test_no_claims_and_extract_failure():
    o=valid(await send(create_app(cfg()),headers={'X-Mock-Scenario':'no_claims'}))
    assert o['status']=='no_checkable_claims' and not o['claims']
    failed=valid(await send(create_app(cfg()),headers={'X-Mock-Scenario':'extraction_failure'}))
    assert failed['status']=='failed' and failed['error']['code']=='upstream_llm_failed'

@pytest.mark.asyncio
async def test_mock_grounding_failure_partial():
    o=valid(await send(create_app(cfg()),headers={'X-Mock-Scenario':'grounding_failure'}))
    assert o['status']=='partial' and o['claims'][0]['assessment']['label']=='inconclusive'
    assert o['pipeline_stages'][1]['error_code']=='serper_mock_search_failure'

@pytest.mark.asyncio
async def test_mock_no_sources_inconclusive():
    o=valid(await send(create_app(cfg()),headers={'X-Mock-Scenario':'no_sources'}))
    assert o['status']=='completed' and not o['claims'][0]['evidence']
    assert o['video_assessment']['label']=='unassessed'  # mock never claims real-world reliability

@pytest.mark.asyncio
@pytest.mark.parametrize('stance,covered,label', [('support', True, 'trusted'), ('contradict', True, 'misinformation'),
                                           ('support', False, 'partly_verified')])
async def test_live_search_and_gemini_use_separate_endpoints_and_credentials(stance, covered, label):
    seen = []
    def handler(req):
        seen.append(req.url.host)
        body = json.loads(req.content)
        if req.url.host == 'google.serper.dev':
            assert req.url.path == '/search'
            assert req.headers['x-api-key'] == 'search-secret'
            assert 'Authorization' not in req.headers
            assert 'x-goog-api-key' not in req.headers
            assert body == {'q': EXTRACT['claims'][0]['search_query'], 'num': 8}
            assert REQ['transcript']['text'] not in body['q']
            return httpx.Response(200, json={'organic': HITS})
        assert req.url.host == 'generativelanguage.googleapis.com'
        assert 'gemini-3.1-flash-lite:generateContent' in req.url.path
        assert req.headers['x-goog-api-key'] == 'gemini-secret'
        assert 'x-api-key' not in req.headers
        assert 'tools' not in body and 'responseJsonSchema' in body['generationConfig']
        if len(seen) == 1:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        prompt = body['contents'][0]['parts'][0]['text']
        assert REQ['transcript']['text'] in prompt
        assert HITS[0]['snippet'] in prompt
        return httpx.Response(200, json=response(json.dumps(context_reply(prompt, covered=covered, stance=stance))))

    app = create_app(cfg('live', gemini_api_key='gemini-secret', serper_api_key='search-secret'),
                     transport=httpx.MockTransport(handler))
    o = valid(await send(app))
    assert seen == ['generativelanguage.googleapis.com', 'google.serper.dev', 'generativelanguage.googleapis.com']
    assert o['status'] == 'completed' and o['video_assessment']['label'] == label
    assert o['claims'][0]['fact_check']['state'] == 'not_attempted'
    search, interpretation = o['pipeline_stages'][1:3]
    assert search['provider'] == 'serper' and interpretation['provider'] == 'gemini'
    assert 'evidence_interpretation_ms' in o['server_timings']
    for actual, hit in zip(o['claims'][0]['evidence'], HITS, strict=True):
        assert actual['provider'] == 'serper_search' and actual['url'] == hit['link']
        assert actual['retrieval_attempt_id'] == search['attempt_id']


@pytest.mark.asyncio
@pytest.mark.parametrize('key,status,results,expected', [
    ('', 200, [], 'serper_key_missing'),
    ('test', 429, [], 'serper_http_429'),
    ('test', 200, None, 'serper_bad_shape'),
    ('test', 200, [], None),
    ('test', 200, 'omitted', None),
])
async def test_search_unavailable_or_empty_still_checks_transcript_context(key, status, results, expected):
    model_prompts = []
    def handler(req):
        if req.url.host == 'generativelanguage.googleapis.com':
            prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
            model_prompts.append(prompt)
            result = EXTRACT if 'claim-extraction stage' in prompt else context_reply(prompt, covered=False)
            return httpx.Response(200, json=response(json.dumps(result)))
        assert req.url.host == 'google.serper.dev'
        payload = {'searchParameters': {'q': EXTRACT['claims'][0]['text']}}
        if results != 'omitted':
            payload['organic'] = results
        return httpx.Response(status, json=payload)

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key=key),
                     transport=httpx.MockTransport(handler))
    o = valid(await send(app))
    attempts = 2 if expected and key else 1
    assert len(model_prompts) == attempts * 2
    assert 'complete original transcript' in model_prompts[-1]
    assert o['status'] == ('partial' if expected else 'completed')
    assert o['pipeline_stages'][1].get('error_code') == expected
    assert o['pipeline_stages'][1].get('error_category') == (
        None if expected is None else 'rate_limit' if status == 429 else 'retrieval'
    )
    assert o['claims'][0]['assessment']['label'] == 'inconclusive'
    assert o['video_assessment']['label'] in {'unassessed', 'unverified'}
    assert 'evidence_interpretation_ms' in o['server_timings']

@pytest.mark.asyncio
async def test_bad_extraction_json_is_not_no_checkable_claims():
    app=create_app(cfg('live',gemini_api_key='k'),transport=httpx.MockTransport(lambda req:httpx.Response(200,json=response('not json'))))
    o=valid(await send(app))
    assert o['status']=='failed' and o['pipeline_stages'][0]['error_code']=='gemini_invalid_json'

@pytest.mark.asyncio
@pytest.mark.parametrize('http_status', [400,401,403,404,429,500,503])
async def test_http_errors_are_diagnostic(http_status):
    app=create_app(cfg('live',gemini_api_key='k'),transport=httpx.MockTransport(lambda req:httpx.Response(http_status)))
    o=valid(await send(app))
    assert o['error']['code']=='upstream_llm_failed'
    assert o['error']['category'] == ('rate_limit' if http_status == 429 else 'provider')
    assert o['pipeline_stages'][0]['error_code']==f'gemini_http_{http_status}'

@pytest.mark.asyncio
async def test_missing_key_does_not_call_network():
    def no(req): raise AssertionError('must not call provider')
    o=valid(await send(create_app(cfg('live'),transport=httpx.MockTransport(no))))
    assert o['pipeline_stages'][0]['error_code']=='gemini_key_missing'

@pytest.mark.asyncio
async def test_transport_error_sanitized():
    def bad(req):raise httpx.ConnectError('secret-network-failure',request=req)
    o=valid(await send(create_app(cfg('live',gemini_api_key='secret'),transport=httpx.MockTransport(bad))))
    assert o['pipeline_stages'][0]['error_code']=='gemini_connect'
    assert o['error']['category'] == 'transport'
    assert 'secret' not in json.dumps(o)

@pytest.mark.asyncio
async def test_legacy_contract_compatible():
    o=(await send(create_app(cfg()),{**REQ,'contract_version':'0.1.0-draft'})).json()
    assert o['contract_version']=='0.1.0-draft'
    assert 'analysis_id' not in o and 'video_assessment' not in o
    assert 'evidence' not in o['claims'][0]
    assert o['claims'][0]['fact_check']['state']=='not_attempted'

@pytest.mark.asyncio
async def test_validation_rejects_extra_and_oversized():
    a=await send(create_app(cfg()),{**REQ,'extra':'bad'})
    assert a.status_code==422 and a.json()['error']['code']=='invalid_request'
    assert a.json()['error']['category'] == 'validation'
    assert a.json()['error']['validation_issues'] == [{'path': ['<extra>'], 'type': 'extra_forbidden'}]
    b=await send(create_app(cfg()),{**REQ,'transcript':{**REQ['transcript'],'text':'X'*20001}})
    assert b.status_code==413

@pytest.mark.asyncio
async def test_health_key_not_exposed():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cfg('live',gemini_api_key='secret-test', serper_api_key='secret-search'))),base_url='http://test') as c:
        o=(await c.get('/health')).json()
    assert o['gemini_key_configured'] is True and o['google_factcheck_api_enabled'] is False
    assert o['serper_key_configured'] is True and o['search_provider'] == 'serper'
    assert 'secret-test' not in json.dumps(o) and 'secret-search' not in json.dumps(o)

@pytest.mark.asyncio
async def test_deadline_keeps_ids():
    req={**REQ,'options':{'deadline_ms':30}}
    o=valid(await send(create_app(cfg()),req,headers={'X-Mock-Delay-Ms':'100'}))
    assert o['status']=='failed' and o['video_id']==REQ['video_id']


def test_utf16_offsets_and_no_hallucinated_spans():
    s='😀 البحث أثبت ارتفاع المخاطر'
    sp=verified_span(s,'البحث أثبت')
    assert s.encode('utf-16-le')[sp.start_char*2:sp.end_char*2].decode('utf-16-le')=='البحث أثبت'
    assert verified_span(s,'not in transcript') is None


def test_export_adapter():
    file=Path('/mnt/data/tiktrust-export (2).json')
    if file.exists():
        records=json.loads(file.read_text())
        requests=convert(records)
        assert len(requests)==9
        assert all(r['video_id'] for r in requests)

@pytest.mark.asyncio
async def test_unanchored_gemini_claim_does_not_become_fact():
    bad={**EXTRACT, 'claims':[{**EXTRACT['claims'][0], 'source_quote':'No such quote is present in the transcript'}]}
    app=create_app(cfg('live',gemini_api_key='test'),transport=httpx.MockTransport(
        lambda req:httpx.Response(200,json=response(json.dumps(bad)))))
    o=valid(await send(app))
    assert o['status']=='failed'
    assert o['pipeline_stages'][0]['error_code']=='gemini_unanchored_claims'

@pytest.mark.asyncio
@pytest.mark.parametrize('interpretation,code', [
    ('This might be supported by two sources', 'gemini_invalid_json'),
    ('bad_source_id', 'gemini_invalid_interpretation'),
])
async def test_invalid_interpretation_keeps_retrieved_sources(interpretation, code):
    def handler(req):
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            result = json.dumps(EXTRACT)
        elif interpretation == 'bad_source_id':
            result = json.dumps(context_reply(prompt, source_ids=[1, 99]))
        else:
            result = interpretation
        return httpx.Response(200, json=response(result))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    o = valid(await send(app))
    assert o['status'] == 'partial'
    assert o['pipeline_stages'][2]['error_code'] == code
    assert o['pipeline_stages'][2]['error_category'] == 'interpretation'
    if interpretation == 'bad_source_id':
        checking = [stage for stage in o['pipeline_stages'] if stage['stage_id'] == 'evidence_interpretation_video']
        assert [stage['attempt_number'] for stage in checking] == [1, 2]
        assert all(stage['validation_check'] == 'source_id_out_of_range' for stage in checking)
        assert o['telemetry']['retry_count'] == 0
    claim = o['claims'][0]
    assert claim['assessment']['label'] == 'inconclusive'
    assert [e['url'] for e in claim['evidence']] == [h['link'] for h in HITS]
    assert all(e['stance'] == 'unknown' for e in claim['evidence'])


@pytest.mark.asyncio
async def test_interpretation_timeout_preserves_search_results():
    calls = 0

    def handler(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        if req.url.host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        raise httpx.ReadTimeout('interpretation timed out', request=req)

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    o = valid(await send(app))
    assert o['status'] == 'partial'
    assert o['pipeline_stages'][1]['status'] == 'ok'
    assert o['pipeline_stages'][2]['status'] == 'timeout'
    assert o['pipeline_stages'][2]['error_code'] == 'gemini_timeout'
    assert len(o['claims'][0]['evidence']) == 2
    interruptions = [call for call in o['telemetry']['calls'] if call.get('outcome') == 'transport_error']
    assert [call['model_role'] for call in interruptions] == (
        ['checking', 'extraction'] if o['telemetry']['retry_count'] else ['checking']
    )
    assert len({call['provider_attempt_id'] for call in interruptions}) == len(interruptions)
    assert all(call['http_status'] is None for call in interruptions)


@pytest.mark.asyncio
async def test_live_no_checkable_claims_remains_unassessed():
    requests = []

    def handler(request):
        requests.append(request.url.host)
        return httpx.Response(200, json=response(json.dumps({**EXTRACT, 'content_type': 'non_checkable', 'claims': []})))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    result = valid(await send(app))
    assert result['status'] == 'no_checkable_claims'
    assert result['video_assessment']['label'] == 'unassessed'
    assert 'No checkable claims were detected' in result['video_assessment']['rationale']
    assert result['claims'] == []
    assert requests == ['generativelanguage.googleapis.com']
