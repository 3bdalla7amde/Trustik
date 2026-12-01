"""Temporal contract regressions with synthetic claims, dates and provider responses."""
from datetime import date, datetime, timezone
import json

import httpx
import pytest

from app.config import CrawlSettings
from app.crawl import PageRetriever, _page_date
from app.main import create_app
from app.models import AnalyzeRequest
from app.sources import SourceRegistry
from app.temporal import assess_timing, claim_dates, publication_day
from scripts.benchmark_crawl import frozen_resolver
from scripts.from_export import convert
from test_gemini_only import EXTRACT, REQ, cfg, context_reply, response, send, valid
from test_task1_contract import synthetic_claim


PUBLISHED = '2021-02-04T11:00:00+00:00'
EVENT = '2021-02-03'
VIDEO_DATE = int(datetime.fromisoformat(PUBLISHED).timestamp())


@pytest.mark.parametrize('reference,anchor,published,expected', [
    ('yesterday', 'The council voted yesterday.', PUBLISHED, EVENT),
    ('امبارح', 'المجلس صوّت امبارح.', PUBLISHED, EVENT),
    ('٣ فبراير ٢٠٢١', 'المجلس صوّت في ٣ فبراير ٢٠٢١.', None, EVENT),
    ('٣ شباط ٢٠٢١م', 'المجلس صوّت في ٣ شباط ٢٠٢١م.', None, EVENT),
    ('٢٠٢١/٢/٣', 'المجلس صوّت في ٢٠٢١/٢/٣.', None, EVENT),
    ('٣/٢/٢٠٢١', 'المجلس صوّت في ٣/٢/٢٠٢١.', None, None),
    ('on February 3, 2021', 'They voted on February 3, 2021.', None, EVENT),
    ('Feb. 3, 2021', 'They voted on Feb. 3, 2021.', None, EVENT),
    ('سنة 1,000 900 69', 'الفيلم نزل سنة 1,000 900 69.', None, ('1969-01-01', '1969-12-31')),
    ('سنة 2,008', 'دي ابتدت سنة 2,008 باربع اشخاص.', None, ('2008-01-01', '2008-12-31')),
    ('1916', 'The agreement was signed decades ago.', PUBLISHED, None),
    ('2021-02-00', 'Article on 2021-02-00.', None, None),
    ('2021-02-29', 'Article on 2021-02-29.', None, None),
    ('2021', 'The numbers were 12021 and 20210.', None, None),
    ('yesterday', 'The council voted yesterday.', None, None),
    ('this week', 'The council voted this week.', PUBLISHED, None),
])
def test_event_date_resolution(reference, anchor, published, expected):
    period = claim_dates(reference, anchor, published)
    if isinstance(expected, str):
        expected = (expected, expected)
    assert period == (tuple(map(date.fromisoformat, expected)) if expected else None)


def test_publication_review_and_retrieval_cannot_replace_event_precision():
    scope = claim_dates('yesterday', 'It was delivered yesterday.', PUBLISHED)
    source = {'snippet': 'A 2021 annual review.', 'published_date': EVENT,
              'review_date': EVENT, 'evidence_retrieved_at': f'{EVENT}T20:00:00+00:00'}
    assert assess_timing(scope, EVENT, source, PUBLISHED).status == 'unknown_event_period'
    result = assess_timing(scope, '2021', source, PUBLISHED)
    assert result.status == 'insufficient_precision'
    assert result.source_published_on == result.source_reviewed_on == EVENT
    assert result.evidence_retrieved_at == source['evidence_retrieved_at']


@pytest.mark.parametrize('raw,expected', [
    ('٣ شباط ٢٠٢١ م', EVENT), ('‏۲۰۲۱-۰۲-۰۳T23:30:00-05:00', EVENT),
    ('Feb. 3, 2021', EVENT), ('٢٣/٢/٢٠٢١', '2021-02-23'),
    ('الأربعاء، ٣ فبراير ٢٠٢١ - ١١:٢٥ ص', EVENT),
    ('Wednesday, February 3, 2021 at 8:15 AM', EVENT),
    ('٣/٢/٢٠٢١', None), ('2021-02', None), ('2021-02-29T12:00:00Z', None), ('أمس', None),
])
def test_publication_dates_normalize_only_unambiguous_days(raw, expected):
    assert publication_day(raw) == expected


