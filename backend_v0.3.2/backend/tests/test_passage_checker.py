"""Offline checks with fixed search passages and scripted provider replies."""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from app.config import ModelStageLimits
from app.jobs import AnalysisJobs
from app.main import create_app
from app.models import AnalyzeRequest
from app.providers import LiveGemini
from app.sources import SourceRegistry
from test_gemini_only import EXTRACT, REQ, cfg, context_reply, response, send, valid
from test_task1_contract import synthetic_claim


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/frozen_passages.json').read_text(encoding='utf-8'))['passages']
CLAIM = 'The council approved the budget on Monday.'


def app_with_passages(settings, *, keys, roles, stance, claim=None, change_review=None, intercept=None):
    calls = []

    def handler(request):
        host = request.url.host
        body = json.loads(request.content)
        if host == 'google.serper.dev':
            calls.append(('search', host))
            if intercept:
                failure = intercept('search', calls)
                if failure is not None:
                    return failure
            return httpx.Response(200, json={'organic': [FIXTURE[key] for key in keys]})
        if host == 'generativelanguage.googleapis.com':
            prompt = body['contents'][0]['parts'][0]['text']
            schema = body['generationConfig']['responseJsonSchema']
        elif host == 'api.groq.com':
            prompt = body['messages'][0]['content']
            schema = body['response_format']['json_schema']['schema']
        else:
            pytest.fail(f'Unexpected provider traffic to {host}')
        stage = 'extraction' if 'claim-extraction stage' in prompt else 'checking'
        calls.append((stage, host))
        if intercept:
            failure = intercept(stage, calls)
            if failure is not None:
                return failure
        if stage == 'extraction':
            candidate = claim or synthetic_claim(CLAIM)
            result = {**EXTRACT, 'central_message': candidate['text'], 'claims': [candidate]}
        else:
            result = context_reply(prompt, stance=stance)
            contents = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert contents['central_message'] == (claim or {'text': CLAIM})['text']
            source_schema = schema['properties']['claim_results']['items']['properties']['source_assessments']['items']
            passage_mode = 'passage' in source_schema['properties']
            assert passage_mode == ('PASSAGE REVIEW:' in prompt)
            items = []
            supplied = len(contents['claims'][0]['sources'])
            for number, (key, role) in enumerate(zip(keys[:supplied], roles[:supplied], strict=True), 1):
                origin = number if role in {'supports', 'contradicts'} else None
                if passage_mode:
                    items.append({
                        'source_id': number, 'origin_group': origin,
                        'passage': {
                            'stance': role, 'quote': FIXTURE[key].get('quote'),
                            'scope': 'The fictional November council budget vote.',
                            'qualifications': ['Only the named meeting is covered.'],
                            'limitations': ['The review has the supplied excerpt only.'],
                        },
                    })
                else:
                    items.append({
                        'source_id': number, 'origin_group': origin,
                        'role': {'supports': 'support', 'contradicts': 'contradict'}.get(role, role),
                    })
            result['claim_results'][0]['source_assessments'] = items
            if change_review:
                change_review(result, contents, passage_mode)
        encoded = json.dumps(result, ensure_ascii=False)
        if host == 'generativelanguage.googleapis.com':
            return httpx.Response(200, json=response(encoded))
        return httpx.Response(200, json={'choices': [{'message': {'content': encoded}}]})

    return create_app(settings, transport=httpx.MockTransport(handler)), calls


def config(**kwargs):
    if kwargs.get('checking_mode') == 'passage' and 'source_registry' not in kwargs:
        hosts = {urlsplit(passage['link']).hostname: key for key, passage in FIXTURE.items()}
        kwargs['source_registry'] = SourceRegistry.model_validate({
            'trusted_hosts': hosts,
            'reports': [
                {'url': passage['link'], 'publisher_id': key, 'originating_report_id': key,
                 'verification_reference': 'https://fixture-registry.invalid/review'}
                for key, passage in FIXTURE.items()
            ],
        })
    return cfg('live', gemini_api_key='fixture-gemini', serper_api_key='fixture-serper', **kwargs)


