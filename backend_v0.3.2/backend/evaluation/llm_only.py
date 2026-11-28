"""Ablation baseline: the same Gemini model judges each transcript with no search, no pages and no policy.

Comparing this run with the full pipeline on the same frozen videos shows what the verification
architecture adds beyond the model itself.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx

from .annotations import DECISIVE_BADGES, AnnotationDataset, fingerprint
from .runs import ErrorEvent, PredictionRun, VideoPrediction, common_input

PROMPT = """You are a fact-checker. Using only your own knowledge (no search), judge this TikTok transcript.
Answer "trusted" if every central factual claim is correct, "misinformation" if a central factual claim is false,
"misleading" if the claims are correct but a conclusion the speaker states outright is wrong, and "none" if you
cannot tell or the video makes no checkable factual claim. Return JSON: {"badge": "..."}

TRANSCRIPT:
"""


def classify(text: str, model: str, api_key: str, client: httpx.Client) -> str:
    body = {'contents': [{'role': 'user', 'parts': [{'text': PROMPT + text}]}],
            'generationConfig': {'temperature': 0, 'responseMimeType': 'application/json'}}
    response = client.post(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                           json=body, headers={'x-goog-api-key': api_key})
    response.raise_for_status()
    raw = response.json()['candidates'][0]['content']['parts'][0]['text']
    badge = json.loads(raw).get('badge')
    return badge if badge in DECISIVE_BADGES or badge == 'none' else 'none'


def capture_llm_only(dataset: AnnotationDataset, model: str, api_key: str, client: httpx.Client) -> PredictionRun:
    if not api_key:
        raise ValueError('set GEMINI_API_KEY for the LLM-only baseline')
    started = datetime.now(timezone.utc)
    videos = []
    for video in dataset.videos:
        digest = fingerprint(common_input(dataset, video))
        try:
            badge = classify(video.transcript.text, model, api_key, client)
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            code = f'http_{exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else 'llm_only_failed'
            videos.append(VideoPrediction(video_id=video.video_id, input_sha256=digest, status='failed',
                                          errors=[ErrorEvent(category='provider', stage='llm_only', code=code)]))
            continue
        decisive = badge if badge in DECISIVE_BADGES else None
        videos.append(VideoPrediction(video_id=video.video_id, input_sha256=digest, status='completed',
                                      verdict=decisive or 'unassessed', badge=decisive,
                                      policy_version=f'llm-only:{model}'))
    return PredictionRun(schema_version='1', checker='llm_only', backend_mode='live',
                         dataset_sha256=fingerprint(dataset), started_at=started,
                         finished_at=datetime.now(timezone.utc), videos=videos)
