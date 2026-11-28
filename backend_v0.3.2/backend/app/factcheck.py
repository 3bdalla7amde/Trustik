"""Google Fact Check Tools Claim Search adapter."""
from hashlib import sha256

import httpx

from .models import FactCheckReview
from .providers import ProviderFailure, _valid_url


class GoogleFactCheck:
    provider_id = 'google_factcheck'

    def __init__(self, http: httpx.AsyncClient, api_key: str, *, language=None):
        self.http = http
        self.api_key = api_key
        self.language = language

    async def search(self, query: str, *, language: str | None = None) -> tuple[FactCheckReview, ...]:
        language = language or self.language
        try:
            response = await self.http.get(
                'https://factchecktools.googleapis.com/v1alpha1/claims:search',
                params={'query': query, 'pageSize': 5, **({'languageCode': language} if language else {})},
                headers={'x-goog-api-key': self.api_key},
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise ProviderFailure('google_factcheck_timeout', True) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ProviderFailure(f'google_factcheck_http_{status}', status == 429 or status >= 500) from exc
        except httpx.RequestError as exc:
            raise ProviderFailure('google_factcheck_network', True) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderFailure('google_factcheck_bad_json') from exc
        if not isinstance(payload, dict) or not isinstance(claims := payload.get('claims', []), list):
            raise ProviderFailure('google_factcheck_bad_shape')

        def field(obj, key):
            value = obj.get(key)
            return value if isinstance(value, str) and value.strip() else None

        reviews = {}
        for claim in claims[:5]:
            if not isinstance(claim, dict) or not isinstance(claim.get('claimReview', []), list):
                raise ProviderFailure('google_factcheck_bad_shape')
            for item in claim.get('claimReview', [])[:5]:
                if not isinstance(item, dict):
                    raise ProviderFailure('google_factcheck_bad_shape')
                publisher = item.get('publisher')
                if not isinstance(publisher, dict):
                    continue
                name, site = field(publisher, 'name'), field(publisher, 'site')
                url, rating = field(item, 'url'), field(item, 'textualRating')
                if not (name or site) or not rating or not _valid_url(url):
                    continue
                reviewed = field(claim, 'text')
                identity = sha256(f'{url}\n{reviewed}\n{rating}'.encode()).hexdigest()[:20]
                reviews.setdefault(identity, FactCheckReview(
                    review_id=f'google_{identity}',
                    publisher=name or site,
                    publisher_site=site,
                    url=url,
                    textual_rating=rating,
                    title=field(item, 'title'),
                    claim_reviewed=reviewed,
                    review_date=field(item, 'reviewDate'),
                    language=field(item, 'languageCode'),
                ))
                if len(reviews) >= 5:
                    return tuple(reviews.values())
        return tuple(reviews.values())
