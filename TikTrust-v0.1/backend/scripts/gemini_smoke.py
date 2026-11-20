"""Explicit live connectivity check. Makes one Gemini API call; requires GEMINI_API_KEY.
Run: python -m scripts.gemini_smoke
"""
import asyncio
import httpx
from app.config import Settings
from app.providers import LiveGemini, ProviderFailure

async def main():
    s=Settings.from_env()
    if not s.gemini_api_key:
        print('GEMINI_API_KEY is not configured; smoke test not run.')
        return
    try:
        async with httpx.AsyncClient(timeout=s.provider_timeout,trust_env=s.trust_env) as client:
            provider=LiveGemini(s,client)
            claims=await provider.extract('A study says regular walking reduces heart disease risk.', 'en', '', 2)
            print('Gemini extraction request succeeded. Extracted claims:', len(claims))
    except ProviderFailure as e:
        print('Gemini failed with safe diagnostic code:',e.code)

if __name__=='__main__': asyncio.run(main())
