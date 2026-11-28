"""Code-owned source identity, scoped primary records and conservative report grouping."""
from __future__ import annotations

from datetime import date
from difflib import SequenceMatcher
from functools import cached_property
from hashlib import sha256
from itertools import combinations
import re
import unicodedata
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .models import Evidence, ExtractedClaim, NonBlank, SourceProvenance, Strict


SOURCE_POLICY_VERSION = 'source-reliability-2'
HOST_PATTERN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
TRACKING_KEYS = {'fbclid', 'gclid', 'msclkid'}
SOCIAL_DOMAINS = {
    'reddit.com', 'redd.it', 'facebook.com', 'fb.com', 'fb.watch', 'instagram.com', 'instagr.am',
    'tiktok.com', 'youtube.com', 'youtu.be', 'youtube-nocookie.com', 'x.com', 'twitter.com', 't.co',
    'threads.net', 'threads.com', 'linkedin.com', 'lnkd.in', 'substack.com', 'quora.com', 't.me', 'telegram.me',
    'telegram.org', 'pinterest.com', 'snapchat.com', 'tumblr.com', 'vk.com',
    # Not sources: translators, study cards, lyrics and document dumps.
    'translate.google.com', 'quizlet.com', 'shazam.com', 'scribd.com',
}
WIRE_NAMES = {'reuters': 'reuters', 'the associated press': 'apnews', 'associated press': 'apnews', 'afp': 'afp'}
SYNDICATION = re.compile(
    r'\b(?:originally published by|republished from|syndicated from|reporting by)\s+'
    r'(the associated press|associated press|reuters|afp)\b', re.IGNORECASE,
)


def source_domain(host: str) -> str:
    parts = host.removeprefix('www.').split('.')
    count = 3 if len(parts) > 2 and parts[-2] in {'co', 'com', 'org', 'gov', 'ac'} and len(parts[-1]) == 2 else 2
    return '.'.join(parts[-count:])


def url_host(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or '').rstrip('.')
    except ValueError:
        return ''
    return host if HOST_PATTERN.fullmatch(host) else ''


FACT_CHECKERS = (
    'snopes.com', 'politifact.com', 'factcheck.org', 'fullfact.org', 'factcheck.afp.com', 'factuel.afp.com',
    'misbar.com', 'fatabyyano.net', 'leadstories.com', 'checkyourfact.com', 'africacheck.org', 'boomlive.in',
    'logically.ai', 'factly.in', 'newschecker.in', 'teyit.org', 'maldita.es', 'correctiv.org', 'healthfeedback.org',
    'sciencefeedback.co',
)


def is_fact_checker(url: str) -> bool:
    """A dedicated fact-checking publisher or a news outlet's fact-check section."""
    low = (url or '').casefold()
    host = url_host(url) if url else ''
    return (any(host == site or host.endswith('.' + site) for site in FACT_CHECKERS)
            or any(mark in low for mark in ('/fact-check', '/factcheck', '/fact_check')))


def is_social_url(url: str) -> bool:
    host = url_host(url)
    if host.startswith('translate.google.') or host in {'google.com', 'www.google.com'} and '/goto?' in url:
        return True
    return any(host == domain or host.endswith('.' + domain) for domain in SOCIAL_DOMAINS)


def canonical_source_url(url: str) -> str | None:
    """Normalize only transport and tracking details. Preserve resource path and query order."""
    if '\\' in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        if (parsed.scheme != 'https' or parsed.username is not None or parsed.port not in {None, 443}
                or not HOST_PATTERN.fullmatch(host) or parsed.netloc.lower() not in {host, f'{host}:443'}
                or not parsed.netloc.isascii()):
            return None
    except ValueError:
        return None
    query = []
    for part in parsed.query.split('&') if parsed.query else ():
        name = unquote_plus(part.partition('=')[0]).lower()
        if name not in TRACKING_KEYS and not name.startswith('utm_'):
            query.append(part)
    return urlunsplit(('https', host, parsed.path or '/', '&'.join(query), ''))


def _required_https(value: str) -> str:
    canonical = canonical_source_url(value)
    if canonical is None:
        raise ValueError('expected an HTTPS URL with an ASCII DNS hostname')
    return canonical


