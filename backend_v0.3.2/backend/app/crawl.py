"""Bounded HTTPS retrieval and offline HTML processing for the passage checker."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from io import BytesIO
from importlib.util import find_spec
from ipaddress import ip_address, ip_network
from itertools import combinations
import json
from math import log
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import unicodedata
from urllib.parse import urljoin
from uuid import uuid4

import httpx

from . import open_apis
from .config import CrawlSettings
from .models import DocumentRetrieval, Evidence, ExtractedClaim
from .sources import SourceRegistry, canonical_source_url, classify_sources, is_social_url, source_domain, url_host
from .temporal import publication_day


CRAWL_VERSION = 'static-crawl-9'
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
    interests: dict = field(default_factory=dict)

    def require_interest(self) -> None:
        if self.interests and not any(interested() for interested in self.interests.values()):
            raise PageFailure('not_selected', 'visit_skipped')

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


def _one_letter_apart(left: str, right: str) -> bool:
    """One missing or extra letter inside a word of five letters or more. Digits must match."""
    short, long = sorted((left, right), key=len)
    return (len(short) >= 5 and len(long) == len(short) + 1 and short[0] == long[0] and short[-1] == long[-1]
            and not any(char.isdigit() for char in left + right)
            and any(long[:index] + long[index + 1:] == short for index in range(1, len(long) - 1)))


def near_exact_quote(quote: str | None, passage: str) -> str | None:
    """The passage's own wording when the quote differs from it by one letter in one word."""
    wanted = _normalize_quote(quote or '').split()
    if len(wanted) < 6:
        return None
    spans = [(match.start(), match.end(), _normalize_quote(match.group())) for match in re.finditer(r'\S+', passage)]
    for start in range(len(spans) - len(wanted) + 1):
        window = spans[start:start + len(wanted)]
        wrong = [(word, found) for word, (_, _, found) in zip(wanted, window) if word != found]
        if len(wrong) == 1 and _one_letter_apart(*wrong[0]):
            return passage[window[0][0]:window[-1][1]]
    return None


def extract_pdf(content):
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(content))
    if reader.is_encrypted:
        raise PageFailure('blocked', 'encrypted_pdf')
    text = '\n'.join((page.extract_text() or '')[:16000] for page in reader.pages[:6])[:MAX_DOCUMENT_CHARS]
    if len(text.split()) < MIN_WORDS:
        raise PageFailure('extraction_failed', 'insufficient_readable_text')
    return text, None, 'pdf'


def publication_reference(html, url, allow_pdf):
    if not isinstance(html, str) or 'citation_' not in html.lower():
        return None
    from lxml.etree import ParserError
    from lxml.html import HTMLParser, fromstring
    try:
        tree = fromstring(html.encode(), parser=HTMLParser(no_network=True, encoding='utf-8'))
    except (ParserError, ValueError):
        return None
    for node in tree.xpath('//head/meta[@name and @content]'):
        name, value = node.get('name').lower(), node.get('content').strip()
        if name == 'citation_doi' and re.fullmatch(r'10\.\d{4,9}/[A-Za-z0-9/._;()\-]{1,150}', value):
            target = 'https://doi.org/' + value
        elif name == 'citation_pdf_url' and allow_pdf:
            target = urljoin(url, value)
            if url_host(target) != url_host(url):
                continue
        else:
            continue
        canonical = canonical_source_url(target)
        if canonical and canonical != canonical_source_url(url) and not is_social_url(canonical):
            return canonical
    return None


def _ordered_terms(text: str) -> list[str]:
    text = ''.join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in _normalize_quote(text).casefold())
    tokens = re.findall(r'[^\W_]+', text)
    return [token for token in tokens if (len(token) >= 3 or token.isdecimal()) and token not in STOP_WORDS]


def _terms(text: str) -> set[str]:
    return set(_ordered_terms(text))


def _covers_proposition(text: str, terms: set[str]) -> bool:
    matches = terms & _terms(text)
    numbers = {term for term in terms if term.isdecimal()}
    return len(matches) >= max(2, len(terms) * 0.6) and numbers <= matches


JINA_FIRST_SECONDS = 7.0
HARD_WORDING = re.compile(
    r'\b(?:because|causes?|caused|leads? to|due to|only|unless|if|except|more than|less than|first|largest|most)\b'
    r'|بسبب|يسبب|تسبب|يؤدي|[اأ]دى [اإ]لى|لأن|لان|فقط|[اإ]لا |بشرط|[اأ]كثر من|[اأ]قل من|[اأ]ول |[اأ]كبر|(?<!\w)لو ', re.IGNORECASE)
LONG_CLAIM_TERMS = 12
ARABIC_PREFIX = re.compile(r'^(?:وال|بال|فال|كال|لل|ال|و|ب|ل)(?=[\u0621-\u064a]{3})')


def _word_stems(text: str) -> set[str]:
    return {ARABIC_PREFIX.sub('', term) for term in _terms(text)}


def _claim_stems(claim) -> list[set[str]]:
    """The claim's own words, and its other-language search words, as alternatives."""
    return [stems for stems in (_word_stems(claim.text), _word_stems(claim.search_query_alt or '')) if stems]


