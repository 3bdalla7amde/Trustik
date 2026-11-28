"""Process-local provider circuit breakers and independent execution budgets."""
import asyncio
from collections import defaultdict, deque
from contextlib import asynccontextmanager
import time

import httpx

from .telemetry import PROVIDERS, model_call_context


CIRCUIT_HEADER = 'X-Trustik-Circuit'  # marks a refusal made here, so it is not reported as the provider's answer


def http_failure_code(provider, response):
    circuit = '_circuit_open' if response.headers.get(CIRCUIT_HEADER) else ''
    return f'{provider}{circuit}_http_{response.status_code}'


class ProviderCapacity:
    def __init__(self):
        self.samples = defaultdict(lambda: deque(maxlen=24))
        self.until = {}
        self.open_status = {}
        self.probes = set()
        self.active = defaultdict(int)
        self.condition = asyncio.Condition()

    def snapshot(self):
        now = time.monotonic()
        for provider in self.samples:
            self.recent(provider, now)
        return {provider: {
            'state': 'open' if self.until.get(provider, 0) > now else
                     'half_open' if provider in self.until else 'closed',
            'samples': len(rows),
            'window_seconds': 60,
            'error_rate': sum(row[0] for row in rows) / len(rows) if rows else 0,
            'mean_ms': round(sum(row[1] for row in rows) / len(rows), 1) if rows else None,
        } for provider, rows in self.samples.items()}

    def recent(self, provider, now):
        rows = self.samples[provider]
        while rows and rows[0][2] <= now - 60:
            rows.popleft()
        return rows

    def degraded(self):
        now = time.monotonic()
        return any(until > now for circuit, until in self.until.items() if circuit.split(' ')[0] == 'gemini')

    @asynccontextmanager
    async def slot(self, request):
        provider = PROVIDERS.get(request.url.host, 'unknown')
        tags = model_call_context.get() or {}
        role = tags.get('model_role', provider)
        key = (provider, role)
        # Outages and quotas belong to one model. A spent model must not block its provider's other model.
        if role in {'extraction', 'checking'} and tags.get('model'):
            provider = f"{provider} {tags['model']}"
        maximum = {'extraction': 2, 'checking': 2, 'serper': 4, 'google_factcheck': 2}.get(role, 2)
        async with self.condition:
            while True:
                now = time.monotonic()
                until = self.until.get(provider, 0)
                # An evidence check has no second chance in a request, so an outage never blocks it. Quota waits still do.
                bypass = role == 'checking' and self.open_status.get(provider, 503) != 429
                if not bypass and (now < until or provider in self.probes):
                    response = httpx.Response(self.open_status.get(provider, 503), request=request,
                                              headers={'Retry-After': str(max(1, int(until-now+1))),
                                                       CIRCUIT_HEADER: 'open'})
                    raise httpx.HTTPStatusError('Provider circuit open', request=request, response=response)
                rows = self.recent(provider, now)
                pressure = len(rows) >= 3 and sum(row[0] for row in rows) / len(rows) >= .35
                if self.active[key] < (1 if (pressure or until) and not bypass else maximum):
                    self.active[key] += 1
                    probing = bool(until) and not bypass
                    if probing:
                        self.probes.add(provider)
                    break
                await self.condition.wait()
        started = time.monotonic()
        outcome = []
        try:
            yield outcome
        except (httpx.TimeoutException, httpx.NetworkError):
            outcome.append(True)
            raise
        finally:
            async with self.condition:
                self.active[key] -= 1
                if probing:
                    self.probes.discard(provider)
                if outcome:
                    finished = time.monotonic()
                    self.samples[provider].append((outcome[0], (finished-started)*1000, finished))
                    tail = list(self.samples[provider])[-3:]
                    status, hint = outcome[1:] if len(outcome) == 3 else (503, 0)
                    if outcome[0] and (status == 429 and hint or probing or len(tail) == 3 and all(row[0] for row in tail)):
                        self.until[provider] = max(self.until.get(provider, 0), finished + max(10, hint))
                        self.open_status[provider] = 429 if status == 429 else 503
                    elif probing or (bypass and not outcome[0]):  # a served call proves recovery
                        self.until.pop(provider, None)
                        self.open_status.pop(provider, None)
                self.condition.notify_all()
