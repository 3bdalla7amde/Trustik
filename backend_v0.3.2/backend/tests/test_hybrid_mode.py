"""Hybrid retrieval: snippets first, pages only for claims that are hard to settle from snippets."""
import time
from types import SimpleNamespace as NS

import httpx
import pytest

from app.config import CrawlSettings, Settings
from app.crawl import PageRetriever, needs_pages, rank_hybrid_pages
from app.policy import _independent_web_sources, main_claim_ids
from app.sources import is_social_url
from test_gemini_only import EXTRACT, REQ, context_reply
from test_task1_contract import run_synthetic, synthetic_claim

WORDS = 'The council approved the plant after a long public review of the budget. ' * 20


def claim(text, alt=None):
    return NS(text=text, search_query_alt=alt)


def rows(*items):
    return [{'id': i, 'url': url, 'title': title, 'snippet': snippet} for i, (url, title, snippet) in enumerate(items, 1)]


SHORT = claim('Morgan Housel wrote The Psychology of Money')
CLEAR = rows(*((f'https://site{i}.com/a', 'The Psychology of Money', 'A book Morgan Housel wrote in 2020.') for i in range(3)))


def test_difficulty_decides_whether_pages_are_opened():
    assert needs_pages(SHORT, CLEAR, True)                 # a central claim always opens pages (policy needs one)
    assert not needs_pages(SHORT, CLEAR, False)            # a short secondary claim settles on snippets
    assert not needs_pages(SHORT, [], False)               # a small short claim never costs a fetch
    long = claim('The ministry delayed the third desert railway tunnel project after engineers found serious cracks '
                 'because flooding damaged 12 of 40 support columns')
    assert needs_pages(long, CLEAR, True) and needs_pages(long, [], False)
    arabic = claim('الهيئة تمنع الشركات المرخصة')
    found = rows(*((f'https://s{i}.com/a', 'قرار', 'منعت: الهيئة تمنع الشركات والمرخصة من الايصالات') for i in range(3)))
    assert not needs_pages(arabic, found, False)           # attached Arabic prefixes do not hide a match


def test_pages_are_ranked_on_rare_details_one_per_site():
    sources = rows(
        ('https://a.com/1', 'Egypt news', 'General Egypt energy plans and projects'),
        ('https://b.com/1', 'Egypt', 'Rosatom floating plant of 110 megawatts in Egypt ...'),
        ('https://b.com/2', 'Egypt', 'Rosatom floating plant of 110 megawatts in Egypt'),
        ('https://www.linkedin.com/x', 'Rosatom', 'Rosatom floating plant of 110 megawatts in Egypt'),
        ('https://c.com/1', 'Cooking', 'Recipes for summer'))
    excluded = {}
    ranked = rank_hybrid_pages(sources, claim('Egypt studies a Rosatom floating plant of 110 megawatts'), 2, excluded)
    assert ranked == [1]
    assert excluded == {0: 'insufficient_term_match', 3: 'social_domain', 4: 'insufficient_term_match', 2: 'same_site'}


def test_paraphrased_results_keep_the_search_order():
    sources = rows(('https://a.com/1', 'Alpha', 'beta'), ('https://b.com/1', 'Gamma', 'delta'))
    assert rank_hybrid_pages(sources, claim('Egypt studies a Rosatom plant'), 2, {}) == [0, 1]


@pytest.mark.parametrize('failed,opened', [(0, 2), (1, 3)])
@pytest.mark.asyncio
async def test_two_pages_are_opened_and_a_spare_only_replaces_a_failure(failed, opened):
    from app.crawl import PageResult, enrich_sources
    from app.models import DocumentRetrieval, Evidence
    calls = []

    class Pages:
        settings = CrawlSettings(hybrid=True, pages_per_claim=2)

        async def get(self, url, **_):
            calls.append(url)
            bad = len(calls) <= failed
            return PageResult(DocumentRetrieval(status='blocked' if bad else 'retrieved', final_url=url),
                              None if bad else WORDS)

    sources = rows(*((f'https://s{i}.com/a', 'Council plant', 'The council approved the plant') for i in range(4)))
    evidence = [Evidence(evidence_id=f'e{i}', provider='serper_search', kind='grounded_source', title='t',
                         url=row['url'], publisher='p', role='uncertain', relevance='partial', stance='unknown')
                for i, row in enumerate(sources)]
    item = NS(text='The council approved the plant because of the review', search_query='council plant',
              search_query_alt=None, search_terms='council plant', domain='health', claim_id='c', importance='central',
              time_reference=None, time_scope=None)
    await enrich_sources(Pages(), sources, evidence, item, None, time.perf_counter() + 5, minimum=2, prefer_known=False)
    assert len(calls) == opened
    assert all(entry.document_retrieval for entry in evidence)


