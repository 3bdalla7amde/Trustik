"""Accuracy and resilience fixes found in the stored live runs of 23-26 Nov 2026 (synthetic fixtures only)."""
from types import SimpleNamespace as NS

import httpx
import pytest

from app.config import Settings
from app.models import AnalyzeRequest, DatePeriod
from app.providers import LiveGemini, ProviderFailure, SerperSearch, _ellipsis_span, _text
from app.reasoning import create_reasoner
from app.service import validate_extraction
from app.temporal import assess_timing, claim_period, dated_reference, disjoint_periods
from test_passage_checker import FIXTURE, app_with_passages, config, request
from test_gemini_only import send, valid

PUBLISHED = '2026-11-22T12:00:00+00:00'


@pytest.mark.parametrize('reference,dated', [
    ('10 دقايق', False), ('تسع ساعات وعشرين دقيقة', False), ('سنة', False), ('in 10 minutes', False),
    ('الساعة 5', False), ('المرة اللي فاتت', True), ('قبل 3 سنين', True), ('النهاردة', True),
    ('صباح تمنطعش نوفمبر', True), ('2019', True), ('last year', True), (None, False),
])
def test_durations_are_not_dates(reference, dated):
    assert dated_reference(reference) is dated


def test_a_duration_reference_does_not_make_a_claim_time_bound():
    claim = {'source_quote': 'الطلب بيوصل في 10 دقايق', 'time_reference': '10 دقايق', 'time_scope': None}
    assert claim_period(claim, PUBLISHED) == (False, None)
    # With a scope but no calendar date, supporting sources count as for a claim without any date.
    timing = assess_timing(None, None, {'snippet': 's'}, PUBLISHED, kind='event', role='support',
                           time_reference='10 دقايق')
    assert timing.status == 'unknown_claim_period' and timing.counts
    refute = assess_timing(None, None, {'snippet': 's'}, PUBLISHED, kind='event', role='contradict',
                           time_reference='10 دقايق')
    assert not refute.counts  # a refutation still needs a known period
    dated = assess_timing(None, None, {'snippet': 's'}, PUBLISHED, kind='event', role='support',
                          time_reference='المرة اللي فاتت')
    assert not dated.counts


def test_only_precise_periods_can_show_two_different_events():
    year = lambda y: DatePeriod(start=f'{y}-01-01', end=f'{y}-12-31')
    day = lambda d: DatePeriod(start=d, end=d)
    assert not disjoint_periods([year(1503), year(1516)])  # years read from quotes are background dating
    assert disjoint_periods([day('2026-03-01'), day('2026-06-01')])
    assert not disjoint_periods([day('2026-03-01'), day('2026-03-03'), year(2019)])


def test_ellipsis_quotes_become_the_sources_own_continuous_wording():
    text = 'قالت المديرة إن مشروع تحلية مياه في الأردن جذب استثمارات 6.7 مليار دولار، وإنه سيزود 40% من السكان بها.'
    span = _ellipsis_span('مشروع تحلية مياه في الأردن جذب... سيزود 40% من السكان', text)
    assert span == 'مشروع تحلية مياه في الأردن جذب استثمارات 6.7 مليار دولار، وإنه سيزود 40% من السكان'
    assert _ellipsis_span('مشروع تحلية مياه ... كلام غير موجود', text) is None
    assert _ellipsis_span('سيزود 40% ... مشروع تحلية', text) is None  # parts out of order
    assert _ellipsis_span('no ellipsis here', text) is None


@pytest.mark.asyncio
async def test_headline_and_ellipsis_quotes_still_count_as_support():
    fixtures = {'minutes': FIXTURE['minutes'], 'monitor': FIXTURE['monitor']}

    def quote_headline_and_shorten(reply, contents, passage_mode):
        first, second = reply['claim_results'][0]['source_assessments']
        first['passage']['quote'] = fixtures['minutes']['title']
        second['passage']['quote'] = 'The observer logged the budget vote ... It passed by six votes.'

    app, _ = app_with_passages(config(checking_mode='passage'), keys=('minutes', 'monitor'),
                               roles=('supports', 'supports'), stance='support', change_review=quote_headline_and_shorten)
    output = valid(await send(app, request()))
    claim = output['claims'][0]
    assert claim['assessment']['label'] == 'supported'
    quotes = [evidence['passage_assessment']['quote'] for evidence in claim['evidence']]
    assert quotes == [fixtures['minutes']['title'], fixtures['monitor']['snippet'].rstrip('.')]