def snippet_sites(claim, sources: list[dict]) -> int:
    """Independent sites whose title and excerpt carry most of the claim and all its numbers."""
    numbers = {term for term in _terms(claim.text) if term.isdecimal()}
    sites = set()
    for source in sources:
        if 'review_date' in source or is_social_url(source['url']):
            continue
        found = _word_stems(f"{source['title']} {source['snippet']}")
        if numbers <= found and any(len(stems & found) >= max(2, .6 * len(stems)) for stems in _claim_stems(claim)):
            sites.add(source_domain(url_host(source['url'])))
    return len(sites)


GONE_PAGE_CODES = {'http_404', 'http_410'}


def needs_pages(claim, sources: list[dict], main: bool) -> bool:
    """Central claims always open pages (the policy needs one). Secondary claims open pages only when they are
    long, compound or qualified and few snippet sites state them."""
    if main:
        return True
    terms = _ordered_terms(claim.text)
    difficulty = ((len(terms) >= LONG_CLAIM_TERMS) + (sum(term.isdecimal() for term in terms) >= 2)
                  + bool(HARD_WORDING.search(claim.text)))
    return difficulty >= 2 and snippet_sites(claim, sources) < 2


def rank_hybrid_pages(sources: list[dict], claim, limit: int, exclusions: dict[int, str]) -> list[int]:
    """Pages most likely to settle the claim: rare details over shared topic words, one page per site."""
    texts = {}
    for index, source in enumerate(sources):
        if 'review_date' in source:
            continue
        if is_social_url(source['url']):
            exclusions[index] = 'social_domain'
        elif canonical_source_url(source['url']) is None:
            exclusions[index] = 'invalid_https_target'
        else:
            texts[index] = _word_stems(f"{source['title']} {source['snippet']}")
    scores = []
    for index, found in texts.items():
        best = 0.0
        for stems in _claim_stems(claim):
            weights = {stem: (2 if stem.isdecimal() or stem.isascii() else 1) / sum(
                stem in other for other in texts.values()) ** .5 if any(stem in other for other in texts.values()) else 1
                for stem in stems}
            best = max(best, sum(weights[stem] for stem in stems & found) / sum(weights.values()))
        if best < .15:
            exclusions[index] = 'insufficient_term_match'
            continue
        snippet = sources[index]['snippet'].rstrip()
        host = url_host(sources[index]['url'])
        primary = host.endswith(('.gov', '.gov.eg', '.gov.uk', '.edu', '.int')) or host == 'doi.org'
        # A cut-off excerpt hides the rest of a promising page, so opening it adds most.
        scores.append((-(best + .1 * ('...' in snippet or '…' in snippet) + .1 * primary), index))
    chosen, seen = [], set()
    if not scores:  # paraphrased or other-language results: trust the search engine's own order
        scores = [(0, index) for index, reason in exclusions.items() if reason == 'insufficient_term_match']
        for _, index in scores:
            exclusions.pop(index)
    for _, index in sorted(scores):
        site = source_domain(url_host(sources[index]['url']))
        if site in seen:
            exclusions[index] = 'same_site'
        elif len(chosen) >= limit:
            exclusions[index] = 'rank_or_claim_cap'
        else:
            chosen.append(index)
            seen.add(site)
    return chosen


def select_pages(sources: list[dict], text: str, registry: SourceRegistry | None, limit: int,
                 *, search_query: str = '', alt_query: str = '', exclusions: dict[int, str] | None = None) -> list[int]:
    if exclusions is None:
        exclusions = {}
    proposition = _ordered_terms(text)
    terms = set(proposition)
    query_terms = _terms(search_query) - terms
    alt_terms = _terms(alt_query)
    phrases = set(zip(proposition, proposition[1:]))
    candidates, alternates = [], set()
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
        # A page in the other language shares no words with the claim, so it is matched on the second query.
        alt_overlap = alt_terms & candidate_terms
        if len(alt_overlap) < 2 or len(alt_overlap) <= len(overlap):
            alt_overlap = set()
        if overlap or len(query_overlap) >= 2 or alt_overlap:
            host = httpx.URL(canonical).host
            known = registry is not None and (host in registry.trusted_hosts or canonical in registry.by_url)
            nearby = phrases & set(zip(tokens, tokens[1:]))
            primary = host.endswith(('.gov', '.gov.eg', '.gov.uk', '.edu')) or host in {
                'doi.org', 'arxiv.org', 'who.int', 'worldbank.org', 'oecd.org',
            }
            score = (3 * len(overlap) + len(terms & title) + 3 * len(nearby)
                     + 3 * sum(term.isdecimal() for term in overlap) + 2 * bool(title & RECORD_TERMS)
                     + (2 if primary and len(overlap) >= 2 else 0))
            if alt_overlap:
                alternates.add(index)
                score = (3 * len(alt_overlap) + len(alt_terms & title)
                         + 3 * sum(term.isdecimal() for term in alt_overlap) + 2 * bool(title & RECORD_TERMS)
                         + 2 * primary)
            candidates.append((-score, -len(query_overlap), not known, index, canonical))
        else:
            exclusions[index] = 'insufficient_term_match'
    candidates.sort()
    if alternates and limit > 1:
        # One place for the best page in each language: their scores count different words.
        best = [next((item for item in candidates if (item[3] in alternates) is group), None) for group in (False, True)]
        lead = sorted(item for item in best if item)
        candidates = lead + [item for item in candidates if item not in lead]
    seen, selected = set(), []
    for _, _, _, index, canonical in candidates:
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


