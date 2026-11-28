"""Orchestrate claim extraction, search, interpretation, and deterministic policy."""
from __future__ import annotations
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import asyncio
from copy import deepcopy
import time
import uuid
from pydantic import ValidationError

from .config import MAX_CRAWL_STAGE_SECONDS, Settings
from .models import (VERSION,AnalyzeRequest,AnalyzeResponse,Claim,FactCheck,Evidence,EvidenceRetrievalStats,
                     Span,Attempt,ServerTimings,ErrorInfo,AssessmentReason,CentralityConflict,
                     ExtractedClaim,ExtractionDraft,ExtractionResult,RejectedClaim,validation_issues)
from .policy import PASSAGE_RULE_VERSION, RULE_VERSION, assess_claim, assess_video, is_high_risk, main_claim_ids, required_sources
from .providers import PASSAGE_PROMPT_VERSION, PROMPT_VERSION, ProviderFailure, ReasoningProvider, SearchProvider, _anchor
from .providers import SearchHit
from .models import DocumentRetrieval, FactCheckReview
from .factcheck import GoogleFactCheck
from .temporal import claim_period, scope_digits
from .reasoning import ModelStage, transcript_route
from .crawl import PageRetriever, enrich_sources, open_more_pages, quote_normalization, url_diagnostic, _terms, _covers_proposition
from .sources import canonical_source_url, is_fact_checker, is_social_url, source_domain, url_host
from .grounding import (MEASURES, POPULATIONS, SCOPES, facets, normalize, quantities, consistency,
                        has_arabic_number_word, same_value_numbers, spoken_quantities)
from .telemetry import analysis_context, model_call_context



def new_id(prefix): return f'{prefix}_{uuid.uuid4().hex[:16]}'
def elapsed(t): return round(max(0.0,(time.perf_counter()-t)*1000),3)

PART_HITS = 3  # web results kept per searchable part, so parts cannot crowd out the main query's results


