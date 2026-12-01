"""FastAPI entry point: Gemini claim extraction + Serper search."""
from __future__ import annotations
import asyncio, json, re, sys, time, uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections import defaultdict, deque
from hmac import compare_digest
from importlib.util import find_spec
from ipaddress import ip_address
from typing import Any
import httpx
from fastapi import FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError
from .config import Settings
from .models import VERSION, PREVIOUS, LEGACY, AnalyzeRequest, AnalyzeResponse, validation_issues
from .providers import MockGemini, SerperSearch, retry_after_seconds
from .service import Analyzer
from .jobs import AnalysisJobs
from .durable import ACTIVE, DurableJobs, QueueFull
from .capacity import ProviderCapacity
from .stage_cache import StageCache
from .build import build_identity
from .health import PAGE as HEALTH_PAGE, Runtime, recent_calls
from .media import install_media
from .telemetry import ProviderTelemetry
from .event_log import EventLog, valid_session_id
from .factcheck import GoogleFactCheck
from .reasoning import ModelStage, create_reasoner, transcript_route
from .crawl import PageRetriever, prepare_crawl4ai
from .runtime_settings import RuntimeEditor

# One HTTP client serves every analysis, so Gemini/Serper connections (and their TLS handshakes) are
# reused instead of rebuilt per video. Per-request telemetry is routed to the analysis that made the
# call through a context variable, because asyncio tasks inherit the context they were created in.
_telemetry: ContextVar[ProviderTelemetry | None] = ContextVar('tiktrust_telemetry', default=None)

async def _on_request(request):
    request.extensions['tiktrust_started'] = time.perf_counter()
    if (t := _telemetry.get()) is not None: await t.request(request)

async def _on_response(response):
    if (t := _telemetry.get()) is not None: await t.response(response)


class MeasuredClient(httpx.AsyncClient):
    def __init__(self, *, capacity, **kwargs):
        super().__init__(**kwargs)
        self.capacity = capacity

    async def send(self, request, **kwargs):
        try:
            async with self.capacity.slot(request) as outcome:
                response = await super().send(request, **kwargs)
                outcome.extend((response.status_code in {429, 500, 502, 503, 504},
                                response.status_code, retry_after_seconds(response)))
                return response
        except (httpx.RequestError, asyncio.CancelledError) as error:
            if (telemetry := _telemetry.get()) is not None:
                telemetry.interrupted(request, error, cancelled=isinstance(error, asyncio.CancelledError))
            raise


MOCK_SCENARIOS={'supported','contradicted','no_sources','no_claims','extraction_failure','grounding_failure'}

