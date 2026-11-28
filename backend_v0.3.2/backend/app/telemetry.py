"""Sanitized per-request HTTP measurements and provider-reported usage."""
import time
import json
import os
import re
from contextvars import ContextVar
from uuid import uuid4


model_call_context: ContextVar[dict | None] = ContextVar('tiktrust_model_call', default=None)
analysis_context: ContextVar[str | None] = ContextVar('tiktrust_analysis_id', default=None)


PROVIDERS = {
    'generativelanguage.googleapis.com': 'gemini',
    'factchecktools.googleapis.com': 'google_factcheck',
    'google.serper.dev': 'serper',
    'api.groq.com': 'groq',
    'api.mistral.ai': 'mistral',
    'integrate.api.nvidia.com': 'nvidia',
    'api.5abeer.ai': 'khabeer',
}


class ProviderTelemetry:
    def __init__(self, event_log=None, *, storage=None, job_id=None):
        self.calls = []
        self.event_log = event_log
        self.storage, self.job_id = storage, job_id
        self.previous = {}

    def finish(self, row, outcome):
        usage = row.get('usage') or None
        row['usage_availability'] = ('reported' if usage else 'unknown_billing'
                                     if row['http_status'] is None else 'missing')
        if self.storage:
            with self.storage.db:
                self.storage.db.execute("""UPDATE provider_attempts SET finished=?,outcome=?,usage=?
                                          WHERE id=? AND outcome='started'""",
                                        (time.time(), outcome, json.dumps(usage) if usage else None, row['provider_attempt_id']))
        self.calls.append(row)

    async def request(self, request):
        request.extensions['tiktrust_started'] = time.perf_counter()
        tags = model_call_context.get() or {}
        provider = PROVIDERS.get(request.url.host, 'unknown')
        stage = tags.get('model_role', provider)
        alias = os.getenv(f'TIKTRUST_{provider.upper()}_{stage.upper()}_PROJECT_ALIAS', '') or os.getenv(
            f'TIKTRUST_{provider.upper()}_PROJECT_ALIAS', '')
        project = alias if re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', alias) else None
        attempt_id = uuid4().hex
        preceding_provider = tags.get('fallback_from', provider)
        retry_of = self.previous.get((preceding_provider, stage)) if tags.get('attempt_number', 1) > 1 or tags.get('fallback') else None
        if retry_of is None and self.storage and self.job_id and stage in {'extraction', 'checking'}:
            preceding = self.storage.db.execute("""SELECT id FROM provider_attempts
                WHERE job_id=? AND stage=? ORDER BY started DESC LIMIT 1""", (self.job_id, stage)).fetchone()
            retry_of = preceding[0] if preceding else None
        self.previous[(provider, stage)] = attempt_id
        tags = {**tags, 'provider_attempt_id': attempt_id, 'project_alias': project, 'retry_of': retry_of}
        request.extensions['tiktrust_model_call'] = tags
        if self.storage:
            with self.storage.db:
                self.storage.db.execute("""INSERT INTO provider_attempts
                    (id,job_id,project,provider,model,stage,attempt_number,started,outcome,analysis_id,retry_of)
                    VALUES (?,?,?,?,?,?,?,?,'started',?,?)""",
                    (attempt_id, self.job_id, project, provider, tags.get('model'), stage,
                     tags.get('attempt_number'), time.time(), analysis_context.get(), retry_of))
        if self.event_log:
            self.event_log('provider_request', provider=provider, **tags)

    def interrupted(self, request, error, *, cancelled):
        tags = request.extensions.get('tiktrust_model_call')
        if tags is None:
            return
        row = {
            'provider': PROVIDERS.get(request.url.host, 'unknown'), 'http_status': None, 'success': False,
            'outcome': 'cancelled' if cancelled else 'transport_error', 'error_type': type(error).__name__,
            'duration_ms': round((time.perf_counter() - request.extensions['tiktrust_started']) * 1000, 3),
            **tags,
        }
        self.finish(row, row['outcome'])
        if self.event_log:
            self.event_log('provider_interrupted', **row)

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
                      'cachedContentTokenCount', 'prompt_tokens', 'completion_tokens', 'total_tokens')
            usage = usage if isinstance(usage, dict) else {}
            row['usage'] = {k: v for k, v in usage.items() if k in fields and isinstance(v, (int, float))}
            if provider == 'serper' and isinstance(data.get('credits'), (int, float)):
                row['credits'] = data['credits']
        self.finish(row, f"http_{response.status_code}")
        if self.event_log:
            self.event_log("provider_response", **row)
