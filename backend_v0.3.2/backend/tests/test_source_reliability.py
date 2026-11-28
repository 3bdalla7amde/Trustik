"""Synthetic proof and provenance fixtures for the source policy."""
import json
from datetime import datetime

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.jobs import AnalysisJobs
from app.models import AnalyzeRequest, Claim, Evidence, ExtractedClaim, FactCheck, PassageAssessment
from app.policy import assess_claim
from app.providers import ClaimReview, Interpretation, SourceAssessment
from app.sources import SourceRegistry, canonical_source_url, classify_sources, default_registry
from test_gemini_only import REQ, send, valid
from test_passage_checker import CLAIM, FIXTURE, app_with_passages, config, request
from test_task1_contract import synthetic_claim


TEXT = 'The council approved twelve appointments.'
QUOTE = 'Twelve appointments were approved.'
PRIMARY = 'https://records.council.invalid/minutes/23'


def extracted(text=TEXT, **changes):
    return ExtractedClaim.model_validate({
        **synthetic_claim(text, **changes), 'claim_id': 'c1', 'span': {'start_char': 0, 'end_char': len(text)},
    })


def evidence(url, ident, snippet=QUOTE, *, role='support', quote=None, origin=None, **changes):
    passage = PassageAssessment(
        stance={'support': 'supports', 'contradict': 'contradicts'}.get(role, role),
        quote=(quote or snippet) if role in {'support', 'contradict'} else None,
        scope='Synthetic scope.', qualifications=[], limitations=[],
    )
    return Evidence.model_validate({
        'evidence_id': ident, 'provider': 'serper_search', 'kind': 'grounded_source',
        'title': 'Synthetic document', 'url': url, 'publisher': 'An untrusted display name',
        'quote_or_summary': snippet, 'passage_assessment': passage, 'role': role,
        'model_origin_group': origin, **changes,
    })


def registered(url, publisher, origin, **changes):
    return {
        'url': url, 'publisher_id': publisher, 'originating_report_id': origin,
        'verification_reference': 'https://registry.invalid/source-verification', **changes,
    }


def decide(sources, registry, *, claim=None, stance='support', reputable_sites=(), source_verification_enabled=True):
    sources = list(sources)
    claim = claim or extracted()
    output = Claim(claim_id=claim.claim_id, text=claim.text, fact_check=FactCheck(state='not_attempted'), evidence=sources)
    review = ClaimReview(
        Interpretation(stance, 'Synthetic assessment.', tuple(range(1, len(sources) + 1))), 'asserted_fact', 'direct',
        tuple(SourceAssessment(index, item.role, item.model_origin_group, item.passage_assessment)
              for index, item in enumerate(sources, 1)),
    )
    assessment = assess_claim(output, claim, review, reputable_sites=reputable_sites, source_registry=registry,
                              source_verification_enabled=source_verification_enabled)
    return assessment, output.evidence


def test_url_canonicalization_preserves_non_tracking_parameters():
    assert canonical_source_url('https://News.Example:443/story?id=4&utm_source=x&id=5#top') == (
        'https://news.example/story?id=4&id=5')
    assert canonical_source_url('https://news.example/story?id=5&id=4') != canonical_source_url(
        'https://news.example/story?id=4&id=5')
    assert canonical_source_url('https://news.example@other.example/story') is None
    assert canonical_source_url('https://news.example:8443/story') is None
    assert canonical_source_url('http://news.example/story') is None


def primary_registry(stance='supports', **scope_changes):
    approval = {'text': TEXT, 'stance': stance, 'quote': QUOTE, **scope_changes}
    return SourceRegistry.model_validate({'reports': [
        registered(PRIMARY, 'council-clerk', 'council-minutes-23', primary_kind='official_record',
                   published_on='2026-11-19', primary_claims=[approval]),
    ]})


@pytest.mark.parametrize('stance,label', [('support', 'supported'), ('contradict', 'contradicted')])
def test_one_registered_primary_record_can_settle_its_exact_reviewed_claim(stance, label):
    registry = primary_registry('supports' if stance == 'support' else 'contradicts')
    result, sources = decide([evidence(PRIMARY + '?utm_campaign=ref', 'a', role=stance)], registry, stance=stance)
    source = sources[0].source_provenance
    assert result.label == label
    assert result.policy_trace.primary_record_ids == ['a']
    assert source.tier == 'tier_2' and source.publisher_id == 'council-clerk'
    assert source.canonical_url == PRIMARY
    assert source.authentication_rule == 'registered_primary_url'
    assert source.primary_acceptance_rule == 'registered_official_record'
    assert source.verification_reference == 'https://registry.invalid/source-verification'
    assert source.registered_publication_date == '2026-11-19'


