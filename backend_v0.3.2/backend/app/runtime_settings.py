"""Allowlisted edits to the backend's startup profile."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from hmac import compare_digest
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import re
from secrets import token_hex
from tempfile import NamedTemporaryFile

from dotenv.parser import parse_stream
from dotenv.variables import parse_variables

from .config import ENV_PATH, STARTUP_ENV, Settings


@dataclass(frozen=True)
class Field:
    label: str
    attribute: str
    kind: str
    recommended: object = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple = ()
    unit: str = ''
    min_from: str | None = None
    max_from: str | None = None


def number(label, attribute, recommended, minimum, maximum, *, unit='', decimal=False, min_from=None, max_from=None):
    return Field(label, attribute, 'decimal' if decimal else 'integer', recommended, minimum, maximum,
                 unit=unit, min_from=min_from, max_from=max_from)


def toggle(label, attribute, recommended):
    return Field(label, attribute, 'boolean', recommended)


GROUPS = {
    'Scheduling and providers': {
        'ANALYSIS_JOB_CAPACITY': number('Concurrent analyses', 'job_capacity', 2, 1, 16, max_from='ANALYSIS_QUEUE_LIMIT'),
        'ANALYSIS_QUEUE_LIMIT': number('Total queue capacity', 'job_queue_limit', 32, 1, 256, min_from='ANALYSIS_JOB_CAPACITY'),
        'ANALYSIS_RETRY_DELAY_SECONDS': number('Analysis retry delay', 'retry_delay_seconds', 10, 0, 90, unit='seconds', decimal=True),
        'PROVIDER_TIMEOUT_SECONDS': number('Provider timeout', 'provider_timeout', 18, 2, 90, unit='seconds', decimal=True),
        'MAX_REQUESTS_PER_MINUTE': number('Backend request limit', 'max_requests_per_minute', 45, 1, 600, unit='requests/min'),
        'MAX_PARALLEL_LOOKUPS': number('Parallel lookups per analysis', 'parallel_lookups', 3, 1, 4),
    },
    'Model budgets': {
        **{f'{name}_{key}': number(f'{label} {description}', f'{name.lower()}_limits.{attribute}', recommended,
                                   low, high, unit=unit, decimal=decimal)
           for name, label in (('EXTRACTION', 'Extraction'), ('CHECKING', 'Checking'))
           for key, description, attribute, recommended, low, high, unit, decimal in (
               ('REQUESTS_PER_MINUTE', 'request limit', 'requests_per_minute', 45, 1, 600, 'requests/min', False),
               ('MAX_ATTEMPTS', 'attempts', 'max_attempts', 2, 1, 3, '', False),
               ('RETRY_BACKOFF_SECONDS', 'retry backoff', 'retry_backoff_seconds', 1, 0, 60, 'seconds', True),
           )},
        'GEMINI_MAX_OUTPUT_TOKENS': number('Gemini output limit', 'gemini_max_output_tokens', 8192, 1024, 65536, unit='tokens'),
        'GEMINI_THINKING_LEVEL': Field('Gemini thinking level', 'gemini_thinking_level', 'choice', '',
                                       choices=('', 'minimal', 'low', 'medium', 'high')),
    },
    'Analysis profile': {
        'TIKTRUST_MODE': Field('Backend mode', 'mode', 'choice', choices=('live', 'mock')),
        'CHECKING_MODE': Field('Evidence checking mode', 'checking_mode', 'choice', choices=('passage', 'baseline')),
        'EVIDENCE_MODE': Field('Counted evidence', 'evidence_mode', 'choice', 'snippet_allowed',
                               choices=('snippet_allowed', 'passage_only')),
        'MAIN_CLAIM_CAP': number('Main claims a badge depends on (0 = all central)', 'main_claim_cap', 2, 0, 5),
        'POLICY_MODE': Field('Verdict decided by', 'policy_mode', 'choice', 'strict', choices=('strict', 'model')),
        'STRICTNESS': Field('Verdict strictness', 'strictness', 'choice', 'standard', choices=('standard', 'strict')),
        'GEMINI_MODEL': Field('Default Gemini model', 'gemini_model', 'model', Settings.gemini_model),
        'ARABIC_MODEL': Field('Arabic model override', 'arabic_model', 'model', ''),
        'ENGLISH_MODEL': Field('English model override', 'english_model', 'model', ''),
        'CHECKING_MODEL': Field('Checking model override', 'checking_model', 'model', ''),
        'GROQ_CHECKING_MODEL': Field('Second Groq checking model', 'groq_checking_model', 'model', ''),
        'MISTRAL_CHECKING_MODEL': Field('Mistral checking backup', 'mistral_checking_model', 'model', ''),
    },
    'Evidence retrieval': {
        'CRAWL_ENABLED': toggle('Fetch source pages', 'crawl.enabled', True),
        'RETRIEVAL_MODE': Field('Page retrieval', 'retrieval_mode', 'choice', 'hybrid', choices=('pages', 'hybrid')),
        'CRAWL_EXTRACTOR': Field('HTML extractor', 'crawl.extractor', 'choice', 'auto', choices=('auto', 'trafilatura', 'crawl4ai')),
        'CRAWL_REFORMULATION_ENABLED': toggle('Reformulate search queries', 'crawl.reformulation_enabled', True),
        'OPEN_APIS_ENABLED': toggle('Use Wikipedia / PubMed / Europe PMC interfaces', 'crawl.open_apis_enabled', True),
        'WAYBACK_ENABLED': toggle('Wayback Machine copy for claims without a date', 'crawl.wayback_enabled', True),
        'JINA_READER_ENABLED': toggle('Jina Reader as the last page fallback', 'crawl.jina_enabled', True),
        'BILINGUAL_SEARCH_ENABLED': toggle('Search general claims in Arabic and English', 'bilingual_search_enabled', True),
        'SEARCH_PARTS_ENABLED': toggle('Search each fact of a compound claim separately', 'search_parts_enabled', False),
        'SCHOLAR_ENABLED': toggle('Google Scholar for health/science claims', 'scholar_enabled', True),
        'CRAWL_PDF_ENABLED': toggle('Extract text from PDFs', 'crawl.pdf_enabled', True),
        'CRAWL_PAGES_PER_CLAIM': number('Pages per claim', 'crawl.pages_per_claim', 2, 1, 3),
        'CRAWL_CONCURRENCY': number('Concurrent page requests', 'crawl.concurrency', 4, 1, 8),
        'CRAWL_TIMEOUT_SECONDS': number('Page timeout', 'crawl.timeout_seconds', 5, .1, 30, unit='seconds', decimal=True),
        'CRAWL_STAGE_BUDGET_SECONDS': number('Retrieval stage budget', 'crawl.stage_budget_seconds', 20, .1, 30, unit='seconds', decimal=True),
        'CRAWL_MAX_BYTES': number('Document size limit', 'crawl.max_bytes', 524288, 1024, 2097152, unit='bytes'),
        'CRAWL_MAX_REDIRECTS': number('Redirect limit', 'crawl.max_redirects', 3, 0, 5),
        'CRAWL_PASSAGE_CHARS': number('Evidence excerpt per page', 'crawl.passage_chars', 900, 512, 8000, unit='characters'),
        'GOOGLE_FACTCHECK_ENABLED': Field('Published fact-check lookup', 'factcheck_enabled', 'choice', 'auto',
                                          choices=('auto', 'true', 'false')),
    },
    'Caching': {
        'ANALYSIS_CACHE_ENABLED': toggle('Cache completed analyses', 'analysis_cache_enabled', True),
        'ANALYSIS_CACHE_TTL_SECONDS': number('Analysis cache lifetime', 'analysis_cache_ttl_seconds', 900, 0, 86400, unit='seconds'),
        'CRAWL_CACHE_ENTRIES': number('Document cache capacity', 'crawl.cache_entries', 64, 0, 256, unit='entries'),
        'CRAWL_CACHE_TTL_SECONDS': number('Document cache lifetime', 'crawl.cache_ttl_seconds', 300, 0, 3600, unit='seconds'),
        'CRAWL_NEGATIVE_TTL_SECONDS': number('Failed document cache lifetime', 'crawl.negative_ttl_seconds', 60, 0, 600, unit='seconds'),
        'STAGE_CACHE_CATEGORIES': Field('Stages to cache', 'stage_cache_categories', 'multiple', ('normalization', 'passage'),
                                        choices=('normalization', 'extraction', 'search', 'passage', 'checking')),
        'STAGE_CACHE_ENTRIES': number('Stage cache capacity', 'stage_cache_entries', 128, 1, 512, unit='entries'),
        **{f'STAGE_CACHE_{name.upper()}_TTL_SECONDS': number(f'{name.title()} cache lifetime', f'stage_cache_ttls.{name}', 120, 0, 3600, unit='seconds')
           for name in ('normalization', 'extraction', 'search', 'passage', 'checking')},
    },
    'Provider keys': {
        'GEMINI_API_KEY': Field('Gemini shared key', 'gemini_api_key', 'secret'),
        'GEMINI_CLAIMS_API_KEY': Field('Gemini extraction key', 'gemini_claims_api_key', 'secret'),
        'GEMINI_CHECKING_API_KEY': Field('Gemini checking key', 'gemini_checking_api_key', 'secret'),
        'SERPER_API_KEY': Field('Serper key', 'serper_api_key', 'secret'),
        'GOOGLE_FACTCHECK_API_KEY': Field('Google Fact Check key', 'google_factcheck_api_key', 'secret'),
    },
}
FIELDS = {key: field for group in GROUPS.values() for key, field in group.items()}
PRESETS = (
    {'name': 'Light browsing', 'description': 'One analysis at a time for occasional checks.',
     'values': {'ANALYSIS_JOB_CAPACITY': 1, 'ANALYSIS_QUEUE_LIMIT': 8, 'CRAWL_CONCURRENCY': 2, 'MAX_PARALLEL_LOOKUPS': 2}},
    {'name': 'Balanced', 'description': 'The recommended starting point for everyday browsing.',
     'values': {'ANALYSIS_JOB_CAPACITY': 2, 'ANALYSIS_QUEUE_LIMIT': 32, 'CRAWL_CONCURRENCY': 4, 'MAX_PARALLEL_LOOKUPS': 3}},
    {'name': 'Busy queue', 'description': 'More room for bursts. Use when your provider quota can support it.',
     'values': {'ANALYSIS_JOB_CAPACITY': 6, 'ANALYSIS_QUEUE_LIMIT': 64, 'CRAWL_CONCURRENCY': 6, 'MAX_PARALLEL_LOOKUPS': 3}},
)


def field_value(settings, key):
    root, _, child = FIELDS[key].attribute.partition('.')
    value = getattr(settings, root)
    if child:
        value = dict(value).get(child, FIELDS[key].recommended) if root == 'stage_cache_ttls' else getattr(value, child)
    if key == 'GOOGLE_FACTCHECK_ENABLED':
        return 'auto' if value is None else str(value).lower()
    if FIELDS[key].kind == 'multiple':
        return tuple(choice for choice in FIELDS[key].choices if choice in value)
    return value


def encode(field, value):
    if field.kind == 'boolean' and type(value) is bool:
        return str(value).lower()
    if field.kind in {'decimal', 'integer'}:
        valid = type(value) is int or (field.kind == 'decimal' and type(value) is float)
        if valid and field.minimum <= value <= field.maximum:
            return str(value)
        raise ValueError(f'Enter a value from {field.minimum} to {field.maximum}.')
    if field.kind == 'choice' and value in field.choices:
        return value
    if field.kind == 'model' and isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:/-]{0,180}', value):
        if value or field.attribute != 'gemini_model':
            return value
        raise ValueError('Enter a default Gemini model ID.')
    if field.kind == 'multiple' and isinstance(value, list) and all(item in field.choices for item in value):
        return ','.join(item for item in field.choices if item in value)
    if field.kind == 'secret' and isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._~+/-]{8,256}={0,2}', value):
        return value
    raise ValueError('Enter a valid value.')


def projected_settings(content, overrides):
    values = {}
    for entry in parse_stream(StringIO(content)):
        if entry.key is not None and entry.value is not None:
            scope = values | overrides
            values[entry.key] = ''.join(part.resolve(scope) for part in parse_variables(entry.value))
    return Settings.from_env(values | overrides)


class RuntimeEditor:
    def __init__(self, active, path=ENV_PATH, overrides=None):
        self.active = active
        self.path = Path(path)
        self.overrides = STARTUP_ENV if overrides is None else overrides
        self.revision_salt = token_hex(32)

    def read(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return b''

    def revision(self, profile):
        return sha256(self.revision_salt.encode() + profile).hexdigest()

    def view(self, profile):
        saved = projected_settings(profile.decode('utf-8-sig'), self.overrides)
        groups = {}
        pending = False
        for group, fields in GROUPS.items():
            rows = []
            for key, field in fields.items():
                current, next_value = (field_value(config, key) for config in (self.active, saved))
                changed = current != next_value
                pending |= changed
                item = {'key': key, **asdict(field), 'locked': key in self.overrides, 'pending': changed}
                del item['attribute']
                if field.kind == 'secret':
                    item['configured'] = bool(next_value)
                else:
                    item.update(value=next_value, active=current)
                rows.append(item)
            groups[group] = rows
        return {'revision': self.revision(profile), 'pending_restart': pending, 'groups': groups, 'presets': PRESETS}

    def save(self, profile, updates):
        original = profile.decode('utf-8-sig')
        encoded, errors = {}, {}
        for key, value in updates.items():
            if key not in FIELDS:
                errors['profile'] = 'Only fields shown in the dashboard can be saved.'
            elif key in self.overrides:
                errors[key] = 'The process environment controls this setting.'
            else:
                try:
                    encoded[key] = encode(FIELDS[key], value)
                except ValueError as error:
                    errors[key] = str(error)
        if errors or not encoded:
            return profile, errors
        newline = '\r\n' if '\r\n' in original else '\n'
        remaining = encoded.copy()
        entries = list(parse_stream(StringIO(original)))
        last = {entry.key: index for index, entry in enumerate(entries) if entry.key in encoded}
        parts = []
        for index, entry in enumerate(entries):
            if last.get(entry.key) == index:
                value = remaining.pop(entry.key)
                leading = re.match(r'[\r\n]*', entry.original.string).group()
                parts.append(f"{leading}{entry.key}='{value}'{newline}")
            else:
                parts.append(entry.original.string)
        candidate = ''.join(parts)
        if remaining:
            if candidate and not candidate.endswith(('\r', '\n')):
                candidate += newline
            candidate += ''.join(f"{key}='{value}'{newline}" for key, value in remaining.items())
        try:
            next_settings = projected_settings(candidate, self.overrides)
        except (ValueError, KeyError, OSError):
            return None, {'profile': 'Check related settings. Queue capacity must cover concurrent analyses, and enabled fact checks require a key.'}
        if next_settings.crawl_active:
            crawler = next_settings.crawl
            html_ready = (crawler.extractor in {'auto', 'trafilatura'} and find_spec('trafilatura')) or (
                crawler.extractor in {'auto', 'crawl4ai'} and find_spec('crawl4ai'))
            if not html_ready or not find_spec('lxml'):
                return None, {'CRAWL_EXTRACTOR': 'Install the optional HTML dependencies before enabling this extractor.'}
            if crawler.pdf_enabled and not find_spec('pypdf'):
                return None, {'CRAWL_PDF_ENABLED': 'Install the optional PDF dependencies before enabling PDF extraction.'}
        new_profile = candidate.encode('utf-8-sig' if profile.startswith(b'\xef\xbb\xbf') else 'utf-8')
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.path.parent, prefix='.env.', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(new_profile)
            if self.read() != profile:
                return None, {'profile': 'The startup profile changed. Reload it before saving.'}
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return new_profile, {}
