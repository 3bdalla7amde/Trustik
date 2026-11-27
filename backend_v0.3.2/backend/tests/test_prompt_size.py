from dataclasses import replace
import json

import httpx
import pytest

from app.crawl import evidence_excerpt, quote_normalization, relevant_passage
from app.providers import _compact_evidence, _note_prompt_sizes
from app.telemetry import model_call_context

CLAIM = 'Saltwater and freshwater mix daily in estuaries in 2024'
FILLER = ['Unrelated sentence about sports results and weather today in the city.'] * 30


def doc(*relevant, gap=FILLER):
    return '\n'.join([*gap, relevant[0], *gap, *relevant[1:], *gap])


def test_short_document_is_unchanged():
    assert relevant_passage('Short page.', CLAIM, 500) == 'Short page.'


def test_relevant_paragraphs_far_apart_are_both_kept_in_order_within_budget():
    first = 'Saltwater and freshwater mix in estuaries every day.'
    second = 'Scientists measured the 2024 mixing of saltwater and freshwater in estuaries.'
    out = relevant_passage(doc(first, second), CLAIM, 400)
    assert len(out) <= 400 and out.index(first) < out.index(second)
    assert out.count('sports results') <= 1  # filler is dropped, not kept as context


def test_numbers_outrank_plain_overlap():
    plain = 'Estuaries are places where rivers meet the sea, a general description of estuaries.'
    exact = 'In 2024 saltwater and freshwater mix daily.'
    out = relevant_passage(doc(plain, exact, gap=['filler words here']), CLAIM, len(exact) + 5)
    assert out.strip().endswith(exact) or exact in out


def test_huge_single_paragraph_and_no_match_fall_back_to_a_window():
    big = 'saltwater ' * 600
    assert len(relevant_passage(big, CLAIM, 500)) <= 500
    assert len(relevant_passage('\n'.join(['nothing relevant here at all'] * 200), CLAIM, 500)) <= 500


def test_arabic_paragraphs_are_ranked():
    claim = 'يختلط الماء العذب بالماء المالح في المصبات'
    rows = ['فقرة غير مرتبطة بالموضوع إطلاقا'] * 40 + ['يختلط الماء العذب بالماء المالح في المصبات يوميا'] + ['فقرة غير مرتبطة'] * 40
    assert 'يختلط الماء العذب' in relevant_passage('\n'.join(rows), claim, 150)


def test_prompt_sizes_are_noted_on_the_model_call():
    context = {}
    token = model_call_context.set(context)
    try:
        claims = [{'sources': [{'snippet': 'abc', 'retrieved_page_content': 'x' * 10}, {'search_snippet': 'de'}]}]
        _note_prompt_sizes('I' * 100 + 'P' * 50, 'P' * 50, 'tt', claims)
    finally:
        model_call_context.reset(token)
    sizes = context['prompt_chars']
    assert sizes['instructions'] == 100 and sizes['transcript'] == 2 and sizes['snippets'] == 5
    assert sizes['pages'] == 10 and sizes['sources'] == 2 and sizes['claims_and_other'] == 33
    _note_prompt_sizes('x', 'x', '', [])  # no active model call: must not raise


def page(*relevant):
    filler = ['The site menu lists sports results. The weather today is mild. Read our cookie notice.'] * 25
    return '\n'.join([*filler, *relevant, *filler])


def test_excerpt_keeps_only_the_evidence_and_its_qualification():
    fact = 'Saltwater and freshwater mix daily in estuaries.'
    caveat = 'However, the effect was not seen during the 2024 drought.'
    document = page('Researchers visited the coast. ' + fact + ' ' + caveat + ' Lunch was served afterwards.')
    out = evidence_excerpt(document, CLAIM, 900)
    assert fact + ' ' + caveat in out and len(out) < 400 and out.count('cookie notice') <= 1
    assert quote_normalization(fact, out) == 'literal'
    assert all(piece in document for piece in out.split('\n'))


def test_excerpt_collects_distant_passages_in_order_within_the_limit():
    first, second = 'Saltwater and freshwater mix in estuaries.', 'In 2024 saltwater and freshwater mixed daily.'
    out = evidence_excerpt(page(first, *(['Opening hours are posted.'] * 20), second), CLAIM, 600)
    assert out.index(first) < out.index(second) and len(out) <= 600


def test_search_snippet_locates_evidence_in_another_language():
    evidence = 'Black tea with a meal lowers iron absorption by 60 to 90 percent.'
    document = page('An introduction to hot drinks.', evidence)
    claim = 'شرب الشاي مع الأكل بيقلل امتصاص الحديد'
    assert evidence not in evidence_excerpt(document, claim, 600)
    assert evidence in evidence_excerpt(document, claim, 600, snippet='tea with a meal lowers iron absorption ...')