@pytest.mark.asyncio
async def test_a_malformed_reason_is_dropped_instead_of_failing_the_check():
    def bad_reason(reply, contents, passage_mode):
        reply['claim_results'][0]['reasons'] = [
            {'code': 'not_a_code', 'explanation': 'x', 'source_ids': []},
            {'code': 'insufficient_evidence', 'explanation': 'Fine.', 'source_ids': [1, 99]},
        ]

    app, calls = app_with_passages(config(checking_mode='passage'), keys=('minutes', 'monitor'),
                                   roles=('supports', 'supports'), stance='support', change_review=bad_reason)
    output = valid(await send(app, request()))
    assert output['status'] == 'completed'
    assert [phase for phase, _ in calls].count('checking') == 1
    assert output['claims'][0]['assessment']['label'] == 'supported'


@pytest.mark.asyncio
async def test_a_failed_scholar_lookup_does_not_make_the_analysis_partial():
    from test_task1_contract import synthetic_claim

    def fail_second_search(stage, calls):
        searches = [call for call in calls if call[0] == 'search']
        return httpx.Response(400, json={'message': 'Bad request'}) if stage == 'search' and len(searches) == 2 else None

    claim = {**synthetic_claim('The council approved the budget on Monday.'), 'domain': 'science'}
    app, calls = app_with_passages(config(checking_mode='passage', scholar_enabled=True), keys=('minutes', 'monitor'),
                                   roles=('supports', 'supports'), stance='support', claim=claim,
                                   intercept=fail_second_search)
    output = valid(await send(app, request()))
    scholar = [stage for stage in output['pipeline_stages'] if stage['stage_id'].startswith('scholar_search_')]
    assert [stage['status'] for stage in scholar] == ['failed']
    assert output['status'] == 'completed'
    assert output['video_assessment']['badge'] == 'trusted'


def test_a_repeated_quote_is_anchored_at_its_first_occurrence():
    from test_task1_contract import synthetic_claim
    from test_gemini_only import EXTRACT
    text = 'The council approved the budget on Monday. Again: The council approved the budget on Monday.'
    req = AnalyzeRequest.model_validate(request(text))
    claim = synthetic_claim('The council approved the budget on Monday.')
    result = validate_extraction({**EXTRACT, 'claims': [claim]}, req, 'analysis_x', 'gemini')
    assert [item.span.start_char for item in result.claims] == [0]
    assert not result.rejected_claims


def test_unset_gemini_fallback_pairs_the_flash_lite_models_and_blank_disables_it():
    base = {'GEMINI_API_KEY': 'k', 'GEMINI_MODEL': 'gemini-3.5-flash-lite'}
    assert Settings.from_env(base).fallback_models()[0] == ('gemini', 'gemini-3.1-flash-lite')
    assert Settings.from_env({**base, 'GEMINI_FALLBACK_MODEL': ''}).fallback_models() == ()
    assert Settings.from_env({**base, 'GEMINI_MODEL': 'gemini-other'}).fallback_models() == ()
    settings = Settings.from_env({**base, 'TIKTRUST_MODE': 'live'})
    reasoner = create_reasoner(settings, httpx.AsyncClient(), 'gemini', 'gemini-3.5-flash-lite')
    assert [type(model).__name__ for model in reasoner.fallbacks] == ['LiveGemini']
    assert reasoner.fallbacks[0].model_id == 'gemini-3.1-flash-lite' and reasoner.fallbacks[0].api_key == 'k'
    # A route already on the fallback model does not fall back to itself.
    same = create_reasoner(settings, httpx.AsyncClient(), 'gemini', 'gemini-3.1-flash-lite')
    assert not getattr(same, 'fallbacks', ())


@pytest.mark.asyncio
async def test_gemini_503_falls_back_to_the_second_gemini_model():
    models = []

    def handler(request):
        model = request.url.path.split('/models/')[1].split(':')[0]
        models.append(model)
        if model == 'gemini-3.5-flash-lite':
            return httpx.Response(503, json={})
        return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': '{"claims": []}'}]}}]})

    settings = Settings.from_env({'GEMINI_API_KEY': 'k', 'GEMINI_MODEL': 'gemini-3.5-flash-lite', 'TIKTRUST_MODE': 'live'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        reasoner = create_reasoner(settings, http, 'gemini', 'gemini-3.5-flash-lite')
        assert await reasoner._generate('prompt', schema={'type': 'object'}) == '{"claims": []}'
    assert models == ['gemini-3.5-flash-lite', 'gemini-3.1-flash-lite']


def test_a_cut_off_gemini_answer_is_reported_as_truncated():
    payload = {'candidates': [{'finishReason': 'MAX_TOKENS', 'content': {'parts': [{'text': '{"claims": ['}]}}]}
    with pytest.raises(ProviderFailure, match='gemini_truncated_output'):
        _text(payload)


@pytest.mark.asyncio
async def test_serper_out_of_credits_is_named():
    def handler(request):
        return httpx.Response(400, json={'message': 'Not enough credits', 'statusCode': 400})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        search = SerperSearch(NS(serper_api_key='k'), http)
        with pytest.raises(ProviderFailure, match='serper_no_credits'):
            await search.search('query')
