"""Bounded HTTPS retrieval and offline HTML processing for the passage checker."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from importlib.util import find_spec
from ipaddress import ip_address, ip_network
from itertools import combinations
import json
import os
import re
import socket
import time
import unicodedata
from urllib.parse import urljoin
from uuid import uuid4

import httpx

from .config import CrawlSettings
from .models import DocumentRetrieval, Evidence, ExtractedClaim
from .sources import SourceRegistry, canonical_source_url, classify_sources, is_social_url, source_domain, url_host
from .temporal import publication_day


CRAWL_VERSION = 'static-crawl-6'
REDIRECTS = {301, 302, 303, 307, 308}
BLOCKED_HTTP = {401, 402, 403, 429, 451}
NAT64 = ip_network('64:ff9b::/96')
LOCAL_NAT64 = ip_network('64:ff9b:1::/48')
MAX_DOCUMENT_CHARS = 80_000
STOP_WORDS = {'the', 'and', 'for', 'was', 'were', 'that', 'with', 'from', 'this', 'من', 'على', 'إلى', 'كان', 'هذا', 'هذه'}
RECORD_TERMS = {'minutes', 'register', 'report', 'audit', 'statement', 'transcript', 'records', 'وثائق', 'محضر', 'بيان', 'تقرير', 'سجل'}
ARABIC_MARKS = str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ٱ': 'ا', 'ـ': None, '\u200b': None,
                             '\u200c': None, '\u200d': None, '\u200e': None, '\u200f': None, '\ufeff': None})


class PageFailure(Exception):
    def __init__(self, status: str, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass
class Transfer:
    deadline: float
    requests: int = 0
    received: int = 0
    started: bool = False
    transfer_id: str = field(default_factory=lambda: uuid4().hex)
    phase: str = 'semaphore'
    phase_started: float = field(default_factory=time.perf_counter)
    phase_seconds: dict[str, float] = field(default_factory=dict)
    http_status: int | None = None
    excluded_target: dict | None = None

    def phase_timings(self, now: float) -> dict[str, float]:
        timings = self.phase_seconds.copy()
        timings[self.phase] = timings.get(self.phase, 0) + now - self.phase_started
        return {phase: round(seconds * 1000, 3) for phase, seconds in timings.items()}

    def enter(self, phase: str) -> None:
        now = time.perf_counter()
        self.phase_seconds[self.phase] = self.phase_seconds.get(self.phase, 0) + now - self.phase_started
        self.phase, self.phase_started = phase, now


def url_diagnostic(url: str) -> dict:
    # Paths, userinfo and query strings can all contain secrets.
    return {'url_host': url_host(url), 'url_hash': sha256(url.encode('utf-8', errors='replace')).hexdigest()}


@dataclass(frozen=True)
class PageResult:
    retrieval: DocumentRetrieval
    text: str | None = None


@dataclass
class InFlightPage:
    task: asyncio.Task
    transfer: Transfer
    waiters: int = 0


def _normalize_quote(text: str) -> str:
    text = ''.join(unicodedata.normalize('NFKC', char) if
                   '\ufb50' <= char <= '\ufdff' or '\ufe70' <= char <= '\ufefc' else char for char in text)
    text = unicodedata.normalize('NFC', text).translate(ARABIC_MARKS)
    text = ''.join(char for char in text if not (
        unicodedata.category(char) == 'Mn' and unicodedata.name(char, '').startswith('ARABIC')
    ))
    return ' '.join(text.split())


def quote_normalization(quote: str | None, passage: str) -> str | None:
    """Report how presence was established. Stance is assessed elsewhere."""
    if not quote or not quote.strip():
        return None
    if quote in passage:
        return 'literal'
    needle = _normalize_quote(quote)
    return 'arabic_whitespace_v1' if needle and needle in _normalize_quote(passage) else None


def _ordered_terms(text: str) -> list[str]:
    tokens = re.findall(r'[^\W_]+', _normalize_quote(text).casefold())
    return [token for token in tokens if (len(token) >= 3 or token.isdecimal()) and token not in STOP_WORDS]


def _terms(text: str) -> set[str]:
    return set(_ordered_terms(text))


def _covers_proposition(text: str, terms: set[str]) -> bool:
    matches = terms & _terms(text)
    numbers = {term for term in terms if term.isdecimal()}
    return len(matches) >= max(2, len(terms) * 0.6) and numbers <= matches


def select_pages(sources: list[dict], text: str, registry: SourceRegistry | None, limit: int,
                 *, search_query: str = '', exclusions: dict[int, str] | None = None) -> list[int]:
    if exclusions is None:
        exclusions = {}
    proposition = _ordered_terms(text)
    terms = set(proposition)
    query_terms = _terms(search_query) - terms
    phrases = set(zip(proposition, proposition[1:]))
    candidates = []
    for index, source in enumerate(sources):
        if 'review_date' in source:  # Published fact-check reviews use their existing API path.
            continue
        if is_social_url(source['url']):
            exclusions[index] = 'social_domain'
            continue
        canonical = canonical_source_url(source['url'])
        if canonical is None:
            exclusions[index] = 'invalid_https_target'
            continue
        title = _terms(source['title'])
        tokens = _ordered_terms(source['snippet'])
        candidate_terms = title | set(tokens)
        overlap = terms & candidate_terms
        query_overlap = query_terms & candidate_terms
        if overlap or len(query_overlap) >= 2:
            host = httpx.URL(canonical).host
            known = registry is not None and (host in registry.trusted_hosts or canonical in registry.by_url)
            nearby = phrases & set(zip(tokens, tokens[1:]))
            score = (3 * len(overlap) + len(terms & title) + 3 * len(nearby)
                     + 3 * sum(term.isdecimal() for term in overlap) + 2 * bool(title & RECORD_TERMS))
            candidates.append((-score, -len(query_overlap), not known, index, canonical))
        else:
            exclusions[index] = 'insufficient_term_match'
    seen, selected = set(), []
    for _, _, _, index, canonical in sorted(candidates):
        if canonical in seen:
            exclusions[index] = 'canonical_duplicate'
        elif len(selected) >= limit:
            exclusions[index] = 'rank_or_claim_cap'
        else:
            selected.append(index)
        seen.add(canonical)
    return selected


def _window_passage(document: str, terms: set[str], numbers: set[str], query_terms: set[str], limit: int) -> str:
    """Contiguous excerpt around the best paragraph; used when no paragraph set fits the budget."""
    best_score = (-1, -1)
    cursor = anchor = 0
    for paragraph in document.split('\n'):
        paragraph_terms = _terms(paragraph)
        score = (len(terms & paragraph_terms) + 2 * len(numbers & paragraph_terms),
                 len(query_terms & paragraph_terms))
        if score > best_score:
            best_score, anchor = score, cursor
        cursor += len(paragraph) + 1
    start = min(max(0, anchor - limit // 4), len(document) - limit)
    if start and not document[start - 1].isspace() and not document[start].isspace():
        next_space = document.find(' ', start, min(anchor, start + 100))
        if next_space != -1:
            start = next_space + 1
    return document[start:start + limit].strip()


def relevant_passage(document: str, text: str, limit: int, *, search_query: str = '') -> str:
    """Pick the most relevant paragraphs (document order) within the character budget.

    Dense relevant text beats one long contiguous window, so the prompt carries fewer tokens for the same evidence."""
    if len(document) <= limit:
        return document
    terms = _terms(text)
    numbers = {term for term in terms if term.isdecimal()}
    query_terms = _terms(search_query) - terms
    paragraphs = [line for line in document.split('\n') if line.strip()]
    ranked = []
    for index, paragraph in enumerate(paragraphs):
        found = _terms(paragraph)
        score = (len(terms & found) + 2 * len(numbers & found), len(query_terms & found))
        if score[0] > 0:
            ranked.append((score, -index, index))
    ranked.sort(reverse=True)
    if not ranked or len(paragraphs[ranked[0][2]]) + 1 > limit:
        return _window_passage(document, terms, numbers, query_terms, limit)
    chosen, used = set(), 0
    for _, _, index in ranked:
        if used + len(paragraphs[index]) + 1 <= limit:
            chosen.add(index)
            used += len(paragraphs[index]) + 1
    best = ranked[0][2]  # keep the paragraph before the best match for context when it fits
    if best and best - 1 not in chosen and used + len(paragraphs[best - 1]) + 1 <= limit:
        chosen.add(best - 1)
    return '\n'.join(paragraphs[index] for index in sorted(chosen))

async def resolve_host(host: str) -> tuple[str, ...]:
    answers = await asyncio.get_running_loop().getaddrinfo(
        host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
    )
    return tuple(row[4][0] for row in answers)


def _public_ip(value: str) -> bool:
    address = ip_address(value)
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_unspecified or address.is_loopback or address.is_link_local):
        return False
    return address.version == 4 or (
        address.scope_id is None and address.ipv4_mapped is None and address.sixtofour is None
        and address.teredo is None and address not in NAT64 and address not in LOCAL_NAT64
    )


def _page_date(tree) -> str | None:
    values = tree.xpath("//meta[@property='article:published_time' or @name='datePublished' "
                        "or @name='pubdate' or @name='publish-date' or @name='dc.date.issued' "
                        "or @itemprop='datePublished']/@content")
    values.extend(node.get('datetime') or node.text_content()
                  for node in tree.xpath("//time[@itemprop='datePublished' or @pubdate]"))
    for value in values:
        if published := publication_day(value):
            return published
    dates = set()
    for script in tree.xpath("//script[@type='application/ld+json']/text()"):
        try:
            data = json.loads(script)
        except (ValueError, RecursionError):
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            graph = node.get('@graph') if isinstance(node, dict) else None
            for item in graph if isinstance(graph, list) else [node]:
                if not isinstance(item, dict) or not isinstance(item.get('datePublished'), str):
                    continue
                types = item.get('@type')
                if any(isinstance(kind, str) and kind.rsplit('/', 1)[-1].endswith(('Article', 'BlogPosting'))
                       for kind in (types if isinstance(types, list) else [types])):
                    if published := publication_day(item['datePublished']):
                        dates.add(published)
    return dates.pop() if len(dates) == 1 else None


def prepare_crawl4ai():
    # Crawl4AI imports LiteLLM even for static extraction. Keep its model map local.
    os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
    os.environ.setdefault('CRAWL4AI_NO_CLOUD_NOTICE', '1')
    import crawl4ai

    return crawl4ai


async def extract_static_html(html: str, final_url: str) -> tuple[str, str | None]:
    """Use Crawl4AI's async raw input path. The strategy has no browser or page navigation."""
    try:
        # A cold import can take seconds, so the retrieval deadline must be able to interrupt the wait.
        crawl4ai = await asyncio.to_thread(prepare_crawl4ai)
        from crawl4ai.async_crawler_strategy import AsyncHTTPCrawlerStrategy
        from crawl4ai.async_logger import AsyncLogger
        from lxml.html import HTMLParser, fromstring
    except ImportError as exc:
        raise PageFailure('extraction_failed', 'crawl4ai_dependency_missing') from exc
    parser = HTMLParser(no_network=True, encoding='utf-8')
    tree = fromstring(html.encode('utf-8'), parser=parser)
    title = ' '.join(tree.xpath('//title/text()')).strip().casefold().strip('.! ')
    if title in {'just a moment', 'access denied', 'attention required', 'verify you are human'}:
        raise PageFailure('blocked', 'access_challenge')
    selector = 'article' if tree.xpath('//article') else 'main' if tree.xpath('//main') else None
    config = crawl4ai.CrawlerRunConfig(
        base_url=final_url, cache_mode=crawl4ai.CacheMode.DISABLED, check_robots_txt=False,
        css_selector=selector, word_count_threshold=1, verbose=False,
        excluded_tags=['nav', 'footer', 'script', 'style', 'noscript', 'form', 'iframe', 'template',
                       'img', 'picture', 'source', 'audio', 'video', 'object', 'embed', 'svg', 'link'],
    )
    async with crawl4ai.AsyncWebCrawler(crawler_strategy=AsyncHTTPCrawlerStrategy(),
                                       config=crawl4ai.BrowserConfig(verbose=False),
                                       logger=AsyncLogger(log_file=None, verbose=False)) as crawler:
        result = await crawler.arun(url='raw:' + html, config=config)
    if not result.success or not result.cleaned_html:
        raise PageFailure('extraction_failed', 'crawl4ai_no_content')
    clean = fromstring(result.cleaned_html.encode('utf-8'), parser=parser)
    paragraphs = clean.xpath('.//p | .//li[not(.//p)] | .//h1 | .//h2 | .//h3 | .//blockquote[not(.//p)] | .//tr')
    text = '\n'.join(line for node in (paragraphs or [clean]) if (line := ' '.join(node.text_content().split())))
    if len(text.split()) < 5:
        raise PageFailure('extraction_failed', 'insufficient_readable_text')
    return text[:MAX_DOCUMENT_CHARS], _page_date(tree)


