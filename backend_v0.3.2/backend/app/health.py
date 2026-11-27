"""Operational facts for /health: how services behaved recently, and whether a restart is pending."""
from __future__ import annotations

from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
import platform
from statistics import median
import time

from .build import backend_source
from .config import ENV_PATH
from .policy import required_sources

PAGE = Path(__file__).with_name('health.html')
WINDOW_SECONDS = 3600
# A call cancelled because a backup answered first, or still in flight, says nothing about the service.
NEUTRAL = {'cancelled', 'started', 'interrupted_unknown'}


def recent_calls(db, now=None) -> dict:
    """Per-service outcomes over the last hour. Error causes only, never request content."""
    now = now or time.time()
    services = {}
    for row in db.execute('SELECT provider,started,finished,outcome FROM provider_attempts WHERE started>? ORDER BY started',
                          (now - WINDOW_SECONDS,)):
        provider, started, finished, outcome = tuple(row)
        item = services.setdefault(provider, {'succeeded': 0, 'failed': 0, 'cancelled': 0, 'failures': {},
                                              'seconds': [], 'results': [], 'last_success': None})
        if outcome in NEUTRAL:
            item['cancelled'] += outcome == 'cancelled'
            continue
        good = outcome.startswith('http_2')
        item['results'].append('ok' if good else outcome)
        if good:
            item['succeeded'] += 1
            if finished:
                item['seconds'].append(finished - started)
                item['last_success'] = datetime.fromtimestamp(finished, timezone.utc).isoformat()
        else:
            item['failed'] += 1
            item['failures'][outcome] = item['failures'].get(outcome, 0) + 1
    for item in services.values():
        seconds = item.pop('seconds')
        item['median_seconds'] = round(median(seconds), 2) if seconds else None
        item['last_ten'] = item.pop('results')[-10:]
    return services


class Runtime:
    """Facts fixed at startup, compared with the files now on disk."""

    def __init__(self, settings):
        self.settings = settings
        self.started = time.time()
        self.source = backend_source()
        self.checked = 0.0
        self.pending = []

    def restart_needed(self) -> list[str]:
        if time.time() - self.checked > 10:  # the page polls; hashing the code every time is wasteful
            self.checked = time.time()
            self.pending = []
            if backend_source.__wrapped__() != self.source:
                self.pending.append('the code')
            try:
                if ENV_PATH.stat().st_mtime > self.started:
                    self.pending.append('.env')
            except OSError:
                pass
        return self.pending

    def snapshot(self) -> dict:
        settings = self.settings
        backups = [*settings.fallback_models(), *settings.fallback_models(checking=True)]
        base = settings.min_independent_web_sources
        return {
            'uptime_seconds': round(time.time() - self.started, 1), 'restart_needed': self.restart_needed(),
            'python': platform.python_version(), 'trafilatura': find_spec('trafilatura') is not None,
            'temperature': settings.gemini_temperature, 'hedge_seconds': settings.hedge_seconds,
            'backup_models': [{'provider': provider, 'model': model} for provider, model in dict.fromkeys(backups)],
            'required_sources': {
                'standard': required_sources(base, strictness=settings.strictness),
                'health': required_sources(base, strictness=settings.strictness, high_risk=not settings.crawl.hybrid)},
            'sources_per_claim': {
                'standard': settings.max_sources_per_claim,
                'health': settings.max_sources_per_claim if settings.crawl.hybrid else
                max(settings.max_sources_per_claim, settings.max_sources_per_health_claim)},
        }