SENTENCE_END = re.compile(r'[.!?؟۔](?=\s)|\n')
SEGMENT_CHARS = 300


def _stems(text: str) -> list[str]:
    """Terms with Arabic conjunctions, prepositions and the article removed (وبالحديد -> حديد)."""
    stems = []
    for term in _ordered_terms(text):
        bare = re.sub(r'^[وف]?(?:[بك]?ال|لل)(?=\w{3})', '', term)
        stems.append(bare)
    return stems


def _segments(document: str) -> list[tuple[int, int]]:
    """Sentence spans. A run without punctuation (captions, tables) is cut at spaces."""
    spans, start = [], 0
    ends = [match.end() for match in SENTENCE_END.finditer(document)] + [len(document)]
    for end in ends:
        while end - start > SEGMENT_CHARS:
            cut = document.rfind(' ', start + SEGMENT_CHARS // 2, start + SEGMENT_CHARS)
            cut = cut + 1 if cut > 0 else start + SEGMENT_CHARS
            spans.append((start, cut))
            start = cut
        if document[start:end].strip():
            spans.append((start, end))
        start = end
    return spans


def evidence_excerpt(document: str, claim: str, limit: int, *, search_query: str = '', snippet: str = '') -> str:
    """Only the sentences that bear on the claim, each with its neighbours, in document order.

    Every piece is an exact substring, so quotes still verify. The search snippet locates the passage when the
    page and the claim are in different languages."""
    if len(document) <= SEGMENT_CHARS:
        return document
    spans = _segments(document)
    words = [set(_stems(document[start:end])) for start, end in spans]
    claim_terms = set(_stems(claim))
    query_terms = set(_stems(search_query)) - claim_terms
    snippet_terms = set(_stems(snippet)) - claim_terms - query_terms
    wanted = claim_terms | query_terms | snippet_terms
    frequency = {term: sum(term in found for found in words) for term in wanted}
    ordered = _stems(claim)
    phrases = set(zip(ordered, ordered[1:]))

    def weight(term):
        rarity = 1 + log(len(spans) / frequency[term])  # a word on every line says little about where to look
        base = 1.0 if term in claim_terms else 0.5
        return base * rarity * (2 if term.isdecimal() and term in claim_terms else 1)

    scores = []
    for index, (start, end) in enumerate(spans):
        score = sum(weight(term) for term in wanted & words[index])
        tokens = _stems(document[start:end]) if score else []
        scores.append(score + sum(phrase in phrases for phrase in zip(tokens, tokens[1:])))
    best = max(scores, default=0)
    if not best:
        return document[:min(limit, SEGMENT_CHARS)].strip()
    chosen, used = set(), 0
    for rank, index in enumerate(sorted(range(len(spans)), key=lambda i: (-scores[i], i))):
        if scores[index] < 0.45 * best:
            break
        # The sentence after often holds the qualification; the one before names what "it" is.
        for part in (index, index + 1, index - 1) if rank < 3 else (index,):
            if 0 <= part < len(spans) and part not in chosen:
                size = spans[part][1] - spans[part][0]
                if used + size + 1 <= limit:
                    chosen.add(part)
                    used += size + 1
    pieces, previous = [], None
    for index in sorted(chosen):
        start, end = spans[index]
        if previous is not None and not document[previous:start].strip():
            pieces[-1] = (pieces[-1][0], end)
        else:
            pieces.append((start, end))
        previous = end
    return '\n'.join(document[start:end].strip() for start, end in pieces)


RESEARCH_SITES = (
    'ncbi.nlm.nih.gov', 'europepmc.org', 'doi.org', 'arxiv.org', 'biorxiv.org', 'medrxiv.org', 'nature.com', 'science.org',
    'sciencedirect.com', 'cell.com', 'thelancet.com', 'nejm.org', 'bmj.com', 'jamanetwork.com', 'cochranelibrary.com',
    'springer.com', 'biomedcentral.com', 'wiley.com', 'plos.org', 'frontiersin.org', 'mdpi.com', 'oup.com',
    'tandfonline.com', 'sagepub.com', 'cambridge.org', 'pnas.org', 'ahajournals.org', 'jstor.org', 'semanticscholar.org',
)
SUMMARY_CHARS = 280
_HEADING = r'(?:^|\n|(?<=[.\s]))(?:\d+\.?\s*)?(?:{})(?:\s*[:.\n]\s*|\s+(?=[A-Z\u0621-\u064a]))'
CONCLUSION = re.compile(_HEADING.format('Conclusions?|CONCLUSIONS?|Interpretation|INTERPRETATION|الخلاصة|الاستنتاجات?|الخاتمة'))
RESULTS = re.compile(_HEADING.format('Results|RESULTS|Findings|FINDINGS|النتائج'))
ABSTRACT = re.compile(_HEADING.format('Abstract|ABSTRACT|الملخص|ملخص البحث|المستخلص'))


def _research_site(url: str) -> bool:
    host = url_host(url)
    return any(host == site or host.endswith('.' + site) for site in RESEARCH_SITES)


def _is_research(url: str, document: str) -> bool:
    if _research_site(url):
        return True
    return bool(ABSTRACT.search(document) and re.search(r'\bdoi(?:\.org/|:\s*)10\.\d{4}', document, re.IGNORECASE))


def _opening(document: str, start: int) -> str:
    """Whole sentences from a position, within the summary budget."""
    text = document[start:start + SUMMARY_CHARS * 2].lstrip()
    if len(text) <= SUMMARY_CHARS:
        return text.strip()
    ends = [match.end() for match in re.finditer(r'[.!?؟](?=\s)', text) if match.end() <= SUMMARY_CHARS]
    return text[:ends[-1] if ends else text.rfind(' ', 0, SUMMARY_CHARS)].strip()


def _section(pattern, document: str, begin: int = 0, end: int | None = None) -> tuple[int, str] | None:
    """The first heading followed by real sentences. Menus and tables of contents also list the headings."""
    for match in pattern.finditer(document, begin, len(document) if end is None else end):
        text = _opening(document, match.end())
        line = text.split('\n', 1)[0]
        if len(line) >= 30 and re.search(r'[.!?؟](?:\s|$)', text) and text.count('\n') <= 2:
            return match.start(), text
    return None


def research_summary(document: str, url: str) -> list[str]:
    """What a research page itself reports: its abstract (the results part if marked) and its conclusion.

    The first conclusion after the abstract is used, which is the abstract's own when it has one."""
    if not _is_research(url, document):
        return []
    # A structured abstract opens with its own "Background:" heading, so its first line can be short.
    heading = next((match for match in ABSTRACT.finditer(document)
                    if re.search(r'[.!?؟]\s', document[match.end():match.end() + SUMMARY_CHARS])), None)
    begin = heading.end() if heading else 0
    parts = []
    conclusion = _section(CONCLUSION, document, begin)
    results = _section(RESULTS, document, begin, min(begin + 4000, conclusion[0] if conclusion else len(document)))
    if results:
        parts.append(results[1])
    elif heading:
        parts.append(_opening(document, begin))
    if conclusion:
        parts.append(conclusion[1])
    elif url_host(url) == 'pubmed.ncbi.nlm.nih.gov':
        # An unstructured abstract states its conclusion last.
        paragraph = max(document.split('\n'), key=len)
        spans = _segments(paragraph)
        at = next((start for start, _ in reversed(spans) if len(paragraph) - start >= SUMMARY_CHARS // 2), 0)
        parts.append(_opening(paragraph, at))
    return [part for part in parts if len(part) >= 25]


def page_evidence(document: str, claim: str, limit: int, url: str, *, search_query: str = '', snippet: str = '') -> str:
    """The sentences about the claim, plus the abstract and conclusion of a research page."""
    excerpt = evidence_excerpt(document, claim, limit, search_query=search_query, snippet=snippet)
    for part in research_summary(document, url):
        if part not in excerpt:
            excerpt += '\n' + part
    return excerpt


BLOCK_PAGE = re.compile(
    r'not a robot|verify(?:ing)? (?:that )?you are (?:a )?human|checking your browser|enable javascript and cookies|'
    r'web server is down|error code:? 5\d\d|host error|attention required|access denied|request blocked|'
    r'complete the security check|security verification|just a moment|too many requests|'
    r'التحقق من أنك لست|لست روبوت', re.IGNORECASE)


def is_block_page(text: str) -> bool:
    """A robot check or server error returned in place of the page. Reported, never worked around."""
    return len(text) < 1500 and bool(BLOCK_PAGE.search(text))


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


FALLBACK_STATUSES = {'blocked', 'timeout', 'network_error', 'extraction_failed', 'inaccessible'}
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


PARSER_DOCUMENTS = 50  # recycle a parser process so untrusted pages cannot accumulate state in it


class PageRetriever:
    """Share a bounded successful-content cache and coalesce repeated URLs."""

    def __init__(self, settings: CrawlSettings, *, transport=None, resolver=resolve_host, extractor=None):
        self.settings = settings
        self.resolver = resolver
        self.extractor = extractor
        self.client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False,
            limits=httpx.Limits(max_connections=settings.concurrency, max_keepalive_connections=0),
        )
        # Separate client for fixed, public API hosts (Wikipedia, NCBI, Europe PMC).
        self.jina_paused_until = 0.0
        self.api_client = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=True)
        self.slots = asyncio.Semaphore(settings.concurrency)
        self.cache: OrderedDict[str, tuple[float, PageResult]] = OrderedDict()
        self.inflight: dict[str, InFlightPage] = {}
        self.loads: set[asyncio.Task] = set()
        self.parsers: list = []  # idle (process, documents served)

    async def close(self):
        tasks = list(self.loads)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        while self.parsers:
            await self._kill_parser(self.parsers.pop()[0])
        await self.client.aclose()
        await self.api_client.aclose()

    async def warm(self):
        """Start the parser processes before the first page needs one."""
        if self.extractor is None:
            started = await asyncio.gather(*(self._spawn_parser() for _ in range(self.settings.concurrency)))
            self.parsers.extend((process, 0) for process in started)

    @staticmethod
    async def _kill_parser(process):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()

    async def _spawn_parser(self):
        environment = {name: os.environ[name] for name in (
            'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR', 'USERPROFILE', 'LOCALAPPDATA',
            'APPDATA', 'HOME', 'PYTHONPATH',
        ) if name in os.environ}
        environment['LITELLM_LOCAL_MODEL_COST_MAP'] = 'True'
        environment['CRAWL4AI_NO_CLOUD_NOTICE'] = '1'
        return await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'app.document_parser', cwd=Path(__file__).resolve().parents[1],
            env=environment, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
        )

    async def parse(self, document, url):
        if self.extractor is not None and isinstance(document, str):
            return await self.extractor(document, url)
        body = document.encode() if isinstance(document, str) else document
        header = json.dumps({'pdf': isinstance(document, bytes), 'url': url, 'mode': self.settings.extractor,
                             'length': len(body)}).encode()
        process, served = None, 0
        while self.parsers and process is None:
            process, served = self.parsers.pop()
            if process.returncode is not None:
                await process.communicate()
                process, served = None, 0
        if process is None:
            process = await self._spawn_parser()
        try:
            process.stdin.write(header + b'\n' + body)
            await process.stdin.drain()
            size = int(await process.stdout.readline())
            response = json.loads(await process.stdout.readexactly(size))
        except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
            await self._kill_parser(process)
            raise PageFailure('extraction_failed', 'parser_process_failed') from exc
        except asyncio.CancelledError:
            await self._kill_parser(process)
            raise
        if served + 1 < PARSER_DOCUMENTS and len(self.parsers) < self.settings.concurrency:
            self.parsers.append((process, served + 1))
        else:
            await self._kill_parser(process)
        if 'error' in response:
            raise PageFailure(*response['error'])
        return response['result']

    async def _download(self, url: str, transfer: Transfer) -> tuple[str, str, bool]:
        visited = set()
        for hop in range(self.settings.max_redirects + 1):
            transfer.require_interest()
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
                headers={'Host': host, 'User-Agent': 'Trustik evidence retrieval',
                         'Accept': ('text/html, application/xhtml+xml, application/pdf' if self.settings.pdf_enabled
                                    else 'text/html, application/xhtml+xml'), 'Accept-Encoding': 'identity'},
                extensions={'sni_hostname': host},
            )
            transfer.require_interest()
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
                pdf = content_type == 'application/pdf'
                if pdf and (not self.settings.pdf_enabled or find_spec('pypdf') is None):
                    raise PageFailure('unsupported_content', 'pdf_response')
                if not pdf and content_type not in {'text/html', 'application/xhtml+xml'}:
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
                if pdf and content.startswith(b'%PDF-') and not truncated:
                    return bytes(content), canonical, False
                if pdf or content.startswith(b'%PDF-'):
                    raise PageFailure('unsupported_content', 'pdf_response')
                html = _decode(bytes(content), response.headers.get('content-type', ''), truncated=truncated, strict=True)
                return html, canonical, truncated
            finally:
                await response.aclose()
        raise PageFailure('inaccessible', 'redirect_limit_or_missing_location')

    async def _load(self, url: str, transfer: Transfer, trace, allow_archive: bool = False) -> PageResult:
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

        if self.settings.hybrid and self.settings.jina_enabled and open_apis.match(url) is None:
            try:
                async with asyncio.timeout(max(.1, transfer.deadline - time.perf_counter())), self.slots:
                    transfer.require_interest()
                    transfer.started = True
                    dashboard('fetch', 'running')
                    # At least a third of the remaining time stays for the direct download.
                    limit = max(.5, min(JINA_FIRST_SECONDS, (transfer.deadline - time.perf_counter()) * 2 / 3))
                    found = await self._jina(url, transfer, limit, 'direct')
            except (TimeoutError, PageFailure):
                found = None
            if found is not None:
                text, published, _ = found
                text = text[:MAX_DOCUMENT_CHARS]
                published = str(published or '')[:10]
                dashboard('fetch', 'done')
                meta = DocumentRetrieval(
                    status='retrieved', cache='fresh', final_url=url, extractor='jina_reader',
                    document_id='page_' + sha256((url + '\n' + text).encode('utf-8')).hexdigest()[:24],
                    retrieved_at=datetime.now(timezone.utc).isoformat(),
                    published_on=published if re.fullmatch(r'\d{4}-\d\d-\d\d', published) else None)
                return self._finish(url, transfer, started, meta, text, report)
        try:
            async with asyncio.timeout(self.settings.timeout_seconds), self.slots:
                if time.perf_counter() >= transfer.deadline:
                    raise TimeoutError
                transfer.require_interest()
                transfer.started = True
                dashboard('fetch', 'running')
                api = await self._open_api(url, transfer)
                if api is not None:  # official interface answered; skip the page download
                    text, final_url, extractor = api
                    dashboard('fetch', 'done')
                    document_id = 'page_' + sha256((url + '\n' + text).encode('utf-8')).hexdigest()[:24]
                    meta = DocumentRetrieval(status='retrieved', document_id=document_id, final_url=url, cache='fresh',
                                             retrieved_at=datetime.now(timezone.utc).isoformat(), extractor=extractor)
                    return self._finish(url, transfer, started, meta, text[:MAX_DOCUMENT_CHARS], report)
                html, final_url, truncated = await self._download(url, transfer)
                dashboard('fetch', 'done')
                retrieved_at = datetime.now(timezone.utc).isoformat()
                transfer.enter('extraction')
                dashboard('crawl', 'running')
                try:
                    text, published_on, *used = await self.parse(html, final_url)
                    if is_block_page(text):
                        raise PageFailure('blocked', 'access_challenge')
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
                                     primary_reference_url=publication_reference(html, final_url, self.settings.pdf_enabled),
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
        if text is None and meta.status in FALLBACK_STATUSES and time.perf_counter() < transfer.deadline:
            alternative = await self._fallback(url, transfer, allow_archive)
            if alternative is not None:
                text, source_url, extractor = alternative
                meta = DocumentRetrieval(status='retrieved', cache='fresh', final_url=url, extractor=extractor,
                                         document_id='page_' + sha256((url + '\n' + text).encode('utf-8')).hexdigest()[:24],
                                         retrieved_at=datetime.now(timezone.utc).isoformat())
                dashboard('fetch', 'done')
        if meta.status != 'retrieved' and transfer.started:
            dashboard('crawl' if final_url is not None else 'fetch', 'failed')
        meta.body_truncated = truncated or None
        return self._finish(url, transfer, started, meta, text, report)

    async def _open_api(self, url: str, transfer: Transfer):
        """Try the site's official interface; any failure falls back to the normal download."""
        if not self.settings.open_apis_enabled or open_apis.match(url) is None:
            return None
        try:
            remaining = max(0.5, min(self.settings.timeout_seconds, transfer.deadline - time.perf_counter()))
            transfer.requests += 1
            result = await open_apis.fetch(url, self.api_client, contact=self.settings.open_api_contact, timeout=remaining)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return None
        if result is None or len(_clean_text(result[0]).split()) < MIN_WORDS:
            return None
        return _clean_text(result[0]), result[1], result[2]

    async def _jina(self, url: str, transfer: Transfer, timeout: float, engine: str):
        """(text, publication time) from Jina Reader, or None. A spent allowance pauses it for a minute."""
        if not self.settings.jina_enabled or time.monotonic() < self.jina_paused_until:
            return None
        headers = {'Accept': 'application/json', 'X-Return-Format': 'text', 'X-Engine': engine}
        if self.settings.jina_api_key:
            headers['Authorization'] = f'Bearer {self.settings.jina_api_key}'
        try:
            transfer.requests += 1
            response = await self.api_client.get('https://r.jina.ai/' + url, headers=headers, timeout=timeout)
            if response.status_code in {401, 402, 429}:
                self.jina_paused_until = time.monotonic() + 60
            if response.status_code == 200:
                data = response.json().get('data') or {}
                text = _clean_text(data.get('content') or data.get('text') or '')
                warning = str(data.get('warning') or '').casefold()
                final = data.get('url')
                if (len(text.split()) >= MIN_WORDS and not is_block_page(text)
                        and not (isinstance(final, str) and is_social_url(final))
                        and not re.search(r'\b(40[1-3]|429|blocked|captcha)\b', warning)):
                    return text, data.get('publishedTime'), str(response.url)
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return None

    async def _fallback(self, url: str, transfer: Transfer, allow_archive: bool):
        """Blocked or failed page: archived copy (claims with no time reference), then Jina Reader."""
        def remaining():
            return max(0.5, min(self.settings.timeout_seconds, transfer.deadline - time.perf_counter() + 2))
        if allow_archive and self.settings.wayback_enabled:
            try:
                transfer.requests += 1
                lookup = await self.api_client.get('https://archive.org/wayback/available', params={'url': url},
                                                   timeout=remaining())
                snapshot = (lookup.json().get('archived_snapshots') or {}).get('closest') or {}
                if snapshot.get('available') and str(snapshot.get('status', '200')).startswith('2'):
                    # id_ asks for the original page bytes without the Wayback toolbar.
                    raw_url = re.sub(r'/web/(\d+)/', r'/web/\1id_/', snapshot['url'], count=1)
                    transfer.requests += 1
                    page = await self.api_client.get(raw_url, timeout=remaining())
                    if page.status_code == 200 and 'html' in page.headers.get('content-type', 'text/html'):
                        text, *_ = await self.parse(page.text, url)
                        if len(text.split()) >= MIN_WORDS and not is_block_page(text):
                            return text[:MAX_DOCUMENT_CHARS], raw_url, 'wayback'
            except (httpx.HTTPError, ValueError, KeyError, TypeError, PageFailure):
                pass
        if not self.settings.hybrid:  # hybrid mode has already asked Jina first
            found = await self._jina(url, transfer, remaining() + 5, self.settings.jina_engine)
            if found is not None:
                return found[0][:MAX_DOCUMENT_CHARS], found[2], 'jina_reader'
        return None

    def _finish(self, url, transfer, started, meta, text, report):
        report(meta.status, meta.error_code, meta.extractor)
        meta.duration_ms = round((time.perf_counter() - started) * 1000, 3)
        meta.http_requests = transfer.requests
        meta.bytes_received = transfer.received
        meta.attempted = transfer.started
        result = PageResult(meta, text)
        blocked = meta.error_code in {'http_401', 'http_402', 'http_403'}
        if self.settings.cache_entries and (text is not None and self.settings.cache_ttl_seconds
                                            or blocked and self.settings.negative_ttl_seconds):
            self.cache[url] = (time.monotonic(), result)
            if len(self.cache) > self.settings.cache_entries:
                self.cache.popitem(last=False)
        return result

    async def get(self, url: str, *, deadline: float, stage_budget: bool = False, trace=None, interested=lambda: True,
                  allow_archive: bool = False) -> PageResult:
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
            ttl = self.settings.cache_ttl_seconds if result.text is not None else self.settings.negative_ttl_seconds
            if time.monotonic() - stored < ttl:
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
            page = InFlightPage(asyncio.create_task(self._load(canonical, transfer, trace, allow_archive)), transfer)
            self.loads.add(page.task)
            page.task.add_done_callback(self.loads.discard)
            self.inflight[canonical] = page
        page.transfer.deadline = max(page.transfer.deadline, deadline)
        page.waiters += 1
        waiter = object()
        page.transfer.interests[waiter] = interested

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
            del page.transfer.interests[waiter]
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
             and (_covers_proposition(item.document_retrieval.passage, terms)
                  or claim.search_query_alt
                  and _covers_proposition(item.document_retrieval.passage, _terms(claim.search_query_alt)))]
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