MIN_WORDS = 40          # a page with less readable text than this is not usable evidence
SHORT_PAGE_WORDS = 150  # markers below only matter on short pages; long articles may mention them
CHALLENGE_MARKERS = ('verify you are human', 'checking your browser', 'are you a robot', 'unusual traffic',
                     'complete the captcha', 'cf-browser-verification', 'access denied')
PAYWALL_MARKERS = ('subscribe to continue', 'subscribe to read', 'sign in to continue', 'log in to continue',
                   'log in to read', 'create a free account to', 'for subscribers only',
                   'اشترك لقراءة', 'سجل الدخول للمتابعة', 'للمشتركين فقط')
SCRIPT_MARKERS = ('enable javascript', 'requires javascript', 'javascript is required', 'javascript is disabled')
EXTRACTOR_MODES = ('auto', 'trafilatura', 'crawl4ai')


def _decode(content: bytes, content_type: str, *, truncated: bool = False, strict: bool = False) -> str:
    """Try the declared charset, BOM, HTML metadata, and UTF-8."""
    candidates = []
    if (match := re.search(r'charset=["\']?([\w.:-]+)', content_type, re.I)):
        declared = match.group(1)
        # Servers often send a default Latin-1/ASCII label for UTF-8 pages; UTF-8 is strict, so try it first.
        if declared.casefold().replace('_', '-') in {'iso-8859-1', 'latin-1', 'latin1', 'ascii', 'us-ascii'}:
            candidates.append('utf-8')
        candidates.append(declared)
    if content.startswith(b'\xef\xbb\xbf'):
        candidates.append('utf-8-sig')
    elif content.startswith((b'\xff\xfe', b'\xfe\xff')):
        candidates.append('utf-16')
    if (match := re.search(rb'<meta[^>]{0,200}?charset=["\']?\s*([\w.:-]+)', content[:4096], re.I)):
        candidates.append(match.group(1).decode('ascii', 'ignore'))
    candidates.append('utf-8')
    for name in candidates:
        try:
            return content.decode(name, errors='strict')
        except UnicodeDecodeError as exc:
            if truncated and exc.end == len(content) and exc.reason in {'unexpected end of data', 'truncated data'}:
                return content[:exc.start].decode(name, errors='strict')
        except LookupError:
            continue
    if strict:
        raise PageFailure('unsupported_content', 'unsupported_charset')
    return content.decode('utf-8', errors='replace')


