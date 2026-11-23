"""Local-only adapter: create one analyze request per available transcript in Claude export.

Usage:
  python scripts/from_export.py /path/to/tiktrust-export.json --out ./requests
Does not contact TikTok or send any data to an API.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time


def convert(records: list[dict], version: str = "0.3.0-draft") -> list[dict]:
    output = []
    now = int(time.time())
    for item in records:
        transcript = item.get("transcript")
        if not isinstance(transcript, dict) or not isinstance(transcript.get("text"), str) or not transcript["text"].strip():
            continue
        video_id = str(item.get("video_id", ""))
        if not video_id.isdecimal() or len(video_id) < 8:
            continue
        metadata = item.get("metadata") or {}
        context = {"description": str(metadata.get("description") or "")[:4000]}
        if version == "0.3.0-draft":
            for key in ("published_at", "create_time"):
                published_at = metadata.get(key)
                if type(published_at) is int and 1 <= published_at <= now:
                    context["published_at_unix"] = published_at
                    break
        text = transcript["text"]
        completeness = transcript.get("completeness")
        if completeness not in ("complete", "truncated", "unknown"):
            completeness = "unknown"
        if len(text) > 20000:
            text, completeness = text[:20000], "truncated"
        output.append({
            "contract_version": version,
            "request_id": f"export_{video_id}",
            "video_id": video_id,
            "transcript": {"text": text, "language": transcript["language"], "source": transcript["source"],
                           "completeness": completeness},
            "context": context,
            "options": {"max_claims": 5, "deadline_ms": 16000},
        })
    return output


def main():
    p = argparse.ArgumentParser()
    p.add_argument("export", type=Path)
    p.add_argument("--out", type=Path, default=Path("requests"))
    args = p.parse_args()
    records = json.loads(args.export.read_text(encoding="utf-8"))
    args.out.mkdir(parents=True, exist_ok=True)
    output = convert(records)
    for i, request in enumerate(output, 1):
        (args.out / f"request-{i:03d}.json").write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Prepared {len(output)} per-video requests from {len(records)} records. No requests were sent.")


if __name__ == "__main__":
    main()
