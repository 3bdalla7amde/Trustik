"""Configuration for model routing and Serper search. Secrets remain backend-side."""
from __future__ import annotations
from dataclasses import dataclass
import math
from pathlib import Path
import os
import re
from dotenv import load_dotenv

from .sources import SourceRegistry, default_registry


ENV_PATH = Path(__file__).resolve().parents[1] / '.env'
STARTUP_ENV = dict(os.environ)
MAX_CRAWL_STAGE_SECONDS = 20.0


@dataclass(frozen=True)
class CrawlSettings:
    enabled: bool = False
    pages_per_claim: int = 3
    timeout_seconds: float = 5.0
    stage_budget_seconds: float = 10.0
    max_bytes: int = 524_288
    concurrency: int = 4
    max_redirects: int = 3
    passage_chars: int = 900
    cache_entries: int = 64
    cache_ttl_seconds: int = 300
    extractor: str = 'auto'
    pdf_enabled: bool = False
    negative_ttl_seconds: int = 60
    reformulation_enabled: bool = False
    second_look_enabled: bool = False  # inconclusive central claims: open skipped pages or search again, check again
    open_apis_enabled: bool = False  # Wikipedia / PubMed / Europe PMC interfaces before page download
    open_api_contact: str = ''  # e-mail or URL sent in the User-Agent, as Wikimedia and NCBI ask
    wayback_enabled: bool = False  # archived copy for claims without a time reference
    jina_enabled: bool = False  # Jina Reader (r.jina.ai) as the last fallback
    jina_api_key: str = ''
    hybrid: bool = False  # snippets first; pages only for claims that are hard to settle from snippets
    jina_engine: str = 'browser'  # Jina renders the page in its own browser (JavaScript pages)

    def __post_init__(self):
        if not 1 <= self.pages_per_claim <= 3 or not 1 <= self.concurrency <= 8:
            raise ValueError('Page retrieval requires 1–3 pages per claim and 1–8 concurrent pages')
        if not 0 < self.timeout_seconds <= 30 or not 1024 <= self.max_bytes <= 2_097_152:
            raise ValueError('Page timeout or maximum response size is out of range')
        if not 0 < self.stage_budget_seconds <= 30:
            raise ValueError('Page retrieval stage budget must be in (0, 30] seconds')
        if not 0 <= self.max_redirects <= 5 or not 512 <= self.passage_chars <= 8_000:
            raise ValueError('Page redirect or passage size limit is out of range')
        if self.extractor not in {'auto', 'trafilatura', 'crawl4ai'}:
            raise ValueError('CRAWL_EXTRACTOR must be auto, trafilatura or crawl4ai')
        if not 0 <= self.cache_entries <= 256 or not 0 <= self.cache_ttl_seconds <= 3_600:
            raise ValueError('Page cache size or TTL is out of range')

    @classmethod
    def from_env(cls, get=os.getenv):
        mode = get('RETRIEVAL_MODE', 'pages').strip().lower()
        if mode not in {'pages', 'hybrid'}:
            raise ValueError('RETRIEVAL_MODE must be pages or hybrid')
        extractor = get('CRAWL_EXTRACTOR', cls.extractor).strip().lower()
        return cls(
            hybrid=mode == 'hybrid',
            extractor=extractor,  # auto: trafilatura, then Crawl4AI when it reads nothing (hybrid included)
            enabled=get('CRAWL_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            pages_per_claim=int(get('CRAWL_PAGES_PER_CLAIM', str(cls.pages_per_claim))),
            timeout_seconds=float(get('CRAWL_TIMEOUT_SECONDS', str(cls.timeout_seconds))),
            stage_budget_seconds=float(get('CRAWL_STAGE_BUDGET_SECONDS', str(cls.stage_budget_seconds))),
            max_bytes=int(get('CRAWL_MAX_BYTES', str(cls.max_bytes))),
            concurrency=int(get('CRAWL_CONCURRENCY', str(cls.concurrency))),
            max_redirects=int(get('CRAWL_MAX_REDIRECTS', str(cls.max_redirects))),
            passage_chars=int(get('CRAWL_PASSAGE_CHARS', str(cls.passage_chars))),
            cache_entries=int(get('CRAWL_CACHE_ENTRIES', str(cls.cache_entries))),
            cache_ttl_seconds=int(get('CRAWL_CACHE_TTL_SECONDS', str(cls.cache_ttl_seconds))),
            pdf_enabled=get('CRAWL_PDF_ENABLED', '').lower() == 'true',
            negative_ttl_seconds=max(0, min(600, int(get('CRAWL_NEGATIVE_TTL_SECONDS', '60')))),
            reformulation_enabled=get('CRAWL_REFORMULATION_ENABLED', 'true').lower() == 'true',
            second_look_enabled=get('SECOND_LOOK_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            open_apis_enabled=get('OPEN_APIS_ENABLED', 'true').strip().lower() != 'false',
            open_api_contact=get('OPEN_API_CONTACT', '').strip()[:120],
            wayback_enabled=get('WAYBACK_ENABLED', 'true').strip().lower() != 'false',
            jina_enabled=get('JINA_READER_ENABLED', 'true').strip().lower() != 'false',
            jina_api_key=get('JINA_API_KEY', '').strip(),
            jina_engine=get('JINA_ENGINE', 'browser').strip().lower() or 'browser',
        )


@dataclass(frozen=True)
class ModelStageLimits:
    requests_per_minute: int = 45
    max_attempts: int = 2
    retry_backoff_seconds: float = 1.0

    def __post_init__(self):
        if self.requests_per_minute < 1 or not 1 <= self.max_attempts <= 3:
            raise ValueError('Model stages require a positive rate limit and one to three attempts')
        if not math.isfinite(self.retry_backoff_seconds) or self.retry_backoff_seconds < 0:
            raise ValueError('Model stage backoff must be finite and nonnegative')

    @classmethod
    def from_env(cls, prefix, get=os.getenv):
        return cls(
            requests_per_minute=int(get(f'{prefix}_REQUESTS_PER_MINUTE', str(cls.requests_per_minute))),
            max_attempts=int(get(f'{prefix}_MAX_ATTEMPTS', str(cls.max_attempts))),
            retry_backoff_seconds=float(get(f'{prefix}_RETRY_BACKOFF_SECONDS', str(cls.retry_backoff_seconds))),
        )


# Unset GEMINI_FALLBACK_MODEL pairs the two Flash-Lite models this project runs on. They have separate capacity,
# so one is usually up while the other returns 503. An explicit blank value turns the Gemini fallback off.
GEMINI_PAIRS = {'gemini-3.5-flash-lite': 'gemini-3.1-flash-lite', 'gemini-3.1-flash-lite': 'gemini-3.5-flash-lite'}


def _gemini_fallback(get) -> str:
    value = get('GEMINI_FALLBACK_MODEL')
    if value is not None:
        return value.strip()
    return GEMINI_PAIRS.get(get('GEMINI_MODEL', 'gemini-3.1-flash-lite').strip(), '')


@dataclass(frozen=True)
class Settings:
    database_path: str = str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')
    analysis_cache_enabled: bool = True
    event_log_path: str = ""
    retry_delay_seconds: float = 10.0
    factcheck_reputable_sites: tuple[str, ...] = ('politifact.com', 'factcheck.org', 'fullfact.org', 'reuters.com', 'apnews.com', 'afp.com', 'factcheck.afp.com', 'misbar.com', 'fatabyyano.net')
    min_independent_web_sources: int = 2
    mode: str = "mock"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.1-flash-lite"
    arabic_provider: str = "gemini"
    arabic_model: str = ""
    english_provider: str = "gemini"
    english_model: str = ""
    checking_mode: str = "baseline"
    checking_provider: str = ""
    checking_model: str = ""
    fallback_provider: str = ""
    fallback_model: str = ""
    gemini_fallback_model: str = ""  # a second Gemini model, tried first: its own capacity, same key and prompts
    mistral_fallback_model: str = ""
    groq_checking_model: str = ""  # second Groq model for evidence checks, with its own quota
    mistral_checking_model: str = ""  # last evidence-checking backup
    groq_fallback_model: str = ""
    nvidia_fallback_model: str = ""
    extraction_limits: ModelStageLimits = ModelStageLimits()
    checking_limits: ModelStageLimits = ModelStageLimits()
    source_registry: SourceRegistry | None = None
    source_verification_enabled: bool = True
    crawl: CrawlSettings = CrawlSettings()
    groq_api_key: str = ""
    nvidia_api_key: str = ""
    mistral_api_key: str = ""
    khabeer_api_key: str = ""  # OpenAI-compatible gateway at api.5abeer.ai (Claude models)
    luna_api_key: str = ""  # second key on the same gateway, used for its GPT models
    khabeer_gemini_api_key: str = ""  # third key on the same gateway, used for its Gemini models
    khabeer_reasoning_effort: str = ""  # low / medium / high; blank sends none
    khabeer_seed: int | None = None
    khabeer_temperature: str = ""  # blank: shared temperature; "default": send none (Claude 5.5 rejects it); else a number
    google_factcheck_api_key: str = ""
    factcheck_enabled: bool | None = None
    stage_cache_categories: tuple[str, ...] = ()
    stage_cache_ttls: tuple[tuple[str, int], ...] = ()
    stage_cache_entries: int = 128
    analysis_cache_ttl_seconds: int = 900
    job_capacity: int = 4
    job_queue_limit: int = 32
    serper_api_key: str = ""
    serper_api_keys: tuple[str, ...] = ()  # every configured key in order; a key out of credits is skipped
    parallel_lookups: int = 3
    gemini_thinking_level: str = ""   # optional: minimal|low|medium|high (Gemini 3); empty = model default
    gemini_extraction_thinking_level: str = ""  # claim extraction only; empty = GEMINI_THINKING_LEVEL
    gemini_temperature: float | None = None  # optional; Google recommends leaving Gemini 3 at its default
    gemini_seed: int | None = None  # optional fixed sampling seed for repeatable runs
    gemini_max_output_tokens: int = 16384  # includes thinking; 8,192 could cut off a long evidence review
    provider_timeout: float = 18.0
    max_sources_per_claim: int = 5  # sources the checker must assess for each claim
    max_sources_per_health_claim: int = 8  # health verdicts need one more agreeing source
    hedge_seconds: float = 0.0  # start the fallback model after this wait; 0 waits for a primary failure
    max_request_bytes: int = 100000
    max_requests_per_minute: int = 45
    allowed_origins: tuple[str, ...] = ("http://localhost:3000",)
    bearer_token: str = ""
    extension_origin: str = ""
    trust_env: bool = True
    policy_mode: str = 'strict'
    evidence_mode: str = 'snippet_allowed'  # or passage_only: every counted source must be a fetched page
    strictness: str = 'standard'  # or strict: one more independent source for every central claim
    main_claim_cap: int = 0  # only this many central claims must be confirmed for a badge; 0 = all of them
    bilingual_search_enabled: bool = False  # general claims are also searched in the other language (Arabic/English)
    debunk_search_enabled: bool = False  # one extra search per central claim aimed at refutations
    search_parts_enabled: bool = False  # each fact inside a compound claim gets its own web search; one verdict per claim
    scholar_enabled: bool = False  # Google Scholar via Serper for health/science claims (on by default from .env)
    gemini_claims_api_key: str = ""
    gemini_checking_api_key: str = ""

    def __post_init__(self):
        if self.factcheck_enabled and self.mode == 'live' and not self.google_factcheck_api_key:
            raise ValueError('GOOGLE_FACTCHECK_ENABLED requires GOOGLE_FACTCHECK_API_KEY in live mode')
        if self.fallback_provider and (self.fallback_provider not in {'groq', 'nvidia'} or not self.fallback_model
                                       or not getattr(self, f'{self.fallback_provider}_api_key', '')):
            raise ValueError('Fallback requires an explicit authorized Groq or NVIDIA model and key')
        if set(self.stage_cache_categories) - {'extraction', 'search', 'checking', 'passage', 'normalization'}:
            raise ValueError('STAGE_CACHE_CATEGORIES contains an unknown category')
        if not 1 <= self.stage_cache_entries <= 512 or any(not 0 <= ttl <= 3600 for _, ttl in self.stage_cache_ttls):
            raise ValueError('Stage cache allows 1–512 entries and TTLs from 0 to 3,600 seconds')
        if not 1 <= self.job_capacity <= 16 or not self.job_capacity <= self.job_queue_limit <= 256:
            raise ValueError('Configure ANALYSIS_JOB_CAPACITY within 1–16 and ANALYSIS_QUEUE_LIMIT within capacity–256')
        if self.policy_mode not in {'strict', 'model'}:
            raise ValueError('POLICY_MODE must be strict or model')
        if self.evidence_mode not in {'snippet_allowed', 'passage_only'}:
            raise ValueError('EVIDENCE_MODE must be snippet_allowed or passage_only')
        if self.strictness not in {'standard', 'strict'}:
            raise ValueError('STRICTNESS must be standard or strict')
        if not 0 <= self.main_claim_cap <= 5:
            raise ValueError('MAIN_CLAIM_CAP must be 0 (no cap) to 5')
        if self.min_independent_web_sources < 1:
            raise ValueError('MIN_INDEPENDENT_WEB_SOURCES must be at least 1')
        if self.checking_mode not in {'baseline', 'passage'}:
            raise ValueError('CHECKING_MODE must be baseline or passage')
        if self.checking_mode == 'passage':
            self.checking_model_for('ar')
            self.checking_model_for('en')

    def model_for(self, route: str) -> tuple[str, str]:
        provider, model = (
            (self.arabic_provider, self.arabic_model) if route == 'ar'
            else (self.english_provider, self.english_model)
        )
        if provider not in {'gemini', 'groq', 'nvidia', 'khabeer'}:
            raise ValueError(f'Unsupported model provider for {route}')
        if provider == 'gemini':
            return provider, model or self.gemini_model
        if not model:
            raise ValueError(f'Model ID required for {route} with {provider}')
        return provider, model

    @property
    def factcheck_active(self) -> bool:
        return self.mode == 'live' and bool(self.google_factcheck_api_key) and self.factcheck_enabled is not False

    def checking_model_for(self, route: str) -> tuple[str, str]:
        extraction_provider, extraction_model = self.model_for(route)
        provider = self.checking_provider or extraction_provider
        if provider not in {'gemini', 'groq', 'nvidia', 'khabeer'}:
            raise ValueError('Unsupported checking model provider')
        model = self.checking_model
        if not model and provider == extraction_provider:
            model = extraction_model
        if not model and provider == 'gemini':
            model = self.gemini_model
        if not model:
            raise ValueError(f'CHECKING_MODEL is required for {provider}')
        return provider, model

    def passage_source_registry(self) -> SourceRegistry:
        return self.source_registry if self.source_registry is not None else default_registry(self.factcheck_reputable_sites)

    @property
    def retrieval_mode(self) -> str:
        return 'hybrid' if self.crawl.hybrid else 'pages'

    def chat_key_for(self, provider: str, model: str) -> str:
        if provider == 'khabeer':
            # Each Khabeer key unlocks one model family; a GPT model needs the Luna key when one is set.
            if model.startswith('gpt-') and self.luna_api_key:
                return self.luna_api_key
            if model.startswith('gemini-') and self.khabeer_gemini_api_key:
                return self.khabeer_gemini_api_key
            return self.khabeer_api_key or self.luna_api_key
        return getattr(self, f'{provider}_api_key')

    def gemini_key_for(self, *, checking: bool = False) -> str:
        stage_key = self.gemini_checking_api_key if checking else self.gemini_claims_api_key
        return stage_key or self.gemini_api_key

    def fallback_models(self, *, checking: bool = False) -> tuple[tuple[str, str], ...]:
        models = []
        if self.gemini_fallback_model and self.gemini_key_for(checking=checking):
            models.append(('gemini', self.gemini_fallback_model))
        if not checking and self.mistral_fallback_model and self.mistral_api_key:
            models.append(('mistral', self.mistral_fallback_model))
        for provider in ('groq', 'nvidia'):
            if checking and provider == 'nvidia':
                continue  # the small NVIDIA model cannot return a usable evidence review in time
            model = getattr(self, f'{provider}_fallback_model')
            if model and getattr(self, f'{provider}_api_key'):
                models.append((provider, model))
        if checking and self.groq_checking_model and self.groq_api_key:
            models.append(('groq', self.groq_checking_model))
        if checking and self.mistral_checking_model and self.mistral_api_key:
            models.append(('mistral', self.mistral_checking_model))
        if self.fallback_provider and self.fallback_provider not in dict(models):
            models.append((self.fallback_provider, self.fallback_model))
        return tuple(models)

    @property
    def crawl_active(self) -> bool:
        return self.crawl.enabled and self.checking_mode == 'passage' and self.mode == 'live'

    @classmethod
    def from_env(cls, environ=None):
        if environ is None:
            load_dotenv(ENV_PATH, override=False)
            environ = os.environ
        get = environ.get
        mode = get('TIKTRUST_MODE', 'mock').lower().strip()
        if mode not in {'mock', 'live'}: raise ValueError('TIKTRUST_MODE must be mock or live')
        checking_mode = get('CHECKING_MODE', 'baseline').strip().lower()
        registry_file = get('SOURCE_REGISTRY_FILE', '').strip()
        registry = None
        if registry_file and checking_mode == 'passage':
            path = Path(__file__).resolve().parents[1] / registry_file
            registry = SourceRegistry.model_validate_json(path.read_text(encoding='utf-8-sig'))
        settings = cls(
            mode=mode,
            database_path=get('ANALYSIS_DATABASE_PATH', str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')),
            analysis_cache_enabled=get('ANALYSIS_CACHE_ENABLED', 'true').strip().lower() == 'true',
            event_log_path=get("TIKTRUST_LOG_PATH", str(Path(__file__).resolve().parents[1] / "data" / "backend.jsonl")),
            retry_delay_seconds=max(0, float(get('ANALYSIS_RETRY_DELAY_SECONDS', '10'))),
            max_sources_per_claim=max(2, int(get('MAX_SOURCES_PER_CLAIM', '5') or 5)),
            max_sources_per_health_claim=max(3, int(get('MAX_SOURCES_PER_HEALTH_CLAIM', '8') or 8)),
            hedge_seconds=max(0, float(get('MODEL_HEDGE_SECONDS', '0') or 0)),
            factcheck_reputable_sites=tuple(x.strip().lower() for x in get('FACTCHECK_REPUTABLE_SITES', ','.join(cls.factcheck_reputable_sites)).split(',') if x.strip()),
            min_independent_web_sources=int(get('MIN_INDEPENDENT_WEB_SOURCES', str(cls.min_independent_web_sources))),
            gemini_api_key=get('GEMINI_API_KEY', '').strip(),
            gemini_claims_api_key=get('GEMINI_CLAIMS_API_KEY', '').strip(),
            gemini_checking_api_key=get('GEMINI_CHECKING_API_KEY', '').strip(),
            gemini_model=get('GEMINI_MODEL', 'gemini-3.1-flash-lite').strip(),
            gemini_fallback_model=_gemini_fallback(get),
            arabic_provider=get('ARABIC_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            arabic_model=get('ARABIC_MODEL', '').strip(),
            english_provider=get('ENGLISH_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            english_model=get('ENGLISH_MODEL', '').strip(),
            checking_mode=checking_mode,
            policy_mode=get('POLICY_MODE', 'strict').strip().lower(),
            evidence_mode=get('EVIDENCE_MODE', 'snippet_allowed').strip().lower(),
            strictness=get('STRICTNESS', 'standard').strip().lower(),
            main_claim_cap=int(get('MAIN_CLAIM_CAP', '0') or 0),
            bilingual_search_enabled=get('BILINGUAL_SEARCH_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            search_parts_enabled=get('SEARCH_PARTS_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            debunk_search_enabled=get('DEBUNK_SEARCH_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            scholar_enabled=get('SCHOLAR_ENABLED', 'true').strip().lower() != 'false',
            checking_provider=get('CHECKING_MODEL_PROVIDER', '').strip().lower(),
            checking_model=get('CHECKING_MODEL', '').strip(),
            fallback_provider=get('FALLBACK_PROVIDER', '').strip().lower(),
            fallback_model=get('FALLBACK_MODEL', '').strip(),
            mistral_fallback_model=get('MISTRAL_FALLBACK_MODEL', '').strip(),
            groq_checking_model=get('GROQ_CHECKING_MODEL', '').strip(),
            mistral_checking_model=get('MISTRAL_CHECKING_MODEL', '').strip(),
            groq_fallback_model=get('GROQ_FALLBACK_MODEL', '').strip(),
            nvidia_fallback_model=get('NVIDIA_FALLBACK_MODEL', '').strip(),
            extraction_limits=ModelStageLimits.from_env('EXTRACTION', get),
            checking_limits=ModelStageLimits.from_env('CHECKING', get),
            source_registry=registry,
            source_verification_enabled=get('SOURCE_VERIFICATION_ENABLED', 'true').strip().lower() != 'false',
            crawl=CrawlSettings.from_env(get),
            groq_api_key=get('GROQ_API_KEY', '').strip(),
            nvidia_api_key=get('NVIDIA_API_KEY', '').strip(),
            mistral_api_key=get('MISTRAL_API_KEY', '').strip(),
            khabeer_api_key=get('KHABEER_API_KEY', '').strip(),
            luna_api_key=get('LUNA_API_KEY', '').strip(),
            khabeer_gemini_api_key=get('KHABEER_GEMINI_API_KEY', '').strip(),
            khabeer_reasoning_effort=get('KHABEER_REASONING_EFFORT', '').strip().lower(),
            khabeer_seed=int(get('KHABEER_SEED')) if get('KHABEER_SEED', '').strip() else None,
            khabeer_temperature=get('KHABEER_TEMPERATURE', '').strip().lower(),
            google_factcheck_api_key=get('GOOGLE_FACTCHECK_API_KEY', '').strip(),
            factcheck_enabled={'true': True, 'false': False, 'auto': None}[get('GOOGLE_FACTCHECK_ENABLED', 'auto').lower().strip()],
            stage_cache_categories=tuple(filter(None, (category.strip() for category in
                                          get('STAGE_CACHE_CATEGORIES', '').split(',')))),
            stage_cache_entries=int(get('STAGE_CACHE_ENTRIES', '128')),
            stage_cache_ttls=tuple((category, int(get(f'STAGE_CACHE_{category.upper()}_TTL_SECONDS', '120')))
                                   for category in ('normalization', 'extraction', 'search', 'passage', 'checking')),
            analysis_cache_ttl_seconds=max(0, min(86400, int(get('ANALYSIS_CACHE_TTL_SECONDS', '900')))),
            job_capacity=int(get('ANALYSIS_JOB_CAPACITY', '4')),
            job_queue_limit=int(get('ANALYSIS_QUEUE_LIMIT', '32')),
            serper_api_key=get('SERPER_API_KEY', '').strip(),
            serper_api_keys=tuple(dict.fromkeys(
                key for key in (get(name, '').strip() for name in ('SERPER_API_KEY', *(f'SERPER_API_KEY{n}' for n in range(2, 10))))
                if key)),
            parallel_lookups=max(1, min(4, int(get('MAX_PARALLEL_LOOKUPS', '3')))),
            gemini_thinking_level=get('GEMINI_THINKING_LEVEL', '').strip().lower(),
            gemini_extraction_thinking_level=get('GEMINI_EXTRACTION_THINKING_LEVEL', '').strip().lower(),
            gemini_temperature=float(environ['GEMINI_TEMPERATURE']) if get('GEMINI_TEMPERATURE', '').strip() else None,
            gemini_seed=int(environ['GEMINI_SEED']) if get('GEMINI_SEED', '').strip() else None,
            gemini_max_output_tokens=max(1024, min(65536, int(get('GEMINI_MAX_OUTPUT_TOKENS', '16384')))),
            provider_timeout=max(2.0, min(90.0, float(get('PROVIDER_TIMEOUT_SECONDS', '18')))),
            max_request_bytes=max(1000,int(get('MAX_REQUEST_BYTES','100000'))),
            max_requests_per_minute=max(1,int(get('MAX_REQUESTS_PER_MINUTE','45'))),
            allowed_origins=tuple(dict.fromkeys([
                *(origin.strip() for origin in get('ALLOWED_ORIGINS', 'http://localhost:3000').split(',') if origin.strip()),
                *(origin for origin in (get('TIKTRUST_EXTENSION_ORIGIN', '').strip(),
                                        get('TIKTRUST_MEDIA_ORIGIN', '').strip())
                  if re.fullmatch(r'chrome-extension://[a-p]{32}', origin)),
            ])),
            bearer_token=get('SERVER_BEARER_TOKEN', '').strip(),
            extension_origin=get('TIKTRUST_EXTENSION_ORIGIN', '').strip(),
            trust_env=get('GEMINI_TRUST_ENV','true').lower() in {'true','yes','1','on'},
        )
        settings.model_for('ar')
        settings.model_for('en')
        return settings
