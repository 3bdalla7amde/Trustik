"""Compare live reasoners on a small, controlled bilingual fixture set.

Uses synthetic transcript excerpts and evidence fixtures. No Serper calls.
"""
import argparse
import asyncio
import json
from time import perf_counter

import httpx

from app.config import Settings
from app.providers import ClaimCandidate, ProviderFailure, SearchHit
from app.reasoning import create_reasoner

MODELS = {
    'gemini': [('gemini-3.1-flash-lite', True)],
    'groq': [('qwen/qwen3.8-27b', True), ('openai/gpt-oss-120b', True)],
    'nvidia': [
        ('qwen/qwen3.5-397b-a17b', False),
        ('deepseek-ai/deepseek-v4.1-flash', False),
        ('nvidia/nemotron-3-super-120b-a12b', False),
        ('nvidia/nemotron-3.5-super-vl-120b-a12b', True),
    ],
}
ASTON = 'ناصف ساويرس اشترى مع ويس إيدينس حصة 55% من أستون فيلا سنة 2018.'
WATER = 'In the trial, 120 households reduced water use by 20% over six months.'
EXTRACTION = [
    ('ar', 'ar-stake', ASTON, 1),
    ('ar', 'ar-opinion', 'أنا بحب النادي ده، وبالنسبة لي هو أحسن نادي في الدنيا.', 0),
    ('en', 'en-trial', WATER, 1),
    ('en', 'en-opinion', 'I prefer the blue shirt. It is my favorite color.', 0),
]


def hits(*snippets):
    return tuple(SearchHit(f'Fixture {i}', f'https://fixture-{i}.invalid/', f'fixture-{i}.invalid', text)
                 for i, text in enumerate(snippets, 1))


STAKE_EVIDENCE = hits(
    'في يوليو 2018 اشترت مجموعة يقودها ناصف ساويرس وويس إيدينس حصة 55% في أستون فيلا.',
    'The joint investment left the previous owner with a minority stake.',
)
WATER_EVIDENCE = hits(
    'The trial followed 120 households for six months. They reduced water use by 20%.',
    'The researchers collected readings from household water meters.',
)
INTERPRETATION = [
    ('ar', 'ar-stake', ASTON, STAKE_EVIDENCE, 'support'),
    ('ar', 'ar-sole-buyout', 'ناصف ساويرس اشترى 100% من أستون فيلا لوحده سنة 2018.', STAKE_EVIDENCE, 'contradict'),
    ('en', 'en-trial', WATER, WATER_EVIDENCE, 'support'),
    ('en', 'en-insufficient', 'The same trial found a 15% improvement in outdoor air quality.', WATER_EVIDENCE, 'insufficient'),
]


def report(**row):
    print(json.dumps(row, ensure_ascii=True), flush=True)


async def compare(settings, provider):
    if not getattr(settings, f'{provider}_api_key'):
        for model, _ in MODELS[provider]:
            report(provider=provider, model=model, error=f'{provider}_key_missing')
        return
    async with httpx.AsyncClient(timeout=settings.provider_timeout, trust_env=settings.trust_env) as client:
        for model, full_suite in MODELS[provider]:
            reasoner = create_reasoner(settings, client, provider, model)
            cases = EXTRACTION if full_suite else EXTRACTION[:1]
            unavailable = False
            for language, case, text, expected in cases:
                t = perf_counter()
                try:
                    result = await asyncio.wait_for(reasoner.extract(text, language, '', 3), settings.provider_timeout)
                except (ProviderFailure, TimeoutError) as error:
                    code = getattr(error, 'code', 'timeout')
                    report(provider=provider, model=model, stage='extraction', case=case, error=code,
                           ms=round((perf_counter() - t) * 1000))
                    if code.endswith(('_400', '_401', '_403', '_404', '_410', '_429')):
                        unavailable = True
                        break
                    continue
                report(provider=provider, model=model, stage='extraction', case=case, expected_count=expected,
                       claims=[c.text for c in result], queries=[c.search_query for c in result],
                       ms=round((perf_counter() - t) * 1000))
            if unavailable or not full_suite:
                continue
            for language, case, claim, evidence, expected in INTERPRETATION:
                t = perf_counter()
                try:
                    result = await asyncio.wait_for(
                        reasoner.interpret(ClaimCandidate(claim, claim), language, evidence), settings.provider_timeout,
                    )
                except (ProviderFailure, TimeoutError) as error:
                    code = getattr(error, 'code', 'timeout')
                    report(provider=provider, model=model, stage='interpretation', case=case, error=code,
                           ms=round((perf_counter() - t) * 1000))
                    if code.endswith(('_400', '_401', '_403', '_404', '_410', '_429')):
                        break
                    continue
                report(provider=provider, model=model, stage='interpretation', case=case, expected=expected,
                       stance=result.stance, source_ids=result.source_ids, ms=round((perf_counter() - t) * 1000))


async def main(providers):
    settings = Settings.from_env()
    if settings.gemini_model != 'gemini-3.1-flash-lite':
        MODELS['gemini'] = [(settings.gemini_model, True), ('gemini-3.1-flash-lite', True)]
    await asyncio.gather(*(compare(settings, provider) for provider in providers))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('providers', nargs='*', metavar='PROVIDER')
    providers = parser.parse_args().providers or list(MODELS)
    if any(provider not in MODELS for provider in providers):
        parser.error('Choose gemini, groq, or nvidia')
    asyncio.run(main(providers))
