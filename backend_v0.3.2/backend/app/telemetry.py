"""Sanitized per-request HTTP measurements and provider-reported usage."""
import time
from contextvars import ContextVar


model_call_context: ContextVar[dict | None] = ContextVar('tiktrust_model_call', default=None)


PROVIDERS = {
    'generativelanguage.googleapis.com': 'gemini',
    'factchecktools.googleapis.com': 'google_factcheck',
    'google.serper.dev': 'serper',
    'api.groq.com': 'groq',
    'integrate.api.nvidia.com': 'nvidia',
}


class ProviderTelemetry:
    def __init__(self, event_log=None):
        self.calls = []
        self.event_log = event_log

    async def request(self, request):
        request.extensions['tiktrust_started'] = time.perf_counter()
        tags = model_call_context.get() or {}
        request.extensions['tiktrust_model_call'] = tags
        if self.event_log:
            self.event_log('provider_request', provider=PROVIDERS.get(request.url.host, 'unknown'), **tags)

    async def response(self, response):
        await response.aread()
        provider = PROVIDERS.get(response.request.url.host, 'unknown')
        row = {
            'provider': provider, 'http_status': response.status_code,
            'success': response.is_success,
            'duration_ms': round((time.perf_counter() - response.request.extensions['tiktrust_started']) * 1000, 3),
            **response.request.extensions.get('tiktrust_model_call', {}),
        }
        try:
            data = response.json()
        except ValueError:
            data = {}
        if isinstance(data, dict):
            usage = data.get('usageMetadata') if provider == 'gemini' else data.get('usage')
            fields = ('promptTokenCount', 'candidatesTokenCount', 'totalTokenCount', 'thoughtsTokenCount',
                      'prompt_tokens', 'completion_tokens', 'total_tokens')
            usage = usage if isinstance(usage, dict) else {}
            row['usage'] = {k: v for k, v in usage.items() if k in fields and isinstance(v, (int, float))}
            if provider == 'serper' and isinstance(data.get('credits'), (int, float)):
                row['credits'] = data['credits']
        self.calls.append(row)
        if self.event_log:
            self.event_log("provider_response", **row)