@pytest.mark.parametrize('html,expected', [
    ('<meta property="article:published_time" content="٣ شباط ٢٠٢١">', EVENT),
    ('<time itemprop="datePublished" datetime="٢٠٢١/٢/٣">3 February</time>', EVENT),
    ('<time itemprop="datePublished"><span>Feb.</span> 3, 2021</time>', EVENT),
    ('<script type="application/ld+json">{"@graph":[{"@type":"NewsArticle",'
     '"datePublished":"٢٠٢١-٠٢-٠٣T13:00:00+02:00","dateModified":"2021-02-05"}]}</script>', EVENT),
    ('<script type="application/ld+json">[{"@type":"NewsArticle","datePublished":"2021-02-03"},'
     '{"@type":"NewsArticle","datePublished":"2021-02-04"}]</script>', None),
    ('<time datetime="2021-02-03">Event</time><meta property="article:modified_time" content="2021-02-04">', None),
])
def test_page_publication_date_uses_explicit_metadata(html, expected):
    from lxml.html import fromstring

    assert _page_date(fromstring(html)) == expected


def test_this_year_cannot_use_an_event_after_the_video_was_posted():
    period = claim_dates('this year', 'The council already voted this year.', PUBLISHED)
    source = {'snippet': 'The vote took place on 2021-04-19.'}
    assert assess_timing(period, '2021-04-19', source, PUBLISHED).status == 'different_period'


