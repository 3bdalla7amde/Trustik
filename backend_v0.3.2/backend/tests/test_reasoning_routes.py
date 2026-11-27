import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from app.config import Settings
from app.reasoning import transcript_route
from test_gemini_only import EXTRACT, HITS, REQ, cfg, send, valid
from app.main import create_app


@pytest.mark.parametrize('text,tag,expected', [
    ('This video is in English.', 'ara-SA', 'en'),
    ('الخبر بيقول إن ناصف ساويرس اشترى حصة في النادي', 'eng-US', 'ar'),
    ('الحصة كانت في Aston Villa سنة 2018', 'und', 'ar'),
    ('2026 !!', 'ar-EG', 'ar'),
])
def test_route_uses_transcript_before_tiktok_tag(text, tag, expected):
    assert transcript_route(text, tag) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('language,provider,model,host', [
    ('ar', 'groq', 'qwen/qwen3.8-27b', 'api.groq.com'),
    ('en', 'nvidia', 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'integrate.api.nvidia.com'),
])
async def test_both_language_routes_use_one_model_and_shared_serper(language, provider, model, host):
    seen = []
    text = 'الخبر بيقول إن الانتشار زاد عشرين في المئة' if language == 'ar' else REQ['transcript']['text']

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == 'google.serper.dev':
            assert request.headers['x-api-key'] == 'search-key'
            assert 'authorization' not in request.headers
            return httpx.Response(200, json={'organic': HITS})
        assert request.url.host == host
        assert request.headers['authorization'] == f'Bearer {provider}-key'
        payload = json.loads(request.content)
        assert payload['model'] == model
        if provider == 'groq':
            assert payload['response_format']['json_schema']['strict'] is True
        from test_gemini_only import context_reply
        response = ({**EXTRACT, 'claims': [{**EXTRACT['claims'][0], 'text': text, 'source_quote': text}]} if len(seen) == 1
                    else context_reply(payload['messages'][-1]['content']))
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(response)}}]})

    settings = cfg('live', arabic_provider='groq', arabic_model='qwen/qwen3.8-27b',
                   english_provider='nvidia', english_model='nvidia/nemotron-3.5-super-vl-120b-a12b',
                   groq_api_key='groq-key', nvidia_api_key='nvidia-key', serper_api_key='search-key')
    request = {**REQ, 'transcript': {**REQ['transcript'], 'text': text, 'language': 'und'}}
    output = valid(await send(create_app(settings, transport=httpx.MockTransport(handler)), request))
    assert seen == [host, 'google.serper.dev', host]
    assert output['status'] == 'completed'
    assert output['models']['claim_extractor'] == output['models']['evidence_interpreter'] == model
    assert output['models']['language_route'] == language
    assert output['pipeline_stages'][0]['provider'] == provider


@pytest.mark.asyncio
async def test_missing_routed_key_never_falls_back_to_another_provider():
    def no_network(request):
        pytest.fail('A missing key must not send the transcript to another service')

    settings = cfg('live', english_provider='groq', english_model='openai/gpt-oss-120b', gemini_api_key='test')
    result = valid(await send(create_app(settings, transport=httpx.MockTransport(no_network))))
    assert result['status'] == 'failed'
    assert result['pipeline_stages'][0]['error_code'] == 'groq_key_missing'


def test_fallback_models_skip_missing_keys_and_use_separate_mistral_models():
    settings = Settings.from_env({
        'MISTRAL_API_KEY': 'mistral-key', 'MISTRAL_FALLBACK_MODEL': 'ministral-14b-2512',
        'GROQ_FALLBACK_MODEL': 'openai/gpt-oss-120b',
        'NVIDIA_API_KEY': 'nvidia-key', 'NVIDIA_FALLBACK_MODEL': 'nvidia/example',
        'MISTRAL_CHECKING_MODEL': 'ministral-checker', 'GROQ_CHECKING_MODEL': 'qwen/second',
    })
    assert settings.fallback_models() == (('mistral', 'ministral-14b-2512'), ('nvidia', 'nvidia/example'))
    assert settings.fallback_models(checking=True) == (('mistral', 'ministral-checker'),)
    both = replace(settings, groq_api_key='groq-key')
    assert both.fallback_models(checking=True) == (
        ('groq', 'openai/gpt-oss-120b'), ('groq', 'qwen/second'), ('mistral', 'ministral-checker'))