@pytest.mark.parametrize('url,excluded', [
    ('https://sa.linkedin.com/x', True), ('https://t.me/s/x', True), ('https://a.substack.com/p', True),
    ('https://translate.google.iq/', True), ('https://www.google.com/goto?url=x', True),
    ('https://it.scribd.com/d', True), ('https://nature.com/x', False), ('https://scholar.google.com/x', False),
])
def test_social_and_junk_sites_are_not_sources(url, excluded):
    assert is_social_url(url) is excluded


async def resolve(*_):
    return ['93.184.216.34']


@pytest.mark.asyncio
@pytest.mark.parametrize('status,extractor,hosts', [
    (200, 'jina_reader', ['r.jina.ai']),
    (429, 'stub', ['r.jina.ai', 'news.example']),
])
async def test_jina_first_then_the_direct_download(status, extractor, hosts):
    seen = []

    def handler(request):
        seen.append(request.url.host if request.url.host == 'r.jina.ai' else request.headers['host'])
        if request.url.host == 'r.jina.ai':
            return httpx.Response(status, json={'data': {'content': WORDS, 'publishedTime': '2026-11-20T10:00:00Z'}})
        return httpx.Response(200, headers={'content-type': 'text/html'}, stream=httpx.ByteStream(WORDS.encode()))

    async def extract(html, url):
        return html, None, 'stub'

    retriever = PageRetriever(CrawlSettings(hybrid=True, jina_enabled=True), resolver=resolve,
                              transport=httpx.MockTransport(handler), extractor=extract)
    try:
        result = await retriever.get('https://news.example/a', deadline=time.perf_counter() + 5)
        assert result.retrieval.status == 'retrieved' and result.retrieval.extractor == extractor and seen == hosts
        if status == 200:
            assert result.retrieval.published_on == '2026-11-20'
        else:  # a spent allowance is not asked again for a while
            await retriever.get('https://news.example/b', deadline=time.perf_counter() + 5)
            assert seen.count('r.jina.ai') == 1
    finally:
        await retriever.close()


def test_an_opened_page_quoted_from_its_snippet_counts_as_a_snippet():
    def source(name, in_page):
        return name, name, name, NS(document_retrieval=NS(status='retrieved'), source_provenance=NS(publisher_id=None),
                                    passage_assessment=NS(quote_found_in_page=in_page))
    snippets = [source('a.org', False), source('b.org', False)]
    assert not _independent_web_sources(snippets, 2, require_retrieved=True)
    assert _independent_web_sources([source('a.org', True), snippets[1]], 2, require_retrieved=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('cap,third,badge', [
    (0, 'insufficient', 'none'),            # no cap: every central claim must be confirmed
    (2, 'insufficient', 'trusted'),
    (1, 'insufficient', 'trusted'),
    (2, 'contradict', 'misinformation'),    # a refuted central claim still counts
])
async def test_main_claim_cap_only_forgives_unconfirmed_claims(cap, third, badge, monkeypatch):
    import test_task1_contract as helper
    original = helper.cfg
    monkeypatch.setattr(helper, 'cfg', lambda *a, **k: original(*a, **{**k, 'main_claim_cap': cap}))
    texts = [REQ['transcript']['text'], 'The bank opened a branch.', 'The mayor cut a ribbon.']

    def evaluate(prompt):
        result = context_reply(prompt)
        last = result['claim_results'][2]
        if third == 'insufficient':
            last.update(stance=third, rationale_stance=third, evidence_match='none', source_assessments=[])
        else:
            last.update(next(item for item in context_reply(prompt, stance=third)['claim_results']
                             if item['claim_id'] == last['claim_id']))
        return result

    output, _ = await run_synthetic({**EXTRACT, 'claims': [synthetic_claim(text) for text in texts]},
                                    ' '.join(texts), evaluate)
    assert output['video_assessment']['badge'] == badge


def test_settings_come_from_the_environment():
    env = {'RETRIEVAL_MODE': 'hybrid', 'MAIN_CLAIM_CAP': '3'}
    crawl = CrawlSettings.from_env(lambda key, default='': env.get(key, default))
    assert crawl.hybrid and crawl.extractor == 'auto'  # Crawl4AI fallback kept in hybrid (owner 2026-11-27)
    assert Settings(crawl=crawl).retrieval_mode == 'hybrid' and Settings().main_claim_cap == 0
    with pytest.raises(ValueError):
        Settings(main_claim_cap=6)
    with pytest.raises(ValueError):
        CrawlSettings.from_env(lambda key, default='': {'RETRIEVAL_MODE': 'x'}.get(key, default))
    extraction = NS(claims=[NS(claim_id=i, importance=kind) for i, kind in (('a', 'central'), ('b', 'central'), ('c', 'secondary'))])
    assert main_claim_ids(extraction, 1) == ['a'] and main_claim_ids(extraction) == ['a', 'b']
