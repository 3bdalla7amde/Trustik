"""All tests use mock Gemini responses / ASGI transport. No live API usage."""
import json
from pathlib import Path
import httpx
import pytest
from jsonschema import Draft202012Validator
from app.config import Settings
from app.main import create_app
from app.models import AnalyzeResponse
from app.service import verified_span
from scripts.from_export import convert

ROOT=Path(__file__).resolve().parents[1]
REQ={"contract_version":"0.2.0-draft","request_id":"req_123456789", "video_id":"7000000000000000001",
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

EXTRACT={'claims':[{'text':'A report found a 20% increase in prevalence.',
        'source_quote':'The report found a 20 percent increase in prevalence.',
        'search_query':'report prevalence increase 20 percent', 'domain':'science','importance':'central','asserted_evidence':[]}]}
INTERPRET = {'stance': 'support', 'rationale': 'Two snippets support the claim.', 'source_ids': [1, 2]}
HITS = [
    {'link': 'https://example-one.org/a', 'title': 'Example One', 'snippet': 'First excerpt.'},
    {'link': 'https://example-two.org/b', 'title': 'Example Two', 'snippet': 'Second excerpt.'},
]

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
@pytest.mark.parametrize('stance,label', [('support', 'trusted'), ('contradict', 'misinformation')])
async def test_live_search_and_gemini_use_separate_endpoints_and_credentials(stance, label):
    seen = []
    def handler(req):
        seen.append(req.url.host)
        body = json.loads(req.content)
        if req.url.host == 'google.serper.dev':
            assert req.url.path == '/search'
            assert req.headers['x-api-key'] == 'search-secret'
            assert 'Authorization' not in req.headers
            assert 'x-goog-api-key' not in req.headers
            assert body == {'q': EXTRACT['claims'][0]['search_query'], 'num': 5}
            assert REQ['transcript']['text'] not in body['q']
            return httpx.Response(200, json={'organic': HITS})
        assert req.url.host == 'generativelanguage.googleapis.com'
        assert 'gemini-3.1-flash-lite:generateContent' in req.url.path
        assert req.headers['x-goog-api-key'] == 'gemini-secret'
        assert 'x-api-key' not in req.headers
        assert 'tools' not in body and 'responseJsonSchema' in body['generationConfig']
        if len(seen) == 1:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        assert 'First excerpt.' in body['contents'][0]['parts'][0]['text']
        return httpx.Response(200, json=response(json.dumps({**INTERPRET, 'stance': stance})))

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
async def test_search_unavailable_or_empty_skips_interpretation(key, status, results, expected):
    seen = []
    def handler(req):
        seen.append(req.url.host)
        if len(seen) == 1:
            return httpx.Response(200, json=response(json.dumps(EXTRACT)))
        assert req.url.host == 'google.serper.dev'
        payload = {'searchParameters': {'q': EXTRACT['claims'][0]['text']}}
        if results != 'omitted':
            payload['organic'] = results
        return httpx.Response(status, json=payload)

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key=key),
                     transport=httpx.MockTransport(handler))
    o = valid(await send(app))
    # A missing key is permanent: it is reported once, not retried (the retry re-ran Gemini extraction for nothing).
    assert len(seen) == ((3 if key else 1) if expected else 2)
    assert o['status'] == ('partial' if expected else 'completed')
    assert o['pipeline_stages'][1].get('error_code') == expected
    assert o['claims'][0]['assessment']['label'] == 'inconclusive'
    assert 'evidence_interpretation_ms' not in o['server_timings']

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
    bad={'claims':[{**EXTRACT['claims'][0], 'source_quote':'No such quote is present in the transcript'}]}
    app=create_app(cfg('live',gemini_api_key='test'),transport=httpx.MockTransport(
        lambda req:httpx.Response(200,json=response(json.dumps(bad)))))
    o=valid(await send(app))
    assert o['status']=='failed'
    assert o['pipeline_stages'][0]['error_code']=='gemini_unanchored_claims'

@pytest.mark.asyncio
@pytest.mark.parametrize('interpretation,code', [
    ('This might be supported by two sources', 'gemini_invalid_json'),
    (json.dumps({**INTERPRET, 'source_ids': [1, 99]}), 'gemini_invalid_interpretation'),
])
async def test_invalid_interpretation_keeps_retrieved_sources(interpretation, code):
    responses = iter([
        response(json.dumps(EXTRACT)),
        {'organic': HITS},
        response(interpretation),
    ])
    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(lambda req: httpx.Response(200, json=next(responses))))
    o = valid(await send(app))
    assert o['status'] == 'partial'
    assert o['pipeline_stages'][2]['error_code'] == code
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


@pytest.mark.asyncio
async def test_live_no_checkable_claims_gets_temporary_trusted_label():
    requests = []

    def handler(request):
        requests.append(request.url.host)
        return httpx.Response(200, json=response('{"claims": []}'))

    app = create_app(cfg('live', gemini_api_key='test', serper_api_key='test'),
                     transport=httpx.MockTransport(handler))
    result = valid(await send(app))
    assert result['status'] == 'no_checkable_claims'
    assert result['video_assessment']['label'] == 'trusted'
    assert 'No checkable claims detected' in result['video_assessment']['rationale']
    assert result['claims'] == []
    assert requests == ['generativelanguage.googleapis.com']
