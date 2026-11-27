"""Wayback (undated claims only) and Jina Reader fallbacks; spoken-year and ongoing date references."""
import time
from datetime import date

import httpx
import pytest

from app.config import CrawlSettings
from app.crawl import PageRetriever
from app.temporal import claim_dates

WORDS = ' '.join(f'word{i}' for i in range(80))
PUB = '2026-11-20T00:00:00+00:00'


async def resolve(host):
    return ('93.184.216.34',)


async def extractor(html, url):
    return html, None, 'stub'


def handler_factory(seen):
    def handler(request):
        seen.append(request.url.host)
        if request.url.host == 'archive.org':
            return httpx.Response(200, json={'archived_snapshots': {'closest': {
                'available': True, 'status': '200', 'url': 'http://web.archive.org/web/20250101000000/https://news.example/a'}}})
        if request.url.host == 'web.archive.org':
            assert '20250101000000id_' in str(request.url)
            return httpx.Response(200, text=WORDS, headers={'content-type': 'text/html'})
        if request.url.host == 'r.jina.ai':
            return httpx.Response(200, json={'data': {'content': WORDS}})
        return httpx.Response(403)
    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize('allow_archive,extractor_name,hosts', [
    (True, 'wayback', ['news.example', 'archive.org', 'web.archive.org']),
    (False, 'jina_reader', ['news.example', 'r.jina.ai']),  # dated claim: no archived copy
])
async def test_blocked_page_falls_back(allow_archive, extractor_name, hosts):
    seen = []
    retriever = PageRetriever(CrawlSettings(wayback_enabled=True, jina_enabled=True), resolver=resolve,
                              extractor=extractor, transport=httpx.MockTransport(handler_factory(seen)))
    try:
        result = await retriever.get('https://news.example/a', deadline=time.perf_counter() + 5,
                                     allow_archive=allow_archive)
    finally:
        await retriever.close()
    assert result.retrieval.status == 'retrieved' and result.retrieval.extractor == extractor_name
    assert [h for h in seen if h != '93.184.216.34'] == hosts or seen[1:] == hosts[1:]


@pytest.mark.asyncio
async def test_fallbacks_off_keep_the_block():
    retriever = PageRetriever(CrawlSettings(), resolver=resolve, extractor=extractor,
                              transport=httpx.MockTransport(handler_factory([])))
    try:
        result = await retriever.get('https://news.example/a', deadline=time.perf_counter() + 5, allow_archive=True)
    finally:
        await retriever.close()
    assert result.retrieval.error_code == 'http_403'


@pytest.mark.parametrize('ref,anchor,period', [
    ('نوفمبر 2,000 26', 'في نوفمبر 2,000 26 دراسة', (date(2026, 11, 1), date(2026, 11, 30))),
    ('مارس 2,020', 'وثائق مارس 2,020', (date(2020, 3, 1), date(2020, 3, 31))),
    ('يوميا', 'ضحايا يوميا في غزة', (date(2025, 11, 20), date(2026, 11, 20))),
])
def test_spoken_years_and_ongoing_references(ref, anchor, period):
    assert claim_dates(ref, anchor, PUB) == period
