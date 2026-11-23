"""Configuration for model routing and Serper search. Secrets remain backend-side."""
from __future__ import annotations
from dataclasses import dataclass
import math
from pathlib import Path
import os
from dotenv import load_dotenv

from .sources import SourceRegistry, default_registry


MAX_CRAWL_STAGE_SECONDS = 5.0


@dataclass(frozen=True)
class CrawlSettings:
    enabled: bool = False
    pages_per_claim: int = 3
    timeout_seconds: float = 5.0
    stage_budget_seconds: float = MAX_CRAWL_STAGE_SECONDS
    max_bytes: int = 524_288
    concurrency: int = 4
    max_redirects: int = 3
    passage_chars: int = 2_500
    cache_entries: int = 64
    cache_ttl_seconds: int = 300
    extractor: str = 'auto'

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
    def from_env(cls):
        return cls(
            extractor=os.getenv('CRAWL_EXTRACTOR', cls.extractor).strip().lower(),
            enabled=os.getenv('CRAWL_ENABLED', 'false').strip().lower() in {'true', 'yes', '1', 'on'},
            pages_per_claim=int(os.getenv('CRAWL_PAGES_PER_CLAIM', str(cls.pages_per_claim))),
            timeout_seconds=float(os.getenv('CRAWL_TIMEOUT_SECONDS', str(cls.timeout_seconds))),
            stage_budget_seconds=float(os.getenv('CRAWL_STAGE_BUDGET_SECONDS', str(cls.stage_budget_seconds))),
            max_bytes=int(os.getenv('CRAWL_MAX_BYTES', str(cls.max_bytes))),
            concurrency=int(os.getenv('CRAWL_CONCURRENCY', str(cls.concurrency))),
            max_redirects=int(os.getenv('CRAWL_MAX_REDIRECTS', str(cls.max_redirects))),
            passage_chars=int(os.getenv('CRAWL_PASSAGE_CHARS', str(cls.passage_chars))),
            cache_entries=int(os.getenv('CRAWL_CACHE_ENTRIES', str(cls.cache_entries))),
            cache_ttl_seconds=int(os.getenv('CRAWL_CACHE_TTL_SECONDS', str(cls.cache_ttl_seconds))),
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
    def from_env(cls, prefix):
        return cls(
            requests_per_minute=int(os.getenv(f'{prefix}_REQUESTS_PER_MINUTE', str(cls.requests_per_minute))),
            max_attempts=int(os.getenv(f'{prefix}_MAX_ATTEMPTS', str(cls.max_attempts))),
            retry_backoff_seconds=float(os.getenv(f'{prefix}_RETRY_BACKOFF_SECONDS', str(cls.retry_backoff_seconds))),
        )


@dataclass(frozen=True)
class Settings:
    database_path: str = str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')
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
    extraction_limits: ModelStageLimits = ModelStageLimits()
    checking_limits: ModelStageLimits = ModelStageLimits()
    source_registry: SourceRegistry | None = None
    source_verification_enabled: bool = True
    crawl: CrawlSettings = CrawlSettings()
    groq_api_key: str = ""
    nvidia_api_key: str = ""
    google_factcheck_api_key: str = ""
    serper_api_key: str = ""
    parallel_lookups: int = 3
    gemini_thinking_level: str = ""   # optional: minimal|low|medium|high (Gemini 3); empty = model default
    gemini_temperature: float | None = None  # optional; Google recommends leaving Gemini 3 at its default
    gemini_max_output_tokens: int = 8192
    provider_timeout: float = 18.0
    max_request_bytes: int = 100000
    max_requests_per_minute: int = 45
    allowed_origins: tuple[str, ...] = ("http://localhost:3000",)
    bearer_token: str = ""
    trust_env: bool = True
    policy_mode: str = 'strict'
    gemini_claims_api_key: str = ""
    gemini_checking_api_key: str = ""

    def __post_init__(self):
        if self.policy_mode not in {'strict', 'model'}:
            raise ValueError('POLICY_MODE must be strict or model')
        if self.min_independent_web_sources < 2:
            raise ValueError('MIN_INDEPENDENT_WEB_SOURCES must be at least 2')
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
        if provider not in {'gemini', 'groq', 'nvidia'}:
            raise ValueError(f'Unsupported model provider for {route}')
        if provider == 'gemini':
            return provider, model or self.gemini_model
        if not model:
            raise ValueError(f'Model ID required for {route} with {provider}')
        return provider, model

    def checking_model_for(self, route: str) -> tuple[str, str]:
        extraction_provider, extraction_model = self.model_for(route)
        provider = self.checking_provider or extraction_provider
        if provider not in {'gemini', 'groq', 'nvidia'}:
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

    def gemini_key_for(self, *, checking: bool = False) -> str:
        stage_key = self.gemini_checking_api_key if checking else self.gemini_claims_api_key
        return stage_key or self.gemini_api_key

    @property
    def crawl_active(self) -> bool:
        return self.crawl.enabled and self.checking_mode == 'passage' and self.mode == 'live'

    @classmethod
    def from_env(cls):
        load_dotenv(Path(__file__).resolve().parents[1] / '.env', override=False)
        mode = os.getenv('TIKTRUST_MODE', 'mock').lower().strip()
        if mode not in {'mock', 'live'}: raise ValueError('TIKTRUST_MODE must be mock or live')
        checking_mode = os.getenv('CHECKING_MODE', 'baseline').strip().lower()
        registry_file = os.getenv('SOURCE_REGISTRY_FILE', '').strip()
        registry = None
        if registry_file and checking_mode == 'passage':
            path = Path(__file__).resolve().parents[1] / registry_file
            registry = SourceRegistry.model_validate_json(path.read_text(encoding='utf-8-sig'))
        settings = cls(
            mode=mode,
            database_path=os.getenv('ANALYSIS_DATABASE_PATH', str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')),
            event_log_path=os.getenv("TIKTRUST_LOG_PATH", str(Path(__file__).resolve().parents[1] / "data" / "backend.jsonl")),
            retry_delay_seconds=max(0, float(os.getenv('ANALYSIS_RETRY_DELAY_SECONDS', '10'))),
            factcheck_reputable_sites=tuple(x.strip().lower() for x in os.getenv('FACTCHECK_REPUTABLE_SITES', ','.join(cls.factcheck_reputable_sites)).split(',') if x.strip()),
            min_independent_web_sources=int(os.getenv('MIN_INDEPENDENT_WEB_SOURCES', str(cls.min_independent_web_sources))),
            gemini_api_key=os.getenv('GEMINI_API_KEY', '').strip(),
            gemini_claims_api_key=os.getenv('GEMINI_CLAIMS_API_KEY', '').strip(),
            gemini_checking_api_key=os.getenv('GEMINI_CHECKING_API_KEY', '').strip(),
            gemini_model=os.getenv('GEMINI_MODEL', 'gemini-3.1-flash-lite').strip(),
            arabic_provider=os.getenv('ARABIC_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            arabic_model=os.getenv('ARABIC_MODEL', '').strip(),
            english_provider=os.getenv('ENGLISH_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            english_model=os.getenv('ENGLISH_MODEL', '').strip(),
            checking_mode=checking_mode,
            policy_mode=os.getenv('POLICY_MODE', 'strict').strip().lower(),
            checking_provider=os.getenv('CHECKING_MODEL_PROVIDER', '').strip().lower(),
            checking_model=os.getenv('CHECKING_MODEL', '').strip(),
            extraction_limits=ModelStageLimits.from_env('EXTRACTION'),
            checking_limits=ModelStageLimits.from_env('CHECKING'),
            source_registry=registry,
            source_verification_enabled=os.getenv('SOURCE_VERIFICATION_ENABLED', 'true').strip().lower() != 'false',
            crawl=CrawlSettings.from_env(),
            groq_api_key=os.getenv('GROQ_API_KEY', '').strip(),
            nvidia_api_key=os.getenv('NVIDIA_API_KEY', '').strip(),
            google_factcheck_api_key=os.getenv('GOOGLE_FACTCHECK_API_KEY', '').strip(),
            serper_api_key=os.getenv('SERPER_API_KEY', '').strip(),
            parallel_lookups=max(1, min(4, int(os.getenv('MAX_PARALLEL_LOOKUPS', '3')))),
            gemini_thinking_level=os.getenv('GEMINI_THINKING_LEVEL', '').strip().lower(),
            gemini_temperature=float(os.environ['GEMINI_TEMPERATURE']) if os.getenv('GEMINI_TEMPERATURE', '').strip() else None,
            gemini_max_output_tokens=max(1024, min(65536, int(os.getenv('GEMINI_MAX_OUTPUT_TOKENS', '8192')))),
            provider_timeout=max(2.0, min(90.0, float(os.getenv('PROVIDER_TIMEOUT_SECONDS', '18')))),
            max_request_bytes=max(1000,int(os.getenv('MAX_REQUEST_BYTES','100000'))),
            max_requests_per_minute=max(1,int(os.getenv('MAX_REQUESTS_PER_MINUTE','45'))),
            allowed_origins=tuple(s.strip() for s in os.getenv('ALLOWED_ORIGINS','http://localhost:3000').split(',') if s.strip()),
            bearer_token=os.getenv('SERVER_BEARER_TOKEN', '').strip(),
            trust_env=os.getenv('GEMINI_TRUST_ENV','true').lower() in {'true','yes','1','on'},
        )
        settings.model_for('ar')
        settings.model_for('en')
        return settings
