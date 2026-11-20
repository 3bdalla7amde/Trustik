"""Route transcripts and construct a reasoning adapter for each model."""
import json
import unicodedata

import httpx
from jsonschema import Draft202012Validator

from .config import Settings
from .providers import LiveGemini, ProviderFailure, StructuredReasoner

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
            raise ProviderFailure(f'{provider}_http_{status}', status == 429 or status >= 500) from exc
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


def create_reasoner(settings: Settings, http: httpx.AsyncClient, provider: str, model: str):
    if provider == 'gemini':
        return LiveGemini(settings, http, model)
    key = settings.groq_api_key if provider == 'groq' else settings.nvidia_api_key
    return ChatReasoner(provider, model, key, http)