class PrimaryClaim(Strict):
    text: NonBlank
    stance: Literal['supports', 'contradicts']
    quote: NonBlank
    time_reference: NonBlank | None = None

    @field_validator('time_reference')
    @classmethod
    def absolute_time_reference(cls, value):
        if value is not None and not re.fullmatch(r'[0-9]{4}', value):
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                raise ValueError('primary scopes use a resolved year or ISO date')
            date.fromisoformat(value)
        return value


class RegisteredReport(Strict):
    url: str
    publisher_id: NonBlank
    originating_report_id: NonBlank
    verification_reference: str
    published_on: date | None = None
    primary_kind: Literal['official_record', 'originating_publication'] | None = None
    primary_claims: list[PrimaryClaim] = Field(default_factory=list)

    @field_validator('url', 'verification_reference')
    @classmethod
    def validate_https(cls, value):
        return _required_https(value)

    @model_validator(mode='after')
    def validate_primary(self):
        if self.primary_claims and self.primary_kind is None:
            raise ValueError('primary claim scopes require a primary record kind')
        return self


class SourceRegistry(Strict):
    schema_version: Literal['1'] = '1'
    trusted_hosts: dict[str, NonBlank] = Field(default_factory=dict)
    reports: list[RegisteredReport] = Field(default_factory=list)

    @field_validator('trusted_hosts')
    @classmethod
    def exact_hosts(cls, value):
        if any(not HOST_PATTERN.fullmatch(host) for host in value):
            raise ValueError('trusted_hosts keys must be exact lowercase ASCII DNS hostnames')
        return value

    @model_validator(mode='after')
    def unique_reports(self):
        if len({report.url for report in self.reports}) != len(self.reports):
            raise ValueError('reports must have distinct canonical URLs')
        for report in self.reports:
            owner = self.trusted_hosts.get(urlsplit(report.url).hostname)
            if owner is not None and owner != report.publisher_id:
                raise ValueError('a registered report must agree with its allowlisted publisher')
        return self

    @cached_property
    def by_url(self) -> dict[str, RegisteredReport]:
        return {report.url: report for report in self.reports}


def default_registry(reputable_sites: tuple[str, ...]) -> SourceRegistry:
    publishers = {'afp.com': 'afp', 'factcheck.afp.com': 'afp', 'reuters.com': 'reuters', 'apnews.com': 'apnews'}
    hosts = {}
    for host in reputable_sites:
        if HOST_PATTERN.fullmatch(host):
            publisher = publishers.get(host, host.removeprefix('www.'))
            hosts[host] = publisher
            if not host.startswith('www.'):
                hosts[f'www.{host}'] = publisher
    return SourceRegistry(trusted_hosts=hosts)


def _digest(text: str) -> str:
    return sha256(text.encode('utf-8')).hexdigest()[:24]


