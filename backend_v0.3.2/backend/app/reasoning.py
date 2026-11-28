"""Route transcripts and construct a reasoning adapter for each model."""
import asyncio
from collections import deque
import json
import random
import time
import unicodedata

import httpx
from jsonschema import Draft202012Validator

from .capacity import http_failure_code
from .config import ModelStageLimits, Settings
from .providers import LiveGemini, ProviderFailure, StructuredReasoner, retry_after_seconds, PROMPT_VERSION, PASSAGE_PROMPT_VERSION
from .telemetry import model_call_context

CHAT_ENDPOINTS = {
    'mistral': 'https://api.mistral.ai/v1/chat/completions',
    'groq': 'https://api.groq.com/openai/v1/chat/completions',
    'nvidia': 'https://integrate.api.nvidia.com/v1/chat/completions',
    'khabeer': 'https://api.5abeer.ai/v1/chat/completions',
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

    async def call(self, reasoner, operation, *, deadline, attempt_timeout, on_attempt, on_retry):
        retried_invalid_interpretation = False
        for number in range(1, self.limits.max_attempts + 1):
            started = time.perf_counter()
            remaining = deadline - started
            if remaining <= 0:
                raise ProviderFailure('deadline_exceeded')
            on_attempt(started, number)
            while self.requests and self.requests[0] <= started - 60:
                self.requests.popleft()
            if len(self.requests) >= self.limits.requests_per_minute:
                raise ProviderFailure(f'{reasoner.provider_id}_stage_rate_limited')
            self.requests.append(started)
            token = model_call_context.set({'model_role': self.role, 'model': reasoner.model_id, 'attempt_number': number})
            try:
                try:
                    timeout = remaining if getattr(reasoner, 'has_fallback', False) else min(remaining, attempt_timeout)
                    return await asyncio.wait_for(operation(), timeout)
                except TimeoutError as exc:
                    if timeout == remaining:
                        raise ProviderFailure('deadline_exceeded') from exc
                    raise ProviderFailure(f'{reasoner.provider_id}_timeout', True) from exc
            except ProviderFailure as exc:
                backoff = self.limits.retry_backoff_seconds * 2 ** (number - 1)
                delay = max(backoff * random.uniform(0.75, 1.25), exc.retry_after)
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
    def __init__(self, provider: str, model: str, key: str, http: httpx.AsyncClient, *, strict_schema=True,
                 temperature: float | None = None):
        self.provider_id = provider
        self.model_id = model
        self.key = key
        self.http = http
        self.strict_schema = strict_schema
        self.temperature = temperature

    async def _generate(self, contents: str, *, schema: dict) -> str:
        provider = self.provider_id
        if not self.key:
            raise ProviderFailure(f'{provider}_key_missing')
        # Reasoning models spend part of this on thinking; 4,096 cut off multi-claim evidence reviews.
        body = {'model': self.model_id, 'max_tokens': 8192, 'stream': False}
        if self.temperature is not None:  # one switch for every model, so a backup is as repeatable as the primary
            body['temperature'] = self.temperature
        if provider in {'groq', 'mistral'} and self.strict_schema:
            body['response_format'] = {
                'type': 'json_schema',
                'json_schema': {'name': 'tiktrust', 'strict': True, 'schema': schema},
            }
        else:
            contents += '\nReturn only a JSON object matching this schema: ' + json.dumps(schema)
            if provider == 'groq':
                body['response_format'] = {'type': 'json_object'}
        if provider == 'khabeer':
            settings = getattr(self, 'settings', None)
            override = getattr(settings, 'khabeer_temperature', '')
            if override == 'default':
                body.pop('temperature', None)
            elif override:
                body['temperature'] = float(override)
            if getattr(settings, 'khabeer_seed', None) is not None:
                body['seed'] = settings.khabeer_seed
            if getattr(settings, 'khabeer_reasoning_effort', ''):
                body['reasoning_effort'] = settings.khabeer_reasoning_effort
        if provider == 'groq' and self.model_id.startswith('openai/gpt-oss-'):
            body['reasoning_effort'] = 'low'
        messages = []
        if provider == 'mistral' and (model_call_context.get() or {}).get('model_role') != 'checking':
            messages.append({'role': 'system', 'content': (
                'Extract claims in the transcript language. Preserve only named attributions that the transcript '
                'actually states. Egyptian Arabic ناس means people. Exclude speculation and personal preferences.'
            )})
        body['messages'] = [*messages, {'role': 'user', 'content': contents}]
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
            raise ProviderFailure(http_failure_code(provider, exc.response), status == 429 or status >= 500,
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
        # An answer without these is still usable: the spoken phrase is parsed, or only one language is searched.
        if any(not (error.validator == 'required' and error.message.startswith(("'time_scope'", "'search_query_alt'", "'search_parts'")))
               for error in Draft202012Validator(schema).iter_errors(self.parse(text))):
            raise ProviderFailure(f'{provider}_invalid_shape')
        return text


CHECK_AGAIN_SECONDS = 6.0  # overloads and per-minute quotas often clear within a few seconds


class HedgeFailed(ProviderFailure):
    """The primary and every fallback already failed for this call."""


class ManagedReasoner(StructuredReasoner):
    def __init__(self, primary, fallbacks, cache, settings, checking):
        self.primary, self.fallbacks, self.cache, self.settings = primary, fallbacks, cache, settings
        self.has_fallback = bool(fallbacks)
        self.provider_id, self.model_id = primary.provider_id, primary.model_id
        self.category = 'checking' if checking else 'extraction'
        self.fallback_used = False

    async def _generate(self, contents, *, schema):
        tags = model_call_context.get() or {}
        async def generate(reasoner):
            return await reasoner._generate(contents, schema=schema)

        async def primary():
            if not self.cache or tags.get('attempt_number', 1) > 1:
                return await generate(self.primary)
            key = [PROMPT_VERSION, PASSAGE_PROMPT_VERSION, self.provider_id, self.model_id,
                   self.settings.gemini_temperature, self.settings.gemini_thinking_level,
                   self.settings.gemini_max_output_tokens, schema, contents]
            return await self.cache.get(self.category, key, lambda: generate(self.primary))

        return await self._with_fallback(primary, generate)

    async def evaluate_video(self, *args, **kwargs):
        async def evaluate(reasoner):
            return await reasoner.evaluate_video(*args, **kwargs)

        return await self._with_fallback(lambda: evaluate(self.primary), evaluate)

    async def _with_fallback(self, primary, run):
        tags = model_call_context.get() or {}
        transient = ('_http_429', '_http_500', '_http_502', '_http_503', '_http_504', '_timeout', '_network',
                     '_connect', '_tls', '_proxy')
        # A blocked, empty or cut-off answer is about this prompt, not the model's availability: another model
        # may answer it, but the primary stays first for the rest of the request.
        unusable = ('_no_candidate', '_empty_output', '_truncated_output', '_invalid_json', '_bad_json')
        if self.fallback_used:
            # Primary already failed transiently in this request: go straight to the fallback
            # instead of hitting an overloaded primary again for every later claim.
            failure = ProviderFailure(self.fallback_used)
        else:
            try:
                if not self.has_fallback:
                    return await primary()
                try:
                    if self.settings.hedge_seconds:
                        return await self._hedged(primary, run)
                    return await asyncio.wait_for(primary(), self.settings.provider_timeout)
                except TimeoutError as exc:
                    raise ProviderFailure(f'{self.provider_id}_timeout', True) from exc
            except HedgeFailed:
                raise
            except ProviderFailure as error:
                if not self.has_fallback or not error.code.endswith(transient + unusable):
                    raise
                if error.code.endswith(transient):
                    self.fallback_used = error.code
                failure = error
        return await self._run_fallbacks(failure, run, tags)

    async def _hedged(self, primary, run):
        """Start the fallbacks beside a slow primary; the first usable answer wins, the other is cancelled."""
        tags = model_call_context.get() or {}
        main = asyncio.create_task(asyncio.wait_for(primary(), self.settings.provider_timeout))
        tasks = {main}
        try:
            await asyncio.wait(tasks, timeout=self.settings.hedge_seconds)
            if main.done():
                return main.result()
            slow = ProviderFailure(f'{self.provider_id}_timeout', True)
            tasks.add(asyncio.create_task(self._run_fallbacks(slow, run, tags)))
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in sorted(done, key=lambda item: item is not main):  # a tie goes to the primary
                    if task.exception() is None:
                        return task.result()
            # Both failed: do not run the same fallbacks a second time.
            error = main.exception()
            code = f'{self.provider_id}_timeout' if isinstance(error, TimeoutError) else getattr(error, 'code', None)
            if code is None:
                raise error
            self.fallback_used = code
            chain = next((task.exception().chain for task in tasks if task is not main
                          and isinstance(task.exception(), ProviderFailure)), ())
            raise HedgeFailed(code, validation_check=getattr(error, 'validation_check', None), chain=(code, *chain[1:]),
                              **self._check_again(slow if isinstance(error, TimeoutError) else error)) from error
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _check_again(self, primary):
        """A call whose models were all briefly unavailable may run once more within its deadline.

        Claim extraction gets the same second pass: when it fails, the whole video is lost, and most Gemini 503s
        and per-minute quotas clear within seconds."""
        if not primary.retryable:
            return {'retryable': False}
        self.fallback_used = False  # the next pass starts from the primary again
        return {'retryable': True, 'retry_after': CHECK_AGAIN_SECONDS}

    async def _run_fallbacks(self, failure, run, tags):
        preceding = self.provider_id
        primary, chain = failure, [failure.code]
        for fallback in self.fallbacks:
            token = model_call_context.set({**tags, 'model': fallback.model_id, 'fallback': True,
                'fallback_reason': failure.code, 'fallback_from': preceding, 'primary_model': self.model_id})
            try:
                return await asyncio.wait_for(run(fallback), self.settings.provider_timeout)
            except TimeoutError:
                failure = ProviderFailure(f'{fallback.provider_id}_timeout')
            except ProviderFailure as fallback_error:
                failure = fallback_error
            finally:
                model_call_context.reset(token)
            chain.append(failure.code)
            preceding = fallback.provider_id
        # Report the failure that started the chain. The last backup's error alone hides it.
        raise ProviderFailure(primary.code, validation_check=failure.validation_check, chain=tuple(chain),
                              **self._check_again(primary)) from failure


def create_reasoner(settings: Settings, http: httpx.AsyncClient, provider: str, model: str, *,
                    checking: bool = False, cache=None):
    key = settings.gemini_key_for(checking=checking)
    if provider == 'gemini':
        primary = LiveGemini(settings, http, model, api_key=key)
    else:
        primary = ChatReasoner(provider, model, settings.chat_key_for(provider, model), http,
                               temperature=settings.gemini_temperature)
    fallbacks = tuple(
        # Another Gemini model has its own capacity, the same prompt support and the primary's Arabic quality.
        LiveGemini(settings, http, fallback_model, api_key=key) if name == 'gemini' else
        ChatReasoner(name, fallback_model, getattr(settings, f'{name}_api_key'), http,
                     strict_schema=name != 'groq', temperature=settings.gemini_temperature)
        for name, fallback_model in settings.fallback_models(checking=checking)
        if not (name == 'gemini' and fallback_model == model)) if provider == 'gemini' else ()
    for model_client in (primary, *fallbacks):
        model_client.settings = settings
    return ManagedReasoner(primary, fallbacks, cache, settings, checking) if fallbacks or cache else primary