def _clean_text(text: str) -> str:
    text = ''.join(ch for ch in text if ch in '\n\t' or unicodedata.category(ch) != 'Cc')
    return '\n'.join(line for raw in text.splitlines() if (line := ' '.join(raw.split())))


def _trafilatura_extract(html: str, url: str) -> str:
    import trafilatura
    return trafilatura.extract(html, url=url, output_format='txt', include_comments=False, include_tables=True,
                               include_links=False, favor_recall=True, deduplicate=False) or ''


def _short_page_failure(tree, html: str) -> PageFailure | None:
    """Name the reason a page has no usable text. Challenges are reported, never worked around."""
    body = tree.xpath('//body | self::body')
    content = body[0] if body else tree
    text = ' '.join(content.xpath('.//text()[not(ancestor::script or ancestor::style or ancestor::template '
                                  'or ancestor::noscript or ancestor::nav or ancestor::footer)]'))
    visible = ' '.join(text.casefold().split())
    if tree.xpath('//meta[@itemprop="isAccessibleForFree" and @content="false"]'):
        return PageFailure('blocked', 'login_or_paywall')
    words = len(visible.split())
    if words >= SHORT_PAGE_WORDS:
        return None
    if any(marker in visible for marker in CHALLENGE_MARKERS) or 'cf-browser-verification' in html[:200_000].casefold():
        return PageFailure('blocked', 'access_challenge')
    if any(marker in visible for marker in PAYWALL_MARKERS):
        return PageFailure('blocked', 'login_or_paywall')
    noscript = ' '.join(' '.join(content.xpath('.//noscript//text()')).casefold().split())
    empty_app = not visible and content.xpath('.//*[@id="root" or @id="app" or @id="__next"]') and tree.xpath('//script[@src]')
    if (empty_app or any(marker in visible for marker in SCRIPT_MARKERS)
            or (words < MIN_WORDS and any(marker in noscript for marker in SCRIPT_MARKERS))):
        return PageFailure('extraction_failed', 'javascript_required')
    return None


