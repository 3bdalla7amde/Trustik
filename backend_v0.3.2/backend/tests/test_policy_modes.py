"""Offline policy regressions using scripted Gemini, search, and page responses."""
from functools import partial
from types import SimpleNamespace

import pytest

from app.config import CrawlSettings, Settings
from app.crawl import PageResult
from app.jobs import AnalysisJobs
from app.main import create_app
from app.models import AnalyzeRequest, DocumentRetrieval
from app.sources import SourceRegistry
import test_passage_checker as checker
from test_gemini_only import send, valid
from test_task1_contract import synthetic_claim


CLAIM = 'Salty water and fresh water do not mix in the sea.'
PAGE = 'Salty water and fresh water mix in the sea.'
SNIPPET = ('The daily mixing of fresh water and saltwater in estuaries leads to variable and '
           'dynamic chemical conditions, especially salinity.')
LIMITATION = "Claim labels are Gemini's unverified reading of search results."


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,stance,quote,label,citations', [
    ('strict', 'contradict', SNIPPET, 'contradicted', [0, 1]),
    ('strict', 'contradict', 'Absent from the snippet.', 'inconclusive', []),
    ('model', 'contradict', SNIPPET, 'contradicted', [0, 1]),
    ('model', 'contradict', 'Absent from the snippet.', 'contradicted', [0]),
    ('model', 'insufficient', SNIPPET, 'inconclusive', []),
    ('model', 'mixed', SNIPPET, 'mixed', []),
])
async def test_saltwater_passage_and_snippet(monkeypatch, mode, stance, quote, label, citations):
    for name, host, snippet, quoted in [('WHOI', 'whoi.edu', PAGE, PAGE), ('NOAA', 'noaa.gov', SNIPPET, quote)]:
        monkeypatch.setitem(checker.FIXTURE, name, {
            'title': name, 'link': f'https://{host}/fixture', 'snippet': snippet, 'quote': quoted,
        })

    async def get_page(url, *, deadline, stage_budget, trace=None, interested=lambda: True, **_):
        assert url == 'https://whoi.edu/fixture'
        return PageResult(DocumentRetrieval(status='retrieved', final_url=url), PAGE)

    crawl = CrawlSettings(enabled=True, pages_per_claim=1)
    retriever = SimpleNamespace(settings=crawl, get=get_page)
    monkeypatch.setattr(checker, 'create_app', partial(create_app, page_retriever=retriever))
    settings = checker.config(checking_mode='passage', crawl=crawl, policy_mode=mode,
                              source_registry=SourceRegistry(), source_verification_enabled=False)
    app, _ = checker.app_with_passages(settings, keys=('WHOI', 'NOAA'), roles=('contradicts', 'contradicts'),
                                       stance=stance, claim=synthetic_claim(CLAIM))
    output = valid(await send(app, checker.request(CLAIM)))
    assert output['status'] == 'completed'
    claim = output['claims'][0]
    whoi, noaa = claim['evidence']
    assert whoi['document_retrieval']['status'] == 'retrieved'
    assert (whoi['role'], whoi['model_origin_group'], whoi['passage_assessment']['quote_found_in_page']) == (
        'contradict', 1, True)
    assert noaa['document_retrieval']['status'] == 'not_selected'
    assert noaa['document_retrieval']['error_code'] == 'rank_or_claim_cap'
    assert noaa['role'] == ('contradict' if quote == SNIPPET else 'uncertain')
    assert noaa.get('model_origin_group') == (2 if quote == SNIPPET else None)
    assert noaa['passage_assessment']['stance'] == 'contradicts'
    assessment = claim['assessment']
    assert assessment['policy_trace']['policy_mode'] == mode
    assert assessment['label'] == label
    assert assessment['contradicting_evidence_ids'] == [claim['evidence'][i]['evidence_id'] for i in citations]
    assert (assessment['rule_version'] == 'v0.11-model-stance-policy') == (mode == 'model')
    assert (LIMITATION in output['video_assessment']['limitations']) == (mode == 'model')
    if label == 'contradicted':
        assert assessment['rationale'] == (
            "Gemini's reading of the retrieved sources. Not independently verified." if mode == 'model'
            else 'Direct contradicting evidence met the provisional source threshold.')
    assert (noaa['stance'], noaa['relevance']) == (
        ('contradict', 'relevant') if 1 in citations else ('unknown', 'partial'))


def test_policy_mode_environment_and_cache_key(monkeypatch):
    monkeypatch.setenv('TIKTRUST_MODE', 'mock')
    monkeypatch.setenv('POLICY_MODE', 'strict')
    payload = AnalyzeRequest.model_validate(checker.request())
    strict_key = AnalysisJobs(Settings.from_env()).key(payload, ())
    monkeypatch.setenv('POLICY_MODE', ' Model ')
    settings = Settings.from_env()
    assert settings.policy_mode == 'model'
    assert AnalysisJobs(settings).key(payload, ()) != strict_key
    monkeypatch.setenv('POLICY_MODE', 'bogus')
    with pytest.raises(ValueError, match='POLICY_MODE'):
        Settings.from_env()


@pytest.mark.asyncio
@pytest.mark.parametrize('match,assertion,expected', [
    ('direct', 'asserted_fact', 'supported'),
    ('related', 'asserted_fact', 'inconclusive'),
    ('absence_only', 'asserted_fact', 'inconclusive'),
    ('direct', 'quoted_or_rebutted', 'not_assessed'),
])
async def test_one_supporting_snippet_requires_direct_match_and_endorsement(match, assertion, expected):
    def review(result, contents, passage_mode):
        result['claim_results'][0].update(evidence_match=match, assertion_type=assertion)

    settings = checker.config(checking_mode='passage', source_registry=SourceRegistry(), policy_mode='model')
    app, _ = checker.app_with_passages(settings, keys=('minutes',), roles=('supports',), stance='support',
                                       change_review=review)
    output = valid(await send(app, checker.request()))
    claim = output['claims'][0]
    assessment = claim['assessment']
    assert assessment['label'] == expected
    expected_ids = [claim['evidence'][0]['evidence_id']] if expected == 'supported' else []
    assert assessment['supporting_evidence_ids'] == expected_ids
