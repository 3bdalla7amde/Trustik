"""Cache, single-flight execution, retry, and short-lived polling handles."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import re
import hashlib
import json
import time
import uuid

from .providers import PASSAGE_PROMPT_VERSION, PROMPT_VERSION
from .policy import PASSAGE_RULE_VERSION, RULE_VERSION
from .sources import SOURCE_POLICY_VERSION
from .crawl import CRAWL_VERSION
from .storage import AnalysisStorage
from .build import backend_source


# Failures that a second attempt cannot fix. Everything else (timeouts, 429/5xx, network, malformed
# model output) is retried once after the configured delay.
PERMANENT_FAILURE = re.compile(r'_(key_missing|http_(400|401|403|404|422))$')


def worth_retrying(result, *, retrieval_only=False) -> bool:
    codes = [stage.error_code for stage in result.pipeline_stages
             if stage.error_code and (not retrieval_only or stage.model is None)]
    if not codes and result.error is not None:
        codes = [result.error.code]
    return not codes or any(not PERMANENT_FAILURE.search(code) for code in codes)


class AnalysisJobs:
    def __init__(self, settings):
        self.settings = settings
        self.storage = AnalysisStorage(settings.database_path)
        self.tasks = {}
        self.handles = {}
        self.submissions = {}
        self.skipped = set()
        self.progress = {}
        self.checkpoints = {}
        self.attempt_duration_ms = None

    def skip(self, handle):
        self.skipped.add(handle)

    def interested(self, key):
        return any(entry[2] == key and handle not in self.skipped
                   for handle, entry in self.handles.items())

    def poll_status(self, handle, deadline_ms):
        _, submitted_at, key = self.handles[handle]
        progress = self.progress.get(key, {'phase': 'analyzing'})
        if progress.get('phase') == 'retry_wait':
            remaining = progress['retry_at'] - time.time() * 1000
        else:
            elapsed_ms = (time.monotonic() - progress.get('attempt_started', submitted_at)) * 1000
            expected = self.attempt_duration_ms or min(deadline_ms, self.settings.provider_timeout * 1000)
            remaining = abs(expected - elapsed_ms)
        # Bound polling overhead and keep the UI responsive when a job runs past its estimate.
        max_poll_ms = 1250 if progress.get('phase') == 'analyzing' and not progress.get('claims_extracted') else 5000
        return {'poll_after_ms': round(max(500, min(max_poll_ms, remaining / 2))),
                'progress': {k: v for k, v in progress.items() if k != 'attempt_started'}}

    def key(self, request, variant):
        # View counts change constantly and never affect an assessment, so they must not split the cache.
        content = request.model_dump(exclude={'request_id': True, 'client': True, 'contract_version': True,
                                              'context': {'view_count', 'stats_captured_at_unix'}})
        content['options'].pop('deadline_ms', None)
        content.update(variant=variant, mode=self.settings.mode, implementation=backend_source(),
                       generation=[self.settings.gemini_temperature, self.settings.gemini_thinking_level,
                                   self.settings.gemini_max_output_tokens],
                       routes=[self.settings.model_for('ar'), self.settings.model_for('en')],
                       fallback=[self.settings.fallback_models(), self.settings.fallback_models(checking=True)],
                       factcheck=self.settings.factcheck_active,
                       reputable=self.settings.factcheck_reputable_sites,
                       min_independent_web_sources=self.settings.min_independent_web_sources,
                       verdict_switches=[self.settings.evidence_mode, self.settings.strictness,
                                         self.settings.scholar_enabled, self.settings.bilingual_search_enabled,
                                         self.settings.crawl.hybrid, self.settings.main_claim_cap,
                                         self.settings.search_parts_enabled],
                       evidence_payload='search-and-page-2',
                       policy=RULE_VERSION, prompts=PROMPT_VERSION)
        if not self.settings.source_verification_enabled:
            content['source_verification_enabled'] = False
        if self.settings.policy_mode != 'strict':
            content['policy_mode'] = self.settings.policy_mode
        if self.settings.checking_mode == 'passage':
            content.update(checking_mode='passage', passage_prompt=PASSAGE_PROMPT_VERSION,
                           policy=PASSAGE_RULE_VERSION, source_policy=SOURCE_POLICY_VERSION,
                           source_registry=self.settings.passage_source_registry().model_dump(mode='json'),
                           checking_routes=[self.settings.checking_model_for('ar'), self.settings.checking_model_for('en')],
                           extraction_limits=asdict(self.settings.extraction_limits),
                           checking_limits=asdict(self.settings.checking_limits))
        if self.settings.crawl_active:
            content.update(crawl=asdict(self.settings.crawl), crawl_version=CRAWL_VERSION)
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()

    def crawl_cache_fresh(self, result, saved_at):
        if (datetime.now(timezone.utc) - datetime.fromisoformat(saved_at)).total_seconds() >= self.settings.analysis_cache_ttl_seconds:
            return False
        if not self.settings.crawl_active:
            return True
        if not self.settings.crawl.cache_entries or not self.settings.crawl.cache_ttl_seconds:
            return False
        dates = [datetime.fromisoformat(saved_at)]
        for claim in result.claims:
            for item in claim.evidence:
                document = item.document_retrieval
                if document is None or document.status == 'not_selected':
                    continue
                if document.status != 'retrieved' or document.retrieved_at is None:
                    return False
                dates.append(datetime.fromisoformat(document.retrieved_at))
        return (datetime.now(timezone.utc) - min(dates)).total_seconds() < self.settings.crawl.cache_ttl_seconds

    def submit(self, request, variant, operation, *, trace=None, session_id=None, cooperative=False,
               replayable=False):
        key = self.key(request, variant)
        task_key = (key, session_id)
        now = time.monotonic()
        submission = (task_key, request.request_id, request.options.deadline_ms) if replayable else None
        previous = self.submissions.get(submission)
        if previous in self.handles:
            task, submitted_at, _ = self.handles[previous]
            if now - submitted_at < 600:
                if trace:
                    trace('job_reconnected', job_id=previous, done=task.done())
                return previous, task
        task = self.tasks.get(task_key)
        joined = task is not None and not task.done()
        if not joined:
            client = getattr(request, 'client', None)
            task = asyncio.create_task(self.execute(
                task_key, operation, trace=trace, cooperative=cooperative, submitted_ms=int(time.time() * 1000),
                active_at_ms=getattr(client, 'active_at_unix_ms', None)))
            self.tasks[task_key] = task
            task.add_done_callback(lambda done: self.tasks.pop(task_key, None) if self.tasks.get(task_key) is done else None)
        self.handles = {k: v for k, v in self.handles.items() if now - v[1] < 600}
        self.submissions = {k: v for k, v in self.submissions.items() if v in self.handles}
        self.skipped.intersection_update(self.handles)
        keep = {entry[2] for entry in self.handles.values()} | set(self.tasks)
        self.progress = {key: value for key, value in self.progress.items() if key in keep}
        self.checkpoints = {key: value for key, value in self.checkpoints.items() if key in keep}
        handle = uuid.uuid4().hex
        self.handles[handle] = (task, now, task_key)
        if submission is not None:
            self.submissions[submission] = handle
        if trace:
            context = getattr(request, 'context', None)  # recorded for analysis only; never used in a verdict
            trace("job_submitted", job_id=handle, joined=joined,
                  published_at_unix=getattr(context, 'published_at_unix', None),
                  view_count=getattr(context, 'view_count', None),
                  stats_captured_at_unix=getattr(context, 'stats_captured_at_unix', None))
        return handle, task

    async def execute(self, key, operation, *, trace=None, cooperative=False, submitted_ms=None, active_at_ms=None):
        try:
            result = await self._execute(key, operation, trace, **({'cooperative': True} if cooperative else {}))
            telemetry = getattr(result, 'telemetry', None)
            if isinstance(telemetry, dict):  # lets the client tell whether a result was ready before the video was active
                served = int(time.time() * 1000)
                telemetry.setdefault('completed_at_unix_ms', served)
                telemetry['served_at_unix_ms'] = served  # a cached result is served now, not when first computed
                if submitted_ms is not None:
                    telemetry['job_ms'] = max(0, served - submitted_ms)
                if active_at_ms is not None:
                    telemetry['active_at_unix_ms'] = active_at_ms
                    telemetry['ready_before_active'] = served <= active_at_ms
                    telemetry['wait_after_active_ms'] = max(0, served - active_at_ms)
                if trace:
                    trace('job_ready', **{k: telemetry[k] for k in ('job_ms', 'ready_before_active', 'wait_after_active_ms')
                                          if k in telemetry})
            return result
        except Exception as exc:
            if trace:
                trace('job_error', error_type=type(exc).__name__)
            raise
        finally:
            self.progress.pop(key, None)

    async def _execute(self, key, operation, trace, cooperative=False, *, durable_checkpoint=None,
                       durable_interest=None, first_attempt=0):
        def interested():
            if durable_interest is not None:
                return durable_interest()
            return not cooperative or self.interested(key)
        started = time.perf_counter()
        lookup = time.perf_counter()
        cached = self.storage.get(key[0]) if self.settings.analysis_cache_enabled else None
        if cached and not self.crawl_cache_fresh(*cached):
            cached = None
        cache_ms = (time.perf_counter() - lookup) * 1000
        if trace:
            trace("cache_lookup", hit=bool(cached), bypassed=not self.settings.analysis_cache_enabled,
                  duration_ms=round(cache_ms, 3))
        if cached:
            result, timestamp = cached
            result.telemetry = {
                **{key: result.telemetry[key] for key in ('claim_grounding', 'retrieval_coverage') if key in result.telemetry},
                'cache': {'hit': True, 'lookup_ms': round(cache_ms, 3), 'saved_at': timestamp},
                'retry_count': 0, 'calls': [],
                'response_ms': round((time.perf_counter() - started) * 1000, 3),
            }
            if trace:
                trace("job_finished", analysis_id=result.analysis_id, status=result.status,
                      label=result.video_assessment.label, cache_hit=True)
            return result
        checkpoint = durable_checkpoint if durable_checkpoint is not None else self.checkpoints.pop(key, {})
        attempts = []
        all_calls = []
        best = None

        def claims_extracted(visual_context=None):
            self.progress[key]['claims_extracted'] = True
            if visual_context is not None:
                self.progress[key]['visual_context'] = visual_context.model_dump()

        for number in range(first_attempt, 2):
            attempt_started = time.monotonic()
            self.progress.setdefault(key, {}).update(
                phase='retrying' if number else 'analyzing',
                retry_count=number, attempt_started=attempt_started,
            )
            self.progress[key].pop('retry_at', None)
            if trace:
                trace("attempt_started", attempt=number + 1)
            if not interested() and best is not None:
                break
            result = await (operation(claims_extracted, interested, checkpoint) if cooperative else operation(claims_extracted))
            duration = (time.monotonic() - attempt_started) * 1000
            if result.status in {'completed', 'no_checkable_claims'}:
                self.attempt_duration_ms = duration if self.attempt_duration_ms is None else (
                    0.75 * self.attempt_duration_ms + 0.25 * duration
                )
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
            if durable_checkpoint is None:
                self.storage.save(key[0] if interested() or result.status in {'completed', 'no_checkable_claims'} else key[0] + ':skipped', result)
            result.telemetry['storage_write_ms'] = round((time.perf_counter() - save_started) * 1000, 3)
            if trace:
                trace('attempt_finished', attempt=number + 1, analysis_id=result.analysis_id,
                      status=result.status, label=result.video_assessment.label,
                      claims=len(result.claims), duration_ms=round(duration, 3),
                      storage_write_ms=result.telemetry['storage_write_ms'])
            if not interested() or result.status not in {'failed', 'partial'}:
                best = result
                break
            final_review = next((stage for stage in reversed(result.pipeline_stages)
                                 if stage.stage_id == 'evidence_interpretation_video'), None)
            if final_review and final_review.error_code == 'gemini_invalid_interpretation':
                break  # Checking already had its one retry. Preserve the rest of the analysis.
            stage_retries = self.settings.checking_mode == 'passage' and self.settings.mode == 'live'
            if stage_retries:
                if result.status == 'failed' or (final_review and final_review.error_code):
                    break  # Model-stage failures have already used their role's retry policy.
            if number == 0 and not worth_retrying(result, retrieval_only=stage_retries):
                break  # a missing key or a 4xx will fail identically; do not make the user wait 20 s for it
            if number == 0:
                if durable_checkpoint is not None and time.time() + self.settings.retry_delay_seconds >= durable_checkpoint.deadline:
                    break
                self.progress[key].update(phase='retry_wait', retry_count=1,
                                          retry_at=round((time.time() + self.settings.retry_delay_seconds) * 1000))
                if trace:
                    trace("retry_scheduled", delay_seconds=self.settings.retry_delay_seconds)
                await asyncio.sleep(self.settings.retry_delay_seconds)
                if interested() and durable_checkpoint is None:
                    checkpoint.clear()
        if durable_checkpoint is None and cooperative and not interested() and best.status in {'partial', 'failed'} and checkpoint:
            self.checkpoints[key] = checkpoint
        best.telemetry.update(
            retry_count=first_attempt + len(attempts) - 1, attempts=attempts, calls=all_calls,
            retry_wait_ms=self.settings.retry_delay_seconds * 1000 if len(attempts) > 1 else 0,
            response_ms=round((time.perf_counter() - started) * 1000, 3),
        )
        if durable_checkpoint is not None:
            durable_checkpoint.save_result(self.storage, key[0], best)
        else:
            self.storage.save(key[0] if interested() or best.status in {'completed', 'no_checkable_claims'} else key[0] + ':skipped', best)
        if trace:
            trace('job_finished', analysis_id=best.analysis_id, status=best.status,
                  label=best.video_assessment.label, claims=len(best.claims),
                  retry_count=len(attempts) - 1, duration_ms=best.telemetry['response_ms'], cache_hit=False)
        return best

    @staticmethod
    def correlate(result, request):
        response = result.model_copy(deep=True)
        response.request_id = request.request_id
        response.video_id = request.video_id
        return response