async def extract_page(html: str, final_url: str, *, mode: str = 'auto') -> tuple[str, str | None, str]:
    """Fast trafilatura first; Crawl4AI's static extractor only when the first result is unusable.

    Returns (text, published_on, extractor). A challenge, paywall or script-only page is a named failure and
    does not trigger the fallback, because a second parser cannot read what the server withheld."""
    html = html.replace('\x00', '')
    if not html.strip():
        raise PageFailure('extraction_failed', 'empty_response')
    from lxml.html import HTMLParser, fromstring
    tree = fromstring(html.encode('utf-8', errors='replace'), parser=HTMLParser(no_network=True, encoding='utf-8'))
    title = ' '.join(tree.xpath('//title/text()')).strip().casefold().strip('.! ')
    if title in {'just a moment', 'access denied', 'attention required', 'verify you are human'}:
        raise PageFailure('blocked', 'access_challenge')
    if (failure := _short_page_failure(tree, html)):
        raise failure
    if html.count('\ufffd') > len(html) * 0.02:
        raise PageFailure('unsupported_content', 'unsupported_charset')
    published, tried = _page_date(tree), False
    if mode in ('auto', 'trafilatura') and find_spec('trafilatura') is not None:
        tried = True
        try:
            raw = await asyncio.to_thread(_trafilatura_extract, html, final_url)
        except Exception:
            raw = ''
        text = _clean_text(raw)
        if len(text.split()) >= MIN_WORDS and text.count('\ufffd') <= len(text) * 0.02:
            return text[:MAX_DOCUMENT_CHARS], published, 'trafilatura'
    if mode in ('auto', 'crawl4ai'):
        try:
            text, found = await extract_static_html(html, final_url)
        except PageFailure as exc:
            if tried and exc.code == 'crawl4ai_dependency_missing':
                raise PageFailure('extraction_failed', 'insufficient_readable_text') from exc
            raise
        return text, published or found, 'crawl4ai'
    raise PageFailure('extraction_failed', 'insufficient_readable_text' if tried else 'extractor_unavailable')


