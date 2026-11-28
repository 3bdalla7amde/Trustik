"""Public build identity. The fingerprint excludes credentials and local paths."""
from dataclasses import asdict
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .models import VERSION
from .policy import PASSAGE_RULE_VERSION, RULE_VERSION
from .providers import PASSAGE_PROMPT_VERSION, PROMPT_VERSION


@lru_cache(maxsize=1)
def backend_source():
    root = Path(__file__).resolve().parent
    digest = sha256()
    for path in sorted(root.rglob('*.py')):
        source = path.read_bytes().replace(b'\r\n', b'\n')
        digest.update(path.relative_to(root).as_posix().encode() + b'\0' + sha256(source).digest())
    return digest.hexdigest()


def build_identity(settings):
    options = {
        'mode': settings.mode,
        'extraction_routes': [settings.model_for(route) for route in ('ar', 'en')],
        'checking_routes': [settings.checking_model_for(route) for route in ('ar', 'en')]
        if settings.checking_mode == 'passage' else [],
        'fallback': [settings.fallback_models(), settings.fallback_models(checking=True)],
        'checking_mode': settings.checking_mode, 'policy_mode': settings.policy_mode,
        'crawl': asdict(settings.crawl), 'factcheck': settings.factcheck_active,
        'source_verification': settings.source_verification_enabled,
        'source_registry': settings.passage_source_registry().model_dump(mode='json') if settings.checking_mode == 'passage' else None,
        'minimum_sources': settings.min_independent_web_sources,
        'bilingual_search': settings.bilingual_search_enabled, 'search_parts': settings.search_parts_enabled,
        'trusted_reviews': settings.factcheck_reputable_sites, 'parallel_lookups': settings.parallel_lookups,
        'provider_timeout': settings.provider_timeout, 'retry_delay': settings.retry_delay_seconds,
        'extraction_limits': asdict(settings.extraction_limits), 'checking_limits': asdict(settings.checking_limits),
        'temperature': settings.gemini_temperature, 'thinking': settings.gemini_thinking_level,
        'output_limit': settings.gemini_max_output_tokens,
        'caches': [settings.analysis_cache_enabled, settings.analysis_cache_ttl_seconds, settings.stage_cache_categories,
                   settings.stage_cache_entries, settings.stage_cache_ttls],
        'scheduler': [settings.job_capacity, settings.job_queue_limit],
    }
    revision = os.getenv('TIKTRUST_SOURCE_REVISION', '')
    return {
        'research_build': 'v0.5', 'backend_version': '0.1.1', 'wire_version': VERSION,
        'prompts': {'extraction': PROMPT_VERSION, 'passage': PASSAGE_PROMPT_VERSION},
        'policy': PASSAGE_RULE_VERSION if settings.checking_mode == 'passage' else RULE_VERSION,
        'policy_mode': settings.policy_mode, 'backend_source_sha256': backend_source(),
        'source_revision': revision if re.fullmatch(r'[0-9a-f]{7,64}', revision) else None,
        'configuration_sha256': sha256(json.dumps(options, sort_keys=True).encode()).hexdigest(),
    }