SECOND_LOOK_SKIPS = {'rank_or_claim_cap', 'snippets_sufficient', 'sufficient_page_candidates', 'insufficient_term_match',
                     'same_site', 'retrieval_budget'}


async def open_more_pages(retriever: PageRetriever, sources: list[dict], evidence: list[Evidence],
                          claim: ExtractedClaim, deadline: float, *, limit: int = 3, interested=lambda: True) -> int:
    """Second look: open the best pages the first pass skipped (page cap, budget, snippets judged enough).
    Returns the number of pages read."""
    skipped = [index for index, item in enumerate(evidence)
               if item.provider == 'serper_search' and item.document_retrieval is not None
               and item.document_retrieval.status == 'not_selected'
               and item.document_retrieval.error_code in SECOND_LOOK_SKIPS]
    if not skipped or deadline <= time.perf_counter():
        return 0
    view = [{**sources[index], 'snippet': sources[index].get('search_snippet') or sources[index].get('snippet') or ''}
            for index in skipped]
    order = rank_hybrid_pages(view, claim, limit, {})
    if not order:  # nothing shares the claim's words: take the search engine's order
        order = list(range(min(limit, len(view))))
    allow_archive = not claim.time_reference or bool(claim.time_scope and claim.time_scope.kind == 'timeless')

    async def read(index):
        source, item = sources[index], evidence[index]
        result = await retriever.get(source['url'], deadline=deadline, stage_budget=True, interested=interested,
                                     allow_archive=allow_archive)
        item.document_retrieval = result.retrieval
        source['document_status'] = result.retrieval.status
        if result.text is None:
            return 0
        passage = page_evidence(result.text, claim.text, retriever.settings.passage_chars, source['url'],
                                search_query=claim.search_terms, snippet=source.get('search_snippet') or '')
        item.document_retrieval = result.retrieval.model_copy(update={'passage': passage})
        source['retrieved_page_content'] = passage
        if result.retrieval.body_truncated:
            source['page_body_truncated'] = True
        if result.retrieval.final_url != source['url']:
            source['document_url'] = result.retrieval.final_url
        source['page_published_date'] = result.retrieval.published_on
        source['evidence_retrieved_at'] = result.retrieval.retrieved_at
        return 1

    return sum(await asyncio.gather(*(read(skipped[k]) for k in order[:limit])))


