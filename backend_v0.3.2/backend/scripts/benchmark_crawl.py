"""Compare static retrieval with frozen inputs or a bounded public URL sample."""
import argparse
import asyncio
from collections import Counter
from dataclasses import replace
import json
import math
from pathlib import Path
from statistics import median
import time

import httpx

from app.config import CrawlSettings, Settings
from app.crawl import PageRetriever, quote_normalization, relevant_passage, select_pages
from app.models import AnalyzeRequest, VERSION
from app.providers import ClaimCandidate, MockGemini, SearchHit
from app.service import Analyzer


FIXTURE = Path(__file__).resolve().parents[1] / 'tests/fixtures/crawl_pages.json'
PUBLIC_PAGES = [
    {'url': 'https://www.iana.org/help/example-domains', 'title': 'Example Domains',
     'quote': 'are maintained for documentation purposes'},
    {'url': 'https://www.rfc-editor.org/rfc/rfc9110.html', 'title': 'HTTP Semantics',
     'quote': 'HTTP is defined as a stateless protocol'},
]


def load_pages():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))['pages']


def frozen_response(page):
    return httpx.Response(
        page['status'], headers={'Content-Type': 'text/html; charset=utf-8'},
        stream=httpx.ByteStream(page['html'].encode('utf-8')),
    )


def frozen_transport(pages):
    by_host = {httpx.URL(page['url']).host: page for page in pages}
    return httpx.MockTransport(lambda req: frozen_response(by_host[req.headers['host']]))


async def frozen_resolver(host):
    return ('93.184.216.34',)


async def replay_pages(pages):
    retriever = PageRetriever(
        CrawlSettings(cache_entries=0, timeout_seconds=15),
        transport=frozen_transport(pages), resolver=frozen_resolver,
    )
    try:
        deadline = time.perf_counter() + 20
        return await asyncio.gather(*(retriever.get(page['url'], deadline=deadline) for page in pages))
    finally:
        await retriever.close()


def latency(values):
    return {'median_ms': round(median(values), 3), 'p95_ms': round(sorted(values)[math.ceil(len(values)*.95)-1], 3)}


class FrozenProviders(MockGemini):
    def __init__(self, cases):
        super().__init__()
        self.by_quote = {case['quote']: case for case in cases}

    async def extract(self, transcript, language, description, max_claims):
        return [ClaimCandidate(text=quote, source_quote=quote, search_query=quote, importance='central')
                for quote in self.by_quote]

    async def search(self, query):
        page = self.by_quote[query]
        return (SearchHit(page['title'], page['url'], httpx.URL(page['url']).host, page['snippet']),)

    async def evaluate_video(self, transcript, language, extraction, claims, **kwargs):
        supplied = [{**claim, 'sources': [
            {**source, 'snippet': source.get('retrieved_page_content') or source['search_snippet']}
            for source in claim['sources']
        ]} for claim in claims]
        return await super().evaluate_video(transcript, language, extraction, supplied, **kwargs)