def test_originating_publication_requires_its_reviewed_excerpt_and_time_scope():
    registry = SourceRegistry.model_validate({'reports': [
        registered(PRIMARY, 'originating-journal', 'original-23', primary_kind='originating_publication',
                   primary_claims=[{'text': TEXT, 'stance': 'supports', 'quote': QUOTE, 'time_reference': '2025'}]),
    ]})
    claim = extracted(time_reference='2025')
    actual, sources = decide([evidence(PRIMARY, 'a')], registry, claim=claim)
    assert actual.label == 'supported'
    assert sources[0].source_provenance.primary_acceptance_rule == 'registered_originating_publication'
    unrelated = extracted('The council approved thirty appointments.', time_reference='2025')
    for candidate, item in [
        (unrelated, evidence(PRIMARY, 'a')),
        (extracted(time_reference='2024'), evidence(PRIMARY, 'a')),
        (claim, evidence(PRIMARY, 'a', snippet='The council met.', quote='The council met.')),
        (claim, evidence(PRIMARY, 'a', role='background')),
    ]:
        result, sources = decide([item], registry, claim=candidate)
        assert result.label == 'inconclusive'
        assert sources[0].source_provenance.tier == 'tier_2'
        assert sources[0].source_provenance.primary_claim_match is False


@pytest.mark.parametrize('url', [
    'https://records.council.invalid.fake/minutes/23',
    'https://login.records.council.invalid/minutes/23',
    'https://records.council.invalid/minutes/24',
    'https://council-research.gov/minutes/23',
    'https://university-looking.edu/minutes/23',
    'https://fulⅼfact.org/minutes/23',
])
def test_official_looking_urls_and_copied_publisher_names_stay_unverified(url):
    result, sources = decide([evidence(url, 'a', publisher='council-clerk', role='contradict')],
                             primary_registry(), stance='contradict')
    assert result.label == 'inconclusive'
    assert result.contradicting_evidence_ids == []
    assert result.policy_trace.direct_contradiction_ids == []
    assert sources[0].source_provenance.tier == 'unverified'
    assert sources[0].source_provenance.publisher_id is None
    assert sources[0].source_provenance.independence_state == 'unknown'


def test_allowlist_does_not_itself_prove_independent_reporting():
    registry = default_registry(('reuters.com', 'apnews.com'))
    sources = [
        evidence('https://www.reuters.com/a', 'a', 'A wire dispatch with one account.', origin=1),
        evidence('https://apnews.com/b', 'b', 'A news report stating another account.', origin=2),
    ]
    result, classified = decide(sources, registry)
    assert result.label == 'inconclusive'
    assert all(source.source_provenance.tier == 'tier_1' for source in classified)
    assert all(source.source_provenance.independence_state == 'unknown' for source in classified)


def test_existing_reputable_factcheck_gate_requires_an_exact_allowlisted_host():
    registry = default_registry(('fullfact.org',))
    for url, expected in [('https://www.fullfact.org/review', 'supported'),
                          ('https://random.fullfact.org/review', 'inconclusive'),
                          ('https://fullfact.org.other.example/review', 'inconclusive')]:
        source = evidence(url, 'review', provider='google_factcheck', kind='published_review', original_rating='Correct')
        actual, _ = decide([source], registry, reputable_sites=('fullfact.org',))
        assert actual.label == expected


def test_bypass_uses_corroboration_for_reviews_and_keeps_strict_diagnostics():
    registry = default_registry(('fullfact.org',))
    known = evidence('https://www.fullfact.org/review', 'a', 'The clerk published twelve approvals.', origin=1,
                     provider='google_factcheck', kind='published_review', original_rating='Correct')
    unknown = evidence('https://independent.example/review', 'b', 'A second count found twelve confirmations.', origin=2,
                       provider='google_factcheck', kind='published_review', original_rating='True')
    one, _ = decide([known], registry, reputable_sites=('fullfact.org',), source_verification_enabled=False)
    assert one.label == 'inconclusive'
    assert one.policy_trace.reputable_review_ids == ['a']
    both, sources = decide([known, unknown], registry, reputable_sites=('fullfact.org',),
                           source_verification_enabled=False)
    assert both.label == 'supported'
    assert both.supporting_evidence_ids == ['a', 'b']
    assert sources[1].source_provenance.tier == 'unverified'


