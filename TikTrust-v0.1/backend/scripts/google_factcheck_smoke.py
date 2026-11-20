"""Live Google Fact Check Tools check using one public search query."""
import argparse
import asyncio

import httpx

from app.config import Settings
from app.factcheck import GoogleFactCheck
from app.providers import ProviderFailure


async def run(query):
    settings = Settings.from_env()
    if not settings.google_factcheck_api_key:
        print('GOOGLE_FACTCHECK_API_KEY is missing.')
        return 2
    try:
        async with httpx.AsyncClient(timeout=settings.provider_timeout, trust_env=settings.trust_env) as client:
            reviews = await GoogleFactCheck(client, settings.google_factcheck_api_key).search(query)
    except ProviderFailure as exc:
        print(f'Lookup failed: {exc.code}')
        return 1
    print(f'Lookup succeeded. Retrieved {len(reviews)} published reviews.')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('query', nargs='?', default='moon landing hoax')
    raise SystemExit(asyncio.run(run(parser.parse_args().query)))
