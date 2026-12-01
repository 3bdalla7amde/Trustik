"""Official Wikipedia / PubMed / Europe PMC interfaces, with fallback to the normal page download."""
import time

import httpx
import pytest

from app import open_apis
from app.config import CrawlSettings
from app.crawl import PageRetriever

WORDS = ' '.join(f'word{i}' for i in range(80))


async def resolve(host):
    return ('93.184.216.34',)


@pytest.mark.parametrize('url,kind', [
    ('https://en.wikipedia.org/wiki/Burj_Khalifa', 'wikipedia_api'),
    ('https://ar.m.wikipedia.org/wiki/%D9%85%D8%B5%D8%B1', 'wikipedia_api'),
    ('https://pubmed.ncbi.nlm.nih.gov/12345678/', 'pubmed_api'),
    ('https://pmc.ncbi.nlm.nih.gov/articles/PMC1234567/', 'europepmc_api'),
    ('https://www.reuters.com/world/', None),
])
def test_match(url, kind):
    assert open_apis.match(url) == kind


@pytest.mark.asyncio
async def test_wikipedia_api_replaces_blocked_page_download():
    seen = []

    def handler(request):
        seen.append(request.url.host + request.url.path)
        if request.url.path == '/w/api.php':
            assert 'Trustik/0.5' in request.headers['user-agent'] and 'me@example.org' in request.headers['user-agent']
            return httpx.Response(200, json={'query': {'pages': [{'title': 'Burj Khalifa', 'extract': WORDS}]}})
        return httpx.Response(403)

    retriever = PageRetriever(CrawlSettings(open_apis_enabled=True, open_api_contact='me@example.org'),
                              resolver=resolve, transport=httpx.MockTransport(handler))
    try:
        result = await retriever.get('https://en.wikipedia.org/wiki/Burj_Khalifa', deadline=time.perf_counter() + 3)
    finally:
        await retriever.close()
    assert result.retrieval.status == 'retrieved' and result.retrieval.extractor == 'wikipedia_api'
    assert seen == ['en.wikipedia.org/w/api.php']


@pytest.mark.asyncio
async def test_failed_interface_falls_back_to_page_download():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if 'efetch' in request.url.path:
            return httpx.Response(503)
        return httpx.Response(403)

    retriever = PageRetriever(CrawlSettings(open_apis_enabled=True), resolver=resolve,
                              transport=httpx.MockTransport(handler))
    try:
        result = await retriever.get('https://pubmed.ncbi.nlm.nih.gov/12345678/', deadline=time.perf_counter() + 3)
    finally:
        await retriever.close()
    assert seen[0].endswith('efetch.fcgi') and len(seen) == 2  # interface first, then the normal page
    assert result.retrieval.error_code == 'http_403'


def test_open_apis_on_from_env():
    assert CrawlSettings.from_env(lambda k, d=None: d).open_apis_enabled is True