@pytest.mark.parametrize('case,reason', [
    ('same-origin', 'same_reviewed_report'),
    ('syndicated', 'shared_syndication_attribution'),
    ('near-copy', 'matching_passages'),
])
@pytest.mark.parametrize('enabled', [True, False])
def test_copies_do_not_fill_a_two_source_threshold(case, reason, enabled):
    left, right = 'https://a.example/one', 'https://b.example/two'
    captions = ['Completely separate first excerpt.', 'A different second report is supplied.']
    if case == 'syndicated':
        captions = ['Originally published by Reuters. Text from the first copy.',
                    'Republished from Reuters. Another description of the dispatch.']
    if case == 'near-copy':
        captions = [
            'The council met in public on Monday and confirmed the appointments after the budget vote.',
            'The council met in public on Monday and announced the appointments after the budget vote.',
        ]
    registry = SourceRegistry.model_validate({
        'trusted_hosts': {'a.example': 'a', 'b.example': 'b'},
        'reports': [registered(left, 'a', 'wire-1'), registered(right, 'b', 'wire-1' if case == 'same-origin' else 'wire-2')],
    })
    rows = [evidence(left, 'a', captions[0], origin=1),
            evidence(right, 'b', captions[1], origin=2)]
    result, sources = decide(rows, registry, source_verification_enabled=enabled)
    provenance = [source.source_provenance for source in sources]
    assert result.label == 'inconclusive' and not result.policy_trace.independent_web_threshold_met
    assert provenance[0].independence_group == provenance[1].independence_group
    assert reason in provenance[0].independence_reasons
    assert provenance[0].independence_state == ('reviewed_origin' if case == 'same-origin' else 'conflicting_origins')


def test_agreeing_publishers_stay_separate_when_the_model_calls_them_one_origin():
    rows = [evidence('https://a.example/one', 'a', 'Completely separate first excerpt.', origin=1),
            evidence('https://b.example/two', 'b', 'A different second report is supplied.', origin=1)]
    result, sources = decide(rows, SourceRegistry(), source_verification_enabled=False)
    assert result.label == 'supported' and result.supporting_evidence_ids == ['a', 'b']
    assert [source.source_provenance.independence_group for source in sources] == [None, None]
    same_page = [evidence('https://a.example/one', 'a', 'Completely separate first excerpt.'),
                 evidence('https://a.example/one?utm_source=x', 'b', 'A different second report is supplied.')]
    assert decide(same_page, SourceRegistry(), source_verification_enabled=False)[0].label == 'inconclusive'


def test_tracking_versions_share_a_source_id_and_a_report_group():
    canonical = 'https://a.example/one'
    registry = SourceRegistry.model_validate({
        'trusted_hosts': {'a.example': 'a'}, 'reports': [registered(canonical, 'a', 'report-1')],
    })
    rows = [evidence(canonical, 'a', 'One excerpt.'), evidence(canonical + '?utm_source=b#summary', 'b', 'Other wording.')]
    result, sources = decide(rows, registry)
    assert result.label == 'inconclusive'
    first, second = [source.source_provenance for source in sources]
    assert first.source_id == second.source_id and first.independence_group == second.independence_group
    assert 'same_canonical_url' in second.independence_reasons


def test_reviewed_independent_origins_count_only_for_distinct_publishers_and_are_deterministic():
    first, second = 'https://original-a.example/entry', 'https://other-site.example/record'
    rows = [evidence(first, 'a', 'The council approved its slate per the clerk record.'),
            evidence(second, 'b', 'Twelve confirmations are listed in the separate vote register.')]
    for second_publisher in ('owner-a', 'owner-b'):
        registry = SourceRegistry.model_validate({
            'trusted_hosts': {'original-a.example': 'owner-a', 'other-site.example': second_publisher},
            'reports': [registered(first, 'owner-a', 'origin-a'), registered(second, second_publisher, 'origin-b')],
        })
        result, sources = decide(rows, registry)
        reverse, other_sources = decide(reversed(rows), registry)
        assert result.model_dump() == reverse.model_dump()
        assert [e.source_provenance for e in sources] == [e.source_provenance for e in reversed(other_sources)]
        assert result.label == ('supported' if second_publisher == 'owner-b' else 'inconclusive')