@pytest.mark.parametrize('mode,crawl,policy', [
    ('baseline', False, 'strict'), ('passage', False, 'strict'), ('passage', True, 'strict'),
    ('passage', True, 'model'),
])
@pytest.mark.parametrize('direction,reference,video_time,event_text,model_event,expected,label', [
    ('support', 'yesterday', VIDEO_DATE, EVENT, EVENT, 'aligned', 'trusted'),
    ('contradict', 'yesterday', VIDEO_DATE, EVENT, EVENT, 'aligned', 'misinformation'),
    ('contradict', 'yesterday', VIDEO_DATE, '2026-11-19', '2026-11-19', 'different_period', 'unverified'),
    ('contradict', 'yesterday', VIDEO_DATE, 'the session', EVENT, 'unknown_event_period', 'unverified'),
    ('support', 'yesterday', None, EVENT, EVENT, 'unknown_claim_period', 'unverified'),
    ('support', 'yesterday', 253402300799, EVENT, EVENT, 'unknown_claim_period', 'unverified'),
    ('support', 'on 2021-02-03', None, EVENT, EVENT, 'aligned', 'trusted'),
    ('support', 'on 2021-02-03', None, '٣ شباط ٢٠٢١', '٣ شباط ٢٠٢١', 'aligned', 'trusted'),
    ('support', 'on 2021-02-03', None, 'Feb. 3, 2021', 'Feb. 3, 2021', 'aligned', 'trusted'),
    ('support', 'on 2021-02-03', None, '٣ شباط ٢٠٢١', EVENT, 'unknown_event_period', 'unverified'),
])
@pytest.mark.asyncio
async def test_only_evidence_about_the_claim_period_can_qualify(mode, crawl, policy, direction, reference, video_time,
                                                               event_text, model_event, expected, label):
    quote = f'The council approved the budget {reference}.'
    urls = ('https://review-one.invalid/budget', 'https://review-two.invalid/budget')
    verb = 'approved' if direction == 'support' else 'rejected'
    excerpts = (f'The council {verb} the budget during the city proceedings dated {event_text}.',
                f'Independent vote records for {event_text} show the committee {verb} the city budget.')
    reports = [{'url': url, 'publisher_id': f'pub-{i}', 'originating_report_id': f'report-{i}',
                'verification_reference': 'https://registry.invalid/budget'} for i, url in enumerate(urls, 1)]
    registry = SourceRegistry(trusted_hosts={httpx.URL(r['url']).host: r['publisher_id'] for r in reports}, reports=reports)
    settings = cfg('live', checking_mode=mode, policy_mode=policy, crawl=CrawlSettings(enabled=crawl), source_registry=registry,
                   gemini_api_key='fixture', serper_api_key='fixture')

    def provider(request):
        if request.url.host == 'google.serper.dev':
            query = json.loads(request.content)['q']
            assert query.endswith(EVENT) == (expected != 'unknown_claim_period')
            return httpx.Response(200, json={'organic': [
                {'link': url, 'title': 'Council budget vote',
                 'snippet': ('Budget meeting archive.', 'Independent minutes in the city budget index.')[i] if crawl else excerpts[i],
                 **({'date': '١٩ نوفمبر ٢٠٢٦'} if i == 0 else {})} for i, url in enumerate(urls)
            ]})
        prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
        if 'claim-extraction stage' in prompt:
            result = {**EXTRACT, 'central_message': quote, 'claims': [synthetic_claim(quote, time_reference=reference)]}
        else:
            data = json.loads(prompt.split('INPUT:\n', 1)[1])
            assert data['video_published_at'] == (PUBLISHED if video_time == VIDEO_DATE else None)
            assert data['video_recorded_at'] is None
            claim = data['claims'][0]
            assert claim['claim_period'] == (None if expected == 'unknown_claim_period' else {'start': EVENT, 'end': EVENT})
            assert claim['sources'][0]['published_date'] == '2026-11-19'
            assert 'evidence_retrieved_at' not in claim['sources'][0]  # kept in the record, not sent to the model
            if crawl:
                assert claim['sources'][0]['page_published_date'] == '2026-11-20'
            result = context_reply(prompt, stance=direction)
            assessments = result['claim_results'][0]['source_assessments']
            for i, assessment in enumerate(assessments):
                assessment['event_reference'] = model_event
                if mode == 'passage':
                    assessment.pop('role')
                    assessment['passage'] = {
                        'stance': direction + 's', 'quote': excerpts[i], 'scope': 'City budget meeting',
                        'qualifications': [], 'limitations': [],
                    }
        return httpx.Response(200, json=response(json.dumps(result)))

    def page(request):
        i = 0 if request.headers['host'] == 'review-one.invalid' else 1
        return httpx.Response(200, headers={'content-type': 'text/html; charset=utf-8'},
                              stream=httpx.ByteStream(excerpts[i].encode('utf-8')))

    async def extract(html, url):
        return html, '2026-11-20' if url == urls[0] else None

    pages = PageRetriever(settings.crawl, transport=httpx.MockTransport(page), resolver=frozen_resolver,
                          extractor=extract) if crawl else None
    app = create_app(settings, transport=httpx.MockTransport(provider), page_retriever=pages)
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': quote},
               'context': {'published_at_unix': video_time}}
    async with app.router.lifespan_context(app):
        result = valid(await send(app, request))
        if reference.startswith('on ') and mode == 'baseline':
            legacy = valid(await send(app, {**request, 'contract_version': '0.2.0-draft', 'context': None}))
            assert legacy['video_assessment']['label'] == label
            assert 'temporal_assessment' not in legacy['claims'][0]['evidence'][0]
    assert result['status'] == 'completed'
    assert result['video_assessment']['label'] == label
    first, second = result['claims'][0]['evidence']
    timing = first['temporal_assessment']
    assert timing['status'] == second['temporal_assessment']['status'] == expected
    assert timing['source_reviewed_on'] is None
    assert timing['source_published_on'] == ('2026-11-20' if crawl else '2026-11-19')
    assert first['date'] == '١٩ نوفمبر ٢٠٢٦'
    assert second['temporal_assessment']['source_published_on'] is None
    assert timing['evidence_retrieved_at'] == (first['document_retrieval']['retrieved_at'] if crawl else first['retrieved_at'])
    assert first['role'] == (direction if expected == 'aligned' else 'uncertain')
    if expected != 'aligned':
        assert result['claims'][0]['assessment']['label'] == 'inconclusive'
        assert any(reason['code'] == 'time_sensitive' for reason in result['video_assessment']['reasons'])


