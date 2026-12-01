"""Official free interfaces for sites that refuse plain page downloads (HTTP 403).

Wikipedia (MediaWiki action API), PubMed (NCBI E-utilities) and PubMed Central (Europe PMC REST) all
invite programmatic access from a client that identifies itself. Each adapter returns the article text,
or None so the caller falls back to the normal page download.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

import httpx

WIKI = re.compile(r'^([a-z\-]{2,12})(?:\.m)?\.wikipedia\.org$')
PMID = re.compile(r'^/(\d{4,9})/?$')
PMCID = re.compile(r'/(PMC\d{4,10})')


def user_agent(contact: str) -> str:
    # Wikimedia's policy asks for a descriptive agent with a way to reach the operator.
    return f'Trustik/0.5 (student fact-checking research{"; " + contact if contact else ""}) httpx'


def match(url: str) -> str | None:
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    if WIKI.match(host) and parsed.path.startswith('/wiki/'):
        return 'wikipedia_api'
    if host == 'pubmed.ncbi.nlm.nih.gov' and PMID.match(parsed.path):
        return 'pubmed_api'
    if host in {'pmc.ncbi.nlm.nih.gov', 'www.ncbi.nlm.nih.gov', 'ncbi.nlm.nih.gov'} and PMCID.search(parsed.path):
        return 'europepmc_api'
    return None


def _strip_xml(xml: str) -> str:
    xml = re.sub(r'<(ref-list|table-wrap|fig)\b.*?</\1>', ' ', xml, flags=re.S)
    text = re.sub(r'<[^>]+>', ' ', xml)
    return ' '.join(text.split())


async def fetch(url: str, client: httpx.AsyncClient, *, contact: str = '', timeout: float = 5.0) -> tuple[str, str, str] | None:
    """Return (text, api_url, extractor) or None when the interface has no usable text."""
    kind = match(url)
    if kind is None:
        return None
    parsed = urlparse(url)
    headers = {'User-Agent': user_agent(contact), 'Accept': 'application/json, text/plain, application/xml'}
    if kind == 'wikipedia_api':
        lang = WIKI.match(parsed.hostname.lower()).group(1)
        title = unquote(parsed.path[len('/wiki/'):]).replace('_', ' ')
        api = f'https://{lang}.wikipedia.org/w/api.php'
        response = await client.get(api, params={'action': 'query', 'prop': 'extracts', 'explaintext': '1',
                                                 'redirects': '1', 'format': 'json', 'formatversion': '2',
                                                 'titles': title}, headers=headers, timeout=timeout)
        response.raise_for_status()
        pages = response.json().get('query', {}).get('pages', [])
        text = pages[0].get('extract', '') if pages and not pages[0].get('missing') else ''
        return (text, str(response.url), kind) if text.strip() else None
    if kind == 'pubmed_api':
        pmid = PMID.match(parsed.path).group(1)
        response = await client.get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi',
                                    params={'db': 'pubmed', 'id': pmid, 'rettype': 'abstract', 'retmode': 'text',
                                            'tool': 'trustik', **({'email': contact} if '@' in contact else {})},
                                    headers=headers, timeout=timeout)
        response.raise_for_status()
        # PubMed wraps its text at 80 columns; rejoin each paragraph so sentences stay whole.
        text = '\n'.join(' '.join(part.split()) for part in re.split(r'\n\s*\n', response.text))
        return (text, str(response.url), kind) if text.strip() else None
    pmcid = PMCID.search(parsed.path).group(1)
    response = await client.get(f'https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML',
                                headers=headers, timeout=timeout)
    if response.status_code == 404:
        return None  # not in the open-access subset: fall back to the page
    response.raise_for_status()
    text = _strip_xml(response.text)
    return (text, str(response.url), kind) if text else None