@pytest.mark.asyncio
@pytest.mark.parametrize('mistral_status', [200, 429])
async def test_fallback_chain_routes_each_stage_and_validates_responses(mistral_status):
    from test_gemini_only import context_reply

    seen = []

    def handler(request):
        host = request.url.host
        seen.append(host)
        if host == 'google.serper.dev':
            return httpx.Response(200, json={'organic': HITS})
        if host == 'generativelanguage.googleapis.com':
            return httpx.Response(503, json={})
        payload = json.loads(request.content)
        if host == 'api.mistral.ai':
            assert request.headers['authorization'] == 'Bearer mistral-key'
            assert payload['response_format']['json_schema']['strict'] is True
            if payload['model'] == 'ministral-checker':
                # The extraction instruction must not reach an evidence check.
                assert [message['role'] for message in payload['messages']] == ['user']
                reply = context_reply(payload['messages'][0]['content'])
            elif mistral_status == 429:
                return httpx.Response(429, json={})
            else:
                assert payload['messages'][0]['role'] == 'system'
                reply = EXTRACT
        elif host == 'api.groq.com':
            assert request.headers['authorization'] == 'Bearer groq-key'
            assert payload['response_format'] == {'type': 'json_object'}
            if 'google.serper.dev' in seen:
                # HTTP success with invalid output still permits the next fallback.
                reply = context_reply(payload['messages'][-1]['content'])
                reply['claim_results'][0]['stance'] = 'probably'  # not a stance the schema allows
            else:
                reply = EXTRACT
        else:
            pytest.fail(f'{host} must not check evidence')
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(reply)}}]})

    settings = cfg('live', gemini_api_key='gemini-key', serper_api_key='serper-key',
                   mistral_api_key='mistral-key', mistral_fallback_model='ministral-14b-2512',
                   mistral_checking_model='ministral-checker',
                   groq_api_key='groq-key', groq_fallback_model='openai/gpt-oss-120b',
                   nvidia_api_key='nvidia-key', nvidia_fallback_model='nvidia/example')
    result = valid(await send(create_app(settings, transport=httpx.MockTransport(handler))))
    assert result['status'] == 'completed', (seen, result['pipeline_stages'])
    assert seen == ['generativelanguage.googleapis.com', 'api.mistral.ai',
                    *(['api.groq.com'] if mistral_status == 429 else []), 'google.serper.dev',
                    'generativelanguage.googleapis.com', 'api.groq.com', 'api.mistral.ai']
    calls = result['telemetry']['calls']
    backup = next(call for call in calls if call.get('model_role') == 'checking' and call['provider'] == 'mistral')
    assert backup['fallback_from'] == 'groq'
    groq = next(call for call in calls if call['provider_attempt_id'] == backup['retry_of'])
    assert groq['model_role'] == 'checking'


@pytest.mark.asyncio
@pytest.mark.parametrize('primary_delay,primary_ok,backup_ok,expected,backups', [
    (0, True, True, 'primary', 0),       # fast primary: no extra request
    (30, True, True, 'backup', 1),       # slow primary: the fallback answers
    (0.15, True, False, 'primary', 1),   # fallback fails: the primary still counts
    (0.1, False, False, None, 1),        # both fail: fallbacks run once
])
async def test_hedging_takes_the_first_usable_answer(primary_delay, primary_ok, backup_ok, expected, backups):
    from types import SimpleNamespace
    from app.providers import ProviderFailure
    from app.reasoning import ManagedReasoner

    ran, cancelled = [], []

    async def primary():
        try:
            await asyncio.sleep(primary_delay)
        except asyncio.CancelledError:
            cancelled.append('primary')
            raise
        if not primary_ok:
            raise ProviderFailure('gemini_http_503', True)
        return 'primary'

    async def run(reasoner):
        ran.append(reasoner.provider_id)
        if not backup_ok:
            raise ProviderFailure('groq_http_429', True)
        return 'backup'

    settings = SimpleNamespace(provider_timeout=5, hedge_seconds=0.05)
    reasoner = ManagedReasoner(SimpleNamespace(provider_id='gemini', model_id='g'),
                               (SimpleNamespace(provider_id='groq', model_id='o'),), None, settings, True)
    if expected is None:
        with pytest.raises(ProviderFailure) as caught:
            await reasoner._with_fallback(primary, run)
        assert caught.value.code == 'gemini_http_503'
    else:
        assert await reasoner._with_fallback(primary, run) == expected
    assert len(ran) == backups
    assert cancelled == (['primary'] if expected == 'backup' else [])


