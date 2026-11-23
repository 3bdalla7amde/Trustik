"""FastAPI entry point: Gemini claim extraction + Serper search."""
from __future__ import annotations
import asyncio, json, re, time, uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections import defaultdict, deque
from hmac import compare_digest
from importlib.util import find_spec
from typing import Any
import httpx
from fastapi import FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from .config import Settings
from .models import VERSION, PREVIOUS, LEGACY, AnalyzeRequest, validation_issues
from .providers import MockGemini, SerperSearch
from .service import Analyzer
from .jobs import AnalysisJobs
from .media import install_media
from .telemetry import ProviderTelemetry
from .event_log import EventLog, valid_session_id
from .factcheck import GoogleFactCheck
from .reasoning import ModelStage, create_reasoner, transcript_route
from .crawl import PageRetriever, prepare_crawl4ai

# One HTTP client serves every analysis, so Gemini/Serper connections (and their TLS handshakes) are
# reused instead of rebuilt per video. Per-request telemetry is routed to the analysis that made the
# call through a context variable, because asyncio tasks inherit the context they were created in.
_telemetry: ContextVar[ProviderTelemetry | None] = ContextVar('tiktrust_telemetry', default=None)

async def _on_request(request):
    request.extensions['tiktrust_started'] = time.perf_counter()
    if (t := _telemetry.get()) is not None: await t.request(request)

async def _on_response(response):
    if (t := _telemetry.get()) is not None: await t.response(response)

MOCK_SCENARIOS={'supported','contradicted','no_sources','no_claims','extraction_failure','grounding_failure'}

