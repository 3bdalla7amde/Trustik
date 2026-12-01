import asyncio
import json
import time

import httpx
import pytest

from app.capacity import ProviderCapacity, http_failure_code
from app.config import CrawlSettings, Settings
from app.crawl import PageResult, PageRetriever, publication_reference
from app.grounding import consistency
from app.providers import _compact_evidence
from app.stage_cache import StageCache
from app.telemetry import model_call_context
from app.main import create_app
from app.models import DocumentRetrieval
from types import SimpleNamespace
from test_gemini_only import EXTRACT, REQ, cfg, context_reply, response, send, valid
from test_task1_contract import synthetic_claim


@pytest.mark.parametrize('claim,quote,verdict', [
    ('Pull requests increased by 44%.', 'Lines of code increased by 44%.', 'evidence_metric_mismatch'),
    ('Pull requests increased by 44%.', 'Increased by 44%.', 'evidence_metric_missing'),
    ('ارتفع المعدل ٤٤٪', 'The rate increased by 44 percentage points.', 'evidence_unit_mismatch'),
    ('Costs rose 30 per person.', 'Costs rose 30 per household.', 'evidence_denominator_mismatch'),
    ('Results improved.', 'Results improved only if patients completed treatment.', 'evidence_condition_missing'),
    ('ارتفع المعدل ٤٤٪', 'The rate increased by 44%.', None),
])
def test_directional_evidence_preserves_measurement_and_qualifiers(claim, quote, verdict):
    assert consistency(claim, quote, 'support') == verdict


def test_compact_prompt_preserves_source_identity_and_drops_duplicate_text():
    text = 'The annual comparative invoice contains 40 line items. ' * 12
    sources = [{'id': 1, 'url': 'https://example.com/article', 'document_url': 'https://example.com/article',
                'snippet': text, 'search_snippet': text, 'published_date': None}]
    prior = [{'claim_id': 'c1', 'sources': sources}]
    compact = _compact_evidence(prior)
    assert compact[0]['sources'][0] == {'id': 1, 'url': 'https://example.com/article', 'snippet': text,
                                       'published_date': None}
    assert len(json.dumps(prior).encode()) - len(json.dumps(compact).encode()) > len(text)
    assert prior[0]['sources'][0]['search_snippet'] == text


@pytest.mark.asyncio
async def test_cache_coalesces_and_bypassed_category_executes_separately():
    cache = StageCache(['search'])
    calls = 0

    async def work():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return [1]

    a, b = await asyncio.gather(cache.get('search', ['q'], work), cache.get('search', ['q'], work))
    a.append(2)
    assert calls == 1 and b == [1]
    await cache.get('extraction', ['q'], work)
    assert calls == 2


@pytest.mark.asyncio
async def test_circuit_opens_and_recovers_with_one_probe():
    capacity = ProviderCapacity()
    request = httpx.Request('POST', 'https://generativelanguage.googleapis.com/fake')
    token = model_call_context.set({'model_role': 'extraction'})
    try:
        for _ in range(3):
            async with capacity.slot(request) as outcome:
                outcome.append(True)
        assert capacity.snapshot()['gemini']['state'] == 'open'
        with pytest.raises(httpx.HTTPStatusError):
            async with capacity.slot(request):
                pytest.fail('open circuit issued a request')
        capacity.until['gemini'] = time.monotonic() - 1
        async with capacity.slot(request) as probe:
            with pytest.raises(httpx.HTTPStatusError):
                async with capacity.slot(request):
                    pytest.fail('a second probe started')
            probe.append(False)
        assert capacity.snapshot()['gemini']['state'] == 'closed'
    finally:
        model_call_context.reset(token)


@pytest.mark.asyncio
async def test_open_outage_circuit_never_blocks_an_evidence_check():
    capacity = ProviderCapacity()
    request = httpx.Request('POST', 'https://generativelanguage.googleapis.com/fake')

    async def refused(role):
        token = model_call_context.set({'model_role': role})
        try:
            async with capacity.slot(request) as outcome:
                outcome.append(False)
            return None
        except httpx.HTTPStatusError as error:
            return error.response
        finally:
            model_call_context.reset(token)

    for _ in range(3):
        async with capacity.slot(request) as outcome:
            outcome.extend((True, 503, 0))
    refusal = await refused('extraction')
    assert http_failure_code('gemini', refusal) == 'gemini_circuit_open_http_503'
    assert await refused('checking') is None
    assert capacity.snapshot()['gemini']['state'] == 'closed' and await refused('extraction') is None
    async with capacity.slot(request) as outcome:
        outcome.extend((True, 429, 60))
    assert (await refused('checking')).status_code == 429  # a quota wait still applies