def test_arabic_prefixes_and_unpunctuated_text_still_match():
    claim = 'القهوة تقلل امتصاص الحديد'
    body = 'كلام عام ' * 120 + 'وبالقهوة يقل امتصاص للحديد بعد الاكل مباشرة ' + 'كلام عام ' * 120
    out = evidence_excerpt(body, claim, 600)
    assert 'امتصاص للحديد' in out and len(out) <= 600
    assert len(evidence_excerpt('x' * 5000, claim, 600)) <= 600


def test_heavy_bookkeeping_is_not_sent_to_the_model_but_stays_in_the_record():
    url = 'https://news.example/' + '%D8%A7' * 60
    claims = [{'claim_id': 'c1', 'time_scope': {'kind': 'timeless'}, 'sources': [
        {'id': 1, 'host': 'news.example', 'url': url, 'evidence_retrieved_at': 'x', 'search_snippet': 's', 'title': 't' * 300}]}]
    wire = _compact_evidence(claims)[0]
    assert wire['sources'] == [{'id': 1, 'host': 'news.example', 'search_snippet': 's', 'title': 't' * 120}]
    assert 'time_scope' not in wire and claims[0]['sources'][0]['url'] == url


def test_source_cap_keeps_reviews_fetched_pages_and_distinct_sites():
    from types import SimpleNamespace
    from app.service import best_sources
    def item(host, snippet='other text', fetched=False, **extra):
        return ({'id': 0, 'url': f'https://{host}/{snippet[:3]}', 'title': '', 'search_snippet': snippet, **extra},
                SimpleNamespace(document_retrieval=SimpleNamespace(status='retrieved') if fetched else None))
    pairs = [item('weak.example'), item('a.example', 'coffee iron absorption'), item('a.example', 'coffee iron'),
             item('b.example', fetched=True), item('c.example', 'coffee'), item('review.example', review_date=None)]
    sources, evidence = map(list, zip(*pairs))
    assert best_sources(sources, evidence, 'coffee iron absorption', 4) == [1, 3, 4, 5]
    assert best_sources(sources, evidence, 'coffee iron absorption', 6) == [0, 1, 2, 3, 4, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize('domain,expected', [('health', 8), ('politics', 5)])
async def test_health_videos_keep_more_sources(domain, expected):
    from app.main import create_app
    from test_gemini_only import EXTRACT, cfg, context_reply, response, send, valid
    extract = {**EXTRACT, 'domains': [domain], 'claims': [{**EXTRACT['claims'][0], 'domain': domain}]}

    def handler(req):
        if req.url.host == 'google.serper.dev':
            kind = 'p' if req.url.path == '/scholar' else 'w'
            return httpx.Response(200, json={'organic': [
                {'link': f'https://{kind}{i}.example/a', 'title': 'Report', 'snippet': f'Prevalence rose by 20 percent, {kind}{i}.'}
                for i in range(5)]})
        prompt = json.loads(req.content)['contents'][0]['parts'][0]['text']
        reply = extract if 'claim-extraction stage' in prompt else context_reply(prompt)
        return httpx.Response(200, json=response(json.dumps(reply)))

    settings = cfg('live', gemini_api_key='k', serper_api_key='s', scholar_enabled=True)
    app = create_app(replace(settings, max_sources_per_health_claim=6), transport=httpx.MockTransport(handler))
    output = valid(await send(app))
    # Five web results plus two papers for health: the wider cap keeps 6 of 7, the normal one 5.
    assert len(output['claims'][0]['evidence']) == (6 if domain == 'health' else 5)
    assert getattr(settings, 'max_sources_per_health_claim' if domain == 'health' else 'max_sources_per_claim') == expected


STRUCTURED = ('Iron study\nAuthors and affiliations listed here.\nAbstract\nBACKGROUND: Coffee is common. METHODS: We fed 37 people. '
              'RESULTS: Iron absorption fell by 39% with coffee and by 64% with tea. '
              'CONCLUSIONS: Coffee with a meal lowers iron absorption. Coffee an hour before has no effect.\n'
              + 'Introduction text that is long and unrelated to the topic of interest here.\n' * 40
              + 'Conclusion\nThe body conclusion differs in wording from the abstract.')


def test_research_pages_add_their_results_and_conclusion():
    from app.crawl import page_evidence, research_summary
    url = 'https://pubmed.ncbi.nlm.nih.gov/1/'
    results, conclusion = research_summary(STRUCTURED, url)
    assert results.startswith('Iron absorption fell by 39%') and conclusion.startswith('Coffee with a meal lowers')
    out = page_evidence(STRUCTURED, 'people common', 600, url)
    assert conclusion in out and all(piece in STRUCTURED for piece in out.split('\n'))
    assert research_summary(STRUCTURED, 'https://news.example/story') == []          # news pages are unchanged
    assert research_summary(STRUCTURED + '\ndoi: 10.1234/abc', 'https://small-journal.example/a')  # journal by its DOI
    assert len(page_evidence(STRUCTURED, 'coffee', 600, url)) <= 600 + 2 * 281


def test_unstructured_pubmed_and_flattened_full_text():
    from app.crawl import research_summary
    plain = ('1. J Nutr. 2001.\nTitle here.\n' + 'We studied many things in detail over time. ' * 12
             + 'These findings show that tea lowers iron absorption in adults eating plant meals every day of the week.')
    assert 'tea lowers iron absorption' in research_summary(plain, 'https://pubmed.ncbi.nlm.nih.gov/2/')[-1]
    flat = 'Title Abstract Background We asked. Results Heart mass was 26% greater in men. Conclusion Men have heavier hearts. Introduction More.'
    assert research_summary(flat, 'https://pmc.ncbi.nlm.nih.gov/articles/PMC1/')[-1].startswith('Men have heavier hearts.')


def test_robot_and_error_pages_are_not_evidence():
    from app.crawl import is_block_page
    for text in ('Verifying that you are not a robot...', 'Web server is down Error code 521 Visit cloudflare.com',
                 'Just a moment... Checking your browser before accessing.', 'Access Denied. Request blocked.'):
        assert is_block_page(text)
    assert not is_block_page('A study of coffee and iron absorption in adults found a 39 percent fall.')
    assert not is_block_page('Researchers said the robot passed the not a robot test. ' * 40)  # a real article


@pytest.mark.asyncio
async def test_a_robot_page_is_not_retrieved_and_jina_error_text_is_refused():
    import time
    from app.config import CrawlSettings
    from app.crawl import PageRetriever

    async def resolver(host):
        return ('93.184.216.34',)

    async def extractor(html, url):
        return 'Verifying that you are not a robot...', None, 'trafilatura'

    def handler(req):
        if req.url.host == 'r.jina.ai':
            return httpx.Response(200, json={'data': {'content': 'Web server is down Error code 521. ' * 12}})
        return httpx.Response(200, headers={'content-type': 'text/html'}, stream=httpx.ByteStream(b'<html><body>x</body></html>'))

    retriever = PageRetriever(CrawlSettings(enabled=True, jina_enabled=True), transport=httpx.MockTransport(handler),
                              resolver=resolver, extractor=extractor)
    try:
        page = await retriever.get('https://site.example/a', deadline=time.perf_counter() + 5)
    finally:
        await retriever.close()
    assert page.text is None and (page.retrieval.status, page.retrieval.error_code) == ('blocked', 'access_challenge')


def test_menus_that_list_the_headings_are_not_taken_as_the_conclusion():
    from app.crawl import research_summary
    menu = 'Abstract\nIntroduction\nResults\nDiscussion\nConclusions\nSupplementary Materials\nFunding\nReferences\n'
    body = ('Abstract\nBackground: We asked about coffee and iron in adults.\nResults\nIron absorption fell by 39 percent with coffee.\n'
            'Conclusions\nCoffee taken with a meal lowers iron absorption in adults.')
    assert research_summary(menu + body, 'https://www.mdpi.com/1') == [
        'Iron absorption fell by 39 percent with coffee.\nConclusions\nCoffee taken with a meal lowers iron absorption in adults.',
        'Coffee taken with a meal lowers iron absorption in adults.']
    assert research_summary(menu, 'https://www.mdpi.com/1') == []


@pytest.mark.asyncio
@pytest.mark.parametrize('domain,expected', [('health', True), ('politics', False)])
async def test_an_english_paper_is_read_for_an_arabic_health_claim(domain, expected):
    import time
    from app.config import CrawlSettings
    from app.crawl import PageRetriever, enrich_sources
    from app.models import Evidence
    from test_source_reliability import extracted
    claim = extracted('القهوة تقلل امتصاص الحديد', domain=domain)
    rows = [('https://news.example/a', 'القهوة تقلل امتصاص الحديد'), ('https://pmc.ncbi.nlm.nih.gov/articles/PMC1/', 'Coffee and iron absorption')]
    sources = [{'id': i, 'url': url, 'host': 'h', 'title': '', 'snippet': text} for i, (url, text) in enumerate(rows, 1)]
    evidence = [Evidence(evidence_id=f'e{i}', provider='serper_search', kind='grounded_source', title='t', url=url, publisher='p',
                         role='uncertain', relevance='partial', stance='unknown') for i, (url, _) in enumerate(rows)]
    fetched = []

    class Pages(PageRetriever):
        async def get(self, url, **kwargs):
            fetched.append(url)
            return await super().get('http://invalid', **kwargs)

    pages = Pages(CrawlSettings(enabled=True))
    try:
        await enrich_sources(pages, sources, evidence, claim, None, time.perf_counter() + 3, minimum=3, prefer_known=False)
    finally:
        await pages.close()
    assert (rows[1][0] in fetched) is expected and rows[0][0] in fetched
