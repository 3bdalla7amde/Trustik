"""Orchestrate claim extraction, search, interpretation, and deterministic policy."""
from __future__ import annotations
from dataclasses import replace
import asyncio
import time
import uuid

from .config import Settings
from .models import (VERSION,AnalyzeRequest,AnalyzeResponse,Claim,FactCheck,Evidence,
                     Span,Attempt,ServerTimings,ErrorInfo)
from .policy import RULE_VERSION,assess_claim,assess_video
from .providers import ProviderFailure, ReasoningProvider, SearchProvider, ClaimCandidate, SearchHit
from .factcheck import GoogleFactCheck


def new_id(prefix): return f'{prefix}_{uuid.uuid4().hex[:16]}'
def elapsed(t): return round(max(0.0,(time.perf_counter()-t)*1000),3)

def verified_span(text:str,quote:str)->Span|None:
    if not quote or quote not in text: return None
    pos=text.index(quote)
    return Span(start_char=len(text[:pos].encode('utf-16-le'))//2,
                end_char=len(text[:pos+len(quote)].encode('utf-16-le'))//2)

class Analyzer:
    def __init__(self,settings:Settings,provider:ReasoningProvider,search:SearchProvider,*,factcheck:GoogleFactCheck|None=None,mock=False,language_route=None):
        self.settings=settings; self.provider=provider; self.search=search; self.mock=mock
        self.language_route=language_route
        self.factcheck=factcheck

    async def analyze(self,req:AnalyzeRequest)->AnalyzeResponse:
        t0=time.perf_counter(); deadline=t0+req.options.deadline_ms/1000
        analysis_id=new_id('analysis');timings=ServerTimings(total_ms=0)
        stages:list[Attempt]=[]; claims:list[Claim]=[]
        notes=['Search supplies snippets and any retrieved published reviews for the model to interpret. TikTrust has not independently verified the source pages.']
        limited=False; had_error=False

        def record(stage,started,status,*,code=None,count=None,provider=None):
            attempt=Attempt(attempt_id=new_id('attempt'),stage_id=stage,provider=provider or self.provider.provider_id,
                            status=status,error_code=code,duration_ms=elapsed(started),result_count=count,mock=self.mock)
            stages.append(attempt)
            return attempt.attempt_id

        def finish(status,error=None):
            timings.total_ms=elapsed(t0)
            return AnalyzeResponse(contract_version=VERSION,request_id=req.request_id,video_id=req.video_id,
                status=status,claims=claims,server_timings=timings,analysis_id=analysis_id,
                pipeline_stages=stages,error=error,uncertainty_notes=notes,
                video_assessment=assess_video(claims,status,transcript_complete=req.transcript.completeness=='complete',limited=limited,mock=self.mock),
                mock=self.mock,models={'claim_extractor':self.provider.model_id,
                     'search_provider':self.search.search_id,
                     'reasoning_provider':self.provider.provider_id,
                     **({'language_route': self.language_route} if self.language_route else {}),
                     'fact_check_source':self.factcheck.provider_id if self.factcheck else 'not_attempted',
                     'evidence_interpreter':self.provider.model_id})

        extraction_stage = f'{self.provider.provider_id.removesuffix("_mock")}_claim_extraction'
        t=time.perf_counter()
        try:
            extracted=await asyncio.wait_for(self.provider.extract(req.transcript.text,req.transcript.language,
                req.context.description if req.context else '',req.options.max_claims),
                timeout=min(self.settings.provider_timeout,max(0.001,deadline-time.perf_counter())))
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'ok' if extracted else 'empty',count=len(extracted))
        except (asyncio.TimeoutError,ProviderFailure) as e:
            code=e.code if isinstance(e,ProviderFailure) else f'{self.provider.provider_id}_timeout'
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'timeout' if code.endswith('_timeout') else 'failed',code=code)
            notes.append(f'Claim extraction failed: {code}.')
            return finish('failed',ErrorInfo(code='upstream_llm_failed',message=f'Claim extraction unavailable ({code})',retryable=True))
        except Exception:
            timings.claim_extraction_ms=elapsed(t)
            record(extraction_stage,t,'failed',code='internal')
            return finish('failed',ErrorInfo(code='internal',message='Claim extraction failed unexpectedly',retryable=False))
        if not extracted:
            notes.append('No checkable claims were detected in the transcript.')
            return finish('no_checkable_claims')

        extracted = [replace(item, transcript_context=req.transcript.text) for item in extracted]
        limited=len(extracted)>=req.options.max_claims
        for n,item in enumerate(extracted,1):
            claims.append(Claim(claim_id=f'{analysis_id}:c{n}',text=item.text,
                 source_quote=item.source_quote or None,span=verified_span(req.transcript.text,item.source_quote),
                 domain=item.domain,importance=item.importance,asserted_evidence=list(item.asserted_evidence),
                 fact_check=FactCheck(state='not_attempted',reviews=[])))
        if limited: notes.append('max_claims reached: there may be additional assertions.')
        sem=asyncio.Semaphore(self.settings.parallel_lookups)
        lookups=[]
        review_times = []
        search_times = []
        interpretation_times = []

        async def run_stage(stage, provider, operation, durations, result_count):
            nonlocal had_error
            started = time.perf_counter()
            remaining = deadline - started
            if remaining <= 0:
                had_error = True
                record(stage, started, 'skipped', code='deadline_exceeded', provider=provider)
                notes.append(f'{stage} skipped (deadline_exceeded).')
                return None, None, 'deadline_exceeded'
            try:
                result = await asyncio.wait_for(operation(), timeout=min(remaining, self.settings.provider_timeout))
                count = result_count(result)
                attempt = record(stage, started, 'ok' if count else 'empty', count=count, provider=provider)
                return result, attempt, None
            except asyncio.TimeoutError:
                code = 'deadline_exceeded' if remaining <= self.settings.provider_timeout else f'{provider}_timeout'
                status = 'timeout'
            except ProviderFailure as exc:
                code = exc.code
                status = 'timeout' if code.endswith('_timeout') else 'failed'
            except Exception:
                code, status = 'internal', 'failed'
            finally:
                durations.append(elapsed(started))
            had_error = True
            attempt = record(stage, started, status, code=code, provider=provider)
            notes.append(f'{stage} unavailable ({code}).')
            return None, attempt, code

        async def run_one(i: int, item: ClaimCandidate):
            async with sem:
                cl = claims[i]
                started = time.perf_counter()
                web_search = run_stage(
                    f'grounded_search_{i}', self.search.search_id,
                    lambda: self.search.search(item.search_query), search_times, len,
                )
                if self.factcheck:
                    (hits, web_attempt, _), (reviews, review_attempt, error) = await asyncio.gather(
                        web_search,
                        run_stage(f'fact_check_{i}', self.factcheck.provider_id,
                                  lambda: self.factcheck.search(item.search_query), review_times, len),
                    )
                    state = ('not_attempted' if error == 'deadline_exceeded' and review_attempt is None
                             else 'lookup_failed' if error else 'reviews_found' if reviews else 'no_matching_review_found')
                    cl.fact_check = FactCheck(state=state, reviews=list(reviews or ()),
                                              query_used=item.search_query, error_code=error)
                else:
                    hits, web_attempt, _ = await web_search
                    reviews, review_attempt = (), None

                sources = []
                for review in reviews or ():
                    title = review.title or review.publisher
                    snippet = f'Published fact check. Reviewed claim: {review.claim_reviewed or "(unavailable)"}. Publisher rating: {review.textual_rating}'
                    sources.append(SearchHit(title, review.url, review.publisher_site or review.publisher, snippet[:2000]))
                    cl.evidence.append(Evidence(
                        evidence_id=f'{cl.claim_id}:review:{review.review_id}',
                        provider='google_factcheck', kind='published_review', title=title,
                        url=review.url, publisher=review.publisher, original_rating=review.textual_rating,
                        date=review.review_date, quote_or_summary=review.claim_reviewed,
                        source_class='fact_checker', retrieval_attempt_id=review_attempt,
                        relevance='partial', stance='unknown',
                    ))
                reviewed_urls = {source.url for source in sources}
                for j, hit in enumerate(hits or (), 1):
                    if hit.url in reviewed_urls:
                        continue
                    sources.append(hit)
                    cl.evidence.append(Evidence(
                        evidence_id=f'{cl.claim_id}:source{j}', provider='serper_search',
                        kind='grounded_source', title=hit.title, url=hit.url, publisher=hit.host,
                        retrieval_attempt_id=web_attempt, relevance='partial', stance='unknown', mock=self.mock,
                    ))
                if sources:
                    result, _, _ = await run_stage(
                        f'evidence_interpretation_{i}', self.provider.provider_id,
                        lambda: self.provider.interpret(item, req.transcript.language, tuple(sources)),
                        interpretation_times, lambda value: len(value.source_ids),
                    )
                    if result:
                        for source_id in result.source_ids:
                            evidence = cl.evidence[source_id - 1]
                            evidence.relevance = 'relevant'
                            evidence.stance = result.stance
                            evidence.interpretation_note = result.rationale
                        cl.assessment = assess_claim(cl, result.stance, self.settings.factcheck_reputable_sites)
                elif hits == () and (reviews == () or not self.factcheck):
                    notes.append(f'{cl.claim_id}: search returned no usable sources.')
                lookups.append({'claim_id': cl.claim_id, 'duration_ms': elapsed(started)})

        await asyncio.gather(*(run_one(i, item) for i, item in enumerate(extracted)))
        if review_times:
            timings.fact_check_ms = round(sum(review_times), 3)
        if search_times:
            timings.grounded_search_ms = round(sum(search_times), 3)
        if interpretation_times:
            timings.evidence_interpretation_ms = round(sum(interpretation_times), 3)
        timings.lookups=lookups
        t=time.perf_counter()
        for cl in claims:
            if cl.assessment is None:
                cl.assessment=assess_claim(cl,None, self.settings.factcheck_reputable_sites)
        timings.assessment_ms=elapsed(t)
        # Keep classification as its own stage for clear time accounting.
        stages.append(Attempt(attempt_id=new_id('attempt'),stage_id='assessment_policy',provider=RULE_VERSION,
                              status='ok',duration_ms=timings.assessment_ms,result_count=len(claims),mock=self.mock))
        if any(c.assessment.label in {'supported','contradicted'} for c in claims):
            notes.append('Provisional claim labels use model interpretation of retrieved evidence. Verify cited sources before treating results as established facts.')
        return finish('partial' if had_error else 'completed')
