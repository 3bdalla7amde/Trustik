"""Cache, single-flight execution, retry, and short-lived polling handles."""
import asyncio
import re
import hashlib
import json
import time
import uuid

from .providers import PROMPT_VERSION
from .storage import AnalysisStorage


# Failures that a second attempt cannot fix. Everything else (timeouts, 429/5xx, network, malformed
# model output) is retried once after the configured delay.
PERMANENT_FAILURE = re.compile(r'_(key_missing|http_(400|401|403|404|422))$')


def worth_retrying(result) -> bool:
    codes = [stage.error_code for stage in result.pipeline_stages if stage.error_code]
    if not codes and result.error is not None:
        codes = [result.error.code]
    return not codes or any(not PERMANENT_FAILURE.search(code) for code in codes)


class AnalysisJobs:
    def __init__(self, settings):
        self.settings = settings
        self.storage = AnalysisStorage(settings.database_path)
        self.tasks = {}
        self.handles = {}
        self.progress = {}

    def key(self, request, variant):
        content = request.model_dump(exclude={'request_id', 'client', 'contract_version'})
        content['options'].pop('deadline_ms', None)
        content.update(variant=variant, mode=self.settings.mode,
                       routes=[self.settings.model_for('ar'), self.settings.model_for('en')],
                       factcheck=bool(self.settings.google_factcheck_api_key),
                       reputable=self.settings.factcheck_reputable_sites, policy='v0.1-release', prompts=PROMPT_VERSION)
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()

    def submit(self, request, variant, operation):
        key = self.key(request, variant)
        task = self.tasks.get(key)
        if task is None:
            task = asyncio.create_task(self.execute(key, operation))
            self.tasks[key] = task
            task.add_done_callback(lambda done: self.tasks.pop(key, None) if self.tasks.get(key) is done else None)
        now = time.monotonic()
        self.handles = {k: v for k, v in self.handles.items() if now - v[1] < 600}
        keep = {entry[2] for entry in self.handles.values()} | set(self.tasks)
        self.progress = {key: value for key, value in self.progress.items() if key in keep}
        handle = uuid.uuid4().hex
        self.handles[handle] = (task, now, key)
        return handle, task

    async def execute(self, key, operation):
        started = time.perf_counter()
        lookup = time.perf_counter()
        cached = self.storage.get(key)
        cache_ms = (time.perf_counter() - lookup) * 1000
        if cached:
            result, timestamp = cached
            result.telemetry = {
                'cache': {'hit': True, 'lookup_ms': round(cache_ms, 3), 'saved_at': timestamp},
                'retry_count': 0, 'calls': [],
                'response_ms': round((time.perf_counter() - started) * 1000, 3),
            }
            return result
        attempts = []
        all_calls = []
        best = None
        for number in range(2):
            self.progress[key] = {'phase': 'retrying' if number else 'analyzing', 'retry_count': number}
            result = await operation()
            attempts.append({'attempt': number + 1, 'status': result.status,
                             'pipeline_stages': [s.model_dump(exclude_none=True) for s in result.pipeline_stages]})
            all_calls.extend(result.telemetry.get('calls', []))
            def quality(value):
                return (value.status in {'completed', 'no_checkable_claims'},
                        value.status != 'failed',
                        sum(c.assessment is not None and c.assessment.label in {'supported', 'contradicted', 'mixed'} for c in value.claims),
                        sum(len(c.evidence) for c in value.claims))
            if best is None or quality(result) >= quality(best):
                best = result
            result.telemetry.update(cache={'hit': False, 'lookup_ms': round(cache_ms, 3)},
                                    retry_count=number, attempts=list(attempts), calls=list(all_calls))
            save_started = time.perf_counter()
            self.storage.save(key, result)
            result.telemetry['storage_write_ms'] = round((time.perf_counter() - save_started) * 1000, 3)
            if result.status not in {'failed', 'partial'}:
                best = result
                break
            if number == 0 and not worth_retrying(result):
                break  # a missing key or a 4xx will fail identically; do not make the user wait 20 s for it
            if number == 0:
                self.progress[key] = {'phase': 'retry_wait', 'retry_count': 1,
                                      'retry_at': round((time.time() + self.settings.retry_delay_seconds) * 1000)}
                await asyncio.sleep(self.settings.retry_delay_seconds)
        best.telemetry.update(
            retry_count=len(attempts) - 1, attempts=attempts, calls=all_calls,
            retry_wait_ms=self.settings.retry_delay_seconds * 1000 if len(attempts) > 1 else 0,
            response_ms=round((time.perf_counter() - started) * 1000, 3),
        )
        self.storage.save(key, best)
        self.progress.pop(key, None)
        return best

    @staticmethod
    def correlate(result, request):
        response = result.model_copy(deep=True)
        response.request_id = request.request_id
        response.video_id = request.video_id
        return response