def create_app(config: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
               page_retriever: PageRetriever | None = None) -> FastAPI:
    settings=config or Settings.from_env()
    pages = page_retriever if settings.crawl_active else None
    if settings.crawl_active and pages is None:
        mode = settings.crawl.extractor
        usable = ((mode in {'auto', 'trafilatura'} and find_spec('trafilatura')) or
                  (mode in {'auto', 'crawl4ai'} and find_spec('crawl4ai')))
        if not usable or find_spec('lxml') is None:
            raise RuntimeError('CRAWL_ENABLED requires the optional requirements-crawl.txt dependencies')
        pages = PageRetriever(settings.crawl)
    event_log = EventLog(settings.event_log_path)
    active_session: ContextVar[str | None] = ContextVar('active_session', default=None)
    clients:dict[str,httpx.AsyncClient]={}
    def http_client()->httpx.AsyncClient:
        if 'live' not in clients:
            clients['live']=httpx.AsyncClient(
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
        event_log('backend_started', mode=settings.mode, retry_delay_seconds=settings.retry_delay_seconds)
        try:
            yield
        finally:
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
    app=FastAPI(title='TikTrust backend',version='0.1.1',lifespan=lifespan)
    app.add_middleware(CORSMiddleware,allow_origins=list(settings.allowed_origins),
        allow_credentials=False,allow_methods=['GET','POST','OPTIONS'],
        allow_headers=['Content-Type','X-Mock-Scenario','X-Mock-Delay-Ms','Authorization','X-TikTrust-Async','X-TikTrust-Session','X-TikTrust-Visual','X-TikTrust-Dashboard'])
    jobs = AnalysisJobs(settings)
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
    def health():
        return {'status':'ok','mode':settings.mode,'contract_version':VERSION,
                'active_provider': (
                    settings.model_for('ar')[0] if settings.model_for('ar')[0] == settings.model_for('en')[0]
                    else 'language_routed'
                ) if settings.mode=='live' else 'synthetic_mock',
                'reasoning_routes': {lang: dict(zip(('provider', 'model'), settings.model_for(lang))) for lang in ('ar', 'en')},
                'checking_mode': settings.checking_mode,
                'policy_mode': settings.policy_mode,
                'source_verification_enabled': settings.source_verification_enabled,
                'crawl_enabled': pages is not None,
                **({'checking_routes': {
                    lang: dict(zip(('provider', 'model'), settings.checking_model_for(lang))) for lang in ('ar', 'en')
                }} if settings.checking_mode == 'passage' else {}),
                'groq_key_configured':bool(settings.groq_api_key),
                'nvidia_key_configured':bool(settings.nvidia_api_key),
                'gemini_key_configured':bool(settings.gemini_api_key),
                'gemini_claims_key_configured':bool(settings.gemini_key_for()),
                'gemini_checking_key_configured':bool(settings.gemini_key_for(checking=True)),
                'search_provider':'serper' if settings.mode=='live' else 'synthetic_mock',
                'serper_key_configured':bool(settings.serper_api_key),
                'google_factcheck_api_enabled':settings.mode == 'live' and bool(settings.google_factcheck_api_key),'gemini_model':settings.gemini_model}

    @app.post('/v1/analyze')
    async def analyze(request:Request,x_mock_scenario:str|None=Header(default=None),x_mock_delay_ms:str=Header(default='0')):
        started=time.perf_counter()
        if request.headers.get('content-length'):
            try:
                if int(request.headers['content-length'])>settings.max_request_bytes:
                    return fail(None,code='payload_too_large',detail='Request exceeds limit',http_status=413,started=started)
            except ValueError: pass
        body=await request.body()
        if len(body)>settings.max_request_bytes:
            return fail(None,code='payload_too_large',detail='Request exceeds limit',http_status=413,started=started)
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

        session_id = valid_session_id(request.headers.get('X-TikTrust-Session'))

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

        async def operation(on_claims_extracted, interested):
            telemetry = ProviderTelemetry(trace)
            _telemetry.set(telemetry)
            if settings.mode=='mock':
                scenario=x_mock_scenario if x_mock_scenario in MOCK_SCENARIOS else 'supported'
                mock = MockGemini(scenario, delay)
                result = await Analyzer(settings,mock,mock,mock=True, event_log=trace).analyze(
                    parsed, on_claims_extracted=on_claims_extracted, interested=interested, visual_context=visual_context)
            else:
                client = http_client()
                route = transcript_route(parsed.transcript.text, parsed.transcript.language)
                provider, model = settings.model_for(route)
                reasoner = create_reasoner(settings, client, provider, model)
                checking_route = settings.checking_model_for(route) if settings.checking_mode == 'passage' else (provider, model)
                checker = create_reasoner(settings, client, *checking_route, checking=True)
                factcheck = GoogleFactCheck(client, settings.google_factcheck_api_key) if settings.google_factcheck_api_key else None
                result = await Analyzer(settings, reasoner, SerperSearch(settings, client), factcheck=factcheck,
                                        language_route=route, event_log=trace, checker=checker,
                                        model_stages=model_stages, page_retriever=pages).analyze(
                                            parsed, on_claims_extracted=on_claims_extracted, interested=interested, visual_context=visual_context)
            result.telemetry = {'calls': telemetry.calls}
            return result

        handle, task = jobs.submit(
            parsed, (x_mock_scenario, delay, 'visual-1') if visual_context else (x_mock_scenario, delay),
            operation, trace=trace, session_id=session_id, cooperative=True)
        request.state.correlation = {**correlation, "job_id": handle}
        # Remember correlation data only for outstanding polling handles.
        for old in list(job_requests):
            if old not in jobs.handles:
                job_requests.pop(old, None)
                dashboard_skips.pop(old, None)
                dashboard_handles.discard(old)
        job_requests[handle] = parsed
        if dashboard is not None:
            dashboard_handles.add(handle)
            if not hasattr(task, 'dashboard_events'):
                task.dashboard_events = dashboard
        if request.headers.get('X-TikTrust-Async') == '1':
            await asyncio.sleep(0)
            if task.done() and not task.cancelled() and task.exception() is None:
                cached = task.result()
                if cached.telemetry.get('cache', {}).get('hit'):
                    result = jobs.correlate(cached, parsed)
                    return JSONResponse(content=result.for_version(parsed.contract_version))
            return JSONResponse(status_code=202, content={
                'job_id': handle, 'request_id': parsed.request_id, 'video_id': parsed.video_id,
                **jobs.poll_status(handle, parsed.options.deadline_ms),
            })
        try:
            result = jobs.correlate(await asyncio.shield(task), parsed)
            return JSONResponse(status_code=502 if result.status=='failed' else 200,
                                content=result.for_version(parsed.contract_version))
        except Exception:
            return fail(payload,code='internal',detail='Analysis storage or execution failed',
                        http_status=500,started=started,retryable=True)

    dashboard_epoch_ms = time.time_ns() / 1_000_000 - time.perf_counter_ns() / 1_000_000

    def dashboard_now_ms():
        return dashboard_epoch_ms + time.perf_counter_ns() / 1_000_000

    dashboard_skips = {}
    dashboard_handles = set()

    @app.post('/v1/jobs/{job_id}/skip')
    async def skip(job_id: str, request: Request):
        if settings.bearer_token and not compare_digest(request.headers.get('authorization', ''), 'Bearer ' + settings.bearer_token):
            return JSONResponse(status_code=401, content={'status': 'unauthorized'})
        entry = jobs.handles.get(job_id)
        parsed = job_requests.get(job_id)
        session = valid_session_id(request.headers.get('X-TikTrust-Session'))
        if (not entry or not parsed or not session or entry[2][1] != session
                or time.monotonic() - entry[1] >= 600
                or request.query_params.get('video_id') != parsed.video_id
                or request.query_params.get('request_id') != parsed.request_id):
            return JSONResponse(status_code=404, content={'status': 'unavailable'})
        if hasattr(entry[0], 'dashboard_events'):
            dashboard_skips.setdefault(job_id, (len(entry[0].dashboard_events), dashboard_now_ms()))
        jobs.skip(job_id)
        return {'job_id': job_id, 'status': 'skipped'}

    @app.get('/v1/jobs/{job_id}/dashboard')
    async def dashboard_poll(job_id: str, request: Request, cursor: int = 0):
        if settings.bearer_token and not compare_digest(request.headers.get('authorization', ''), 'Bearer ' + settings.bearer_token):
            return JSONResponse(status_code=401, content={'status': 'unauthorized'})
        entry = jobs.handles.get(job_id)
        session = valid_session_id(request.headers.get('X-TikTrust-Session'))
        if (not entry or job_id not in dashboard_handles or entry[2][1] != session
                or time.monotonic() - entry[1] >= 600
                or not hasattr(entry[0], 'dashboard_events')):
            return JSONResponse(status_code=404, content={'status': 'unavailable'})
        task = entry[0]
        skip_cursor, skip_at_ms = dashboard_skips.get(job_id, (None, None))
        return {'events': task.dashboard_events[max(0, cursor):], 'done': task.done(),
                'skip_cursor': skip_cursor, 'skip_at_ms': skip_at_ms, 'server_at_ms': dashboard_now_ms()}

    @app.get('/v1/jobs/{job_id}')
    async def poll(job_id:str, request:Request):
        started = time.perf_counter()
        if settings.bearer_token and not compare_digest(request.headers.get('Authorization',''), 'Bearer '+settings.bearer_token):
            return fail(None,code='invalid_request',detail='Unauthorized',http_status=401,started=started)
        entry = jobs.handles.get(job_id)
        parsed = job_requests.get(job_id)
        if entry is None or parsed is None or time.monotonic() - entry[1] >= 600:
            return fail(None,code='invalid_request',detail='Analysis job expired or unavailable',http_status=404,started=started,retryable=True)
        request.state.correlation = {"video_id": parsed.video_id, "request_id": parsed.request_id, "job_id": job_id}
        if job_id in jobs.skipped:
            return JSONResponse(status_code=410, content={'job_id': job_id, 'status': 'skipped'})
        task = entry[0]
        if not task.done():
            return JSONResponse(status_code=202,content={'job_id':job_id,**jobs.poll_status(job_id, parsed.options.deadline_ms)})
        try:
            result = jobs.correlate(task.result(), parsed)
            return JSONResponse(status_code=502 if result.status=='failed' else 200,
                                content=result.for_version(parsed.contract_version))
        except Exception:
            return fail(parsed.model_dump(),code='internal',detail='Analysis storage or execution failed',
                        http_status=500,started=started,retryable=True)
    install_media(app)
    return app

app=create_app()