def verified_span(text:str,quote:str)->Span|None:
    if not quote or quote not in text: return None
    pos=text.index(quote)
    return Span(start_char=len(text[:pos].encode('utf-16-le'))//2,
                end_char=len(text[:pos+len(quote)].encode('utf-16-le'))//2)


STITCH_GAP = 300   # characters allowed between the two halves of a stitched quote
WIDEN_CHARS = 60   # how far past a quote its claim number may be found


def _stitched(transcript: str, quote: str) -> str | None:
    """A quote the model joined from two nearby transcript passages: the span covering both halves, in order."""
    words = quote.split()
    if len(words) < 6:
        return None
    for cut in range(3, len(words) - 2):  # each half keeps at least three words
        first = _anchor(transcript, ' '.join(words[:cut]), unique=True)
        second = first and _anchor(transcript, ' '.join(words[cut:]), unique=True)
        if not second:
            continue
        start, end = transcript.find(first), transcript.find(second)
        if 0 <= start < end and end - (start + len(first)) <= STITCH_GAP:
            return transcript[start:end + len(second)]
    return None


def _widened(transcript: str, quote: str, missing: set[str]) -> str | None:
    """The quote extended by a few words on either side when that brings in the claim's missing numbers."""
    at = transcript.find(quote)
    if at < 0:
        return None
    start = transcript.rfind(' ', 0, max(0, at - WIDEN_CHARS)) + 1
    end = transcript.find(' ', at + len(quote) + WIDEN_CHARS)
    window = transcript[start:end if end >= 0 else len(transcript)].strip()
    return window if missing <= quantities(window) | spoken_quantities(window) else None


def validate_extraction(raw: dict, req: AnalyzeRequest, analysis_id: str, provider: str) -> ExtractionResult:
    draft = ExtractionDraft.model_validate(raw)
    transcript = req.transcript.text
    accepted: list[ExtractedClaim] = []
    rejected: list[RejectedClaim] = []
    seen = set()
    ordered = sorted(enumerate(draft.claims), key=lambda entry: entry[1].importance != 'central')
    for index, item in ordered:
        text = item.text.strip()
        if not text or len(text) > 500:
            rejected.append(RejectedClaim(candidate_index=index, reason='invalid_claim_text', importance=item.importance))
            continue
        # A caption repeats a phrase (a hook said again at the end): the words are still the speaker's own,
        # so a repeated quote is anchored at its first occurrence instead of costing the claim.
        quote = (_anchor(transcript, item.source_quote, unique=True) or _anchor(transcript, item.source_quote)
                 or _stitched(transcript, item.source_quote))
        if quote is None:
            rejected.append(RejectedClaim(candidate_index=index, reason='unresolved_anchor', importance=item.importance,
                                          text=text, detail='quote_not_in_transcript'))
            continue
        dates = scope_digits(item.model_dump())
        unspoken = (quantities(text) - quantities(quote) - quantities(dates) - spoken_quantities(quote)
                    - same_value_numbers(text, quote))
        # Captions often spell numbers out in Egyptian Arabic; digits in the claim are then expected.
        if has_arabic_number_word(quote):
            unspoken = set()
        if unspoken and (wider := _widened(transcript, quote, unspoken)):
            quote, unspoken = wider, set()
        conflict = consistency(text, quote, 'extract', ' '.join([dates, *(quantities(text) - unspoken)]))
        if unspoken or conflict:
            rejected.append(RejectedClaim(
                candidate_index=index, reason='ambiguous_scope', importance=item.importance, text=text,
                detail='number_not_in_quote:' + ','.join(sorted(unspoken)) if unspoken else conflict))
            continue
        identity = (text.casefold(), quote, item.assertion_status)
        if identity in seen:
            continue
        seen.add(identity)
        query = item.search_query.strip()
        # A number the speaker did not say leaves the query. Searching the whole sentence instead finds nothing.
        said = quantities(quote) | quantities(dates) | spoken_quantities(quote)
        query = ' '.join(word for word in query.split() if not quantities(word) - said)
        query = query if 0 < len(query) <= 300 else text[:300]
        alt = item.search_query_alt
        # The second query is a bonus, so an unsaid number drops it. It must really be in the other language.
        if alt and (transcript_route(alt, '') == transcript_route(query, '') or quantities(alt) - said):
            alt = None
        parts, part_queries = [], {query.casefold()}
        for part in item.search_parts:
            # A part repeating the main query adds nothing; an unsaid number drops the part, as for the second query.
            if part.search_query.casefold() in part_queries or quantities(part.search_query) - said:
                continue
            part_queries.add(part.search_query.casefold())
            parts.append(part.model_dump())
        accepted.append(ExtractedClaim.model_validate({
            **item.model_dump(), 'text': text, 'source_quote': quote, 'span': verified_span(transcript, quote),
            'domain': item.domain.strip().lower(), 'search_query': query, 'search_query_alt': alt,
            'search_parts': parts if len(parts) >= 2 else [],
            'claim_id': f'{analysis_id}:c{len(accepted) + 1}',
        }))
        if len(accepted) == req.options.max_claims:
            break
    if draft.claims and not accepted and not any(claim.reason == 'ambiguous_scope' for claim in rejected):
        raise ProviderFailure(f'{provider}_unanchored_claims', True)
    return ExtractionResult.model_validate({
        **draft.model_dump(), 'schema_version': '1', 'video_id': req.video_id,
        'transcript_completeness': req.transcript.completeness, 'claims': accepted,
        'rejected_claims': rejected,
    }, context={'transcript': transcript})


def best_sources(sources: list[dict], evidence: list, text: str, limit: int) -> list[int]:
    """Indexes of the sources worth checking, in their original order.

    Published reviews come first, then fetched pages, then snippets by overlap with the claim. A second source
    from the same site waits until other sites have had a place, because it cannot add independence."""
    if len(sources) <= limit:
        return list(range(len(sources)))
    terms = _terms(text)

    def rank(index):
        source, item = sources[index], evidence[index]
        fetched = bool(item.document_retrieval and item.document_retrieval.status == 'retrieved')
        content = f"{source.get('title') or ''} {source.get('search_snippet') or source.get('snippet') or ''} " \
                  f"{source.get('retrieved_page_content') or ''}"
        return 'review_date' not in source, not fetched, -len(terms & _terms(content)), index

    ordered, first, repeat, seen = sorted(range(len(sources)), key=rank), [], [], set()
    for index in ordered:
        site = source_domain(url_host(sources[index]['url'])) or sources[index]['url']
        (repeat if site in seen else first).append(index)
        seen.add(site)
    return sorted((first + repeat)[:limit])


def failure_category(code, stage):
    if code == 'internal':
        return 'internal'
    if code.endswith(('_http_429', '_stage_rate_limited')):
        return 'rate_limit'
    if code == 'deadline_exceeded' or code.endswith(('_timeout', '_network', '_connect', '_tls', '_proxy')):
        return 'transport'
    if stage == 'extraction' and (code.startswith('invalid_extraction_')
                                  or code.endswith(('_invalid_json', '_invalid_shape', '_unanchored_claims'))):
        return 'validation'
    if stage == 'evidence_interpretation_video':
        return 'provider' if '_http_' in code or code.endswith('_key_missing') else 'interpretation'
    return 'provider' if stage == 'extraction' else 'retrieval'



SCHOLAR_DOMAINS = frozenset({'health', 'science'})  # claims that also get a Google Scholar lookup

class Analyzer:
    def __init__(self, settings: Settings, provider: ReasoningProvider, search: SearchProvider, *,
                 factcheck: GoogleFactCheck | None = None, mock=False, language_route=None, event_log=None,
                 checker: ReasoningProvider | None = None, model_stages: dict[str, ModelStage] | None = None,
                 page_retriever: PageRetriever | None = None, stage_cache=None):
        self.settings=settings; self.provider=provider; self.search=search; self.mock=mock
        self.checker = checker or provider
        self.passage_review = settings.checking_mode == 'passage'
        self.source_registry = settings.passage_source_registry() if self.passage_review else None
        self.rule_version = PASSAGE_RULE_VERSION if self.passage_review else RULE_VERSION
        self.model_stages = model_stages or {}
        self.page_retriever = page_retriever
        self.language_route=language_route
        self.factcheck=factcheck
        self.event_log=event_log
        self.stage_cache=stage_cache

    async def analyze(self,req:AnalyzeRequest, *, on_claims_extracted=None, interested=lambda: True, visual_context=False, checkpoint=None)->AnalyzeResponse:
        t0=time.perf_counter(); deadline=t0+req.options.deadline_ms/1000
        if hasattr(checkpoint, 'deadline'):
            # Stop before the queue expires the job, so finished claims and sources are returned.
            left = max(0, checkpoint.deadline - time.time())
            deadline = min(deadline, t0 + left - min(2.0, left / 10))
        analysis_id=getattr(checkpoint, 'analysis_id', None) or new_id('analysis')
        timings=ServerTimings(total_ms=0)
        analysis_context.set(analysis_id)
        stages:list[Attempt]=[]; claims:list[Claim]=[]
        notes=['Search supplies snippets and any retrieved published reviews for the model to interpret. Trustik has not independently verified the source pages.']
        if self.page_retriever:
            notes = ['Retrieved page excerpts and published reviews are supplied for interpretation. '
                     'Unretrieved web results provide context only.']
        limited=False; had_error=False
        context_evaluation = None
        extraction = None
        centrality_conflict = None
        reasons = []
        checked_at = None
        published_at = req.context.published_at_unix if req.context else None
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        video_published_at = ((epoch + timedelta(seconds=published_at)).isoformat()
                              if published_at and published_at <= time.time() else None)
        model_attempts: dict[str, tuple[float, int]] = {}

        def dashboard(stage, state):
            if self.event_log:
                self.event_log('dashboard_stage', stage=stage, state=state)

        def dashboard_stage(stage):
            if stage == extraction_stage:
                return 'extract'
            if stage.startswith('grounded_search_'):
                return 'serper'
            if stage == 'evidence_interpretation_video':
                return 'analysis'
            return None

        def record(stage,started,status,*,code=None,category=None,count=None,provider=None,model=None,validation_check=None):
            attempt_start, number = model_attempts.get(stage, (started, None))
            attempt=Attempt(attempt_id=new_id('attempt'),stage_id=stage,provider=provider or self.provider.provider_id,
                            status=status,error_code=code,error_category=category,
                            duration_ms=elapsed(attempt_start),result_count=count,mock=self.mock,
                            model=model, attempt_number=number, validation_check=validation_check)
            stages.append(attempt)
            name = dashboard_stage(stage)
            if name:
                dashboard(name, 'done' if status in {'ok', 'empty'} else
                          'skipped' if code == 'visit_skipped' else 'failed')
            if self.event_log:
                self.event_log("pipeline_stage", analysis_id=analysis_id, **attempt.model_dump(exclude_none=True))
            return attempt.attempt_id

        async def stage_result(stage, operation, *, reusable=True):
            if not interested():
                raise ProviderFailure('visit_skipped')
            if hasattr(checkpoint, 'begin'):
                checkpoint.begin(stage)
            if reusable and checkpoint is not None and stage in checkpoint:
                saved = deepcopy(checkpoint[stage][0])
                if hasattr(checkpoint, 'persist'):
                    if stage.startswith(('grounded_search_', 'scholar_search_')):
                        return tuple(SearchHit(**hit) for hit in saved)
                    if stage.startswith('fact_check_'):
                        return tuple(FactCheckReview.model_validate(review) for review in saved)
                return saved
            result = await operation()
            if reusable and checkpoint is not None:
                saved = deepcopy(result)
                if hasattr(checkpoint, 'persist'):
                    if stage.startswith(('grounded_search_', 'scholar_search_')):
                        saved = [asdict(hit) for hit in result]
                    elif stage.startswith('fact_check_'):
                        saved = [review.model_dump(mode='json') for review in result]
                checkpoint[stage] = (saved, datetime.now(timezone.utc).isoformat())
                if hasattr(checkpoint, 'persist'):
                    checkpoint.persist()
            return result

        async def call_model(role, stage, reasoner, operation, timeout):
            async def guarded_operation():
                if not interested():
                    raise ProviderFailure('visit_skipped')
                if name := dashboard_stage(stage):
                    dashboard(name, 'running')
                if model_call_context.get() is not None:
                    return await stage_result(stage, operation, reusable=role == 'extraction')
                _, number = model_attempts.get(stage, (None, 1))
                token = model_call_context.set({'model_role': role, 'model': reasoner.model_id, 'attempt_number': number})
                try:
                    return await stage_result(stage, operation, reusable=role == 'extraction')
                finally:
                    model_call_context.reset(token)

            if checkpoint is not None and stage in checkpoint:
                return await stage_result(stage, operation)

            budget = self.model_stages.get(role)
            def on_attempt(started, number):
                model_attempts[stage] = (started, number)

            def on_retry(error):
                started, _ = model_attempts[stage]
                record(stage, started, 'timeout' if error.code.endswith('_timeout') else 'failed',
                       code=error.code, category=failure_category(error.code, 'extraction' if role == 'extraction' else stage),
                       provider=reasoner.provider_id, model=reasoner.model_id,
                       validation_check=error.validation_check)
                model_attempts.pop(stage)

            if budget is None:
                if getattr(reasoner, 'has_fallback', False):
                    timeout = max(0.001, deadline - time.perf_counter())
                if role != 'checking' or reasoner.provider_id != 'gemini':
                    return await asyncio.wait_for(guarded_operation(), timeout)

                async def check_with_retry():
                    on_attempt(time.perf_counter(), 1)
                    try:
                        return await guarded_operation()
                    except ProviderFailure as error:
                        if error.code != 'gemini_invalid_interpretation':
                            raise
                        on_retry(error)
                    on_attempt(time.perf_counter(), 2)
                    return await guarded_operation()

                return await asyncio.wait_for(check_with_retry(), timeout)

            return await budget.call(
                reasoner, guarded_operation, deadline=deadline, attempt_timeout=self.settings.provider_timeout,
                on_attempt=on_attempt, on_retry=on_retry,
            )

        def finish(status,error=None,assessment=None):
            timings.total_ms=elapsed(t0)
            if extraction and extraction.visual_context and extraction.visual_context.needs_visual_context:
                notes.append('Material visual context has not been assessed.')
            assessment = assessment or assess_video(
                claims, status, transcript_complete=req.transcript.completeness == 'complete',
                limited=limited, mock=self.mock, extraction=extraction, context=context_evaluation,
                rule_version=self.rule_version, transcript_text=req.transcript.text,
                main_claim_cap=self.settings.main_claim_cap,
            )
            if self.event_log and not self.mock and interested():
                self.event_log('dashboard_stage', stage='analysis', state='done', assessment=assessment.label)
            def grounding():
                return [{ 'claim_id': item.claim_id, 'quantities': sorted(quantities(item.source_quote)),
                          'metrics_and_units': sorted(facets(normalize(item.source_quote), MEASURES)),
                          'populations': sorted(facets(normalize(item.source_quote), POPULATIONS)),
                          'geographic_scope': sorted(facets(normalize(item.source_quote), SCOPES)),
                          'time_reference': item.time_reference } for item in (extraction.claims if extraction else [])]
            def retrieval_coverage():
                documents = [item.document_retrieval for claim in claims for item in claim.evidence
                             if item.document_retrieval]
                useful = {eid for claim in claims if claim.assessment
                          for eid in claim.assessment.supporting_evidence_ids + claim.assessment.contradicting_evidence_ids}
                return {
                    'discovered': sum(item.provider == 'serper_search' for claim in claims for item in claim.evidence),
                    'selected': sum(doc.status != 'not_selected' for doc in documents),
                    'started': sum(doc.attempted is True for doc in documents),
                    'retrieved': sum(doc.status == 'retrieved' for doc in documents),
                    'interrupted': sum(doc.status == 'timeout' and doc.attempted is True for doc in documents),
                    'budget_exclusions': sum(doc.status == 'not_selected' and doc.error_code == 'retrieval_budget' for doc in documents),
                    'access_failures': sum(doc.status == 'blocked' for doc in documents),
                    'extraction_failures': sum(doc.status == 'extraction_failed' for doc in documents),
                    'useful_documents': sum(item.evidence_id in useful and item.document_retrieval is not None
                                            and item.document_retrieval.status == 'retrieved'
                                            for claim in claims for item in claim.evidence),
                    'published_reviews_retrieved': sum(len(claim.fact_check.reviews) for claim in claims),
                    'published_reviews_applicable': sum(item.provider == 'google_factcheck' and item.evidence_id in useful
                                                         for claim in claims for item in claim.evidence),
                }
            return AnalyzeResponse(contract_version=VERSION,request_id=req.request_id,video_id=req.video_id,
                status=status,claims=claims,server_timings=timings,analysis_id=analysis_id,
                pipeline_stages=stages,error=error,uncertainty_notes=notes,
                extraction=extraction,centrality_conflict=centrality_conflict,
                video_assessment=assessment,
                telemetry={'claim_grounding': grounding(), 'retrieval_coverage': retrieval_coverage()},
                mock=self.mock,models={'claim_extractor':self.provider.model_id,
                     'search_provider':self.search.search_id,
                     'reasoning_provider':self.provider.provider_id,
                     **({'language_route': self.language_route} if self.language_route else {}),
                     'fact_check_source':self.factcheck.provider_id if self.factcheck else 'not_attempted',
                     'evidence_interpreter':self.checker.model_id,
                     **({'checking_mode': 'passage', 'extraction_provider': self.provider.provider_id,
                         'checking_provider': self.checker.provider_id} if self.passage_review else {})})

        if not interested():
            return finish('partial')

        extraction_stage = f'{self.provider.provider_id.removesuffix("_mock")}_claim_extraction'
        extraction_model = self.provider.model_id if self.passage_review else None
        t=time.perf_counter()
        try:
            raw = await call_model(
                'extraction', extraction_stage, self.provider,
                lambda: self.provider.extract_video(
                    req.transcript.text, req.transcript.language, req.context.description if req.context else '',
                    req.options.max_claims, completeness=req.transcript.completeness,
                    **({'visual_context': True} if visual_context else {}),
                    **({'published_at': video_published_at[:10]} if video_published_at else {}),
                ),
                min(self.settings.provider_timeout, max(0.001, deadline - time.perf_counter())),
            )
            extraction = validate_extraction(raw, req, analysis_id, self.provider.provider_id)
            extracted = extraction.claims
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'ok' if extracted else 'empty',count=len(extracted),model=extraction_model)
        except (asyncio.TimeoutError,ProviderFailure,ValidationError) as e:
            if checkpoint is not None:
                checkpoint.pop(extraction_stage, None)
                if hasattr(checkpoint, 'persist'):
                    checkpoint.persist()
            code = ('invalid_extraction_output' if isinstance(e, ValidationError)
                    else e.code if isinstance(e, ProviderFailure) else f'{self.provider.provider_id}_timeout')
            category = failure_category(code, 'extraction')
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'timeout' if code.endswith('_timeout') or code == 'deadline_exceeded' else 'failed',
                   code=code,category=category,model=extraction_model)
            notes.append(f'Claim extraction failed: {code}.')
            return finish('failed', ErrorInfo(
                code='invalid_extraction_output' if category == 'validation' else 'upstream_llm_failed',
                category=category, message=f'Claim extraction unavailable ({code})',
                validation_issues=validation_issues(e) if isinstance(e, ValidationError) else None,
                retryable=(not self.model_stages
                           and (category == 'validation' or not isinstance(e, ProviderFailure) or e.retryable)),
            ))
        except Exception:
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'failed',code='internal',category='internal',model=extraction_model)
            return finish('failed',ErrorInfo(code='internal',category='internal',message='Claim extraction failed unexpectedly',retryable=False))
        if on_claims_extracted:
            on_claims_extracted(extraction.visual_context) if visual_context else on_claims_extracted()
        if not extracted:
            if any(claim.reason == 'ambiguous_scope' for claim in extraction.rejected_claims):
                notes.append('The transcript did not establish the scope or quantity of an extracted claim.')
            else:
                notes.append('No checkable claims were detected in the transcript.')
            return finish('no_checkable_claims')

        limited=len(extracted)>=req.options.max_claims
        for item in extracted:
            claims.append(Claim(claim_id=item.claim_id,text=item.text,
                 source_quote=item.source_quote,span=item.span,
                 domain=item.domain,importance=item.importance,asserted_evidence=list(item.asserted_evidence),
                 fact_check=FactCheck(state='not_attempted',reviews=[])))
        if not interested():
            notes.append('Analysis skipped after claim extraction.')
            return finish('partial')
        if limited: notes.append('max_claims reached: there may be additional assertions.')
        if extraction.rejected_claims:
            notes.append('Some extraction candidates were rejected because their text or transcript anchor was invalid.')
        sem=asyncio.Semaphore(self.settings.parallel_lookups)
        lookups=[]
        review_times = []
        search_times = []
        interpretation_times = []
        retrieved_at = {}

        async def run_stage(stage, provider, operation, durations, result_count, *, reasoner=None, optional=False):
            # optional: an extra lookup (Scholar, other-language, reworded retry). Its failure is recorded and noted,
            # but it does not make the analysis partial, because the required evidence route still ran.
            if not interested():
                return None, None, 'skipped'
            nonlocal had_error
            started = time.perf_counter()
            remaining = deadline - started
            model = reasoner.model_id if reasoner is not None and self.passage_review else None
            if remaining <= 0:
                had_error = had_error or not optional
                record(stage, started, 'skipped', code='deadline_exceeded', category='transport', provider=provider, model=model)
                notes.append(f'{stage} skipped (deadline_exceeded).')
                return None, None, 'deadline_exceeded'
            validation_check = None
            chain = ()
            try:
                timeout = min(remaining, self.settings.provider_timeout)
                if reasoner is None and (name := dashboard_stage(stage)):
                    dashboard(name, 'running')
                result = (await call_model('checking', stage, reasoner, operation, timeout) if reasoner is not None
                          else await asyncio.wait_for(stage_result(stage, operation), timeout=timeout))
                count = result_count(result)
                attempt = record(stage, started, 'ok' if count else 'empty', count=count, provider=provider, model=model)
                if reasoner is None and count:
                    retrieved_at[attempt] = (checkpoint[stage][1] if checkpoint is not None
                                             else datetime.now(timezone.utc).isoformat())
                return result, attempt, None
            except asyncio.TimeoutError:
                code = 'deadline_exceeded' if remaining <= self.settings.provider_timeout else f'{provider}_timeout'
                status = 'timeout'
            except ProviderFailure as exc:
                code = exc.code
                validation_check = exc.validation_check
                chain = exc.chain
                status = 'timeout' if code.endswith('_timeout') or code == 'deadline_exceeded' else 'failed'
            except Exception:
                code, status = 'internal', 'failed'
            finally:
                durations.append(elapsed(started))
            had_error = had_error or not optional
            attempt = record(stage, started, status, code=code, category=failure_category(code, stage), provider=provider,
                             model=model, validation_check=validation_check)
            notes.append(f'{stage} unavailable ({", then ".join(chain) or code}).')
            return None, attempt, code

        search_tasks = {}
        claim_sources = {}
        second_looks = {}
        results_found = {}

        def crawl_trace(event, **fields):
            if self.event_log:
                self.event_log(event, analysis_id=analysis_id, **fields)

        crawl_times = []
        crawl_started = None
        hybrid = self.settings.crawl.hybrid
        main_ids = set(main_claim_ids(extraction, self.settings.main_claim_cap))
        # Hybrid mode treats every topic alike.
        high_risk = not hybrid and is_high_risk(extraction.domains if extraction else ())

        async def enrich(cl, item):
            nonlocal crawl_started
            started = time.perf_counter()
            crawl_started = started if crawl_started is None else crawl_started
            configured = self.settings.crawl.stage_budget_seconds
            budget = min(MAX_CRAWL_STAGE_SECONDS, configured)
            if (configured >= MAX_CRAWL_STAGE_SECONDS and item.importance == 'central'
                    and len(extracted) > 1 and len(cl.evidence) > 1):
                budget = min(budget + 2, max(budget, (deadline-started)/3))
            reserve = min(3, max(0, (deadline-started)/5))
            until = min(deadline-reserve, started+budget)
            def trace(event, **fields):
                crawl_trace(event, claim_id=cl.claim_id, **fields,
                            deadline_scope='analysis' if deadline-reserve <= started+budget else 'retrieval_stage')
            await enrich_sources(self.page_retriever, claim_sources[cl.claim_id], cl.evidence,
                                 item, self.source_registry, until, minimum=required_sources(self.settings.min_independent_web_sources, strictness=self.settings.strictness, high_risk=high_risk),
                                 main=item.claim_id in main_ids, prefer_known=self.settings.source_verification_enabled,
                                 trace=trace if self.event_log else None, interested=interested,
                                 stage_cache=self.stage_cache, checkpoint=checkpoint if hasattr(checkpoint, 'persist') else None)
            crawl_times.append(time.perf_counter())

        async def cached_search(provider, query, operation, language=None):
            if self.stage_cache:
                return await self.stage_cache.get('search', [provider, language or self.language_route, query], operation)
            return await operation()

        async def retrieve(i, query, fact_query, *, suffix='', language=None):
            web = run_stage(f'grounded_search_{suffix}{i}', self.search.search_id,
                            lambda: cached_search(self.search.search_id, query, lambda: self.search.search(query)),
                            search_times, len, optional=bool(suffix))
            if not self.factcheck:
                return await web, ((), None, None)
            # Google filters reviews by language, so each query states its own when both languages are searched.
            options = {'language': language} if language else {}
            return await asyncio.gather(
                web, run_stage(f'fact_check_{suffix}{i}', self.factcheck.provider_id,
                               lambda: cached_search(self.factcheck.provider_id, fact_query,
                                                     lambda: self.factcheck.search(fact_query, **options), language),
                               review_times, len, optional=bool(suffix)),
            )

        async def run_one(i: int, item: ExtractedClaim):
            async with sem:
                cl = claims[i]
                started = time.perf_counter()
                query = item.search_query
                alt = alt_query = item.search_query_alt if self.settings.bilingual_search_enabled else None
                if item.assertion_status == 'asserted':
                    _, period = claim_period(item.model_dump(), video_published_at)
                    if period:
                        start, end = period
                        date_term = start.isoformat() if start == end else str(start.year) if start.year == end.year else ''
                        if date_term and date_term not in query.split():
                            query = f'{query[:299 - len(date_term)].rstrip()} {date_term}'
                        if alt and date_term and date_term not in alt.split():
                            alt_query = f'{alt[:299 - len(date_term)].rstrip()} {date_term}'
                # Use the original neutral query for published-review matching.
                language = transcript_route(item.search_query, '') if alt else None
                key = (query, item.search_query if self.factcheck else '', language)
                if key not in search_tasks:
                    search_tasks[key] = asyncio.create_task(retrieve(i, query, item.search_query, language=language))
                searches = [search_tasks[key]]
                if alt:
                    alt_language = transcript_route(alt, '')
                    key = (alt_query, alt if self.factcheck else '', alt_language)
                    if key not in search_tasks:
                        search_tasks[key] = asyncio.create_task(
                            retrieve(i, alt_query, alt, suffix='alt_', language=alt_language))
                    searches.append(search_tasks[key])
                part_queries = ([part.search_query for part in item.search_parts]
                                if self.settings.search_parts_enabled else [])
                if self.settings.debunk_search_enabled and item.importance == 'central' and item.assertion_status == 'asserted':
                    # Search for refutations on purpose: support-only searches rarely surface a debunk.
                    suffix = ' حقيقة أم شائعة' if transcript_route(item.search_query, '') == 'ar' else ' fact check myth'
                    part_queries.append(item.search_query[:300 - len(suffix)] + suffix)
                part_tasks = [asyncio.create_task(run_stage(
                    f'grounded_search_part{k}_{i}', self.search.search_id,
                    lambda q=q: cached_search(self.search.search_id, q, lambda: self.search.search(q)),
                    search_times, len, optional=True)) for k, q in enumerate(part_queries, 1)]
                found = await asyncio.gather(*searches)
                part_found = await asyncio.gather(*part_tasks)
                (hits, web_attempt, _), (reviews, review_attempt, error) = found[0]
                (alt_hits, alt_attempt, _), (alt_reviews, alt_review_attempt, alt_error) = (
                    found[1] if alt else ((None, None, None), ((), None, None)))
                # The same review can be listed under both languages.
                found_reviews = {}
                for rows, row_attempt in ((reviews, review_attempt), (alt_reviews, alt_review_attempt)):
                    for review in rows or ():
                        found_reviews.setdefault(review.review_id, (review, row_attempt))
                all_reviews = [review for review, _ in found_reviews.values()]
                results_found[i] = len(hits or ()) + len(alt_hits or ())
                async def normalize_query():
                    return sorted(_terms(item.text)), ' '.join(item.text.split())[:285]
                normalized, revised_query = (await self.stage_cache.get('normalization', item.text, normalize_query)
                                             if self.stage_cache else await normalize_query())
                terms = set(normalized)
                retry_urls = set()
                retry_attempt = None
                # Retry once when no result in either language states the claim: the same search without its
                # numbers (exact figures narrow results to pages that repeat them), else the claim's own wording.
                bare = ' '.join(word for word in (alt or query).split() if not quantities(word))
                if bare and bare.casefold() not in {query.casefold(), (alt or '').casefold()}:
                    revised_query = bare
                if (self.page_retriever and self.settings.crawl.reformulation_enabled
                        and item.importance == 'central' and len(terms) >= 4 and
                        revised_query.casefold() != query.casefold() and deadline-time.perf_counter() > 8
                        and hits is not None and not any(_covers_proposition(hit.title+' '+hit.snippet, terms)
                                                         for hit in (*hits, *(alt_hits or ())))):
                    more, retry_attempt, _ = await run_stage(
                        f'grounded_search_reformulated_{i}', self.search.search_id,
                        lambda: cached_search(self.search.search_id, revised_query, lambda: self.search.search(revised_query)),
                        search_times, len, optional=True)
                    if more:
                        results_found[i] += len(more)
                        retry_urls = {hit.url for hit in more}
                        hits = tuple(dict.fromkeys((*more, *hits)))[:7]
                if self.factcheck:
                    # "No match" is only reported when every lookup completed.
                    failed = None if alt and all_reviews else error or alt_error
                    state = ('not_attempted' if failed == 'deadline_exceeded' and review_attempt is None
                             and alt_review_attempt is None
                             else 'lookup_failed' if failed else 'reviews_found' if all_reviews
                             else 'no_matching_review_found')
                    cl.fact_check = FactCheck(state=state, reviews=all_reviews,
                                              query_used=f'{item.search_query} | {alt}' if alt else item.search_query,
                                              error_code=failed)

                sources = []
                seen_urls = set()
                alt_terms = _terms(alt or '')
                for review, found_by in found_reviews.values():
                    review_url = canonical_source_url(review.url) or review.url
                    reviewed = review.claim_reviewed or ''
                    reviewed_terms = _terms(reviewed)
                    if (review_url in seen_urls
                            or not (_terms(item.text) & reviewed_terms or len(alt_terms & reviewed_terms) >= 2)
                            or consistency(item.text, reviewed, 'review')):
                        continue
                    seen_urls.add(review_url)
                    title = review.title or review.publisher
                    snippet = f'Published fact check. Reviewed claim: {review.claim_reviewed or "(unavailable)"}. Publisher rating: {review.textual_rating}'
                    sources.append({'id': len(sources) + 1, 'title': title,
                                    'host': review.publisher_site or review.publisher, 'snippet': snippet[:2000],
                                    'url': review.url, 'review_date': review.review_date, 'source_verified': False,
                                    'evidence_retrieved_at': retrieved_at.get(found_by)})
                    cl.evidence.append(Evidence(
                        evidence_id=f'{cl.claim_id}:review:{review.review_id}',
                        provider='google_factcheck', kind='published_review', title=title,
                        url=review.url, publisher=review.publisher, original_rating=review.textual_rating,
                        date=review.review_date, quote_or_summary=review.claim_reviewed,
                        source_class='fact_checker', retrieval_attempt_id=found_by,
                        retrieved_at=retrieved_at.get(found_by),
                        relevance='partial', stance='unknown', role='uncertain',
                    ))
                def add_hits(web_hits, used_query, attempt, fallback_urls=(), fallback_attempt=None, start_index=1):
                    for j, hit in enumerate(web_hits, start_index):
                        hit_attempt = fallback_attempt if hit.url in fallback_urls else attempt
                        if is_social_url(hit.url):
                            crawl_trace('webpage_selection', claim_id=cl.claim_id, search_attempt_id=hit_attempt,
                                        evidence_id=f'{cl.claim_id}:source{j}', **url_diagnostic(hit.url),
                                        status='not_selected', reason='social_domain', scheduled=False)
                            continue
                        hit_url = canonical_source_url(hit.url) or hit.url
                        if hit_url in seen_urls:
                            # Keep the search excerpt on the published-review row for this URL.
                            index = next((pos for pos, source in enumerate(sources)
                                          if (canonical_source_url(source['url']) or source['url']) == hit_url), None)
                            if index is None:
                                # v0.6: ranking already dropped this URL from the claim's sources; a later search
                                # (the second look) finding it again used to crash the analysis (StopIteration).
                                continue
                            sources[index]['search_snippet'] = hit.snippet
                            cl.evidence[index].search_snippet = hit.snippet
                            cl.evidence[index].search_query = used_query
                            continue
                        seen_urls.add(hit_url)
                        sources.append({'id': len(sources) + 1, 'title': hit.title, 'host': hit.host, 'snippet': hit.snippet,
                                        'url': hit.url, 'published_date': hit.published_date, 'source_verified': False,
                                        'evidence_retrieved_at': retrieved_at.get(hit_attempt)})
                        cl.evidence.append(Evidence(
                            evidence_id=f'{cl.claim_id}:source{j}', provider='serper_search',
                            kind='grounded_source', title=hit.title, url=hit.url, publisher=hit.host,
                            quote_or_summary=hit.snippet[:1000], date=hit.published_date, retrieval_attempt_id=hit_attempt,
                            retrieved_at=retrieved_at.get(hit_attempt),
                            search_snippet=hit.snippet, search_query=used_query,
                            relevance='partial', stance='unknown', role='uncertain', mock=self.mock,
                        ))
                add_hits(hits or (), query, web_attempt, retry_urls, retry_attempt)
                if alt_hits:
                    add_hits(alt_hits, alt_query, alt_attempt, start_index=len(hits or ()) + 1)
                web_count = len(hits or ()) + len(alt_hits or ())
                for (part_hits, part_attempt, _), part_query in zip(part_found, part_queries):
                    part_hits = tuple(part_hits or ())[:PART_HITS]
                    results_found[i] += len(part_hits)
                    # Each source keeps the part query that found it.
                    add_hits(part_hits, part_query, part_attempt, start_index=web_count + 1)
                    web_count += len(part_hits)
                scholar_count = 0
                if (self.settings.scholar_enabled and hasattr(self.search, 'scholar')
                        and item.domain in SCHOLAR_DOMAINS and deadline-time.perf_counter() > 6):
                    papers, scholar_attempt, _ = await run_stage(
                        f'scholar_search_{i}', self.search.scholar_id,
                        lambda: cached_search(self.search.scholar_id, item.search_query,
                                              lambda: self.search.scholar(item.search_query)),
                        search_times, len, optional=True)
                    if papers:
                        papers = papers[:2]
                        scholar_count = len(papers)
                        results_found[i] += scholar_count
                        add_hits(papers, item.search_query, scholar_attempt, start_index=web_count + 1)
                claim_sources[cl.claim_id] = sources

                async def second_look(follow_up=None):
                    """Search the checker's follow-up query and open its best pages; without one, open the pages the
                    first pass skipped, then search once more without numbers."""
                    until = deadline - 3
                    searched = {query.casefold(), (alt_query or '').casefold(), revised_query.casefold()}
                    if not follow_up or follow_up.casefold() in searched:
                        opened = await open_more_pages(self.page_retriever, sources, cl.evidence, item, until,
                                                       interested=interested)
                        if opened:
                            return opened
                    bare = ' '.join(word for word in (alt or query).split() if not quantities(word))
                    again = (follow_up if follow_up and follow_up.casefold() not in searched
                             else bare if bare and bare.casefold() not in searched else ' '.join(item.text.split())[:285])
                    if again.casefold() in searched:
                        # v0.6: every earlier wording was already searched (typical when the checker sided with the
                        # claim and so gave no follow-up query), so look for the primary source instead.
                        again = (revised_query + (' المصدر الرسمي' if self.language_route == 'ar'
                                                  else ' official publication'))[:300]
                    if again.casefold() in searched or until - time.perf_counter() < 4:
                        return 0
                    more, attempt, _ = await run_stage(
                        f'grounded_search_second_look_{i}', self.search.search_id,
                        lambda: cached_search(self.search.search_id, again, lambda: self.search.search(again)),
                        search_times, len, optional=True)
                    if not more:
                        return 0
                    first_new = len(sources)
                    add_hits(more, again, attempt, start_index=101)  # ids past any first-pass source number
                    for source, evidence in zip(sources[first_new:], cl.evidence[first_new:], strict=True):
                        source['search_snippet'] = source.pop('snippet', '')
                        evidence.document_retrieval = DocumentRetrieval(status='not_selected', error_code='rank_or_claim_cap')
                    opened = await open_more_pages(self.page_retriever, sources, cl.evidence, item, until,
                                                   interested=interested)
                    # v0.6: new search results are worth a re-check even when their pages block downloads
                    # (snippet_allowed mode can use quote-verified excerpts).
                    return opened or max(0, len(sources) - first_new)

                second_looks[cl.claim_id] = second_look
                if (not sources and hits is not None and (not alt or alt_hits is not None)
                        and (not self.factcheck or not (all_reviews or error or alt_error))):
                    notes.append(f'{cl.claim_id}: search returned no usable sources.')
                lookups.append({'claim_id': cl.claim_id, 'duration_ms': elapsed(started)})

            if self.page_retriever and interested():
                await enrich(cl, item)
                documents = [e.document_retrieval for e in cl.evidence if e.document_retrieval]
                if (self.settings.crawl.reformulation_enabled and item.importance == 'central'
                        and retry_attempt is None and deadline-time.perf_counter() > 8
                        and any(doc.status == 'blocked' for doc in documents)
                        and not any(doc.status == 'retrieved' for doc in documents)):
                    public_query = revised_query + (' المصدر الرسمي' if self.language_route == 'ar' else ' official publication')
                    async with sem:
                        more, attempt, _ = await run_stage(
                            f'grounded_search_public_{i}', self.search.search_id,
                            lambda: cached_search(self.search.search_id, public_query, lambda: self.search.search(public_query)),
                            search_times, len, optional=True)
                    if more:
                        results_found[i] += len(more)
                        add_hits(more, public_query, attempt, start_index=web_count + scholar_count + 1)
                        await enrich(cl, item)

        await asyncio.gather(*(run_one(i, item) for i, item in enumerate(extracted)))
        if crawl_times:
            timings.document_retrieval_ms = round((max(crawl_times) - crawl_started)*1000, 3)
        if not interested():
            return finish('partial')
        if self.page_retriever is None or not any(
                evidence.document_retrieval and evidence.document_retrieval.attempted
                for claim in claims for evidence in claim.evidence):
            dashboard('fetch', 'na')
            dashboard('crawl', 'na')
        documents = [e.document_retrieval for c in claims for e in c.evidence if e.document_retrieval is not None]
        failures = Counter(d.error_code or d.status for d in documents if d.status not in {'retrieved', 'not_selected'})
        timings.evidence_retrieval = EvidenceRetrievalStats(
            serper_results_found=sum(results_found.values()), snippets_provided=0,
            webpages_attempted=sum(d.attempted is True for d in documents),
            webpages_retrieved=sum(d.status == 'retrieved' for d in documents),
            retrieval_failures=sum(failures.values()), failure_causes=dict(failures),
            webpages_skipped_due_to_budget=sum(d.status == 'not_selected' and d.error_code == 'retrieval_budget'
                                               for d in documents),
        )
        for cl in claims:
            # A non-social discovery URL can still redirect to an excluded platform.
            sources = claim_sources[cl.claim_id]
            if any(e.document_retrieval and e.document_retrieval.error_code == 'social_domain' for e in cl.evidence):
                kept = [(source, e) for source, e in zip(sources, cl.evidence, strict=True)
                        if not e.document_retrieval or e.document_retrieval.error_code != 'social_domain']
                sources[:] = [dict(source, id=index) for index, (source, _) in enumerate(kept, 1)]
                cl.evidence[:] = [e for _, e in kept]
        # Same test as the verdict rule, so the cap is wider exactly where more sources are required.
        source_cap = (max(self.settings.max_sources_per_claim, self.settings.max_sources_per_health_claim)
                      if high_risk else self.settings.max_sources_per_claim)
        for cl, item in zip(claims, extracted, strict=True):
            kept = best_sources(claim_sources[cl.claim_id], cl.evidence, f'{item.text} {item.search_terms}',
                                source_cap)
            if len(kept) < len(cl.evidence):
                if self.event_log:
                    self.event_log('sources_not_checked', claim_id=cl.claim_id, kept=len(kept),
                                   dropped=[e.evidence_id for i, e in enumerate(cl.evidence) if i not in kept])
                claim_sources[cl.claim_id][:] = [dict(claim_sources[cl.claim_id][index], id=number)
                                                 for number, index in enumerate(kept, 1)]
                cl.evidence[:] = [cl.evidence[index] for index in kept]
        evaluation_input = [
            {**item.model_dump(exclude={'search_query', 'search_query_alt', 'search_parts', 'asserted_evidence'}),
             'sources': claim_sources[item.claim_id]}
            for item in extracted
        ]
        review_started_at = datetime.now(timezone.utc).isoformat()
        passage_options = {'passage_review': True} if self.passage_review else {}

        async def check_evidence():
            timings.evidence_retrieval.snippets_provided = sum(e.search_snippet is not None for c in claims for e in c.evidence)
            async def evaluate():
                context, reviews = await self.checker.evaluate_video(
                    req.transcript.text, req.transcript.language, extraction, evaluation_input,
                    video_published_at=video_published_at, evidence_checked_at=review_started_at, **passage_options)
                return context, reviews

            if not self.stage_cache or 'checking' not in self.stage_cache.categories or getattr(self.checker, 'has_fallback', False):
                return await evaluate()
            claim_ids = [item['claim_id'] for item in evaluation_input]
            cache_claims = [
                {**{key: value for key, value in item.items() if key not in {'claim_id', 'sources'}},
                 'sources': [{**source, 'evidence_retrieved_at': (source.get('evidence_retrieved_at') or '')[:10]}
                             for source in item['sources']]}
                for item in evaluation_input
            ]
            key = [PROMPT_VERSION, PASSAGE_PROMPT_VERSION, self.checker.provider_id, self.checker.model_id,
                   self.settings.source_verification_enabled, self.settings.gemini_temperature,
                   self.settings.gemini_thinking_level, self.settings.gemini_max_output_tokens,
                   self.settings.checking_mode, req.transcript.text, req.transcript.language,
                   extraction.transcript_completeness, extraction.content_type, extraction.central_message,
                   extraction.domains, video_published_at, review_started_at[:10], cache_claims]

            async def load():
                context, reviews = await evaluate()
                return context, reviews, claim_ids

            context, reviews, original_ids = await self.stage_cache.get('checking', key, load)
            aliases = dict(zip(original_ids, claim_ids, strict=True))
            return replace(context, central_claim_ids=tuple(aliases[identity] for identity in context.central_claim_ids)), {
                aliases[identity]: review for identity, review in reviews.items()
            }

        combined, _, _ = await run_stage(
            'evidence_interpretation_video', self.checker.provider_id, check_evidence,
            interpretation_times, lambda result: len(result[1]), reasoner=self.checker,
        )
        if (combined and self.settings.crawl.second_look_enabled and self.page_retriever
                and deadline - time.perf_counter() > 10):
            # v0.6: main claims the checker adds decide the badge too, so they get the same second look.
            checker_central = set(combined[0].central_claim_ids) - {
                item.claim_id for item in extracted if item.importance == 'central'}
            needed = required_sources(self.settings.min_independent_web_sources,
                                      strictness=self.settings.strictness, high_risk=high_risk)

            def wants_second_look(review):
                stance = review.interpretation.stance
                if stance in {'support', 'contradict'} and review.direct:
                    # v0.6: "insufficient web" also means the checker took a side but too few independent
                    # sources back it for the policy's source count, so look for more.
                    origins = {source.origin_group if source.origin_group is not None else f'source:{source.source_id}'
                               for source in review.sources if source.role == stance}
                    return len(origins) < needed
                return not review.core_supported

            unsettled = [cl for cl, item in zip(claims, extracted, strict=True)
                         if (item.claim_id in main_ids or item.claim_id in checker_central)
                         and item.assertion_status == 'asserted'
                         and cl.claim_id in second_looks and cl.claim_id in combined[1]
                         and wants_second_look(combined[1][cl.claim_id])]
            if unsettled:
                saved = {cl.claim_id: ([dict(source) for source in claim_sources[cl.claim_id]], list(cl.evidence))
                         for cl in unsettled}
                added = sum(await asyncio.gather(*(second_looks[cl.claim_id](combined[1][cl.claim_id].follow_up_query)
                                                   for cl in unsettled)))
                if self.event_log:
                    self.event_log('second_look', analysis_id=analysis_id, claims=[cl.claim_id for cl in unsettled],
                                   pages_read=added)
                if added:
                    for cl, item in zip(claims, extracted, strict=True):
                        if cl.claim_id not in saved:
                            continue
                        kept = best_sources(claim_sources[cl.claim_id], cl.evidence, f'{item.text} {item.search_terms}',
                                            source_cap)
                        claim_sources[cl.claim_id][:] = [dict(claim_sources[cl.claim_id][index], id=number)
                                                         for number, index in enumerate(kept, 1)]
                        cl.evidence[:] = [cl.evidence[index] for index in kept]
                    evaluation_input[:] = [
                        {**item.model_dump(exclude={'search_query', 'search_query_alt', 'search_parts', 'asserted_evidence'}),
                         'sources': claim_sources[item.claim_id]}
                        for item in extracted
                    ]
                    again, _, _ = await run_stage(
                        'evidence_interpretation_second_look', self.checker.provider_id, check_evidence,
                        interpretation_times, lambda result: len(result[1]), reasoner=self.checker, optional=True,
                    )
                    if again:
                        combined = again
                    else:  # keep the first check, which numbered the sources as they were
                        for cl in unsettled:
                            claim_sources[cl.claim_id][:], cl.evidence[:] = saved[cl.claim_id]
        if combined:
            context_evaluation, interpretations = combined
            for claim_id, review in list(interpretations.items()):
                roles = [source.role for source in review.sources]
                if review.interpretation.stance == 'contradict' and review.asserted and 'contradict' in roles and 'support' in roles:
                    # Gemini weighed the pages and refutes the claim; a verified contradicting quote stands, and pages
                    # that merely repeat the story no longer turn it into "mixed".
                    review = interpretations[claim_id] = replace(review, sources=tuple(
                        replace(source, role='uncertain', origin_group=None, downgrade='outweighed_by_contradiction')
                        if source.role == 'support' else source for source in review.sources))
                    notes.append(f'{claim_id}: the model refutes it; pages repeating the claim were outweighed.')
                if review.interpretation.stance == 'mixed' and review.asserted:
                    urls = {index + 1: source.get('url', '') for index, source in enumerate(claim_sources.get(claim_id, ()))}
                    checker = {source.role for source in review.sources if is_fact_checker(urls.get(source.source_id, ''))}
                    other = {source.role for source in review.sources if not is_fact_checker(urls.get(source.source_id, ''))}
                    if checker == {'contradict'} and 'contradict' not in other:
                        review = interpretations[claim_id] = replace(
                            review, evidence_match='direct', rationale_stance='contradict',
                            interpretation=replace(review.interpretation, stance='contradict'))
                        notes.append(f'{claim_id}: fact-checkers refute it; supporting pages only repeat the story.')
                roles = {source.role for source in review.sources}
                if (review.core_supported and review.asserted and review.interpretation.stance == 'insufficient'
                        and 'support' in roles and 'contradict' not in roles):
                    interpretations[claim_id] = replace(
                        review, evidence_match='direct', rationale_stance='support',
                        interpretation=replace(review.interpretation, stance='support'))
                    notes.append(f'{claim_id}: the main point is directly supported; a minor detail is unconfirmed.')
            central_ids = tuple(item.claim_id for item in extracted if item.importance == 'central')
            if set(context_evaluation.central_claim_ids) != set(central_ids):
                centrality_conflict = CentralityConflict(
                    extracted_claim_ids=list(central_ids), proposed_claim_ids=list(context_evaluation.central_claim_ids),
                    explanation=('Checking proposed a different central claim set. The badge requires both sets to hold: '
                                 'a contradicted claim from either set is a warning, and Trusted needs all of them supported.'),
                )
                notes.append(centrality_conflict.explanation)
            checked_at = datetime.now(timezone.utc).isoformat()
            for cl, item in zip(claims, extracted, strict=True):
                review = interpretations[cl.claim_id]
                result = review.interpretation
                cl.interpretation_rationale = result.rationale
                asserted = item.assertion_status == 'asserted' and review.asserted
                stance = result.stance if asserted and (review.direct or result.stance == 'mixed') else None
                for source in review.sources:
                    evidence = cl.evidence[source.source_id - 1]
                    if source.normalization and self.event_log:
                        self.event_log('evidence_normalized', analysis_id=analysis_id, claim_id=cl.claim_id,
                                       evidence_id=evidence.evidence_id, reason=source.normalization)
                    evidence.evidence_checked_at = checked_at
                    evidence.interpretation_note = result.rationale
                    evidence.role = source.role
                    evidence.passage_assessment = source.passage
                    if evidence.provider == 'google_factcheck':
                        evidence.evidence_basis = 'published_review'
                    elif evidence.document_retrieval and evidence.document_retrieval.status == 'retrieved':
                        if (source.passage and source.passage.quote_found_in_page is False
                                and quote_normalization(source.passage.quote, evidence.search_snippet or '')):
                            evidence.evidence_basis = 'search_snippet'
                        else:
                            evidence.evidence_basis = 'retrieved_page'
                    elif evidence.search_snippet is not None:
                        evidence.evidence_basis = 'search_snippet'
                    evidence.temporal_assessment = source.timing
                    evidence.downgrade_reason = getattr(source, 'downgrade', None)
                    evidence.model_origin_group = source.origin_group
                    if source.role == 'irrelevant':
                        evidence.relevance = 'unrelated'
                    elif stance and source.role in {'support', 'contradict'}:
                        evidence.relevance = 'relevant'
                        evidence.stance = source.role
                cl.assessment = assess_claim(
                    cl, item, review, reputable_sites=self.settings.factcheck_reputable_sites,
                    min_independent_web_sources=self.settings.min_independent_web_sources,
                    source_registry=self.source_registry,
                    source_verification_enabled=self.settings.source_verification_enabled,
                    policy_mode=self.settings.policy_mode,
                    evidence_mode=self.settings.evidence_mode, strictness=self.settings.strictness,
                    high_risk=high_risk, hybrid=hybrid, main=item.claim_id in main_ids,
                )
                model_policy = self.settings.policy_mode == 'model'
                if self.source_registry is not None or model_policy:
                    if model_policy:
                        supporting = cl.assessment.supporting_evidence_ids
                        contradicting = cl.assessment.contradicting_evidence_ids
                    else:
                        trace = cl.assessment.policy_trace
                        supporting = trace.direct_support_ids
                        contradicting = trace.direct_contradiction_ids
                    eligible = set(supporting + contradicting)
                    for evidence in cl.evidence:
                        if model_policy and evidence.evidence_id in eligible:
                            evidence.stance = 'support' if evidence.evidence_id in supporting else 'contradict'
                            evidence.relevance = 'relevant'
                        elif evidence.stance in {'support', 'contradict'} and evidence.evidence_id not in eligible:
                            evidence.stance = 'unknown'
                            evidence.relevance = 'partial'
                if cl.assessment.policy_trace.explanation_stance_consistent is False:
                    notes.append(f'{cl.claim_id}: the model’s explanation stance disagreed with its overall evidence stance.')
                if cl.assessment.policy_trace.structured_stance_consistent is False:
                    notes.append(f'{cl.claim_id}: the structured stance disagreed with the eligible source roles.')
                # Only evidence that took a side and was then excluded by its date makes timing the reason.
                unresolved_dates = [e.evidence_id for e in cl.evidence if e.temporal_assessment
                                    and not e.temporal_assessment.counts
                                    and (item.time_scope is None or (e.passage_assessment and e.passage_assessment.stance
                                                                     in {'supports', 'contradicts'}))]
                timed, period = claim_period(item.model_dump(), video_published_at)
                if (timed and asserted and cl.assessment.label == 'inconclusive'
                        and (unresolved_dates or (item.time_scope is None and not review.sources))
                        and not any(reason.code == 'time_sensitive' for reason in review.reasons)):
                    explanation = ('The transcript time reference could not be resolved to a calendar period.'
                                   if period is None else 'The evidence did not establish the relevant event period.')
                    reasons.append(AssessmentReason(
                        code='time_sensitive', explanation=explanation,
                        claim_ids=[cl.claim_id], evidence_ids=unresolved_dates,
                    ))
                fallback = {
                    'absence_only': ('insufficient_evidence', 'A missing search result cannot establish that something does not exist.'),
                    'related': ('context_mismatch', 'The retrieved material addresses a related topic or a different claim.'),
                }.get(review.evidence_match)
                if not asserted:
                    fallback = ('non_checkable', 'The speaker did not endorse this proposition as a checkable assertion.')
                if (fallback and cl.assessment.label in {'inconclusive', 'not_assessed'}
                        and not any(reason.code == fallback[0] for reason in review.reasons)):
                    code, explanation = fallback
                    reasons.append(AssessmentReason(
                        code=code, explanation=explanation, claim_ids=[cl.claim_id],
                        evidence_ids=[cl.evidence[i - 1].evidence_id for i in result.source_ids],
                    ))
                for reason in review.reasons:
                    cited = [cl.evidence[i - 1] for i in reason.source_ids]
                    for evidence in cited:
                        evidence.evidence_checked_at = checked_at
                    reasons.append(AssessmentReason(
                        code=reason.code, explanation=reason.explanation, claim_ids=[cl.claim_id],
                        evidence_ids=[e.evidence_id for e in cited],
                        direct_match=bool(cited) and all(e.relevance == 'relevant' for e in cited) and asserted and review.direct,
                    ))
        if review_times:
            timings.fact_check_ms = round(sum(review_times), 3)
        if search_times:
            timings.grounded_search_ms = round(sum(search_times), 3)
        if interpretation_times:
            timings.evidence_interpretation_ms = round(sum(interpretation_times), 3)
        timings.lookups=lookups
        for cl, item in zip(claims, extracted, strict=True):
            if cl.assessment is None:
                cl.assessment = assess_claim(
                    cl, item, None, reputable_sites=self.settings.factcheck_reputable_sites,
                    min_independent_web_sources=self.settings.min_independent_web_sources,
                    source_registry=self.source_registry,
                    source_verification_enabled=self.settings.source_verification_enabled,
                    policy_mode=self.settings.policy_mode,
                    evidence_mode=self.settings.evidence_mode, strictness=self.settings.strictness,
                    high_risk=high_risk, hybrid=hybrid, main=item.claim_id in main_ids,
                )
        private_ids = frozenset(cl.claim_id for cl in claims if combined and cl.claim_id in combined[1]
                                and combined[1][cl.claim_id].assertion_type == 'personal')
        for claim_id in sorted(private_ids):
            notes.append(f'{claim_id}: a private or personal fact no published source records; not used for the badge.')
        t = time.perf_counter()
        assessment = assess_video(
            claims, 'partial' if had_error else 'completed', transcript_complete=req.transcript.completeness == 'complete',
            private_claim_ids=private_ids,
            limited=limited, mock=self.mock, extraction=extraction, context=context_evaluation,
            reasons=reasons, evidence_checked_at=checked_at,
            rule_version=self.rule_version, transcript_text=req.transcript.text,
            main_claim_cap=self.settings.main_claim_cap,
        )
        timings.assessment_ms=elapsed(t)
        # Keep classification as its own stage for clear time accounting.
        record('assessment_policy', t, 'ok', provider=self.rule_version, count=len(claims))
        if any(c.assessment.label in {'supported','contradicted'} for c in claims):
            notes.append('Provisional claim labels use model interpretation of retrieved evidence. Verify cited sources before treating results as established facts.')
        return finish('partial' if had_error else 'completed', assessment=assessment)