def test_export_adapter_uses_old_and_new_metadata_with_no_views_or_invented_values():
    item = {'video_id': REQ['video_id'], 'metadata': {'published_at': None, 'create_time': VIDEO_DATE},
            'transcript': {'text': ' '.join(['caption'] * 3000), 'language': 'en', 'source': 'native_captions'}}
    historical = convert([item])[0]
    assert historical['context']['published_at_unix'] == VIDEO_DATE
    assert historical['transcript']['completeness'] == 'truncated'
    assert len(historical['transcript']['text']) == 20000
    item['metadata'].update(published_at=VIDEO_DATE + 1, view_count=0, stats_captured_at=VIDEO_DATE * 1000)
    item['transcript']['text'] = 'Existing transcript.'
    modern = convert([item])[0]
    assert modern['context'] == {'description': '', 'published_at_unix': VIDEO_DATE + 1}
    assert modern['transcript']['completeness'] == 'unknown'
    undated = convert([item], version='0.2.0-draft')[0]
    assert undated['context'] == {'description': ''}
    for req in (historical, modern, undated):
        AnalyzeRequest.model_validate(req)


def test_the_extractors_resolved_dates_replace_phrase_parsing():
    from app.models import ClaimDraft
    from app.temporal import claim_period
    base = {key: value for key, value in synthetic_claim('Forces entered Gaza.').items()}
    spoken = {**base, 'time_reference': 'صباح تمنطعش نوفمبر', 'source_quote': 'صباح تمنطعش نوفمبر دخلت القوات'}
    assert claim_period(spoken, '2026-11-21T10:00:00+00:00') == (True, None)  # the old parser cannot read it
    scoped = {**spoken, 'time_scope': {'kind': 'event', 'start': '2026-11-18', 'end': '2026-11-18'}}
    assert claim_period(ClaimDraft.model_validate(scoped).model_dump(), None) == (True, (date(2026, 11, 18),) * 2)
    advert = {**spoken, 'time_reference': 'دلوقتي', 'time_scope': {'kind': 'timeless', 'start': None, 'end': None}}
    assert claim_period(advert, '2026-11-21T10:00:00+00:00') == (False, None)
    for bad in ({'kind': 'event', 'start': 'soon', 'end': None}, {'kind': 'event', 'start': '2026-11-20', 'end': '2026-11-01'}):
        assert ClaimDraft.model_validate({**spoken, 'time_scope': bad}).time_scope.kind == 'unresolved'
    for bad in ('yesterday', {'kind': 'someday'}, 5):
        assert ClaimDraft.model_validate({**spoken, 'time_scope': bad}).time_scope is None


@pytest.mark.parametrize('kind,reference,start,published_on,accepted', [
    ('event', '18 November 2026', None, None, True),
    ('event', 'November 2026', None, None, True),            # overlaps
    ('event', None, '2026-11-19', None, True),               # reported a day later
    ('event', None, '2026-11-10', '2026-11-19', False),      # a different event
    ('event', None, '2025-11-18', None, False),
    ('event', None, None, '2026-11-19', True),               # undated text, published after the event
    ('event', None, None, '2025-01-01', False),              # published before it could have happened
    ('event', None, None, None, False),                      # nothing ties it to the event
    ('ongoing', None, None, None, True),
    (None, 'November 2026', None, None, False),              # results without a scope keep the exact rule
])
def test_source_dates_exclude_only_real_conflicts(kind, reference, start, published_on, accepted):
    day = date(2026, 11, 18)
    source = {'snippet': f'Forces advanced, {reference or "officials said"}.', 'published_date': published_on}
    timing = assess_timing((day, day), reference, source, PUBLISHED, kind=kind, event_start=start, event_end=start)
    assert timing.counts is accepted