class PageRetriever:
    """Share a bounded successful-content cache and coalesce repeated URLs."""

    def __init__(self, settings: CrawlSettings, *, transport=None, resolver=resolve_host, extractor=None):
        self.settings = settings
        self.resolver = resolver
        self.extractor = extractor or partial(extract_page, mode=settings.extractor)
        self.client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False,
            limits=httpx.Limits(max_connections=settings.concurrency, max_keepalive_connections=0),
        )
        self.slots = asyncio.Semaphore(settings.concurrency)
        self.cache: OrderedDict[str, tuple[float, PageResult]] = OrderedDict()
        self.inflight: dict[str, InFlightPage] = {}
        self.loads: set[asyncio.Task] = set()

    async def close(self):
        tasks = list(self.loads)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.aclose()

    async def _download(self, url: str, transfer: Transfer) -> tuple[str, str, bool]:
        visited = set()
        for hop in range(self.settings.max_redirects + 1):
            transfer.enter('destination')
            if is_social_url(url):
                transfer.excluded_target = url_diagnostic(url)
                raise PageFailure('not_selected', 'social_domain')
            canonical = canonical_source_url(url)
            if canonical is None:
                raise PageFailure('unsafe_destination', 'invalid_https_target')
            if canonical in visited:
                raise PageFailure('inaccessible', 'redirect_loop')
            visited.add(canonical)
            target = httpx.URL(canonical)
            host = target.host
            transfer.enter('dns')
            try:
                addresses = set(await self.resolver(host))
                allowed = addresses and all(_public_ip(ip) for ip in addresses)
            except socket.gaierror as exc:
                raise PageFailure('network_error', 'dns_resolution_failed') from exc
            except ValueError as exc:
                raise PageFailure('unsafe_destination', 'invalid_dns_address') from exc
            if not allowed:
                raise PageFailure('unsafe_destination', 'non_public_address')
            # The connection uses the validated IP. Host and TLS identity remain the original hostname.
            if time.perf_counter() >= transfer.deadline:
                raise TimeoutError
            address = min(addresses, key=lambda ip: (ip_address(ip).version, ip_address(ip).packed))
            request = httpx.Request(
                'GET', target.copy_with(host=address),
                headers={'Host': host, 'User-Agent': 'TikTrust evidence retrieval',
                         'Accept': 'text/html, application/xhtml+xml', 'Accept-Encoding': 'identity'},
                extensions={'sni_hostname': host},
            )
            transfer.requests += 1
            transfer.enter('response_headers')
            response = await self.client.send(request, stream=True, follow_redirects=False)
            self.client.cookies.clear()
            try:
                status = transfer.http_status = response.status_code
                if status in REDIRECTS:
                    location = response.headers.get('location')
                    if not location or hop == self.settings.max_redirects:
                        raise PageFailure('inaccessible', 'redirect_limit_or_missing_location')
                    url = urljoin(canonical, location)
                    continue
                if status in BLOCKED_HTTP:
                    raise PageFailure('blocked', f'http_{status}')
                if status != 200:
                    raise PageFailure('inaccessible', f'http_{status}')
                content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                if content_type == 'application/pdf':
                    raise PageFailure('unsupported_content', 'pdf_response')
                if content_type not in {'text/html', 'application/xhtml+xml'}:
                    raise PageFailure('unsupported_content', 'non_html_response')
                if response.headers.get('content-encoding', 'identity').strip().lower() != 'identity':
                    raise PageFailure('unsupported_content', 'encoded_response')
                declared = response.headers.get('content-length', '')
                limit = self.settings.max_bytes
                declared_complete = declared.strip() == str(limit)
                content = bytearray()
                truncated = False
                transfer.enter('body_read')
                async for chunk in response.aiter_raw():
                    transfer.received += len(chunk)
                    remaining = limit - len(content)
                    content.extend(chunk[:remaining])
                    if len(content) == limit:
                        truncated = len(chunk) > remaining or not declared_complete
                        break
                transfer.enter('decode')
                if content.startswith(b'%PDF-'):
                    raise PageFailure('unsupported_content', 'pdf_response')
                html = _decode(bytes(content), response.headers.get('content-type', ''), truncated=truncated, strict=True)
                return html, canonical, truncated
            finally:
                await response.aclose()
        raise PageFailure('inaccessible', 'redirect_limit_or_missing_location')

    async def _load(self, url: str, transfer: Transfer, trace) -> PageResult:
        started = time.perf_counter()
        def dashboard(stage, state):
            if trace:
                trace('dashboard_stage', stage=stage, state=state)

        final_url = None
        truncated = False

        def report(status, reason=None, extractor=None):
            if trace:
                trace('webpage_transfer', **url_diagnostic(url), transfer_id=transfer.transfer_id,
                      status=status, reason=reason, extractor=extractor, http_status=transfer.http_status,
                      phase=transfer.phase, phase_ms=transfer.phase_timings(time.perf_counter()),
                      http_requests=transfer.requests, bytes_received=transfer.received,
                      excluded_target=transfer.excluded_target, cache='fresh')

        try:
            async with asyncio.timeout(self.settings.timeout_seconds), self.slots:
                if time.perf_counter() >= transfer.deadline:
                    raise TimeoutError
                transfer.started = True
                dashboard('fetch', 'running')
                html, final_url, truncated = await self._download(url, transfer)
                dashboard('fetch', 'done')
                retrieved_at = datetime.now(timezone.utc).isoformat()
                transfer.enter('extraction')
                dashboard('crawl', 'running')
                try:
                    text, published_on, *used = await self.extractor(html, final_url)
                    dashboard('crawl', 'done')
                except PageFailure:
                    raise
                except Exception as exc:
                    raise PageFailure('extraction_failed', 'html_processing_failed') from exc
                if time.perf_counter() - started >= self.settings.timeout_seconds:
                    raise TimeoutError
            document_id = 'page_' + sha256((final_url + '\n' + text).encode('utf-8')).hexdigest()[:24]
            meta = DocumentRetrieval(status='retrieved', document_id=document_id, final_url=final_url, cache='fresh',
                                     retrieved_at=retrieved_at, published_on=published_on,
                                     extractor=used[0] if used else None)
        except PageFailure as exc:
            text, meta = None, DocumentRetrieval(status=exc.status, error_code=exc.code, final_url=final_url)
        except (TimeoutError, httpx.TimeoutException):
            text, meta = None, DocumentRetrieval(status='timeout', error_code='page_deadline', final_url=final_url)
        except (httpx.RequestError, ValueError):
            text, meta = None, DocumentRetrieval(status='network_error', error_code='page_request_failed', final_url=final_url)
        except asyncio.CancelledError:
            report('cancelled')
            raise
        if meta.status != 'retrieved' and transfer.started:
            dashboard('crawl' if final_url is not None else 'fetch', 'failed')
        report(meta.status, meta.error_code, meta.extractor)
        meta.body_truncated = truncated or None
        meta.duration_ms = round((time.perf_counter() - started) * 1000, 3)
        meta.http_requests = transfer.requests
        meta.bytes_received = transfer.received
        meta.attempted = transfer.started
        result = PageResult(meta, text)
        if text is not None and self.settings.cache_entries and self.settings.cache_ttl_seconds:
            self.cache[url] = (time.monotonic(), result)
            if len(self.cache) > self.settings.cache_entries:
                self.cache.popitem(last=False)
        return result

    async def get(self, url: str, *, deadline: float, stage_budget: bool = False, trace=None) -> PageResult:
        started = time.perf_counter()
        if is_social_url(url):
            return PageResult(DocumentRetrieval(status='not_selected', error_code='social_domain'))
        canonical = canonical_source_url(url)
        if canonical is None:
            return PageResult(DocumentRetrieval(status='unsafe_destination', error_code='invalid_https_target'))
        if deadline <= started:
            if stage_budget:
                return PageResult(DocumentRetrieval(status='not_selected', error_code='retrieval_budget'))
            return PageResult(DocumentRetrieval(status='timeout', error_code='analysis_deadline'))
        cached = self.cache.get(canonical)
        if cached:
            stored, result = cached
            if time.monotonic() - stored < self.settings.cache_ttl_seconds:
                self.cache.move_to_end(canonical)
                return PageResult(result.retrieval.model_copy(update={
                    'cache': 'stored', 'http_requests': 0, 'bytes_received': 0, 'attempted': False,
                    'duration_ms': round((time.perf_counter() - started) * 1000, 3),
                }), result.text)
            self.cache.pop(canonical)
        page = self.inflight.get(canonical)
        shared = page is not None
        if page is None:
            if len(self.inflight) >= self.settings.concurrency * 8:
                return PageResult(DocumentRetrieval(status='unavailable', error_code='page_capacity'))
            transfer = Transfer(deadline)
            page = InFlightPage(asyncio.create_task(self._load(canonical, transfer, trace)), transfer)
            self.loads.add(page.task)
            page.task.add_done_callback(self.loads.discard)
            self.inflight[canonical] = page
        page.transfer.deadline = max(page.transfer.deadline, deadline)
        page.waiters += 1

        def report_interrupted(status, reason):
            if trace:
                transfer = page.transfer
                trace('webpage_attempt_interrupted', transfer_id=transfer.transfer_id, status=status, reason=reason,
                      cache='coalesced' if shared else 'fresh', phase=transfer.phase,
                      phase_ms=transfer.phase_timings(time.perf_counter()), started=transfer.started)

        try:
            async with asyncio.timeout(max(0.0, deadline - time.perf_counter())):
                result = await asyncio.shield(page.task)
            if time.perf_counter() >= deadline:
                raise TimeoutError
        except TimeoutError:
            transfer = page.transfer
            skipped = stage_budget and not transfer.started
            report_interrupted('not_started' if not transfer.started else 'cancelled_at_deadline',
                               'retrieval_budget' if stage_budget else 'analysis_deadline')
            return PageResult(DocumentRetrieval(
                status='not_selected' if skipped else 'timeout',
                error_code='retrieval_budget' if stage_budget else 'analysis_deadline',
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                attempted=transfer.started and not shared, http_requests=0 if shared else transfer.requests,
                bytes_received=0 if shared else transfer.received,
            ))
        except asyncio.CancelledError:
            report_interrupted('cancelled' if page.transfer.started else 'not_started', 'caller_cancelled')
            raise
        finally:
            page.waiters -= 1
            if page.waiters == 0 and self.inflight.get(canonical) is page:
                self.inflight.pop(canonical)
                if not page.task.done():
                    page.task.cancel()
        if shared:
            result = PageResult(result.retrieval.model_copy(update={
                'cache': 'coalesced', 'http_requests': 0, 'bytes_received': 0, 'attempted': False,
                'duration_ms': round((time.perf_counter() - started) * 1000, 3),
            }), result.text)
        if trace:
            trace('webpage_attempt_finished', transfer_id=page.transfer.transfer_id, status=result.retrieval.status,
                  reason=result.retrieval.error_code, cache='coalesced' if shared else 'fresh')
        return result


