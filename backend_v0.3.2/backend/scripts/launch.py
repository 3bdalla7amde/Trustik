"""Validate or launch this exact v0.5 backend."""
import argparse
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys

def available(package):
    spec = find_spec(package)
    return bool(spec and spec.origin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--media', action='store_true', help='install optional OCR and speech dependencies')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.install:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-r', str(root / 'requirements.txt')], check=True, cwd=root)
    from app.config import Settings
    settings = Settings.from_env()
    if args.install:
        files = []
        if settings.crawl_active:
            files.append('requirements-crawl.txt')
            if settings.crawl.pdf_enabled:
                files.append('requirements-pdf.txt')
        if args.media:
            files.append('requirements-media.txt')
        command = [sys.executable, '-m', 'pip', 'install', *(item for file in files for item in ('-r', str(root / file)))]
        if files:
            subprocess.run(command, check=True, cwd=root)
    dependencies = {'fastapi', 'uvicorn', 'httpx'}
    if settings.crawl_active:
        dependencies.add('lxml')
        if settings.crawl.extractor == 'crawl4ai':
            dependencies.add('crawl4ai')
        elif settings.crawl.extractor == 'trafilatura' or not available('crawl4ai'):
            dependencies.add('trafilatura')
        if settings.crawl.pdf_enabled:
            dependencies.add('pypdf')
    missing = sorted(name for name in dependencies if not available(name))
    if missing:
        parser.exit(2, 'Missing runtime dependencies: ' + ', '.join(missing) + '. Run Start-TikTrust.ps1 -Install.\n')
    if args.check:
        from app.build import build_identity
        print(json.dumps({
            'build': build_identity(settings),
            'mode': settings.mode, 'checking': settings.checking_mode, 'policy': settings.policy_mode,
            'source_verification': settings.source_verification_enabled, 'fallback_configured': bool(settings.fallback_provider),
            'gemini_extraction_key_configured': bool(settings.gemini_key_for()),
            'gemini_checking_key_configured': bool(settings.gemini_key_for(checking=True)),
            'serper_key_configured': bool(settings.serper_api_key), 'factcheck': settings.factcheck_active,
            'crawl': settings.crawl_active, 'extractor': settings.crawl.extractor,
            'reformulation': settings.crawl_active and settings.crawl.reformulation_enabled,
            'html_parsers': [name for name in ('trafilatura', 'crawl4ai') if available(name)],
            'pdf': settings.crawl_active and settings.crawl.pdf_enabled,
            'queue': [settings.job_capacity, settings.job_queue_limit],
            'stage_caches': list(settings.stage_cache_categories), 'analysis_cache': settings.analysis_cache_enabled,
            'document_cache_entries': settings.crawl.cache_entries, 'authentication_required': bool(settings.bearer_token),
        }, indent=2))
        return
    import uvicorn
    uvicorn.run('app.main:app', host='127.0.0.1', port=args.port, proxy_headers=False, access_log=False)


if __name__ == '__main__':
    main()
