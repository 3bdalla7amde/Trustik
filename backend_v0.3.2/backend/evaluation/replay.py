"""Run the two shipped checkers on frozen evidence without supplying human labels."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from importlib import import_module, util
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter
from unittest.mock import patch

import httpx
from dotenv import dotenv_values

from scripts.benchmark_crawl import frozen_resolver, frozen_transport, latency, load_pages
from scripts.from_export import convert
from .annotations import fingerprint, read_json
from .metrics import _ratio
from .runs import WIRE_VERSIONS, _prediction


BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parents[1]
WORKSPACE = ROOT.parent if not (ROOT / 'backend/app/__init__.py').is_file() else ROOT
TRIAL = WORKSPACE / '.files/Video_assesser/New folder/v0.2_trial.json'
FIXTURES = BACKEND / 'tests/fixtures'
CLAIM = 'The council approved the budget on Monday.'
DIRECTIONAL = {'support', 'contradict'}


def load_apps():
    # Each package keeps its own relative imports. Import-time default apps use memory databases.
    baseline = WORKSPACE / 'backend/app'
    name = 'tiktrust_original'
    with patch.dict(os.environ, TIKTRUST_MODE='mock', ANALYSIS_DATABASE_PATH=':memory:', TIKTRUST_LOG_PATH='',
                    CHECKING_MODE='baseline', CRAWL_ENABLED='false'):
        if name not in sys.modules:
            spec = util.spec_from_file_location(name, baseline / '__init__.py', submodule_search_locations=[str(baseline)])
            package = sys.modules[name] = util.module_from_spec(spec)
            spec.loader.exec_module(package)
        return {checker: (import_module(f'{package}.main').create_app, import_module(f'{package}.config').Settings)
                for checker, package in [('baseline', name), ('redesigned', 'app')]}


def packet(claim, position, hits, roles, *, assertion='asserted', reviews=(), quotes=None):
    return {
        'draft': {
            'text': claim['text'], 'source_quote': claim['source_quote'], 'importance': claim.get('importance', 'central'),
            'domain': claim.get('domain', 'other'), 'asserted_evidence': claim.get('asserted_evidence', []),
            'search_query': f'replay-c{position}', 'assertion_status': assertion, 'time_reference': None,
            'claim_type': 'factual', 'centrality_reason': 'Centrality supplied by the replay fixture.',
        },
        'hits': hits, 'roles': roles, 'reviews': list(reviews), 'quotes': quotes or {},
    }


def historical(path):
    rows = read_json(path)
    sources = {row['video_id']: row for row in rows}
    requests = convert(rows)
    cases, excluded = [], Counter({'no_transcript': len(rows) - len(requests)})
    for request in requests:
        row = sources[request['video_id']]
        saved = row.get('analysis') or {}
        if saved.get('status') not in {'completed', 'partial', 'no_checkable_claims'}:
            excluded['no_recorded_extraction'] += 1
            continue
        cases.append({'name': row['video_id'], 'input': {
            **{key: request[key] for key in ('video_id', 'transcript', 'options')},
            'context': {'description': request['context']['description']},
        }, 'packets': archived_packets(saved), 'interpret_http': next((int(stage['error_code'].rsplit('_', 1)[1])
            for stage in saved.get('pipeline_stages', []) if re.fullmatch(r'gemini_http_\d{3}', stage.get('error_code') or '')
            and stage['stage_id'].startswith('evidence_interpretation')), None)})
    return cases, dict(excluded)


def archived_packets(saved):
    packets = []
    for n, claim in enumerate(saved['claims'], 1):
        evidence = claim['evidence']
        hits = [{'link': item['url'], 'title': item['title'], 'snippet': item['quote_or_summary'], 'date': item.get('date')}
                for item in evidence if item['provider'] == 'serper_search' and item.get('quote_or_summary')]
        reviews = [{
            'text': review.get('claim_reviewed'), 'claimReview': [{
                'publisher': {'name': review.get('publisher'), 'site': review.get('publisher_site')},
                'url': review['url'], 'textualRating': review['textual_rating'], 'title': review.get('title'),
                'reviewDate': review.get('review_date'), 'languageCode': review.get('language'),
            }],
        } for review in claim['fact_check']['reviews']]
        roles = {item['url']: item['stance'] for item in evidence if item.get('stance') in DIRECTIONAL}
        assessment = (claim.get('assessment') or {}).get('label')
        packets.append(packet(claim, n, hits, roles, reviews=reviews,
                              assertion='ambiguous' if assessment == 'not_assessed' else 'asserted'))
    return packets


def fixture_case(name, index, packets, text=CLAIM, **extra):
    return {'name': name, 'input': {'video_id': str(7000000000000010000 + index),
            'transcript': {'text': text, 'language': 'en', 'source': 'native_captions', 'completeness': 'complete'},
            'context': {'description': ''}, 'options': {'max_claims': 5, 'deadline_ms': 30000}},
            'packets': packets, **extra}


def fixture_cases():
    bank = read_json(FIXTURES / 'frozen_passages.json')['passages']

    def make(keys, roles, text=CLAIM, position=1, **kw):
        hits = [bank[key] for key in keys]
        return packet({'text': text, 'source_quote': text}, position, hits,
                      {hit['link']: role for hit, role in zip(hits, roles, strict=True)}, **kw)

    support = make(('minutes', 'monitor'), ('support', 'support'))
    contradict = make(('register', 'observer'), ('contradict', 'contradict'))
    duplicate = [{**bank['minutes'], 'link': f'https://reprint-{i}.invalid/budget'} for i in (1, 2)]
    second = 'The council recorded six votes.'
    return [
        fixture_case('support', 1, [support, make(('minutes', 'monitor'), ('support', 'support'), second, 2)],
                     f'{CLAIM} {second}'),
        fixture_case('contradiction', 2, [contradict]),
        fixture_case('no_claim', 3, [], 'I prefer the blue shirt.'),
        fixture_case('quoted_falsehood', 4, [make(('register', 'observer'), ('contradict', 'contradict'), assertion='quoted')],
                     f'A critic said: {CLAIM} I reject that statement.'),
        fixture_case('duplicate_report', 5, [packet({'text': CLAIM, 'source_quote': CLAIM}, 1, duplicate,
                                                   {hit['link']: 'support' for hit in duplicate})]),
        fixture_case('omitted_opposition', 6, [make(('minutes', 'monitor', 'register'), ('support', 'support', 'contradict'))],
                     omit_opposition=True),
        fixture_case('invented_quote', 7, [make(('minutes', 'monitor'), ('support', 'support'),
                                               quotes={bank['minutes']['link']: 'Invented text absent from the record.'})]),
        fixture_case('provider_503', 8, [support], interpret_http=503),
    ]


def crawl_case():
    pages = load_pages()[:2]
    hits = [{**page, 'link': page['url']} for page in pages]
    scenario = packet({'text': CLAIM, 'source_quote': CLAIM}, 1, hits,
                      {page['url']: 'support' for page in pages}, quotes={page['url']: page['quote'] for page in pages})
    return fixture_case('crawl_budget', 9, [scenario], require_quote=True), pages


def model_data(prompt):
    return json.JSONDecoder().raw_decode(prompt.split('INPUT:\n', 1)[1].lstrip())[0]


def supplied_excerpt(source):
    return source.get('retrieved_page_content') or source.get('snippet') or source['search_snippet']


def observe_sources(data, observed):
    claims = data['claims'] if 'claims' in data else [{'text': data['claim'], 'sources': data['sources']}]
    for claim in claims:
        observed.setdefault(claim['text'], []).append([(s['title'], s['host'], supplied_excerpt(s)) for s in claim['sources']])


def stance_for(roles):
    found = set(roles) & DIRECTIONAL
    return 'mixed' if len(found) == 2 else next(iter(found), 'insufficient')


def model_reply(case, checker, extraction, data, *, registered):
    packets = case['packets']
    if extraction:
        claims = [p['draft'] for p in packets]
        if checker == 'baseline':
            omit = {'assertion_status', 'centrality_reason', 'claim_type', 'time_reference'}
            return {'claims': [{key: value for key, value in claim.items() if key not in omit} for claim in claims]}
        return {'claims': claims, 'central_message': claims[0]['text'] if claims else 'No scripted claims.',
                'content_type': 'factual' if claims else 'non_checkable', 'domains': sorted({c['domain'] for c in claims})}
    by_claim = {p['draft']['text']: p for p in packets}

    def evidence_for(claim):
        item = by_claim[claim['text']]
        sources = claim['sources']
        # The old checking prompt supplies IDs, titles, hosts and snippets. Google reviews come first on both paths.
        urls = [r['claimReview'][0]['url'] for r in item['reviews']]
        urls += [h['link'] for h in item['hits'] if h['link'] not in urls]
        if len(urls) != len(sources):
            raise ValueError('fixtures and supplied evidence disagree on source count')
        quotes = [item['quotes'].get(url, supplied_excerpt(source)) for url, source in zip(urls, sources, strict=True)]
        roles = [item['roles'].get(url, 'uncertain') for url in urls]
        if case.get('require_quote'):
            roles = [role if quote in supplied_excerpt(source) else 'background'
                     for role, quote, source in zip(roles, quotes, sources, strict=True)]
        return item, roles, quotes

    if checker == 'baseline':
        _, roles, _ = evidence_for({'text': data['claim'], 'sources': data['sources']})
        if case.get('omit_opposition'):
            roles = ['uncertain' if role == 'contradict' else role for role in roles]
        return {'stance': stance_for(roles), 'rationale': 'Scripted replay of the supplied evidence roles.',
                'source_ids': [i for i, role in enumerate(roles, 1) if role in DIRECTIONAL]}
    central = [claim['claim_id'] for claim in data['claims'] if claim['importance'] == 'central']
    results = []
    for claim in data['claims']:
        item, roles, quotes = evidence_for(claim)
        direction = stance_for(roles)
        results.append({'claim_id': claim['claim_id'], 'stance': direction, 'rationale_stance': direction,
                        'rationale': 'Scripted replay of the supplied evidence roles.', 'reasons': [],
                        'assertion_type': 'asserted_fact' if item['draft']['assertion_status'] == 'asserted' else 'quoted_or_rebutted',
                        'evidence_match': 'direct' if direction != 'insufficient' else 'none', 'source_assessments': [
            {'source_id': i, 'origin_group': i if registered and role in DIRECTIONAL else None,
             'passage': {'stance': role + 's' if role in DIRECTIONAL else role,
                         'quote': quote if role in DIRECTIONAL else None, 'scope': 'Fixture excerpt.',
                         'qualifications': [], 'limitations': []}}
            for i, (role, quote) in enumerate(zip(roles, quotes, strict=True), 1)
        ]})
    return {'central_claim_ids': central, 'main_message_covered': bool(central), 'main_message_verifiable': True,
            'rationale': 'Scripted replay of the supplied evidence roles.', 'claim_results': results}


async def run_checker(apps, checker, cases, *, registry=None, pages=None, live=None, keys=None):
    from app.config import CrawlSettings, ModelStageLimits
    from app.crawl import PageRetriever, prepare_crawl4ai

    create_app, settings_type = apps[checker]
    options = dict(mode='live', database_path=':memory:', retry_delay_seconds=0, max_requests_per_minute=500,
                   gemini_api_key=keys['GEMINI_API_KEY'] if live else 'fixture', serper_api_key='fixture',
                   google_factcheck_api_key='fixture', trust_env=False)
    if live and keys.get('GEMINI_MODEL'):
        options['gemini_model'] = keys['GEMINI_MODEL']
    extra = {}
    if checker == 'redesigned':
        limits = ModelStageLimits(requests_per_minute=500, retry_backoff_seconds=0)
        crawl = CrawlSettings(enabled=bool(pages), cache_entries=0)
        options.update(checking_mode='passage', source_registry=registry, extraction_limits=limits,
                       checking_limits=limits, crawl=crawl)
        if pages:
            prepare_crawl4ai()
            extra['page_retriever'] = PageRetriever(crawl, transport=frozen_transport(pages), resolver=frozen_resolver)

    async def upstream(request):
        try:
            return await dispatch(request)
        except httpx.RequestError:
            raise  # A real upstream failure is part of the live result.
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            replay_errors.append(type(exc).__name__)
            raise

    async def dispatch(request):
        host = request.url.host
        if host == 'generativelanguage.googleapis.com':
            prompt = json.loads(request.content)['contents'][0]['parts'][0]['text']
            extraction = 'claim-extraction stage' in prompt
            calls['extraction' if extraction else 'checking'] += 1
            calls['model_request_bytes'] += len(request.content)
            data = None if extraction else model_data(prompt)
            if data is not None:
                observe_sources(data, observed)
            if live:
                return await live.post(request.url, content=request.content, headers={
                    'content-type': 'application/json', 'x-goog-api-key': request.headers['x-goog-api-key'],
                })
            reply = model_reply(case, checker, extraction, data, registered=registry is not None)
            if not extraction and case.get('interpret_http'):
                return httpx.Response(case['interpret_http'], json={'error': 'frozen provider failure'})
            return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': json.dumps(reply)}]}}]})
        if host not in {'google.serper.dev', 'factchecktools.googleapis.com'}:
            raise ValueError('unexpected provider in replay')
        web = host == 'google.serper.dev'
        calls['serper' if web else 'google_factcheck'] += 1
        query = json.loads(request.content)['q'] if web else request.url.params['query']
        if live:
            supplied = case['packets'][0] if case['packets'] else {'hits': [], 'reviews': []}
        else:
            supplied = case['packets'][int(re.match(r'^replay-c(\d+)\b', query)[1]) - 1]
        return httpx.Response(200, json={'organic': supplied['hits']} if web else {'claims': supplied['reviews']})

    app = create_app(settings_type(**options), transport=httpx.MockTransport(upstream), **extra)
    result = {}
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                                  base_url='http://replay.invalid') as client:
        health = (await client.get('/health')).json()
        if health['contract_version'] != WIRE_VERSIONS[checker] or bool(health.get('crawl_enabled')) != bool(pages):
            raise ValueError('checker identity does not match the replay configuration')
        for case in cases:
            calls, observed, replay_errors = Counter(), {}, []
            common = case['input']
            digest = fingerprint(common)
            payload = {**common, 'contract_version': WIRE_VERSIONS[checker], 'request_id': 'eval_' + digest[:32]}
            started = perf_counter()
            response = await client.post('/v1/analyze', json=payload)
            duration = (perf_counter() - started) * 1000
            if replay_errors:
                raise ValueError(f'replay adapter failed for {case["name"]}: {replay_errors}')
            body = response.json()
            prediction = _prediction(checker, body, payload, digest)
            evidence = [e for claim in body['claims'] for e in claim['evidence']]
            urls = {claim['text']: [e['url'] for e in claim['evidence']] for claim in body['claims']}
            docs = [e['document_retrieval'] for e in evidence if 'document_retrieval' in e]
            telemetry = body.get('telemetry') or {}
            tokens = [call['usage']['totalTokenCount'] for call in telemetry.get('calls', [])
                      if 'totalTokenCount' in call.get('usage', {})]
            result[case['name']] = {'prediction': prediction, 'sources': observed, 'urls': urls, 'ms': duration,
                'calls': calls, 'tokens': tokens, 'tiers': Counter((e.get('source_provenance') or {}).get('tier', 'absent')
                                                                 for e in evidence),
                'job_retries': telemetry.get('retry_count', 0),
                'time_references': [(c['text'], c.get('time_reference')) for c in (body.get('extraction') or {}).get('claims', [])],
                'temporal': Counter(e['temporal_assessment']['status'] for e in evidence if e.get('temporal_assessment')),
                'origins': Counter((e.get('source_provenance') or {}).get('independence_state', 'absent') for e in evidence),
                'passages': Counter((e.get('passage_assessment') or {}).get('stance', 'absent') for e in evidence),
                'documents': Counter(d['status'] for d in docs), 'page_requests': sum(d['http_requests'] for d in docs),
                'page_bytes': sum(d['bytes_received'] for d in docs),
                'rejections': Counter(c['reason'] for c in (body.get('extraction') or {}).get('rejected_claims', []))}
    return result


def summarize(results):
    rows = list(results.values())
    predictions = [r['prediction'] for r in rows]
    labels = Counter(p.verdict for p in predictions)
    usable = [p for p in predictions if p.status != 'failed']
    return {'videos': len(rows), 'claims': sum(len(p.claims) for p in predictions),
            'rejections': sum((r['rejections'] for r in rows), Counter()),
            'verdicts': labels, 'statuses': Counter(p.status for p in predictions),
            'badges': Counter(p.badge for p in predictions if p.badge),
            'abstentions': _ratio(sum(not p.badge for p in usable), len(usable)),
            'errors': Counter(e.code for p in predictions for e in p.errors),
            'error_categories': Counter(e.category for p in predictions for e in p.errors),
            'whole_job_retries': sum(r['job_retries'] for r in rows),
            'latency': latency([r['ms'] for r in rows]),
            'calls': sum((r['calls'] for r in rows), Counter()),
            'tokens': sum(value for r in rows for value in r['tokens']) if any(r['tokens'] for r in rows) else None,
            'source_tiers': sum((r['tiers'] for r in rows), Counter()),
            'independence_states': sum((r['origins'] for r in rows), Counter()),
            'passage_roles': sum((r['passages'] for r in rows), Counter()),
            'documents': sum((r['documents'] for r in rows), Counter()),
            'page_requests': sum(r['page_requests'] for r in rows), 'page_bytes': sum(r['page_bytes'] for r in rows)}


async def paired(apps, cases, *, registry=None, live=None, keys=None):
    results = {checker: await run_checker(apps, checker, cases, registry=registry, live=live, keys=keys)
               for checker in WIRE_VERSIONS}
    pairs, matches = [], 0
    for case in cases:
        left, right = (results[checker][case['name']] for checker in WIRE_VERSIONS)
        a, b = left['prediction'], right['prediction']
        if a.input_sha256 != b.input_sha256:
            raise ValueError('mismatched paired transcript input')
        observed = {}
        for claim in left['sources'].keys() & right['sources'].keys():
            # Retry counts may differ. Each attempt still sees the same first frozen input.
            snapshots = left['sources'][claim] + right['sources'][claim]
            if (any(snapshot != snapshots[0] for snapshot in snapshots)
                    or left['urls'].get(claim) != right['urls'].get(claim)):
                raise ValueError(f'evidence mismatch in {case["name"]}')
            observed[claim] = {'passages': snapshots[0], 'urls': left['urls'].get(claim)}
        matches += len(observed)
        extra = {}
        if live:
            # Search delivers one common pool per video. Extraction can still create different claim–evidence pairs.
            extra = {'claim_texts': [[claim.text for claim in p.claims] for p in (a, b)],
                     'case_latency_ms': [round(row['ms'], 3) for row in (left, right)],
                     'redesigned_time_references': right['time_references'],
                     'redesigned_temporal_statuses': right['temporal'],
                     'frozen_pool_sha256': fingerprint([{'hits': p['hits'], 'reviews': p['reviews']}
                                                       for p in case['packets'][:1]])}
        pairs.append({'case': case['name'], 'input_sha256': a.input_sha256,
                      'compared_evidence_sha256': fingerprint(observed),
                      'claims': [len(a.claims), len(b.claims)], 'verdicts': [a.verdict, b.verdict],
                      'statuses': [a.status, b.status], 'badges': [a.badge, b.badge], **extra})
    return {'compared_claim_source_arrays': matches, 'pairs': pairs,
            **{checker: summarize(results[checker]) for checker in WIRE_VERSIONS}}


def register_fixture_sources(cases):
    from app.sources import SourceRegistry

    urls = {hit['link'] for case in cases for p in case['packets'] for hit in p['hits']}
    hosts = {httpx.URL(url).host: httpx.URL(url).host for url in urls}
    return SourceRegistry(trusted_hosts=hosts, reports=[
        {'url': url, 'publisher_id': host, 'originating_report_id': 'one-reprint' if 'reprint-' in host else host,
         'verification_reference': 'https://fixture-registry.invalid/frozen'}
        for url in sorted(urls) for host in [httpx.URL(url).host]
    ])


async def compare(args):
    apps = load_apps()
    fixtures = fixture_cases()
    if args.live_gemini:
        keys = dotenv_values(BACKEND / '.env')
        if not keys.get('GEMINI_API_KEY'):
            raise ValueError('GEMINI_API_KEY is required for the optional live synthetic probes')
        probes = [fixtures[i] for i in (1, 2, 3)]  # One fixed evidence pool per synthetic video.
        async with httpx.AsyncClient(timeout=18) as live:
            return {'regime': 'live Gemini on three synthetic transcripts with frozen retrieval',
                    'model': keys.get('GEMINI_MODEL') or 'gemini-3.1-flash-lite',
                    'results': await paired(apps, probes, registry=register_fixture_sources(probes), live=live, keys=keys)}
    saved, excluded = historical(args.trial)
    report = {'regime': 'offline replay, no independent labels', 'historical_exclusions': excluded,
              'historical': await paired(apps, saved),
              'synthetic': await paired(apps, fixtures, registry=register_fixture_sources(fixtures))}
    if args.with_crawl:
        case, pages = crawl_case()
        registry = register_fixture_sources([case])
        report['crawl_augmentation'] = {'evidence_changed': True}
        for mode, content in [('snippet', None), ('page', pages)]:
            result = await run_checker(apps, 'redesigned', [case], registry=registry, pages=content)
            report['crawl_augmentation'][mode] = summarize(result)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial', type=Path, default=TRIAL)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--with-crawl', action='store_true', help='also replay the frozen Crawl4AI pages')
    mode.add_argument('--live-gemini', action='store_true', help='bounded live model probes on synthetic inputs only')
    try:
        print(json.dumps(asyncio.run(compare(parser.parse_args())), ensure_ascii=True, indent=2))
    except (OSError, ValueError) as exc:
        parser.exit(2, f'{exc}\n')