async def compare_budgets(runs, *, public=False, delayed=False):
    """One fixed cohort of central claims, each with one preselected candidate."""
    frozen = load_pages()
    pages = [{**page, 'snippet': page['quote']} for page in PUBLIC_PAGES] if public else frozen
    cases = [page for page in pages if select_pages([page], page['quote'], None, 1)]
    await replay_pages(frozen)  # Prime parser imports with a separate retriever and no stored page cache.
    if delayed:
        by_host = {httpx.URL(page['url']).host: page for page in cases}

        async def respond(request):
            host = request.headers['host']
            if host == 'arabic.invalid':
                await asyncio.sleep(3.5)
            return frozen_response(by_host[host])

        transport = httpx.MockTransport(respond)
    else:
        transport = None if public else frozen_transport(cases)

    buckets = {(seconds, cache): [] for seconds in (3, 5) for cache in ('cold', 'warm')}
    provider = FrozenProviders(cases)
    request = AnalyzeRequest(contract_version=VERSION, request_id='replay-request', video_id='12345678',
                             transcript={'text': '\n'.join(provider.by_quote), 'language': 'en',
                                         'source': 'native_captions', 'completeness': 'complete'},
                             options={'max_claims': len(cases) + 1})

    async def replay(retriever, seconds, cache):
        total = None
        phases = Counter()

        def trace(event, **fields):
            if event == 'webpage_transfer':
                phases.update(fields['phase_ms'])

        if public:
            started = time.perf_counter()
            results = await asyncio.gather(*(retriever.get(
                page['url'], deadline=started + seconds, stage_budget=True, trace=trace,
            ) for page in cases))
            passages = [relevant_passage(result.text, page['quote'], retriever.settings.passage_chars)
                        if result.text else '' for page, result in zip(cases, results, strict=True)]
            documents = [result.retrieval for result in results]
            duration = (time.perf_counter() - started) * 1000
        else:
            settings = Settings(checking_mode='passage', crawl=replace(retriever.settings, stage_budget_seconds=seconds))
            analysis = await Analyzer(settings, provider, provider, mock=True, page_retriever=retriever,
                                      event_log=trace).analyze(request)
            if analysis.status != 'completed' or len(analysis.claims) != len(cases):
                raise RuntimeError(f'Frozen analysis was {analysis.status}: {analysis.uncertainty_notes}')
            documents = [claim.evidence[0].document_retrieval for claim in analysis.claims]
            passages = [doc.passage or '' for doc in documents]
            duration = analysis.server_timings.document_retrieval_ms
            total = analysis.server_timings.total_ms
        quotes = [quote_normalization(page['quote'], passage)
                  for page, passage in zip(cases, passages, strict=True)]
        buckets[seconds, cache].append((duration, documents, quotes, total, phases))

    for index in range(runs):
        # Alternate order so both budgets include first- and second-run conditions.
        order = (3, 5) if index % 2 == 0 else (5, 3)
        kwargs = {} if public else {'transport': transport, 'resolver': frozen_resolver}
        retriever = PageRetriever(CrawlSettings(concurrency=2), **kwargs)
        try:
            for seconds in order:
                retriever.cache.clear()
                await replay(retriever, seconds, 'cold')
                if seconds == 5:
                    warm_cache = retriever.cache.copy()
            for seconds in order:
                retriever.cache = warm_cache.copy()
                await replay(retriever, seconds, 'warm')
        finally:
            await retriever.close()

    summary = {}
    for (seconds, cache), rows in buckets.items():
        documents = [doc for _, cohort, _, _, _ in rows for doc in cohort]
        quotes = [quote for _, _, matched, _, _ in rows for quote in matched if quote]
        readable = sum(doc.status == 'retrieved' for doc in documents)
        phases = sum((phase for _, _, _, _, phase in rows), Counter())
        summary[f'{seconds}s_{cache}'] = {
            'retrieval': latency([duration for duration, _, _, _, _ in rows]),
            'central_claims_with_reference_passage': len(quotes),
            'eligible_central_claims': len(documents),
            'readable_passages_per_cohort': readable / runs,
            'reference_passages_per_cohort': len(quotes) / runs,
            'readable_without_reference_quote': readable - len(quotes),
            'quote_matches': dict(Counter(quotes)),
            'matches_by_host': {
                httpx.URL(page['url']).host: sum(matched[index] is not None for _, _, matched, _, _ in rows)
                for index, page in enumerate(cases)
            },
            'http_requests': sum(doc.http_requests or 0 for doc in documents),
            'outcomes': dict(Counter(f'{doc.status}:{doc.error_code}' if doc.error_code else doc.status for doc in documents)),
            'extractors': dict(Counter(doc.extractor for doc in documents if doc.extractor)),
            'total_transfer_phase_ms': {phase: round(ms, 3) for phase, ms in phases.items()},
        }
        if not public:
            summary[f'{seconds}s_{cache}']['simulated_analysis'] = latency([total for _, _, _, total, _ in rows])
    return {'runs_per_condition': runs, 'concurrency': 2, 'scope': 'crawl_only' if public else 'simulated_analysis',
            'input': 'public' if public else 'frozen_delayed' if delayed else 'frozen',
            'excluded_by_selection': len(pages) - len(cases), 'results': summary}


async def benchmark(runs):
    pages = load_pages()
    started = time.perf_counter()
    await replay_pages(pages)  # Include the first parser import in cold latency only.
    cold = round((time.perf_counter() - started) * 1000, 3)
    snippet_ms, page_ms = [], []
    for _ in range(runs):
        started = time.perf_counter()
        in_snippet = [page['quote'] in page['snippet'] for page in pages]
        snippet_ms.append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        results = await replay_pages(pages)
        in_page = [bool(result.text and quote_normalization(page['quote'], result.text))
                   for page, result in zip(pages, results, strict=True)]
        page_ms.append((time.perf_counter() - started) * 1000)
    return {
        'runs': runs, 'pages_per_run': len(pages), 'cold_replay_ms': cold,
        'snippet': {**latency(snippet_ms), 'quotes_present': sum(in_snippet),
                    'text_characters': sum(len(page['snippet']) for page in pages), 'http_requests': 0,
                    'html_body_bytes': 0},
        'static_page': {**latency(page_ms), 'quotes_present': sum(in_page),
                        'text_characters': sum(len(result.text or '') for result in results),
                        'http_requests': sum(result.retrieval.http_requests for result in results),
                        'html_body_bytes': sum(result.retrieval.bytes_received for result in results),
                        'status_counts': dict(Counter(result.retrieval.status for result in results))},
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs', type=int, default=20)
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument('--compare-budgets', action='store_true')
    comparison.add_argument('--compare-delayed', action='store_true')
    comparison.add_argument('--compare-public', action='store_true')
    args = parser.parse_args()
    if args.runs < 1:
        parser.error('--runs must be positive')
    if args.compare_budgets or args.compare_delayed or args.compare_public:
        if args.compare_public and args.runs > 3:
            parser.error('public comparison allows at most three paired runs')
        result = asyncio.run(compare_budgets(args.runs, public=args.compare_public, delayed=args.compare_delayed))
    else:
        result = asyncio.run(benchmark(args.runs))
    print(json.dumps(result, indent=2))