@pytest.mark.asyncio
@pytest.mark.parametrize('temperature', [None, 0.0])
async def test_backup_models_use_the_configured_temperature(temperature):
    from app.reasoning import create_reasoner
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})

    settings = cfg('live', gemini_api_key='g', gemini_temperature=temperature,
                   mistral_api_key='m', mistral_fallback_model='ministral-14b-2512',
                   groq_api_key='q', groq_fallback_model='openai/gpt-oss-120b',
                   nvidia_api_key='n', nvidia_fallback_model='nvidia/example')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for backup in create_reasoner(settings, http, 'gemini', 'g').fallbacks:
            await backup._generate('Text.', schema={'type': 'object'})
    assert [body.get('temperature') for body in sent] == [temperature] * 3


@pytest.mark.asyncio
async def test_khabeer_route_sends_seed_effort_and_temperature():
    from app.reasoning import create_reasoner
    sent = []

    def handler(request):
        sent.append((str(request.url), request.headers['Authorization'], json.loads(request.content)))
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})

    settings = cfg('live', gemini_api_key='g', gemini_temperature=0.0, khabeer_api_key='k',
                   khabeer_seed=0, khabeer_reasoning_effort='high', arabic_provider='khabeer',
                   arabic_model='gpt-6-luna')
    assert settings.model_for('ar') == ('khabeer', 'gpt-6-luna')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await create_reasoner(settings, http, 'khabeer', 'gpt-6-luna')._generate('Text.', schema={'type': 'object'})
    url, auth, body = sent[0]
    assert url == 'https://api.5abeer.ai/v1/chat/completions' and auth == 'Bearer k'
    assert (body['model'], body['temperature'], body['seed'], body['reasoning_effort']) == ('gpt-6-luna', 0.0, 0, 'high')


def test_khabeer_key_is_chosen_by_model_family():
    settings = Settings.from_env({'KHABEER_API_KEY': ' c ', 'LUNA_API_KEY': ' g ', 'KHABEER_SEED': '0',
                                  'KHABEER_REASONING_EFFORT': 'High'})
    assert (settings.khabeer_seed, settings.khabeer_reasoning_effort) == (0, 'high')
    assert settings.chat_key_for('khabeer', 'gpt-6-luna') == 'g'
    assert settings.chat_key_for('khabeer', 'claude-sonnet-5-5') == 'c'
    gem = Settings.from_env({'KHABEER_API_KEY': 'c', 'KHABEER_GEMINI_API_KEY': 'm'})
    assert gem.chat_key_for('khabeer', 'gemini-3.8-flash') == 'm'
    assert Settings.from_env({'LUNA_API_KEY': 'g'}).chat_key_for('khabeer', 'claude-haiku-4-5') == 'g'


@pytest.mark.asyncio
@pytest.mark.parametrize('override,expected', [('default', None), ('0.5', 0.5), ('', 0.0)])
async def test_khabeer_temperature_override(override, expected):
    from app.reasoning import create_reasoner
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})

    settings = cfg('live', gemini_api_key='g', gemini_temperature=0.0, khabeer_api_key='k',
                   khabeer_temperature=override)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await create_reasoner(settings, http, 'khabeer', 'claude-sonnet-5-5')._generate('Text.', schema={'type': 'object'})
    assert sent[0].get('temperature') == expected


@pytest.mark.asyncio
async def test_serper_moves_to_the_next_key_when_one_runs_out_of_credits():
    from app.providers import ProviderFailure, SerperSearch
    used = []

    def handler(request):
        key = request.headers['X-API-KEY']
        used.append(key)
        if key in {'one', 'two'}:
            return httpx.Response(400, json={'message': 'Not enough credits', 'statusCode': 400})
        return httpx.Response(200, json={'organic': [{'link': 'https://example.org/a', 'title': 'A', 'snippet': 'Text.'}]})

    settings = Settings.from_env({'SERPER_API_KEY': 'one', 'SERPER_API_KEY2': 'two', 'SERPER_API_KEY3': 'three'})
    assert settings.serper_api_keys == ('one', 'two', 'three')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        search = SerperSearch(settings, http)
        assert len(await search.search('query')) == 1
        assert len(await search.search('query')) == 1  # spent keys are not tried again
        assert used == ['one', 'two', 'three', 'three']
        empty = SerperSearch(Settings.from_env({'SERPER_API_KEY': 'one', 'SERPER_API_KEY2': 'two'}), http)
        with pytest.raises(ProviderFailure) as failure:
            await empty.search('query')
        assert failure.value.code == 'serper_no_credits'
