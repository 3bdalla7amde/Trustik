"""Evidence filters must reject real mismatches without discarding sources that settle the claim."""
import pytest

from app.grounding import consistency, unsupported_numbers
from app.models import AnalyzeRequest, DatePeriod
from app.providers import BILINGUAL_EXTRACT_SCHEMA, VIDEO_EXTRACT_SCHEMA
from app.service import validate_extraction
from app.temporal import assess_timing, claim_period, disjoint_periods
from test_gemini_only import REQ
from test_temporal_verification import synthetic_claim

PUBLISHED = '2026-11-22T10:00:00+00:00'
PAINTED = 'دافنشي بدأ رسم الموناليزا سنة 1503 وقضى أكثر من 14 سنة في تعديلها حتى وفاته سنة 1519.'


@pytest.mark.parametrize('claim,quote,missing', [
    (PAINTED, 'Leonardo began painting it in 1503, and it was in his studio when he died in 1519.', set()),
    (PAINTED, 'Date: c.1503 - c.1519; Florence, Italy', set()),
    (PAINTED, 'Painted between 1503 and 1517.', {'1519', '14'}),            # exactly 14 is not more than 14
    ('It took 16 years.', 'Built from 1503 to 1519.', set()),
    ('It took 15 years.', 'Built from 1503 to 1519.', {'15'}),
    (PAINTED, 'Painted in 1503 and 1506; he kept it until 1519.', {'14'}),  # three years do not give one span
    ('يتجاوز وزنه 14 كيلو', 'صنع بين 1503 و 1519', {'14'}),                 # not a duration
])
def test_two_years_can_back_a_duration(claim, quote, missing):
    assert unsupported_numbers(claim, quote, spans=True) == missing
    assert unsupported_numbers('It took 16 years.', 'Built from 1503 to 1519.') == {'16'}  # opt-in


def test_spans_never_help_an_extracted_claim_or_hide_a_wrong_figure():
    assert consistency('It took 16 years.', 'Built from 1503 to 1519.', 'extract') == 'evidence_quantity_mismatch'
    assert consistency('ارتفاع الجبل 650 مترا', 'ارتفاعه 634 مترا', 'support') == 'evidence_quantity_mismatch'


def timing(kind, role, reference=None, start=None, published=None, period=None):
    return assess_timing(period, None, {'snippet': 's', 'published_date': published}, PUBLISHED, kind=kind,
                         event_start=start, event_end=start, role=role, time_reference=reference).counts


@pytest.mark.parametrize('role,reference,start,counts', [
    ('support', None, '2026-03-01', True),
    ('support', None, None, True),
    ('support', None, '2026-12-25', False),     # after the video
    ('support', 'المرة اللي فاتت', None, False),  # the speaker gave a date nobody could resolve
    ('contradict', None, '2026-03-01', False),  # may describe another time
])
def test_a_claim_without_any_date_keeps_its_support(role, reference, start, counts):
    assert timing('unresolved', role, reference, start) is counts


@pytest.mark.parametrize('role,reference,start,published,counts', [
    ('support', 'النهارده', '2026-11-16', None, True),
    ('support', 'النهارده', None, '2026-11-19', True),
    ('support', 'النهارده', '2026-11-10', None, False),
    ('support', 'النهارده', None, '2026-11-10', False),
    ('support', '22 November 2026', '2026-11-16', None, False),  # a stated date stays exact
    ('contradict', 'النهارده', '2026-11-16', None, False),       # an older figure never refutes today's
    ('contradict', 'النهارده', None, '2026-11-19', False),
])
def test_news_called_today_may_be_a_few_days_old(role, reference, start, published, counts):
    from datetime import date
    assert timing('event', role, reference, start, published, (date(2026, 11, 22),) * 2) is counts


def test_sources_about_events_far_apart_do_not_agree():
    def period(day):
        return DatePeriod(start=day, end=day)
    assert disjoint_periods([period('2011-02-11'), None, period('2026-03-01')])
    assert not disjoint_periods([period('2026-03-01'), period('2026-03-02'), None])
    assert not disjoint_periods([DatePeriod(start='2026-01-01', end='2026-12-31'), period('2026-03-01')])
    assert not disjoint_periods([None])


@pytest.mark.parametrize('schema', [VIDEO_EXTRACT_SCHEMA, BILINGUAL_EXTRACT_SCHEMA])
def test_claims_are_written_before_the_content_type(schema):
    order = list(schema['properties'])
    assert order.index('claims') < order.index('content_type')
    assert set(schema['required']) == set(order)


@pytest.mark.parametrize('kind,reference,published,days', [
    ('ongoing', 'النهارده', PUBLISHED, 365),
    ('ongoing', None, PUBLISHED, 365),
    ('ongoing', '22 November 2026', PUBLISHED, 0),  # a stated date stays exact
    ('ongoing', None, None, 0),
    ('event', 'النهارده', PUBLISHED, 0),
])
def test_an_ongoing_state_is_not_limited_to_the_day_it_was_described(kind, reference, published, days):
    scope = {'kind': kind, 'start': '2026-11-22', 'end': '2026-11-22'}
    _, (start, end) = claim_period({'time_scope': scope, 'time_reference': reference, 'source_quote': ''}, published)
    assert (end - start).days == days


def test_a_number_the_speaker_did_not_say_leaves_the_search_query():
    quote = 'مصر تدرس انشاء محطة نووية عائمة مع روساتوم'
    draft = {'central_message': 'm', 'content_type': 'factual', 'domains': ['politics'], 'claims': [{
        **synthetic_claim(quote), 'source_quote': quote, 'search_query': 'محطة نووية عائمة مصر روساتوم 110',
        'search_query_alt': 'Egypt floating nuclear plant Rosatom'}]}
    request = AnalyzeRequest.model_validate({**REQ, 'transcript': {**REQ['transcript'], 'text': quote}})
    claim = validate_extraction(draft, request, 'a', 'gemini').claims[0]
    assert claim.search_query == 'محطة نووية عائمة مصر روساتوم'
    assert claim.search_query_alt == 'Egypt floating nuclear plant Rosatom'


@pytest.mark.parametrize('quote,counts', [
    ('Mona Lisa (c. 1503-1519) by Leonardo', True),
    ('Hogarth (2001) introduced wicked environments', False),   # another year than the claim
    ('An unfinished early painting by Leonardo', False),        # no year at all
])
def test_years_in_the_quote_date_a_historical_source(quote, counts):
    from datetime import date
    timing = assess_timing((date(1503, 1, 1), date(1519, 12, 31)), None, {'snippet': quote}, None, kind='event',
                           role='support', quote=quote)
    assert timing.counts is counts


@pytest.mark.parametrize('claim,quote,same', [
    ('احنا 120 مليون مصري', 'احنا 120,000,000 واحد مصري', {'120'}),  # scale word vs digits
    ('cost 35 million dollars', 'cost $35,000,000', {'35'}),
    ('cost 35 million', 'cost 34,000,000', set()),                 # a different value
    ('built in 1925', 'built in 1930', set()),                     # plain numbers and years stay exact
])
def test_scaled_figures_match_the_same_value_written_out(claim, quote, same):
    from app.grounding import same_value_numbers
    assert same_value_numbers(claim, quote) == same