@pytest.mark.asyncio
async def test_a_spent_model_quota_leaves_the_providers_other_model_available():
    capacity = ProviderCapacity()
    request = httpx.Request('POST', 'https://api.groq.com/openai/v1/chat/completions')

    async def call(model, *outcome):
        token = model_call_context.set({'model_role': 'checking', 'model': model})
        try:
            async with capacity.slot(request) as result:
                result.extend(outcome)
        finally:
            model_call_context.reset(token)

    await call('first', True, 429, 900)
    with pytest.raises(httpx.HTTPStatusError):
        await call('first', False)
    await call('second', False)


def test_live_fact_check_enable_requires_credentials():
    with pytest.raises(ValueError, match='GOOGLE_FACTCHECK_ENABLED'):
        Settings(mode='live', factcheck_enabled=True)
    assert not Settings(mode='live', factcheck_enabled=False, google_factcheck_api_key='fixture').factcheck_active


@pytest.mark.asyncio
async def test_initial_search_can_reformulate_and_retrieve_while_other_claim_is_searching():
    first = 'The council approved the budget on Monday.'
    second = 'The annual tax meeting took place on Friday.'
    first_page_started = asyncio.Event()
    queries = []

    async def retrieve(url, **kwargs):
        first_page_started.set()
        metadata = '<meta name="citation_doi" content="10.1234/fixture">'
        reference = publication_reference(metadata, url, False) if 'council.example' in url else None
        return PageResult(DocumentRetrieval(status='retrieved', final_url=url, primary_reference_url=reference), first)

    async def handler(request):
        body = json.loads(request.content)
        if request.url.host == 'google.serper.dev':
            query = body['q']
            queries.append(query)
            if query == 'annual tax meeting':
                await asyncio.wait_for(first_page_started.wait(), 1)
                return httpx.Response(200, json={'organic': []})
            if query == first:
                return httpx.Response(200, json={'organic': [
                    {'title': 'Council record', 'snippet': first, 'link': 'https://council.example/record'},
                ]})
            return httpx.Response(200, json={'organic': []})
        prompt = body['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            packet = {**EXTRACT, 'claims': [synthetic_claim(first, search_query='budget record'),
                                            synthetic_claim(second, search_query='annual tax meeting', importance='secondary')]}
        else:
            packet = context_reply(prompt, stance='insufficient')
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            for claim, reply in zip(data['claims'], packet['claim_results'], strict=True):
                reply['source_assessments'] = [
                    {'source_id': source['id'], 'origin_group': None,
                     'passage': {'stance': 'uncertain', 'quote': None, 'scope': 'Test source.',
                                 'qualifications': [], 'limitations': []}}
                    for source in claim['sources']
                ]
        return httpx.Response(200, json=response(json.dumps(packet)))

    crawl = CrawlSettings(enabled=True, reformulation_enabled=True)
    app = create_app(cfg('live', checking_mode='passage', crawl=crawl, gemini_api_key='fixture', serper_api_key='fixture'),
                     transport=httpx.MockTransport(handler), page_retriever=SimpleNamespace(get=retrieve, settings=crawl))
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': first + ' ' + second}}
    result = valid(await send(app, request))
    assert first_page_started.is_set() and result['status'] == 'completed'
    assert sorted(queries) == sorted(['budget record', first, 'annual tax meeting'])
    assert result['telemetry']['retrieval_coverage']['retrieved'] == 2
    assert result['claims'][0]['evidence'][1]['url'] == 'https://doi.org/10.1234/fixture'


@pytest.mark.asyncio
async def test_public_pdf_returns_searchable_text_when_optional_parser_is_enabled():
    pytest.importorskip('pypdf')
    text = b'The council approved the budget during the public Monday meeting. ' * 12
    stream = b'BT /F1 12 Tf 20 100 Td (' + text + b') Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Count 1 /Kids [3 0 R] >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 600] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
        f'<< /Length {len(stream)} >>\nstream\n'.encode() + stream + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    pdf = bytearray(b'%PDF-1.4\n')
    offsets = []
    for index, item in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f'{index} 0 obj\n'.encode() + item + b'\nendobj\n')
    index_start = len(pdf)
    pdf.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets:
        pdf.extend(f'{offset:010d} 00000 n \n'.encode())
    pdf.extend(f'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{index_start}\n%%EOF\n'.encode())

    async def resolver(_host):
        return ('93.184.216.34',)

    retriever = PageRetriever(CrawlSettings(pdf_enabled=True), resolver=resolver, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={'content-type': 'application/pdf'}, stream=httpx.ByteStream(bytes(pdf)))
    ))
    try:
        result = await retriever.get('https://example.org/report.pdf', deadline=time.perf_counter()+3)
        assert result.retrieval.status == 'retrieved'
        assert result.retrieval.extractor == 'pdf'
        assert 'approved the budget' in result.text
    finally:
        await retriever.close()