@pytest.mark.asyncio
async def test_same_unverified_passages_keep_baseline_runnable_and_are_context_only_in_passage_mode():
    results = {}
    for mode in ('baseline', 'passage'):
        app, _ = app_with_passages(config(checking_mode=mode, source_registry=SourceRegistry()),
                                   keys=('register', 'observer'), roles=('contradicts', 'contradicts'), stance='contradict')
        results[mode] = valid(await send(app, request()))
    assert results['baseline']['video_assessment']['label'] == 'misinformation'
    assert results['passage']['video_assessment']['label'] == 'unverified'
    sources = results['passage']['claims'][0]['evidence']
    assert all(source['source_provenance']['tier'] == 'unverified' for source in sources)
    assert all(datetime.fromisoformat(source['retrieved_at']).tzinfo for source in sources)
    assert all(source['date'] for source in sources)
    assert all(source['stance'] == 'unknown' and source['passage_assessment']['stance'] == 'contradicts'
               for source in sources)
    assert results['passage']['claims'][0]['assessment']['contradicting_evidence_ids'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize('keys,roles,stance,label', [
    (('minutes', 'monitor'), ('supports', 'supports'), 'support', 'trusted'),
    (('register', 'observer'), ('contradicts', 'contradicts'), 'contradict', 'misinformation'),
    (('background', 'irrelevant'), ('background', 'irrelevant'), 'support', 'unverified'),
    (('minutes',), ('supports',), 'support', 'unverified'),
])
async def test_source_verification_flag_changes_eligibility_only(enabled, keys, roles, stance, label):
    settings = config(checking_mode='passage', source_registry=SourceRegistry(), source_verification_enabled=enabled)
    app, calls = app_with_passages(settings, keys=keys, roles=roles, stance=stance)
    output = valid(await send(app, request()))
    expected = 'unverified' if enabled else label
    assert output['status'] == 'completed'
    assert output['video_assessment']['label'] == expected
    claim = output['claims'][0]
    trace = claim['assessment']['policy_trace']
    assert trace['source_verification_enabled'] is enabled
    assert all(e['source_provenance']['tier'] == 'unverified' for e in claim['evidence'])
    assert all(e['source_verified'] is False and e['source_class'] == 'unknown' for e in claim['evidence'])
    assert [e['passage_assessment']['stance'] for e in claim['evidence']] == list(roles)
    assert [phase for phase, _ in calls] == ['extraction', 'search', 'checking']


def test_source_verification_environment_and_cache_partition(monkeypatch):
    monkeypatch.setenv('TIKTRUST_MODE', 'mock')
    req = AnalyzeRequest.model_validate(REQ)
    for mode in ('baseline', 'passage'):
        monkeypatch.setenv('CHECKING_MODE', mode)
        monkeypatch.setenv('SOURCE_VERIFICATION_ENABLED', 'false')
        bypass = Settings.from_env()
        monkeypatch.setenv('SOURCE_VERIFICATION_ENABLED', 'true')
        strict = Settings.from_env()
        assert not bypass.source_verification_enabled and strict.source_verification_enabled
        assert AnalysisJobs(bypass).key(req, ()) != AnalysisJobs(strict).key(req, ())


@pytest.mark.asyncio
async def test_primary_scope_is_enforced_through_the_passage_checker():
    primary = FIXTURE['minutes']
    registry = SourceRegistry.model_validate({'reports': [
        registered(primary['link'], 'council', 'original-minutes', primary_kind='official_record',
                   primary_claims=[{'text': CLAIM, 'stance': 'supports', 'quote': primary['quote']}]),
    ]})
    app, _ = app_with_passages(config(checking_mode='passage', source_registry=registry),
                               keys=('minutes',), roles=('supports',), stance='support')
    response = valid(await send(app, request()))
    source = response['claims'][0]['evidence'][0]['source_provenance']
    assert source['tier'] == 'tier_2' and source['primary_claim_match'] is True
    assert response['video_assessment']['label'] == 'trusted'


def test_registry_load_and_cache_key_change_with_reviewed_settings(monkeypatch, tmp_path):
    path = tmp_path / 'registry.json'
    path.write_text(json.dumps(primary_registry().model_dump(mode='json')), encoding='utf-8')
    monkeypatch.setenv('CHECKING_MODE', 'passage')
    monkeypatch.setenv('SOURCE_REGISTRY_FILE', str(path))
    monkeypatch.setenv('TIKTRUST_MODE', 'mock')
    assert Settings.from_env().source_registry.by_url[PRIMARY].publisher_id == 'council-clerk'
    req = AnalyzeRequest.model_validate(REQ)
    first = AnalysisJobs(config(checking_mode='passage', source_registry=primary_registry())).key(req, ())
    second = AnalysisJobs(config(checking_mode='passage', source_registry=SourceRegistry())).key(req, ())
    assert first != second
    with pytest.raises(ValidationError, match='distinct canonical URLs'):
        SourceRegistry.model_validate({'reports': [registered(PRIMARY, 'a', 'x'),
                                                   registered(PRIMARY + '?utm_source=x', 'a', 'x')]})
    with pytest.raises(ValidationError, match='resolved year or ISO date'):
        primary_registry(time_reference='last year')