def _claim_text(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFC', text).casefold().split())


def _primary_match(report: RegisteredReport, claim: ExtractedClaim, evidence: Evidence) -> bool:
    passage = evidence.passage_assessment
    if evidence.document_retrieval is not None and (not passage or passage.quote_found_in_page is not True):
        return False
    return bool(passage and claim.claim_type in {'factual', 'attribution'} and any(
        _claim_text(item.text) == _claim_text(claim.text)
        and item.time_reference == claim.time_reference
        and item.stance == passage.stance and item.quote == passage.quote
        for item in report.primary_claims
    ))


def _tokens(text: str) -> tuple[str, ...]:
    text = unicodedata.normalize('NFKD', text).casefold()
    text = ''.join(char for char in text if unicodedata.category(char) != 'Mn' and char != '\u0640')
    return tuple(re.findall(r'[^\W_]+', text)[:512])


def _matching_passages(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    first, second = sorted((first, second))
    return bool(first and (first == second or (min(len(first), len(second)) >= 8
                 and SequenceMatcher(None, first, second, autojunk=False).ratio() >= 0.90)))


def _syndication(evidence: Evidence) -> set[str]:
    if evidence.provider != 'serper_search':
        return set()
    document = evidence.document_retrieval
    text = f'{evidence.title} {evidence.quote_or_summary or ""}\n{(document.passage or "") if document else ""}'
    return {WIRE_NAMES[match.casefold()] for match in SYNDICATION.findall(text)}


def classify_sources(evidence_list: list[Evidence], claim: ExtractedClaim, registry: SourceRegistry) -> None:
    """Annotate sources and group copies from code-checked signals. Model origin hints are recorded, not counted."""
    proofs = []
    for evidence in evidence_list:
        final_url = evidence.document_retrieval.final_url if evidence.document_retrieval else None
        canonical = canonical_source_url(final_url or evidence.url)
        report = registry.by_url.get(canonical) if canonical else None
        host = urlsplit(canonical).hostname if canonical else None
        publisher = registry.trusted_hosts.get(host) if host else None
        kind = report.primary_kind if report else None
        if publisher:
            tier, rule = 'tier_1', 'allowlisted_https_host'
        elif kind:
            tier, rule = 'tier_2', 'registered_primary_url'
        elif report:
            tier, rule = 'unverified', 'untrusted_publisher'
        else:
            tier, rule = 'unverified', 'unregistered_source' if canonical else 'invalid_url'
        provenance = SourceProvenance(
            source_id='source_' + _digest(canonical or evidence.url), canonical_url=canonical,
            publisher_id=publisher or (report.publisher_id if report else None), tier=tier, authentication_rule=rule,
            primary_acceptance_rule=f'registered_{kind}' if kind else None,
            primary_claim_match=_primary_match(report, claim, evidence) if kind else None,
            verification_reference=report.verification_reference if report else None,
            registered_publication_date=report.published_on.isoformat() if report and report.published_on else None,
        )
        evidence.source_provenance = provenance
        proofs.append(report.originating_report_id if report else None)

    _group_reports(evidence_list, proofs)


def _group_reports(evidence_list: list[Evidence], origins: list[str | None]) -> None:
    # A Google result's reviewed claim is different from the publisher's actual review text.
    snippets = [_tokens(evidence.quote_or_summary or '') if evidence.provider == 'serper_search' else ()
                for evidence in evidence_list]
    pages = [_tokens(evidence.document_retrieval.passage or '') if evidence.document_retrieval else ()
             for evidence in evidence_list]
    wires = [_syndication(evidence) for evidence in evidence_list]
    sources = [evidence.source_provenance for evidence in evidence_list]
    parents = list(range(len(sources)))
    links = [set() for _ in sources]

    def find(index):
        while parents[index] != index:
            index = parents[index]
        return index

    for left, right in combinations(range(len(sources)), 2):
        a, b = sources[left], sources[right]
        reasons = set()
        if a.canonical_url and a.canonical_url == b.canonical_url:
            reasons.add('same_canonical_url')
        if origins[left] and origins[left] == origins[right]:
            reasons.add('same_reviewed_report')
        if wires[left] & wires[right] or a.publisher_id in wires[right] or b.publisher_id in wires[left]:
            reasons.add('shared_syndication_attribution')
        if _matching_passages(snippets[left], snippets[right]) or _matching_passages(pages[left], pages[right]):
            reasons.add('matching_passages')
        if reasons:
            parents[find(right)] = find(left)
            links[left].update(reasons)
            links[right].update(reasons)

    components = {}
    for index in range(len(sources)):
        components.setdefault(find(index), []).append(index)
    for component in components.values():
        reviewed = {origins[i] for i in component if origins[i]}
        reasons = sorted(set().union(*(links[i] for i in component)))
        group = None
        if len(reviewed) == 1:
            group = 'report:' + next(iter(reviewed))
        elif len(component) > 1:
            group = 'copies:' + _digest('\n'.join(sorted({sources[i].source_id for i in component})))
        for index in component:
            source = sources[index]
            source.independence_group = group
            if len(reviewed) > 1:
                source.independence_state = 'conflicting_origins'
            elif origins[index]:
                source.independence_state = 'reviewed_origin'
            elif group:
                source.independence_state = 'shared_unverified'
            basis = 'reviewed_report' if origins[index] else 'no_reviewed_origin'
            source.independence_reasons = [basis, *reasons]