async def enrich_sources(retriever: PageRetriever, sources: list[dict], evidence: list[Evidence],
                         claim: ExtractedClaim, registry: SourceRegistry | None, deadline: float,
                         *, minimum: int, prefer_known: bool, trace=None, interested=lambda: True,
                         stage_cache=None, checkpoint=None, main: bool = True) -> None:
    for source in sources:
        if 'snippet' not in source:
            source['snippet'] = source.get('search_snippet', '')
    exclusions = {}
    if not retriever.settings.hybrid:
        ranked = select_pages(sources, claim.text, registry if prefer_known else None, retriever.settings.pages_per_claim,
                              search_query=claim.search_query, alt_query=claim.search_query_alt or '', exclusions=exclusions)
    elif needs_pages(claim, sources, main):
        # One spare replaces a page that fails to open.
        ranked = rank_hybrid_pages(sources, claim, retriever.settings.pages_per_claim + 1, exclusions)
    else:
        ranked = []
        exclusions.update((index, 'snippets_sufficient') for index in range(len(sources)))
    if not retriever.settings.hybrid and claim.domain in {'health', 'science'} and not any(
            _research_site(sources[index]['url']) for index in ranked):
        # A paper found for an Arabic claim shares no words with it. Read the best one as an extra page.
        paper = next((index for index, reason in sorted(exclusions.items())
                      if reason in {'insufficient_term_match', 'rank_or_claim_cap'}
                      and _research_site(sources[index]['url'])), None)
        if paper is not None:
            exclusions.pop(paper)
            ranked = [*ranked[:1], paper, *ranked[1:]]
    # Central claims open the top pages in parallel: the policy needs an opened page, and snippets rarely suffice.
    target = (min(len(ranked), retriever.settings.pages_per_claim) if retriever.settings.hybrid and main
              else min(len(ranked), minimum, retriever.settings.pages_per_claim))
    remaining = iter(ranked)
    terms = _terms(claim.text)

    async def apply_result(index, result):
        item, source = evidence[index], sources[index]
        item.document_retrieval = result.retrieval
        if result.text is None:
            return
        async def extract():
            return page_evidence(result.text, claim.text, retriever.settings.passage_chars, source['url'],
                                 search_query=claim.search_terms, snippet=source.get('snippet') or '')
        passage = (await stage_cache.get('passage', [CRAWL_VERSION, sha256(result.text.encode()).hexdigest(),
                                                   claim.text, claim.search_terms, retriever.settings.passage_chars,
                                                   'excerpt-2', source['url'], source.get('snippet') or ''], extract)
                   if stage_cache else await extract())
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
    reference_id = f'{claim.claim_id}:primary_reference'

    def follow_reference(result, parent):
        url = result.retrieval.primary_reference_url
        if (not url or not retriever.settings.reformulation_enabled or claim.importance != 'central'
                or deadline-time.perf_counter() < .5
                or any(item.evidence_id == reference_id or canonical_source_url(item.url) == url for item in evidence)):
            return
        index = len(sources)
        host = url_host(url)
        sources.append({'id': index + 1, 'title': 'Publisher-cited record', 'host': host,
                        'url': url, 'snippet': '', 'source_verified': False})
        evidence.append(Evidence(evidence_id=reference_id, provider='serper_search', kind='grounded_source',
                                 title='Publisher-cited record', url=url, publisher=host,
                                 role='uncertain', relevance='partial', stance='unknown',
                                 retrieval_attempt_id=parent.retrieval_attempt_id))
        exclusions[index] = 'retrieval_budget'
        if trace:
            trace('webpage_primary_reference', evidence_id=reference_id, parent_evidence_id=parent.evidence_id,
                  **url_diagnostic(url))
        start(index)

    async def restore_or_retrieve(url, attempt_trace, snippet=''):
        key = 'document:' + sha256(json.dumps([url, claim.text, claim.search_terms], ensure_ascii=False).encode()).hexdigest()
        if checkpoint is not None and key in checkpoint:
            saved = checkpoint[key]
            return PageResult(DocumentRetrieval.model_validate(saved['retrieval']), saved['passage'])
        # An archived copy is acceptable only when the claim names no time (stable facts).
        result = await retriever.get(url, deadline=deadline, stage_budget=True, trace=attempt_trace, interested=interested,
                                     allow_archive=not claim.time_reference or bool(claim.time_scope and claim.time_scope.kind == 'timeless'))
        if checkpoint is not None and result.text is not None:
            checkpoint[key] = {
                'retrieval': result.retrieval.model_dump(mode='json'),
                'passage': page_evidence(result.text, claim.text, retriever.settings.passage_chars, url,
                                         search_query=claim.search_terms, snippet=snippet),
            }
            checkpoint.persist()
        return result

    def start(index):
        if not interested():
            evidence[index].document_retrieval = DocumentRetrieval(status='not_selected', error_code='visit_skipped')
            return
        if deadline <= time.perf_counter():
            evidence[index].document_retrieval = DocumentRetrieval(status='not_selected', error_code='retrieval_budget')
            return

        def attempt_trace(event, **fields):
            trace(event, evidence_id=evidence[index].evidence_id, **fields)

        scheduled.add(index)
        task = asyncio.create_task(restore_or_retrieve(sources[index]['url'], attempt_trace if trace else None,
                                                       sources[index].get('snippet') or ''))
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
                index = pending.pop(task)
                await apply_result(index, result)
                follow_reference(result, evidence[index])
                successes += result.text is not None
                budget_expired |= result.retrieval.error_code == 'retrieval_budget'
            while candidate is not None and (successes + len(pending) < target
                                             or not pending and not retriever.settings.hybrid):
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
        spare = retriever.settings.hybrid and successes >= target
        evidence[candidate].document_retrieval = DocumentRetrieval(
            status='not_selected', error_code='rank_or_claim_cap' if spare else 'retrieval_budget')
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
        if item.document_retrieval.error_code in GONE_PAGE_CODES:
            source['page_gone'] = True  # the page no longer exists, so its search excerpt cannot be verified
        if trace:
            doc = item.document_retrieval
            trace('webpage_selection', evidence_id=item.evidence_id, **url_diagnostic(item.url),
                  status=doc.status, reason=doc.error_code, ranked=index in ranked_indices,
                  scheduled=index in scheduled, search_attempt_id=item.retrieval_attempt_id,
                  cache=doc.cache, attempted=doc.attempted, extractor=doc.extractor,
                  duration_ms=doc.duration_ms)
