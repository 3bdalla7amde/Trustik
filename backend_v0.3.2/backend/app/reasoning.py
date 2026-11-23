"""Route transcripts and construct a reasoning adapter for each model."""
import asyncio
from collections import deque
import json
import time
import unicodedata

import httpx
from jsonschema import Draft202012Validator

from .config import ModelStageLimits, Settings
from .providers import LiveGemini, ProviderFailure, StructuredReasoner, retry_after_seconds
from .telemetry import model_call_context

CHAT_ENDPOINTS = {
    'groq': 'https://api.groq.com/openai/v1/chat/completions',
    'nvidia': 'https://integrate.api.nvidia.com/v1/chat/completions',
}


def transcript_route(text: str, language: str) -> str:
    arabic = 0
    letters = 0
    for char in text:
        if char.isalpha():
            letters += 1
            arabic += unicodedata.name(char, '').startswith('ARABIC ')
    if letters:
        # Treat mixed transcripts with substantial Arabic as Arabic.
        return 'ar' if arabic * 3 >= letters else 'en'
    primary = language.lower().replace('_', '-').split('-', 1)[0]
    return 'ar' if primary in {'ar', 'ara', 'arz'} else 'en'


class ModelStage:
    """In-process request budget and retry policy for one model role."""

    def __init__(self, role: str, limits: ModelStageLimits):
        self.role = role
        self.limits = limits
        self.requests = deque()

    async def call(self, reasoner, operation, *, deadline, on_attempt, on_retry):
        retried_invalid_interpretation = False
        for number in range(1, self.limits.max_attempts + 1):
            started = time.perf_counter()
            on_attempt(started, number)
            while self.requests and self.requests[0] <= started - 60:
                self.requests.popleft()
            if len(self.requests) >= self.limits.requests_per_minute:
                raise ProviderFailure(f'{reasoner.provider_id}_stage_rate_limited')
            self.requests.append(started)
            token = model_call_context.set({'model_role': self.role, 'model': reasoner.model_id, 'attempt_number': number})
            try:
                return await operation()
            except ProviderFailure as exc:
                delay = max(self.limits.retry_backoff_seconds * 2 ** (number - 1), exc.retry_after)
                invalid_interpretation = exc.code == 'gemini_invalid_interpretation'
                if (not exc.retryable or number == self.limits.max_attempts or time.perf_counter() + delay >= deadline
                        or (invalid_interpretation and retried_invalid_interpretation)):
                    raise
                retried_invalid_interpretation |= invalid_interpretation
                on_retry(exc)
            finally:
                model_call_context.reset(token)
            await asyncio.sleep(delay)


class ChatReasoner(StructuredReasoner):
    def __init__(self, provider: str, model: str, key: str, http: httpx.AsyncClient):
        self.provider_id = provider
        self.model_id = model
        self.key = key
        self.http = http

    async def _generate(self, contents: str, *, schema: dict) -> str:
        provider = self.provider_id
        if not self.key:
            raise ProviderFailure(f'{provider}_key_missing')
        body = {'model': self.model_id, 'max_tokens': 4096}
        if provider == 'groq':
            body['response_format'] = {
                'type': 'json_schema',
                'json_schema': {'name': 'tiktrust', 'strict': True, 'schema': schema},
            }
            if self.model_id.startswith('openai/gpt-oss-'):
                body['reasoning_effort'] = 'low'
        else:
            # The hosted NVIDIA catalog supports different generation options per model.
            contents += '\nReturn only a JSON object matching this schema: ' + json.dumps(schema)
        body['messages'] = [{'role': 'user', 'content': contents}]
        try:
            response = await self.http.post(
                CHAT_ENDPOINTS[provider], json=body,
                headers={'Authorization': f'Bearer {self.key}'},
            )
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise ProviderFailure(f'{provider}_timeout', True) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ProviderFailure(f'{provider}_http_{status}', status == 429 or status >= 500,
                                  retry_after=retry_after_seconds(exc.response)) from exc
        except httpx.RequestError as exc:
            raise ProviderFailure(f'{provider}_network', True) from exc
        try:
            choice = response.json()['choices'][0]
            text = choice['message']['content']
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderFailure(f'{provider}_bad_shape') from exc
        if not isinstance(text, str) or not text.strip():
            raise ProviderFailure(f'{provider}_empty_output')
        if choice.get('finish_reason') == 'length':
            raise ProviderFailure(f'{provider}_truncated_output')
        if not Draft202012Validator(schema).is_valid(self.parse(text)):
            raise ProviderFailure(f'{provider}_invalid_shape')
        return text


def create_reasoner(settings: Settings, http: httpx.AsyncClient, provider: str, model: str, *, checking: bool = False):
    if provider == 'gemini':
        return LiveGemini(settings, http, model, api_key=settings.gemini_key_for(checking=checking))
    key = settings.groq_api_key if provider == 'groq' else settings.nvidia_api_key
    return ChatReasoner(provider, model, key, http)
