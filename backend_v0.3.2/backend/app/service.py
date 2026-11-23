"""Orchestrate claim extraction, search, interpretation, and deterministic policy."""
from __future__ import annotations
from collections import Counter
from datetime import datetime, timedelta, timezone
import asyncio
import time
import uuid
from pydantic import ValidationError

from .config import MAX_CRAWL_STAGE_SECONDS, Settings
from .models import (VERSION,AnalyzeRequest,AnalyzeResponse,Claim,FactCheck,Evidence,EvidenceRetrievalStats,
                     Span,Attempt,ServerTimings,ErrorInfo,AssessmentReason,CentralityConflict,
                     ExtractedClaim,ExtractionDraft,ExtractionResult,RejectedClaim,validation_issues)
from .policy import PASSAGE_RULE_VERSION, RULE_VERSION, assess_claim, assess_video
from .providers import ProviderFailure, ReasoningProvider, SearchProvider, _anchor
from .factcheck import GoogleFactCheck
from .temporal import claim_dates
from .reasoning import ModelStage
from .crawl import PageRetriever, enrich_sources, quote_normalization, url_diagnostic
from .sources import is_social_url


def new_id(prefix): return f'{prefix}_{uuid.uuid4().hex[:16]}'
def elapsed(t): return round(max(0.0,(time.perf_counter()-t)*1000),3)