def create_app(config: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
               page_retriever: PageRetriever | None = None, runtime_editor: RuntimeEditor | None = None) -> FastAPI:
    settings=config or Settings.from_env()
    build = build_identity(settings)
    runtime = Runtime(settings)
    capacity = ProviderCapacity()
    stage_cache = StageCache(settings.stage_cache_categories, maximum=settings.stage_cache_entries,
                             ttls=settings.stage_cache_ttls)
    pages = page_retriever if settings.crawl_active else None
    if settings.crawl_active and pages is None:
        mode = settings.crawl.extractor
        usable = ((mode in {'auto', 'trafilatura'} and find_spec('trafilatura')) or
                  (mode in {'auto', 'crawl4ai'} and find_spec('crawl4ai')))
        if not usable or find_spec('lxml') is None:
            raise RuntimeError('CRAWL_ENABLED requires the optional requirements-crawl.txt dependencies')
        if mode == 'auto' and find_spec('trafilatura') is None:
            print('WARNING: trafilatura is missing from this Python, so page extraction will be slow or time out. '
                  'Start the backend with .venv/Scripts/python.exe.', file=sys.stderr)
        pages = PageRetriever(settings.crawl)
    event_log = EventLog(settings.event_log_path)
    active_session: ContextVar[str | None] = ContextVar('active_session', default=None)
    clients:dict[str,httpx.AsyncClient]={}
    def http_client()->httpx.AsyncClient:
        if 'live' not in clients:
            clients['live']=MeasuredClient(capacity=capacity,
                timeout=settings.provider_timeout,transport=transport,trust_env=settings.trust_env,
                limits=httpx.Limits(max_connections=32,max_keepalive_connections=16,keepalive_expiry=20),
                event_hooks={'request':[_on_request],'response':[_on_response]})
        return clients['live']
    @asynccontextmanager
    async def lifespan(_app):
        if settings.crawl_active and page_retriever is None:
            if find_spec('trafilatura') is not None:
                import trafilatura  # noqa: F401  warm the fast path
            if settings.crawl.extractor != 'trafilatura' and find_spec('crawl4ai') is not None:
                prepare_crawl4ai()
            await pages.warm()
        event_log('backend_started', mode=settings.mode, retry_delay_seconds=settings.retry_delay_seconds)
        worker = asyncio.create_task(durable.serve(run_durable))
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await durable.close()
            try:
                if (client := clients.pop('live', None)) is not None:
                    await client.aclose()
            finally:
                try:
                    if pages is not None:
                        await pages.close()
                finally:
                    event_log('backend_stopped')
                    event_log.close()
    app=FastAPI(title='Trustik backend',version='0.5.0',lifespan=lifespan)
    app.add_middleware(CORSMiddleware,allow_origins=list(settings.allowed_origins),
        allow_credentials=False,allow_methods=['GET','POST','OPTIONS'],
        allow_headers=['Content-Type','X-Mock-Scenario','X-Mock-Delay-Ms','Authorization','X-TikTrust-Async','X-TikTrust-Session','X-TikTrust-Visual','X-TikTrust-Dashboard','X-TikTrust-Priority'])
    jobs = AnalysisJobs(settings)
    durable = DurableJobs(jobs.storage, capacity=settings.job_capacity, queue_limit=settings.job_queue_limit,
                          degraded=capacity.degraded)
    app.state.durable_jobs = durable
    editor = runtime_editor or (RuntimeEditor(settings) if config is None else None)
    model_stages = ({
        'extraction': ModelStage('extraction', settings.extraction_limits),
        'checking': ModelStage('checking', settings.checking_limits),
    } if settings.checking_mode == 'passage' and settings.mode == 'live' else {})

    async def log_http(request, call_next):
        started = time.perf_counter()
        response = None
        token = active_session.set(valid_session_id(request.headers.get('X-TikTrust-Session')))
        try:
            response = await call_next(request)
            return response
        except Exception as exc:
            event_log('http_error', session_id=active_session.get(), error_type=type(exc).__name__)
            raise
        finally:
            route = request.scope.get('route')
            event_log('http_request', method=request.method, route=getattr(route, 'path', None),
                      status_code=response.status_code if response is not None else 500,
                      duration_ms=round((time.perf_counter() - started) * 1000, 3),
                      session_id=active_session.get(), **getattr(request.state, 'correlation', {}))
            active_session.reset(token)

    if settings.event_log_path:
        app.middleware('http')(log_http)
    job_requests = {}
    windows:dict[str,deque[float]]=defaultdict(deque)
    def fail(body:Any,*,code:str,detail:str,http_status:int,started:float,retryable=False,retry_after_ms=None,
             issues=None):
        raw=body if isinstance(body,dict) else {}
        vid=raw.get('video_id'); rid=raw.get('request_id')
        supplied_version = raw.get('contract_version')
        version = supplied_version if supplied_version in (VERSION, PREVIOUS, LEGACY) else VERSION
        obj={'contract_version':version,'request_id':rid if isinstance(rid,str) and 8<=len(rid)<=64 else None,
             'video_id':vid if isinstance(vid,str) and re.fullmatch(r'[0-9]{8,}',vid) else None,
             'status':'failed','claims':[],
             'server_timings':{'total_ms':round(max(0,(time.perf_counter()-started)*1000),3)},
             'error':{'code':code,'message':detail,'retryable':retryable}}
        event_log('request_rejected', code=code, status_code=http_status, retryable=retryable,
                  video_id=obj['video_id'], request_id=obj['request_id'], session_id=active_session.get())
        if retry_after_ms is not None: obj['error']['retry_after_ms']=retry_after_ms
        if version == VERSION:
            obj['error']['category'] = {
                400: 'validation', 413: 'validation', 422: 'validation', 429: 'rate_limit', 500: 'internal',
            }.get(http_status, 'http')
            if issues is not None:
                obj['error']['validation_issues'] = [issue.model_dump() for issue in issues]
        if version != LEGACY:
            obj.update({'analysis_id':'analysis_'+uuid.uuid4().hex[:16],'mock':settings.mode=='mock','pipeline_stages':[],
                'video_assessment':{'label':'unassessed','rationale':'Request could not be processed.',
                    'coverage':0,'material_claim_ids':[],'assessed_claim_ids':[],
                    'limitations':[],'rule_version':'gemini-grounded-v0.4'}})
        return JSONResponse(status_code=http_status,content=obj)

    @app.get('/health')
    async def health(request: Request, format: str = ''):
        # A browser visiting the address gets a readable page. The extension and scripts keep the JSON.
        if format != 'json' and 'text/html' in request.headers.get('Accept', ''):
            return HTMLResponse(HEALTH_PAGE.read_text(encoding='utf-8'), headers={
                'Cache-Control': 'no-store', 'Vary': 'Accept', 'X-Content-Type-Options': 'nosniff',
                'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                           "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"})
        return {'status':'ok','mode':settings.mode,'contract_version':VERSION,
                'active_provider': (
                    settings.model_for('ar')[0] if settings.model_for('ar')[0] == settings.model_for('en')[0]
                    else 'language_routed'
                ) if settings.mode=='live' else 'synthetic_mock',
                'reasoning_routes': {lang: dict(zip(('provider', 'model'), settings.model_for(lang))) for lang in ('ar', 'en')},
                'checking_mode': settings.checking_mode,
                'policy_mode': settings.policy_mode,
                'verdict_switches': {'evidence_mode': settings.evidence_mode, 'strictness': settings.strictness,
                                     'scholar_enabled': settings.scholar_enabled,
                                     'bilingual_search_enabled': settings.bilingual_search_enabled,
                                     'search_parts_enabled': settings.search_parts_enabled,
                                     'retrieval_mode': settings.retrieval_mode, 'main_claim_cap': settings.main_claim_cap},
                'source_verification_enabled': settings.source_verification_enabled,
                'crawl_enabled': pages is not None,
                **({'checking_routes': {
                    lang: dict(zip(('provider', 'model'), settings.checking_model_for(lang))) for lang in ('ar', 'en')
                }} if settings.checking_mode == 'passage' else {}),
                'groq_key_configured':bool(settings.groq_api_key),
                'nvidia_key_configured':bool(settings.nvidia_api_key),
                'khabeer_key_configured':bool(settings.khabeer_api_key),
                'luna_key_configured':bool(settings.luna_api_key),
                'gemini_key_configured':bool(settings.gemini_api_key),
                'gemini_claims_key_configured':bool(settings.gemini_key_for()),
                'gemini_checking_key_configured':bool(settings.gemini_key_for(checking=True)),
                'search_provider':'serper' if settings.mode=='live' else 'synthetic_mock',
                'serper_key_configured':bool(settings.serper_api_key),
                'google_factcheck_api_enabled':settings.factcheck_active,
                'google_factcheck_key_configured': bool(settings.google_factcheck_api_key), 'gemini_model':settings.gemini_model,
                'provider_capacity': capacity.snapshot(), 'build': build,
                'recent_calls': recent_calls(jobs.storage.db), 'runtime': runtime.snapshot(),
                'authentication_required': bool(settings.bearer_token),
                'retrieval': {'extractor': settings.crawl.extractor, 'reformulation': pages is not None and settings.crawl.reformulation_enabled,
                              'pdf': pages is not None and settings.crawl.pdf_enabled and find_spec('pypdf') is not None},
                'queue': {'capacity': durable.capacity, 'limit': durable.queue_limit, 'states': durable.counts()},
                'cache': {'analysis': settings.analysis_cache_enabled and settings.analysis_cache_ttl_seconds > 0,
                          'analysis_ttl_seconds': settings.analysis_cache_ttl_seconds,
                          'document_entries': settings.crawl.cache_entries if pages is not None else 0,
                          'document_ttl_seconds': settings.crawl.cache_ttl_seconds,
                          'stages': {name: stage_cache.ttls.get(name, stage_cache.ttl) for name in sorted(stage_cache.categories)},
                          'stage_entries': stage_cache.maximum}}

    @app.post('/v1/runtime-settings')
    async def edit_runtime_settings(request: Request):
        def reply(status, **payload):
            return JSONResponse(payload, status_code=status, headers={'Cache-Control': 'no-store'})

        if editor is None:
            return reply(404, message='This backend does not expose a startup profile.')
        try:
            loopback = request.client is not None and ip_address(request.client.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback or request.url.hostname not in {'localhost', '127.0.0.1', '::1'}:
            return reply(403, message='The startup profile can only be edited over loopback.')
        origin = request.headers.get('Origin', '')
        extension_request = re.fullmatch(r'chrome-extension://[a-p]{32}', origin) is not None
        if origin and not extension_request:
            return reply(403, message='Open the Trustik extension dashboard to edit settings.')
        if settings.bearer_token:
            expected = ('Bearer ' + settings.bearer_token).encode()
            if not compare_digest(request.headers.get('Authorization', '').encode(), expected):
                return reply(401, message='Save the backend access token in Diagnostics, then reload this tab.')
        elif not extension_request or origin != settings.extension_origin:
            return reply(403, message='Set TIKTRUST_EXTENSION_ORIGIN in the backend .env to the extension origin shown below, then restart the backend.')
        if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
            return reply(415, message='Send a JSON settings request.')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 16_384:
                return reply(413, message='The settings request is too large.')
            raw.extend(chunk)
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return reply(400, message='The settings request is invalid.')
        if type(payload) is not dict or (payload and (
                set(payload) != {'revision', 'updates'} or type(payload['revision']) is not str
                or type(payload['updates']) is not dict)):
            return reply(400, message='The settings request is invalid.')
        try:
            profile = editor.read()
            if payload:
                if payload['revision'] != editor.revision(profile):
                    return reply(409, message='The startup profile changed. Reload it before saving.')
                profile, errors = editor.save(profile, payload['updates'])
                if errors:
                    return reply(422, message='Review the settings before saving.', errors=errors)
            return reply(200, **editor.view(profile))
        except (OSError, ValueError, KeyError):
            return reply(409, message='The backend could not read or save the startup profile. Check the .env file and its permissions.')

    @app.post('/v1/analyze')
    async def analyze(request:Request,x_mock_scenario:str|None=Header(default=None),x_mock_delay_ms:str=Header(default='0')):
        started=time.perf_counter()
        if request.headers.get('content-length'):
            try:
                if int(request.headers['content-length'])>settings.max_request_bytes:
                    return fail(None,code='payload_too_large',detail='Request exceeds limit',http_status=413,started=started)
            except ValueError: pass
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > settings.max_request_bytes:
                return fail(None,code='payload_too_large',detail='Request exceeds limit',http_status=413,started=started)
            body.extend(part)
        try: payload=json.loads(body)
        except (ValueError,UnicodeDecodeError):
            return fail(None,code='invalid_request',detail='Malformed JSON',http_status=400,started=started)
        if not isinstance(payload,dict):
            return fail(payload,code='invalid_request',detail='JSON object required',http_status=422,started=started)
        if settings.bearer_token:
            provided=request.headers.get('Authorization','')
            if not compare_digest(provided,'Bearer '+settings.bearer_token):
                return fail(payload,code='invalid_request',detail='Unauthorized',http_status=401,started=started)
        try: parsed=AnalyzeRequest.model_validate(payload)
        except ValidationError as exc:
            too_long=any(it.get('type')=='string_too_long' and 'transcript' in it.get('loc',()) for it in exc.errors())
            return fail(payload,code='payload_too_large' if too_long else 'invalid_request',
                        detail='Transcript too long' if too_long else 'Request did not match contract',
                        http_status=413 if too_long else 422,started=started,issues=validation_issues(exc))
        address=request.client.host if request.client else 'local'
        q=windows[address];now=time.monotonic()
        while q and q[0]<=now-60:q.popleft()
        if len(q)>=settings.max_requests_per_minute:
            return fail(payload,code='rate_limited',detail='Pilot rate limit exceeded',http_status=429,
                        started=started,retryable=True,retry_after_ms=60000)
        q.append(now)
        try:delay=int(x_mock_delay_ms)
        except ValueError:
            return fail(payload,code='invalid_request',detail='Mock delay must be integer',http_status=422,started=started)
        if not 0 <= delay <= 1000:
            return fail(payload,code='invalid_request',detail='Mock delay must be between 0 and 1000',http_status=422,started=started)

        correlation = {
            'video_id': parsed.video_id,
            'request_id': parsed.request_id,
        }
        request.state.correlation = correlation

        raw_session = request.headers.get('X-TikTrust-Session')
        session_id = valid_session_id(raw_session)
        if raw_session is not None and session_id is None:
            return fail(payload, code='invalid_request', detail='Invalid feed session',
                        http_status=400, started=started)

        dashboard = [] if request.headers.get('X-TikTrust-Dashboard') == '1' and settings.mode != 'mock' else None

        def trace(event, **fields):
            if dashboard is not None and event == 'dashboard_stage':
                entry = {'stage': fields['stage'], 'state': fields['state'], 'at_ms': dashboard_now_ms()}
                if 'assessment' in fields:
                    entry['assessment'] = fields['assessment']
                dashboard.append(entry)
                return
            if event == 'dashboard_stage':
                return
            event_log(event, session_id=session_id, **correlation, **fields)

        visual_context = request.headers.get('X-TikTrust-Visual') == '1'

        def operation(on_claims_extracted, interested, checkpoint):
            return run_analysis(parsed, x_mock_scenario, delay, visual_context, trace,
                                on_claims_extracted, interested, checkpoint)

        variant = (x_mock_scenario, delay, 'visual-1') if visual_context else (x_mock_scenario, delay)
        if request.headers.get('X-TikTrust-Async') == '1':
            priority = priority_of(request)
            try:
                handle = durable.submit(parsed, jobs.key(parsed, variant), session_id, variant, priority, build)
            except QueueFull:
                return fail(payload, code='rate_limited', detail='Analysis queue is full', http_status=429,
                            started=started, retryable=True, retry_after_ms=1500)
            row = durable.get(handle)
            request.state.correlation = {**correlation, 'job_id': handle}
            if dashboard is not None:
                dashboard_handles.add(handle)
                dashboard_events.setdefault(row['id'], dashboard)
                if len(dashboard_handles) > 512:
                    current_handles = {key: saved['id'] for key in dashboard_handles if (saved := durable.get(key))}
                    dashboard_handles.intersection_update(current_handles)
                    for key in dashboard_skips.keys() - dashboard_handles:
                        dashboard_skips.pop(key, None)
                    for key in set(dashboard_events) - set(current_handles.values()):
                        dashboard_events.pop(key, None)
            trace('job_submitted', job_id=handle, logical_job_id=row['id'], durable=True)
            durable.pump(run_durable)
            await asyncio.sleep(0)
            return JSONResponse(status_code=202, content={
                'job_id': handle, 'request_id': parsed.request_id, 'video_id': parsed.video_id,
                **durable_status(durable.get(handle)),
            })
        handle, task = jobs.submit(parsed, variant, operation, trace=trace, session_id=session_id, cooperative=True)
        request.state.correlation = {**correlation, 'job_id': handle}
        try:
            result = jobs.correlate(await asyncio.shield(task), parsed)
            result.telemetry['build'] = {**build, 'extension_version': getattr(parsed.client,'extension_version',None)}
            return JSONResponse(status_code=502 if result.status=='failed' else 200,
                                content=result.for_version(parsed.contract_version))
        except Exception:
            return fail(payload,code='internal',detail='Analysis storage or execution failed',
                        http_status=500,started=started,retryable=True)

    dashboard_epoch_ms = time.time_ns() / 1_000_000 - time.perf_counter_ns() / 1_000_000

    def dashboard_now_ms():
        return dashboard_epoch_ms + time.perf_counter_ns() / 1_000_000

    dashboard_skips = {}
    dashboard_events = {}
    dashboard_handles = set()
    wait_slots = asyncio.Semaphore(32)
    dashboard_slots = asyncio.Semaphore(8)

    async def run_analysis(parsed, scenario, delay, visual_context, trace,
                           on_claims_extracted, interested, checkpoint, job_id=None):
        telemetry = ProviderTelemetry(trace, storage=jobs.storage, job_id=job_id)
        token = _telemetry.set(telemetry)
        try:
            if settings.mode == 'mock':
                mock = MockGemini(scenario if scenario in MOCK_SCENARIOS else 'supported', delay)
                analyzer = Analyzer(settings, mock, mock, mock=True, event_log=trace)
            else:
                client = http_client()
                route = transcript_route(parsed.transcript.text, parsed.transcript.language)
                provider, model = settings.model_for(route)
                reasoner = create_reasoner(settings, client, provider, model,
                                           cache=stage_cache if 'extraction' in stage_cache.categories else None)
                checking_route = settings.checking_model_for(route) if settings.checking_mode == 'passage' else (provider, model)
                checker = create_reasoner(settings, client, *checking_route, checking=True)
                factcheck = GoogleFactCheck(client, settings.google_factcheck_api_key,
                                            language=route) if settings.factcheck_active else None
                analyzer = Analyzer(settings, reasoner, SerperSearch(settings, client), factcheck=factcheck,
                                    language_route=route, event_log=trace, checker=checker,
                                    model_stages=model_stages, page_retriever=pages, stage_cache=stage_cache)
            result = await analyzer.analyze(parsed, on_claims_extracted=on_claims_extracted,
                                           interested=interested, visual_context=visual_context, checkpoint=checkpoint)
            result.telemetry['calls'] = telemetry.calls
            return result
        finally:
            _telemetry.reset(token)

    def durable_status(row):
        progress = jobs.progress.get((row['content_key'], row['id']), {})
        progress = {key: value for key, value in progress.items() if key != 'attempt_started'}
        progress.setdefault('phase', {'queued': 'queued', 'retry_wait': 'retry_wait'}.get(row['state'], 'analyzing'))
        return {'poll_after_ms': 500 if row['state'] == 'retry_wait' else 1000,
                'wait_supported': True, 'progress': progress}

    def priority_of(request):
        return {'active': 3, 'next': 2, 'preload': 1}.get(request.headers.get('X-TikTrust-Priority'), 0)

    async def run_durable(row, checkpoint):
        parsed = AnalyzeRequest.model_validate_json(row['payload'])
        recorded_build = json.loads(row['configuration'])
        if recorded_build and any(recorded_build.get(field) != value for field, value in build.items()
                                  if field != 'source_revision'):
            stopped = fail(parsed.model_dump(), code='internal', detail='Job configuration changed before recovery',
                           http_status=409, started=time.perf_counter())
            return AnalyzeResponse.model_validate_json(stopped.body)
        variant = json.loads(row['variant'])
        job_id = row['id']
        generation = row['lease_generation']
        progress_key = (row['content_key'], job_id)

        def trace(event, **fields):
            if event == 'dashboard_stage':
                if job_id in dashboard_events:
                    dashboard_events[job_id].append({**fields, 'at_ms': dashboard_now_ms()})
                    durable.changed.set()
                return
            if event == 'pipeline_stage':
                durable.update(job_id, generation, stage=fields['stage_id'])
            if event == 'retry_scheduled':
                durable.update(job_id, generation, state='retry_wait', retry_count=1, retry_at=time.time()+fields['delay_seconds'])
            if event == 'attempt_started':
                durable.update(job_id, generation, state='running', retry_count=fields['attempt']-1)
            event_log(event, session_id=row['session'], video_id=parsed.video_id,
                      request_id=parsed.request_id, logical_job_id=job_id, lease_generation=generation, **fields)

        async def operation(on_claims_extracted, interested, saved):
            def extracted(*args):
                on_claims_extracted(*args)
                durable.changed.set()
            return await run_analysis(parsed, variant[0], variant[1], len(variant) == 3,
                                      trace, extracted, interested, saved, job_id)
        try:
            if row['state'] == 'retry_wait' and row['retry_at']:
                await asyncio.sleep(max(0, row['retry_at']-time.time()))
            result = await jobs._execute(progress_key, operation, trace, cooperative=True,
                                         durable_checkpoint=checkpoint, durable_interest=lambda: durable.interested(job_id, generation),
                                         first_attempt=min(row['retry_count'], 1))
            result.telemetry['build'] = {**build, 'extension_version': getattr(parsed.client,'extension_version',None)}
            result.telemetry['logical_job_id'] = job_id
            return result
        finally:
            jobs.progress.pop(progress_key, None)

    def authorized(request):
        return not settings.bearer_token or compare_digest(
            request.headers.get('Authorization',''), 'Bearer '+settings.bearer_token)

    def scoped(row, request):
        supplied = request.headers.get('X-TikTrust-Session')
        session = valid_session_id(supplied)
        return row is not None and (supplied is None or session is not None) and row['session'] == session

    @app.post('/v1/jobs/cancel')
    async def cancel_submission(request: Request, request_id: str, video_id: str):
        if not authorized(request):
            return JSONResponse(status_code=401, content={'status': 'unauthorized'})
        session = valid_session_id(request.headers.get('X-TikTrust-Session'))
        if not session or not 8 <= len(request_id) <= 64 or not re.fullmatch(r'[0-9]{8,30}', video_id):
            return JSONResponse(status_code=404, content={'status': 'unavailable'})
        durable.cancel_submission(session, request_id, video_id)
        return {'status': 'cancelled'}

    @app.post('/v1/jobs/{job_id}/skip')
    async def skip(job_id: str, request: Request):
        if not authorized(request):
            return JSONResponse(status_code=401, content={'status': 'unauthorized'})
        row = durable.get(job_id)
        if (not scoped(row, request) or not row['session']
                or request.query_params.get('video_id') != row['video_id']
                or request.query_params.get('request_id') != row['request_id']):
            return JSONResponse(status_code=404, content={'status': 'unavailable'})
        if row['id'] in dashboard_events:
            dashboard_skips.setdefault(job_id, (len(dashboard_events[row['id']]), dashboard_now_ms()))
        durable.cancel(job_id)
        return {'job_id': job_id, 'status': 'skipped'}

    @app.get('/v1/jobs/{job_id}/dashboard')
    async def dashboard_poll(job_id: str, request: Request, cursor: int = 0, wait_ms: int = 0):
        if not authorized(request):
            return JSONResponse(status_code=401, content={'status': 'unauthorized'})
        row = durable.get(job_id)
        if not scoped(row, request) or job_id not in dashboard_handles:
            return JSONResponse(status_code=404, content={'status': 'unavailable'})
        events = dashboard_events.get(row['id'], [])
        def done():
            saved = durable.get(job_id)
            return saved is None or saved['state'] not in ACTIVE and row['id'] not in durable.running
        if wait_ms > 0 and len(events) <= cursor and not done() and not dashboard_slots.locked():
            async with dashboard_slots:
                stop = time.monotonic()+min(wait_ms, 10000)/1000
                while len(events) <= cursor and not done() and time.monotonic() < stop:
                    await durable.wait(min(1, max(0, stop-time.monotonic())))
        skip_cursor, skip_at_ms = dashboard_skips.get(job_id, (None, None))
        return {'events': events[max(0, cursor):], 'done': done(),
                'skip_cursor': skip_cursor, 'skip_at_ms': skip_at_ms, 'server_at_ms': dashboard_now_ms()}

    @app.get('/v1/jobs/{job_id}')
    async def poll(job_id: str, request: Request, wait_ms: int = 0):
        started = time.perf_counter()
        if not authorized(request):
            return fail(None,code='invalid_request',detail='Unauthorized',http_status=401,started=started)
        row = durable.get(job_id)
        if not scoped(row, request):
            return fail(None,code='invalid_request',detail='Analysis job expired or unavailable',
                        http_status=404,started=started,retryable=True)
        durable.promote(row, priority_of(request))
        durable.pump(run_durable)
        row = durable.get(job_id)
        if row['state'] in ACTIVE and not row['cancelled'] and wait_ms > 0 and not wait_slots.locked():
            async with wait_slots:
                stop = time.monotonic() + min(wait_ms, 18000)/1000
                initial = durable_status(row)['progress']
                while time.monotonic() < stop and row['state'] in ACTIVE and not row['cancelled']:
                    await durable.wait(min(1, max(0, stop-time.monotonic())))
                    row = durable.get(job_id)
                    if durable_status(row)['progress'] != initial:
                        break
        if row['cancelled'] or row['state'] == 'cancelled':
            return JSONResponse(status_code=410, content={'job_id':job_id, 'status':'skipped'})
        if row['state'] in ACTIVE:
            return JSONResponse(status_code=202, content={'job_id':job_id, 'wait_busy': wait_slots.locked(),
                                                          **durable_status(row)})
        if row['result'] is None:
            if row['state'] == 'expired':
                return JSONResponse(status_code=410, content={'job_id':job_id, 'status':'expired'})
            return fail({'video_id':row['video_id'], 'request_id':row['request_id'], 'contract_version':row['version']},
                        code='internal', detail='Analysis execution failed', http_status=502, started=started, retryable=True)
        result = durable.result(row)
        return JSONResponse(status_code=502 if result.status=='failed' else 200,
                            content=result.for_version(row['version']))

    install_media(app)
    return app

app=create_app()