def request(text=CLAIM, *, completeness='complete', **extra):
    return {**REQ, 'transcript': {**REQ['transcript'], 'text': text, 'completeness': completeness}, **extra}


@pytest.mark.asyncio
@pytest.mark.parametrize('keys,roles,stance,claim_label,badge', [
    (('minutes', 'monitor'), ('supports', 'supports'), 'support', 'supported', 'trusted'),
    (('register', 'observer'), ('contradicts', 'contradicts'), 'contradict', 'contradicted', 'misinformation'),
    (('minutes', 'register'), ('supports', 'contradicts'), 'mixed', 'mixed', 'unverified'),
    (('minutes', 'background', 'irrelevant', 'uncertain'), ('supports', 'background', 'irrelevant', 'uncertain'),
     'insufficient', 'inconclusive', 'unverified'),
])
async def test_frozen_passages_flow_through_the_existing_policy(keys, roles, stance, claim_label, badge):
    app, calls = app_with_passages(config(checking_mode='passage'), keys=keys, roles=roles, stance=stance)
    output = valid(await send(app, request()))
    claim = output['claims'][0]
    assert claim['assessment']['label'] == claim_label
    assert output['video_assessment']['label'] == badge
    assert [source['passage_assessment']['stance'] for source in claim['evidence']] == list(roles)
    for source, key in zip(claim['evidence'], keys, strict=True):
        assessment = source['passage_assessment']
        assert assessment['quote'] == FIXTURE[key].get('quote')
        assert assessment['scope'] and assessment['qualifications'] and assessment['limitations']
        assert source['source_verified'] is False
    assert calls == [
        ('extraction', 'generativelanguage.googleapis.com'), ('search', 'google.serper.dev'),
        ('checking', 'generativelanguage.googleapis.com'),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('assertion,completeness,transcript,quote,time_ref', [
    ('quoted', 'complete', 'هو قال: المجلس وافق يوم الاثنين، وأنا بنقل كلامه.', 'المجلس وافق يوم الاثنين', 'يوم الاثنين'),
    ('ambiguous', 'truncated', '… approved it last Monday.', 'approved it last Monday', 'last Monday'),
])
async def test_passage_review_receives_the_exact_extraction_context(assertion, completeness, transcript, quote, time_ref):
    claim = synthetic_claim(quote, assertion_status=assertion, time_reference=time_ref)

    def inspect_context(reply, contents, passage_mode):
        assert passage_mode and contents['transcript'] == transcript
        assert contents['transcript_completeness'] == completeness
        assert contents['video_published_at'] == '2026-11-19T00:00:00+00:00'
        item = contents['claims'][0]
        assert item['assertion_status'] == assertion and item['importance'] == 'central'
        assert item['time_reference'] == time_ref and item['centrality_reason'] == claim['centrality_reason']
        start, end = item['span']['start_char'], item['span']['end_char']
        assert transcript.encode('utf-16-le')[2*start:2*end].decode('utf-16-le') == item['source_quote'] == quote
        # A proposed demotion is auditable and cannot alter the extracted centrality.
        reply.update(central_claim_ids=[], main_message_covered=False)

    quoted = assertion == 'quoted'
    app, _ = app_with_passages(
        config(checking_mode='passage'), claim=claim, change_review=inspect_context,
        keys=('register', 'observer') if quoted else ('uncertain',),
        roles=('contradicts', 'contradicts') if quoted else ('uncertain',),
        stance='contradict' if quoted else 'insufficient',
    )
    output = valid(await send(app, request(transcript, completeness=completeness,
                                           context={'published_at_unix': 1795046400})))
    assert output['status'] == 'completed'
    assert output['claims'][0]['assessment']['label'] == 'not_assessed'
    assert output['video_assessment']['label'] == 'unverified'
    assert output['centrality_conflict']['extracted_claim_ids'] == [output['claims'][0]['claim_id']]
    assert output['centrality_conflict']['proposed_claim_ids'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('malformed,code', [
    ('invented_quote', 'invalid_passage_quote'),
    ('missing_decisive_quote', 'invalid_passage_quote'),
    ('omitted_pair', 'incomplete_passage_review'),
    ('wrong_field_shape', 'invalid_passage_review'),
    ('missing_claim', 'invalid_interpretation'),
    ('duplicate_source_id', 'invalid_interpretation'),
])
async def test_invalid_passage_outputs_are_rejected_before_they_can_supply_evidence(malformed, code):
    def corrupt(reply, contents, passage_mode):
        sources = reply['claim_results'][0]['source_assessments']
        if malformed == 'omitted_pair':
            sources.pop()
        elif malformed == 'missing_claim':
            reply['claim_results'].clear()
        elif malformed == 'duplicate_source_id':
            sources[1]['source_id'] = sources[0]['source_id']
        elif malformed == 'wrong_field_shape':
            sources[0]['passage']['limitations'] = 'not a list'
        else:
            sources[0]['passage']['quote'] = 'This string is absent.' if malformed == 'invented_quote' else None

    settings = config(checking_mode='passage', checking_limits=ModelStageLimits(retry_backoff_seconds=0))
    app, calls = app_with_passages(settings,
                                   keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                                   stance='support', change_review=corrupt)
    output = valid(await send(app, request()))
    assert output['status'] == 'partial'
    failures = [stage for stage in output['pipeline_stages'] if stage['status'] == 'failed']
    expected_attempts = 2 if code in {'incomplete_passage_review', 'invalid_interpretation'} else 1
    assert len(failures) == expected_attempts
    failure = failures[-1]
    assert failure['error_code'] == f'gemini_{code}' and failure['error_category'] == 'interpretation'
    assert failure['model'] == output['models']['evidence_interpreter']
    assert all('passage_assessment' not in source for source in output['claims'][0]['evidence'])
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'
    assert output['video_assessment']['label'] == 'unassessed'
    assert len(calls) == 2 + expected_attempts
    assert output['telemetry']['retry_count'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['baseline', 'passage'])
async def test_gemini_retries_invalid_source_id_once_and_logs_check(mode):
    from tempfile import TemporaryDirectory
    checks = 0

    def corrupt_first(reply, contents, passage_mode):
        nonlocal checks
        checks += 1
        if checks == 1:
            reply['claim_results'][0]['source_assessments'][0]['source_id'] = 99

    with TemporaryDirectory() as directory:
        log_path = Path(directory) / 'backend.jsonl'
        settings = config(checking_mode=mode, event_log_path=str(log_path),
                          checking_limits=ModelStageLimits(max_attempts=3, retry_backoff_seconds=0))
        app, calls = app_with_passages(settings, keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                                      stance='support', change_review=corrupt_first)
        async with app.router.lifespan_context(app):
            output = valid(await send(app, request()))
        events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()]
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking', 'checking']
    assert output['status'] == 'completed'
    assert output['video_assessment']['label'] == 'trusted'
    checking = [stage for stage in output['pipeline_stages'] if stage['stage_id'] == 'evidence_interpretation_video']
    assert [(stage['attempt_number'], stage.get('validation_check')) for stage in checking] == [
        (1, 'source_id_out_of_range'), (2, None),
    ]
    assert any(event.get('attempt_id') == checking[0]['attempt_id'] and
               event.get('validation_check') == 'source_id_out_of_range' for event in events)


@pytest.mark.asyncio
async def test_gemini_retries_an_incomplete_http_200_review_without_using_its_partial_stance():
    reviews = 0

    def omit_opposition_once(reply, contents, passage_mode):
        nonlocal reviews
        reviews += 1
        if reviews == 1:
            result = reply['claim_results'][0]
            result['source_assessments'].pop()
            result.update(stance='support', rationale_stance='support')

    settings = config(checking_mode='passage', checking_limits=ModelStageLimits(retry_backoff_seconds=0))
    app, calls = app_with_passages(settings,
                                   keys=('minutes', 'monitor', 'register'),
                                   roles=('supports', 'supports', 'contradicts'),
                                   stance='mixed', change_review=omit_opposition_once)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    assert output['claims'][0]['assessment']['label'] == 'mixed'
    assert output['video_assessment']['label'] == 'unverified'
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking', 'checking']
    checking = [s for s in output['pipeline_stages'] if s['stage_id'] == 'evidence_interpretation_video']
    assert [(s['attempt_number'], s['status'], s.get('error_code')) for s in checking] == [
        (1, 'failed', 'gemini_incomplete_passage_review'), (2, 'ok', None),
    ]
    assert [c['http_status'] for c in output['telemetry']['calls'] if c.get('model_role') == 'checking'] == [200, 200]
    assert output['telemetry']['retry_count'] == 0


@pytest.mark.asyncio
async def test_extraneous_origin_on_background_cannot_break_or_support_review():
    def add_origin(reply, *_):
        source = reply['claim_results'][0]['source_assessments'][0]
        source['origin_group'] = 7

    app, calls = app_with_passages(config(checking_mode='passage'), keys=('minutes', 'monitor'),
                                   roles=('background', 'supports'), stance='support', change_review=add_origin)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    source = output['claims'][0]['evidence'][0]
    assert source['role'] == 'background' and source.get('model_origin_group') is None
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'
    assert [phase for phase, _ in calls].count('checking') == 1


@pytest.mark.asyncio
async def test_model_reported_source_scope_mismatch_cannot_regain_direct_status():
    def mismatches(reply, *_):
        for source in reply['claim_results'][0]['source_assessments']:
            source['alignment_issues'] = ['population']

    app, _ = app_with_passages(config(checking_mode='passage', policy_mode='model'), keys=('minutes', 'monitor'),
                               roles=('supports', 'supports'), stance='support', change_review=mismatches)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    assert all(item['role'] == 'uncertain' for item in output['claims'][0]['evidence'])
    assert all(item['downgrade_reason'] == 'source_alignment_population' for item in output['claims'][0]['evidence'])
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'


@pytest.mark.asyncio
async def test_checking_cache_rebinds_claim_ids_for_matching_evidence():
    settings = config(checking_mode='passage', stage_cache_categories=('checking',))
    app, calls = app_with_passages(settings, keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                                   stance='support')
    first = valid(await send(app, request()))
    second = valid(await send(app, request(video_id='7000000000000000002')))
    assert [phase for phase, _ in calls].count('checking') == 1
    assert first['claims'][0]['claim_id'] != second['claims'][0]['claim_id']
    assert second['video_assessment']['material_claim_ids'] == [second['claims'][0]['claim_id']]
    assert second['video_assessment']['label'] == 'trusted'


@pytest.mark.asyncio
@pytest.mark.parametrize('policy_mode', ['strict', 'model'])
async def test_correctly_quoted_wrong_percentage_does_not_support_claim(monkeypatch, policy_mode):
    claim = 'Pull requests increased by ٤٤٪.'
    for key in ('minutes', 'monitor'):
        text = f'{key}: pull requests increased by 35.7% in the reported study.'
        monkeypatch.setitem(FIXTURE, key, {**FIXTURE[key], 'snippet': text, 'quote': text})
    app, _ = app_with_passages(config(checking_mode='passage', policy_mode=policy_mode),
                               keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                               stance='support', claim=synthetic_claim(claim))
    output = valid(await send(app, request(claim)))
    assert output['status'] == 'completed'
    assert all(item['role'] == 'uncertain' for item in output['claims'][0]['evidence'])
    assert output['claims'][0]['assessment']['label'] == 'inconclusive'
    assert not output['video_assessment']['policy_trace']['trusted_eligible']


@pytest.mark.asyncio
async def test_passage_checklist_includes_unavailable_pages_and_empty_claims():
    # The live incident included two claims with five sources each and no successfully retrieved pages.
    page_statuses = ('not_selected', 'too_large', 'not_selected', 'too_large', 'not_selected')
    claims = [
        {'claim_id': name, 'text': CLAIM, 'importance': 'central', 'time_reference': None, 'domain': 'other', 'sources': [
            {'id': number, 'snippet': 'Search context only.', 'document_status': status}
            for number, status in enumerate(statuses, 1)
        ]}
        for name, statuses in [('c1', page_statuses), ('c2', page_statuses), ('c3', ())]
    ]

    def handler(request):
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        checklist = prompt.split('Coverage checklist (claim ID to required source IDs): ', 1)[1].splitlines()[0]
        assert json.loads(checklist) == {'c1': [1, 2, 3, 4, 5], 'c2': [1, 2, 3, 4, 5], 'c3': []}
        assert 'for each cited excerpt' not in prompt
        assert 'still requires an assessment' in prompt
        reply = context_reply(prompt, covered=False, stance='insufficient')
        for result, claim in zip(reply['claim_results'], claims, strict=True):
            result['source_assessments'] = [
                {'source_id': s['id'], 'origin_group': None, 'passage': {
                    'stance': 'uncertain', 'quote': None, 'scope': 'Search context only.',
                    'qualifications': [], 'limitations': [],
                }} for s in claim['sources']
            ]
        return httpx.Response(200, json=response(json.dumps(reply)))

    extraction = SimpleNamespace(domains=[], central_message=CLAIM, transcript_completeness='complete', content_type='factual')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        checker = LiveGemini(config(checking_mode='passage'), http)
        _, results = await checker.evaluate_video(CLAIM, 'en', extraction, claims, passage_review=True)
    assert {key: len(review.sources) for key, review in results.items()} == {'c1': 5, 'c2': 5, 'c3': 0}


@pytest.mark.asyncio
async def test_fixed_evidence_comparison_preserves_the_baseline_and_surfaces_conflicting_passages():
    def omit_opposition_in_baseline(reply, contents, passage_mode):
        if not passage_mode:
            reply['claim_results'][0]['source_assessments'].pop()

    results = {}
    for mode in ('baseline', 'passage'):
        app, _ = app_with_passages(config(checking_mode=mode), keys=('minutes', 'monitor', 'register'),
                                   roles=('supports', 'supports', 'contradicts'), stance='support',
                                   change_review=omit_opposition_in_baseline)
        results[mode] = valid(await send(app, request()))
    baseline, passage = results['baseline'], results['passage']
    assert [e['url'] for e in baseline['claims'][0]['evidence']] == [e['url'] for e in passage['claims'][0]['evidence']]
    assert baseline['video_assessment']['label'] == 'trusted'
    assert all('passage_assessment' not in source for source in baseline['claims'][0]['evidence'])
    assert passage['video_assessment']['label'] == 'unverified'
    assert passage['claims'][0]['assessment']['label'] == 'mixed'
    assert baseline['video_assessment']['rule_version'] != passage['video_assessment']['rule_version']


@pytest.mark.asyncio
async def test_independent_checking_provider_retries_without_repeating_extraction_or_search():
    def unavailable_once(stage, calls):
        if stage == 'checking' and sum(phase == 'checking' for phase, _ in calls) == 1:
            return httpx.Response(503)

    settings = config(
        checking_mode='passage', checking_provider='groq', checking_model='fixture-checker', groq_api_key='fixture-groq',
        checking_limits=ModelStageLimits(retry_backoff_seconds=0),
    )
    app, calls = app_with_passages(settings, keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                                   stance='support', intercept=unavailable_once)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    assert calls == [('extraction', 'generativelanguage.googleapis.com'), ('search', 'google.serper.dev'),
                     ('checking', 'api.groq.com'), ('checking', 'api.groq.com')]
    assert output['models']['checking_provider'] == 'groq'
    assert output['models']['extraction_provider'] == 'gemini'
    reviews = [stage for stage in output['pipeline_stages'] if stage['stage_id'] == 'evidence_interpretation_video']
    assert [(stage['provider'], stage['model'], stage['attempt_number'], stage['status']) for stage in reviews] == [
        ('groq', 'fixture-checker', 1, 'failed'), ('groq', 'fixture-checker', 2, 'ok'),
    ]
    telemetry = output['telemetry']['calls']
    assert [(call.get('model_role'), call.get('attempt_number')) for call in telemetry] == [
        ('extraction', 1), (None, None), ('checking', 1), ('checking', 2),
    ]
    assert output['telemetry']['retry_count'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('max_attempts,expected_phases,expected_status', [
    (1, ['extraction'], 'failed'),
    (2, ['extraction', 'extraction', 'search', 'checking'], 'completed'),
])
async def test_extraction_has_its_own_retry_budget(max_attempts, expected_phases, expected_status):
    def unavailable_once(stage, calls):
        if stage == 'extraction' and len(calls) == 1:
            return httpx.Response(503)

    settings = config(
        checking_mode='passage',
        extraction_limits=ModelStageLimits(max_attempts=max_attempts, retry_backoff_seconds=0),
        checking_limits=ModelStageLimits(max_attempts=1),
    )
    app, calls = app_with_passages(settings, keys=('minutes', 'monitor'), roles=('supports', 'supports'),
                                   stance='support', intercept=unavailable_once)
    output = valid(await send(app, request()))
    assert output['status'] == expected_status
    assert [phase for phase, _ in calls] == expected_phases
    assert output['telemetry']['retry_count'] == 0
    extractor_attempts = [stage for stage in output['pipeline_stages'] if stage['stage_id'].endswith('_claim_extraction')]
    assert [stage['attempt_number'] for stage in extractor_attempts] == list(range(1, max_attempts + 1))
    if expected_status == 'failed':
        assert output['error']['code'] == 'upstream_llm_failed'
        assert not output['error']['retryable']


@pytest.mark.asyncio
async def test_retry_after_beyond_deadline_does_not_start_another_provider_call():
    def throttled(stage, _):
        if stage == 'extraction':
            return httpx.Response(429, headers={'Retry-After': '60'})

    app, calls = app_with_passages(config(checking_mode='passage'), keys=(), roles=(),
                                   stance='insufficient', intercept=throttled)
    output = valid(await send(app, request(options={'deadline_ms': 500, 'max_claims': 5})))
    assert output['status'] == 'failed'
    assert output['error']['category'] == 'rate_limit'
    assert [stage for stage, _ in calls] == ['extraction']


@pytest.mark.asyncio
async def test_checking_rate_budget_is_separate_and_returns_partial_with_evidence():
    settings = config(checking_mode='passage', checking_limits=ModelStageLimits(requests_per_minute=1))
    app, calls = app_with_passages(settings, keys=('minutes', 'monitor'), roles=('supports', 'supports'), stance='support')
    assert valid(await send(app, request()))['status'] == 'completed'
    second = valid(await send(app, request(video_id='7000000000000000002')))
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking', 'extraction', 'search']
    assert second['status'] == 'partial'
    assert second['claims'][0]['evidence']
    failure = next(stage for stage in second['pipeline_stages'] if stage.get('error_code'))
    assert failure['error_code'] == 'gemini_stage_rate_limited' and failure['error_category'] == 'rate_limit'


@pytest.mark.asyncio
async def test_upstream_retry_after_outside_stage_budget_never_retries_early():
    def rate_limit(stage, calls):
        if stage == 'checking':
            return httpx.Response(429, headers={'Retry-After': '120'})

    app, calls = app_with_passages(config(checking_mode='passage'), keys=('minutes',), roles=('supports',),
                                   stance='support', intercept=rate_limit)
    output = valid(await send(app, request()))
    assert output['status'] == 'partial'
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking']
    failure = next(stage for stage in output['pipeline_stages'] if stage.get('error_code'))
    assert failure['error_code'] == 'gemini_http_429' and failure['error_category'] == 'rate_limit'


def test_cache_keys_separate_passage_mode_and_checking_models():
    payload = AnalyzeRequest.model_validate(request())
    baseline = AnalysisJobs(config()).key(payload, ())
    passage = AnalysisJobs(config(checking_mode='passage')).key(payload, ())
    different_model = AnalysisJobs(config(checking_mode='passage', checking_model='fixture-model')).key(payload, ())
    assert len({baseline, passage, different_model}) == 3


@pytest.mark.asyncio
async def test_retrieval_only_failures_keep_the_existing_job_retry():
    def unavailable_once(stage, calls):
        if stage == 'search' and sum(phase == 'search' for phase, _ in calls) == 1:
            return httpx.Response(503)

    app, calls = app_with_passages(config(checking_mode='passage'), keys=('minutes', 'monitor'),
                                   roles=('supports', 'supports'), stance='support', intercept=unavailable_once)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    assert output['telemetry']['retry_count'] == 1
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking'] * 2