def verified_span(text:str,quote:str)->Span|None:
    if not quote or quote not in text: return None
    pos=text.index(quote)
    return Span(start_char=len(text[:pos].encode('utf-16-le'))//2,
                end_char=len(text[:pos+len(quote)].encode('utf-16-le'))//2)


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
        quote = _anchor(transcript, item.source_quote, unique=True)
        if quote is None:
            rejected.append(RejectedClaim(candidate_index=index, reason='unresolved_anchor', importance=item.importance))
            continue
        identity = (text.casefold(), quote, item.assertion_status)
        if identity in seen:
            continue
        seen.add(identity)
        query = item.search_query.strip()
        accepted.append(ExtractedClaim.model_validate({
            **item.model_dump(), 'text': text, 'source_quote': quote, 'span': verified_span(transcript, quote),
            'domain': item.domain.strip().lower(), 'search_query': query if 0 < len(query) <= 300 else text[:300],
            'claim_id': f'{analysis_id}:c{len(accepted) + 1}',
        }))
        if len(accepted) == req.options.max_claims:
            break
    if draft.claims and not accepted:
        raise ProviderFailure(f'{provider}_unanchored_claims', True)
    return ExtractionResult.model_validate({
        **draft.model_dump(), 'schema_version': '1', 'video_id': req.video_id,
        'transcript_completeness': req.transcript.completeness, 'claims': accepted,
        'rejected_claims': rejected,
    }, context={'transcript': transcript})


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


class Analyzer:
    def __init__(self, settings: Settings, provider: ReasoningProvider, search: SearchProvider, *,
                 factcheck: GoogleFactCheck | None = None, mock=False, language_route=None, event_log=None,
                 checker: ReasoningProvider | None = None, model_stages: dict[str, ModelStage] | None = None,
                 page_retriever: PageRetriever | None = None):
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

    async def analyze(self,req:AnalyzeRequest, *, on_claims_extracted=None, interested=lambda: True, visual_context=False)->AnalyzeResponse:
        t0=time.perf_counter(); deadline=t0+req.options.deadline_ms/1000
        analysis_id=new_id('analysis');timings=ServerTimings(total_ms=0)
        stages:list[Attempt]=[]; claims:list[Claim]=[]
        notes=['Search supplies snippets and any retrieved published reviews for the model to interpret. TikTrust has not independently verified the source pages.']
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

        async def call_model(role, stage, reasoner, operation, timeout):
            async def guarded_operation():
                if not interested():
                    raise ProviderFailure('visit_skipped')
                if name := dashboard_stage(stage):
                    dashboard(name, 'running')
                return await operation()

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

            return await asyncio.wait_for(budget.call(
                reasoner, guarded_operation, deadline=time.perf_counter() + timeout, on_attempt=on_attempt, on_retry=on_retry,
            ), timeout)

        def finish(status,error=None,assessment=None):
            timings.total_ms=elapsed(t0)
            if extraction and extraction.visual_context and extraction.visual_context.needs_visual_context:
                notes.append('Material visual context has not been assessed.')
            assessment = assessment or assess_video(
                claims, status, transcript_complete=req.transcript.completeness == 'complete',
                limited=limited, mock=self.mock, extraction=extraction, context=context_evaluation,
                rule_version=self.rule_version,
            )
            if self.event_log and not self.mock and interested():
                self.event_log('dashboard_stage', stage='analysis', state='done', assessment=assessment.label)
            return AnalyzeResponse(contract_version=VERSION,request_id=req.request_id,video_id=req.video_id,
                status=status,claims=claims,server_timings=timings,analysis_id=analysis_id,
                pipeline_stages=stages,error=error,uncertainty_notes=notes,
                extraction=extraction,centrality_conflict=centrality_conflict,
                video_assessment=assessment,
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
                ),
                min(self.settings.provider_timeout, max(0.001, deadline - time.perf_counter())),
            )
            extraction = validate_extraction(raw, req, analysis_id, self.provider.provider_id)
            extracted = extraction.claims
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'ok' if extracted else 'empty',count=len(extracted),model=extraction_model)
        except (asyncio.TimeoutError,ProviderFailure,ValidationError) as e:
            code = ('invalid_extraction_output' if isinstance(e, ValidationError)
                    else e.code if isinstance(e, ProviderFailure) else f'{self.provider.provider_id}_timeout')
            category = failure_category(code, 'extraction')
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'timeout' if code.endswith('_timeout') else 'failed',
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

        async def run_stage(stage, provider, operation, durations, result_count, *, reasoner=None):
            if not interested():
                return None, None, 'skipped'
            nonlocal had_error
            started = time.perf_counter()
            remaining = deadline - started
            model = reasoner.model_id if reasoner is not None and self.passage_review else None
            if remaining <= 0:
                had_error = True
                record(stage, started, 'skipped', code='deadline_exceeded', category='transport', provider=provider, model=model)
                notes.append(f'{stage} skipped (deadline_exceeded).')
                return None, None, 'deadline_exceeded'
            validation_check = None
            try:
                timeout = min(remaining, self.settings.provider_timeout)
                if reasoner is None and (name := dashboard_stage(stage)):
                    dashboard(name, 'running')
                result = (await call_model('checking', stage, reasoner, operation, timeout) if reasoner is not None
                          else await asyncio.wait_for(operation(), timeout=timeout))
                count = result_count(result)
                attempt = record(stage, started, 'ok' if count else 'empty', count=count, provider=provider, model=model)
                if reasoner is None and count:
                    retrieved_at[attempt] = datetime.now(timezone.utc).isoformat()
                return result, attempt, None
            except asyncio.TimeoutError:
                code = 'deadline_exceeded' if remaining <= self.settings.provider_timeout else f'{provider}_timeout'
                status = 'timeout'
            except ProviderFailure as exc:
                code = exc.code
                validation_check = exc.validation_check
                status = 'timeout' if code.endswith('_timeout') else 'failed'
            except Exception:
                code, status = 'internal', 'failed'
            finally:
                durations.append(elapsed(started))
            had_error = True
            attempt = record(stage, started, status, code=code, category=failure_category(code, stage), provider=provider,
                             model=model, validation_check=validation_check)
            notes.append(f'{stage} unavailable ({code}).')
            return None, attempt, code

        search_tasks = {}
        claim_sources = {}
        results_found = {}

        def crawl_trace(event, **fields):
            if self.event_log:
                self.event_log(event, analysis_id=analysis_id, **fields)

        async def retrieve(i, query, fact_query):
            web = run_stage(f'grounded_search_{i}', self.search.search_id,
                            lambda: self.search.search(query), search_times, len)
            if not self.factcheck:
                return await web, ((), None, None)
            return await asyncio.gather(
                web, run_stage(f'fact_check_{i}', self.factcheck.provider_id,
                               lambda: self.factcheck.search(fact_query), review_times, len),
            )

        async def run_one(i: int, item: ExtractedClaim):
            async with sem:
                cl = claims[i]
                started = time.perf_counter()
                query = item.search_query
                if item.time_reference and item.assertion_status == 'asserted':
                    period = claim_dates(item.time_reference, item.source_quote, video_published_at)
                    if period:
                        start, end = period
                        date_term = start.isoformat() if start == end else str(start.year) if start.year == end.year else ''
                        if date_term and date_term not in query.split():
                            query = f'{query[:299 - len(date_term)].rstrip()} {date_term}'
                # Use the original neutral query for published-review matching.
                key = (query, item.search_query if self.factcheck else '')
                if key not in search_tasks:
                    search_tasks[key] = asyncio.create_task(retrieve(i, query, item.search_query))
                (hits, web_attempt, _), (reviews, review_attempt, error) = await search_tasks[key]
                results_found[i] = len(hits or ())
                if self.factcheck:
                    state = ('not_attempted' if error == 'deadline_exceeded' and review_attempt is None
                             else 'lookup_failed' if error else 'reviews_found' if reviews else 'no_matching_review_found')
                    cl.fact_check = FactCheck(state=state, reviews=list(reviews or ()),
                                              query_used=item.search_query, error_code=error)

                sources = []
                seen_urls = set()
                for review in reviews or ():
                    if review.url in seen_urls:
                        continue
                    seen_urls.add(review.url)
                    title = review.title or review.publisher
                    snippet = f'Published fact check. Reviewed claim: {review.claim_reviewed or "(unavailable)"}. Publisher rating: {review.textual_rating}'
                    sources.append({'id': len(sources) + 1, 'title': title,
                                    'host': review.publisher_site or review.publisher, 'snippet': snippet[:2000],
                                    'url': review.url, 'review_date': review.review_date, 'source_verified': False,
                                    'evidence_retrieved_at': retrieved_at.get(review_attempt)})
                    cl.evidence.append(Evidence(
                        evidence_id=f'{cl.claim_id}:review:{review.review_id}',
                        provider='google_factcheck', kind='published_review', title=title,
                        url=review.url, publisher=review.publisher, original_rating=review.textual_rating,
                        date=review.review_date, quote_or_summary=review.claim_reviewed,
                        source_class='fact_checker', retrieval_attempt_id=review_attempt,
                        retrieved_at=retrieved_at.get(review_attempt),
                        relevance='partial', stance='unknown', role='uncertain',
                    ))
                for j, hit in enumerate(hits or (), 1):
                    if is_social_url(hit.url):
                        crawl_trace('webpage_selection', claim_id=cl.claim_id, search_attempt_id=web_attempt,
                                    evidence_id=f'{cl.claim_id}:source{j}', **url_diagnostic(hit.url),
                                    status='not_selected', reason='social_domain', scheduled=False)
                        continue
                    if hit.url in seen_urls:
                        # Keep the search excerpt on the published-review row for this URL.
                        index = next(pos for pos, source in enumerate(sources) if source['url'] == hit.url)
                        sources[index]['search_snippet'] = hit.snippet
                        cl.evidence[index].search_snippet = hit.snippet
                        cl.evidence[index].search_query = query
                        continue
                    seen_urls.add(hit.url)
                    sources.append({'id': len(sources) + 1, 'title': hit.title, 'host': hit.host, 'snippet': hit.snippet,
                                    'url': hit.url, 'published_date': hit.published_date, 'source_verified': False,
                                    'evidence_retrieved_at': retrieved_at.get(web_attempt)})
                    cl.evidence.append(Evidence(
                        evidence_id=f'{cl.claim_id}:source{j}', provider='serper_search',
                        kind='grounded_source', title=hit.title, url=hit.url, publisher=hit.host,
                        quote_or_summary=hit.snippet[:1000], date=hit.published_date, retrieval_attempt_id=web_attempt,
                        retrieved_at=retrieved_at.get(web_attempt),
                        search_snippet=hit.snippet, search_query=query,
                        relevance='partial', stance='unknown', role='uncertain', mock=self.mock,
                    ))
                claim_sources[cl.claim_id] = sources
                if not sources and hits is not None and (reviews == () or not self.factcheck):
                    notes.append(f'{cl.claim_id}: search returned no usable sources.')
                lookups.append({'claim_id': cl.claim_id, 'duration_ms': elapsed(started)})

        await asyncio.gather(*(run_one(i, item) for i, item in enumerate(extracted)))
        if not interested():
            return finish('partial')
        if self.page_retriever:
            started = time.perf_counter()
            stage_end = started + min(MAX_CRAWL_STAGE_SECONDS, self.settings.crawl.stage_budget_seconds)
            crawl_deadline = min(deadline, stage_end)

            async def enrich(cl, item):
                def trace(event, **fields):
                    crawl_trace(event, claim_id=cl.claim_id, **fields,
                                deadline_scope='analysis' if deadline <= stage_end else 'retrieval_stage')

                await enrich_sources(self.page_retriever, claim_sources[cl.claim_id], cl.evidence,
                                     item, self.source_registry, crawl_deadline,
                                     minimum=self.settings.min_independent_web_sources,
                                     prefer_known=self.settings.source_verification_enabled,
                                     trace=trace if self.event_log else None)

            await asyncio.gather(*(
                enrich(cl, item)
                for cl, item in zip(claims, extracted, strict=True)
            ))
            timings.document_retrieval_ms = elapsed(started)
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
        evaluation_input = [
            {**item.model_dump(exclude={'search_query', 'asserted_evidence'}), 'sources': claim_sources[item.claim_id]}
            for item in extracted
        ]
        review_started_at = datetime.now(timezone.utc).isoformat()
        passage_options = {'passage_review': True} if self.passage_review else {}

        def check_evidence():
            timings.evidence_retrieval.snippets_provided = sum(e.search_snippet is not None for c in claims for e in c.evidence)
            return self.checker.evaluate_video(req.transcript.text, req.transcript.language, extraction, evaluation_input,
                                               video_published_at=video_published_at, evidence_checked_at=review_started_at,
                                               **passage_options)

        combined, _, _ = await run_stage(
            'evidence_interpretation_video', self.checker.provider_id, check_evidence,
            interpretation_times, lambda result: len(result[1]), reasoner=self.checker,
        )
        if combined:
            context_evaluation, interpretations = combined
            central_ids = tuple(item.claim_id for item in extracted if item.importance == 'central')
            if set(context_evaluation.central_claim_ids) != set(central_ids):
                centrality_conflict = CentralityConflict(
                    extracted_claim_ids=list(central_ids), proposed_claim_ids=list(context_evaluation.central_claim_ids),
                    explanation='Checking proposed a different central claim set. Extraction centrality was retained and coverage treated as incomplete.',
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
                unresolved_dates = [e.evidence_id for e in cl.evidence if e.temporal_assessment
                                    and e.temporal_assessment.status != 'aligned']
                if (item.time_reference and asserted and cl.assessment.label == 'inconclusive'
                        and (unresolved_dates or not review.sources)
                        and not any(reason.code == 'time_sensitive' for reason in review.reasons)):
                    period = claim_dates(item.time_reference, item.source_quote, video_published_at)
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
                )
        t = time.perf_counter()
        assessment = assess_video(
            claims, 'partial' if had_error else 'completed', transcript_complete=req.transcript.completeness == 'complete',
            limited=limited, mock=self.mock, extraction=extraction, context=context_evaluation,
            reasons=reasons, evidence_checked_at=checked_at,
            rule_version=self.rule_version,
        )
        timings.assessment_ms=elapsed(t)
        # Keep classification as its own stage for clear time accounting.
        record('assessment_policy', t, 'ok', provider=self.rule_version, count=len(claims))
        if any(c.assessment.label in {'supported','contradicted'} for c in claims):
            notes.append('Provisional claim labels use model interpretation of retrieved evidence. Verify cited sources before treating results as established facts.')
        return finish('partial' if had_error else 'completed', assessment=assessment)