@pytest.mark.parametrize('claim,quote,kept', [
    ('The operation began on 18 November.', 'العملية بدات صباح تمنطعش نوفمبر', True),
    ('More than 2 million people were affected.', 'اكتر من مليونين واحد اتأثروا', True),
    ('It costs 25 dollars.', 'it costs twenty five dollars', True),
    ('It costs 25 dollars.', 'it costs thirty dollars', False),
    ('The price rose 30 percent.', 'السعر زاد', False),
])
def test_numbers_spoken_as_words_do_not_reject_the_claim(claim, quote, kept):
    from app.service import validate_extraction
    request = AnalyzeRequest.model_validate({**REQ, 'transcript': {**REQ['transcript'], 'text': quote}})
    raw = {**EXTRACT, 'claims': [{**EXTRACT['claims'][0], 'text': claim, 'source_quote': quote}]}
    result = validate_extraction(raw, request, 'a', 'gemini')
    assert bool(result.claims) is kept
    if not kept:
        assert result.rejected_claims[0].detail.startswith('number_not_in_quote') and result.rejected_claims[0].text == claim


@pytest.mark.parametrize('claim,quote,missing', [
    ('القهوة بتقلل امتصاص الحديد حوالي 40%', 'تقلل امتصاص الحديد بنحو 39%', set()),
    ('Coffee cuts absorption by 40%', 'absorption fell by 39%', {'40'}),          # stated as exact
    ('Coffee cuts absorption by about 40%', 'absorption fell by up to 90%', {'40'}),
    ('Coffee cuts absorption by about 40%', 'coffee cuts iron absorption', {'40'}),
    ('Coffee cuts absorption by about 40%', 'absorption measured over 40 days', set()),
    ('About 40% of 12 people', '39% of 30 people', {'12'}),
    ('3 to 7 beats faster', 'women were 4.4 bpm higher', set()),
    ('3 to 7 beats faster', 'women were 12 bpm higher', {'3', '7'}),
    ('3 to 7 beats faster', 'women tend to be higher', {'3', '7'}),
])
def test_numbers_match_exactly_unless_the_claim_is_approximate_or_a_range(claim, quote, missing):
    from app.grounding import unsupported_numbers
    assert unsupported_numbers(claim, quote) == missing


def test_a_nearly_exact_quote_is_anchored_to_the_real_transcript_words():
    from app.providers import _anchor
    text = 'يا جماعة صباح تمنطعش نوفمبر اعلن جيش الاحتلال بدء عملية عسكرية مركزة وسط قطاع غزة وبعدها حصل كلام تاني خالص'
    quote = 'صباح 18 نوفمبر اعلن جيش الاحتلال بدء عملية عسكرية مركزة وسط قطاع غزة'
    assert _anchor(text, quote, unique=True) == text[text.index('صباح'):text.index(' وبعدها')]
    assert _anchor(text, 'صباح 18 نوفمبر اعلن وزير الصحة افتتاح مستشفى جديد وسط مدينة القاهرة') is None
    assert _anchor(text, 'قطاع غزة الان') is None


@pytest.mark.parametrize('url,expected', [
    ('https://www.reuters.com/ar/world/UNYNFXQ3BY-2026-11-18/', '2026-11-18'),
    ('https://www.aljazeera.net/news/2026/5/30/title', '2026-05-30'),
    ('https://www.france24.com/ar/20261119-title', '2026-11-19'),
    ('https://example.com/id/20269999-x', None),
    ('https://example.com/page?date=2026-11-18', None),
    ('https://example.com/920261118/x', None),
    (None, None),
])
def test_news_urls_supply_a_publication_day(url, expected):
    from app.temporal import url_day
    assert url_day(url) == expected
