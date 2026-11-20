"""Configuration for model routing and Serper search. Secrets remain backend-side."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import os
from dotenv import load_dotenv

@dataclass(frozen=True)
class Settings:
    database_path: str = str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')
    retry_delay_seconds: float = 20.0
    factcheck_reputable_sites: tuple[str, ...] = ('politifact.com', 'factcheck.org', 'fullfact.org', 'reuters.com', 'apnews.com', 'afp.com', 'factcheck.afp.com', 'misbar.com', 'fatabyyano.net')
    mode: str = "mock"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.1-flash-lite"
    arabic_provider: str = "gemini"
    arabic_model: str = ""
    english_provider: str = "gemini"
    english_model: str = ""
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

    @classmethod
    def from_env(cls):
        load_dotenv(Path(__file__).resolve().parents[1] / '.env', override=False)
        mode = os.getenv('TIKTRUST_MODE', 'mock').lower().strip()
        if mode not in {'mock', 'live'}: raise ValueError('TIKTRUST_MODE must be mock or live')
        settings = cls(
            mode=mode,
            database_path=os.getenv('ANALYSIS_DATABASE_PATH', str(Path(__file__).resolve().parents[1] / 'data' / 'analyses.sqlite3')),
            retry_delay_seconds=max(0, float(os.getenv('ANALYSIS_RETRY_DELAY_SECONDS', '20'))),
            factcheck_reputable_sites=tuple(x.strip().lower() for x in os.getenv('FACTCHECK_REPUTABLE_SITES', ','.join(cls.factcheck_reputable_sites)).split(',') if x.strip()),
            gemini_api_key=os.getenv('GEMINI_API_KEY', '').strip(),
            gemini_model=os.getenv('GEMINI_MODEL', 'gemini-3.1-flash-lite').strip(),
            arabic_provider=os.getenv('ARABIC_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            arabic_model=os.getenv('ARABIC_MODEL', '').strip(),
            english_provider=os.getenv('ENGLISH_MODEL_PROVIDER', 'gemini').strip().lower() or 'gemini',
            english_model=os.getenv('ENGLISH_MODEL', '').strip(),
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