def _enough_page_candidates(evidence: list[Evidence], claim: ExtractedClaim, terms: set[str],
                            registry: SourceRegistry | None, minimum: int, prefer_known: bool) -> bool:
    ready = [item.model_copy() for item in evidence if item.document_retrieval and item.document_retrieval.passage
             and _covers_proposition(item.document_retrieval.passage, terms)]
    if len(ready) < minimum:
        return False
    classify_sources(ready, claim, registry if registry is not None else SourceRegistry())
    if prefer_known:
        ready = [item for item in ready if item.source_provenance.tier == 'tier_1'
                 and item.source_provenance.independence_state == 'reviewed_origin']
    for batch in combinations(ready, minimum):
        groups = [item.source_provenance for item in batch]
        domains = {source_domain(httpx.URL(item.canonical_url).host) for item in groups}
        origins = {item.independence_group or item.source_id for item in groups}
        publishers = [item.publisher_id for item in groups if item.publisher_id]
        if len(domains) == len(origins) == minimum and len(publishers) == len(set(publishers)):
            return True
    return False


async def enrich_sources(retriever: PageRetriever, sources: list[dict], evidence: list[Evidence],
                         claim: ExtractedClaim, registry: SourceRegistry | None, deadline: float,
                         *, minimum: int, prefer_known: bool, trace=None) -> None:
    exclusions = {}
    ranked = select_pages(sources, claim.text, registry if prefer_known else None, retriever.settings.pages_per_claim,
                          search_query=claim.search_query, exclusions=exclusions)
    target = min(len(ranked), minimum)
    remaining = iter(ranked)
    terms = _terms(claim.text)

    def apply_result(index, result):
        item, source = evidence[index], sources[index]
        item.document_retrieval = result.retrieval
        if result.text is None:
            return
        passage = relevant_passage(result.text, claim.text, retriever.settings.passage_chars,
                                   search_query=claim.search_query)
        item.document_retrieval = result.retrieval.model_copy(update={'passage': passage})
        source['retrieved_page_content'] = passage
        if result.retrieval.body_truncated:
            source['page_body_truncated'] = True
        if result.retrieval.final_url != source['url']:
            source['document_url'] = result.retrieval.final_url
        source['page_published_date'] = result.retrieval.published_on
        source['evidence_retrieved_at'] = result.retrieval.retrieved_at

    pending = {}
    scheduled = set()

    def start(index):
        if deadline <= time.perf_counter():
            evidence[index].document_retrieval = DocumentRetrieval(status='not_selected', error_code='retrieval_budget')
            return

        def attempt_trace(event, **fields):
            trace(event, evidence_id=evidence[index].evidence_id, **fields)

        scheduled.add(index)
        task = asyncio.create_task(retriever.get(sources[index]['url'], deadline=deadline, stage_budget=True,
                                                trace=attempt_trace if trace else None))
        pending[task] = index

    for _ in range(target):
        start(next(remaining))
    candidate = next(remaining, None)
    successes = 0
    budget_expired = False
    try:
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                result = task.result()
                apply_result(pending.pop(task), result)
                successes += result.text is not None
                budget_expired |= result.retrieval.error_code == 'retrieval_budget'
            while candidate is not None and (successes + len(pending) < target or not pending):
                if budget_expired or time.perf_counter() >= deadline:
                    skip = 'retrieval_budget'
                elif (len(terms & _terms(f"{sources[candidate]['title']} {sources[candidate]['snippet']}")) < 2
                      and _enough_page_candidates(evidence, claim, terms, registry, minimum, prefer_known)):
                    skip = 'sufficient_page_candidates'
                else:
                    skip = None
                if skip:
                    evidence[candidate].document_retrieval = DocumentRetrieval(status='not_selected', error_code=skip)
                else:
                    start(candidate)
                candidate = next(remaining, None)
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    while candidate is not None:
        evidence[candidate].document_retrieval = DocumentRetrieval(status='not_selected', error_code='retrieval_budget')
        candidate = next(remaining, None)
    ranked_indices = set(ranked)
    for index, (source, item) in enumerate(zip(sources, evidence, strict=True)):
        if item.provider != 'serper_search':
            continue
        if item.document_retrieval is None:
            reason = exclusions[index]
            status = 'unsafe_destination' if reason == 'invalid_https_target' else 'not_selected'
            item.document_retrieval = DocumentRetrieval(status=status, error_code=reason)
        source['search_snippet'] = source.pop('snippet')
        source['document_status'] = item.document_retrieval.status
        if trace:
            doc = item.document_retrieval
            trace('webpage_selection', evidence_id=item.evidence_id, **url_diagnostic(item.url),
                  status=doc.status, reason=doc.error_code, ranked=index in ranked_indices,
                  scheduled=index in scheduled, search_attempt_id=item.retrieval_attempt_id,
                  cache=doc.cache, attempted=doc.attempted, extractor=doc.extractor,
                  duration_ms=doc.duration_ms)
