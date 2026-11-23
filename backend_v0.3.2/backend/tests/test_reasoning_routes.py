import json

import httpx
import pytest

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
        response = ({**EXTRACT, 'claims': [{**EXTRACT['claims'][0], 'source_quote': text}]} if len(seen) == 1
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
