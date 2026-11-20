"""Local-only adapter: create one analyze request per available transcript in Claude export.

Usage:
  python scripts/from_export.py /path/to/tiktrust-export.json --out ./requests
Does not contact TikTok or send any data to an API.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def convert(records: list[dict], version: str = "0.2.0-draft") -> list[dict]:
    output = []
    for item in records:
        transcript = item.get("transcript")
        if not isinstance(transcript, dict) or not transcript.get("text"):
            continue
        video_id = str(item.get("video_id", ""))
        if not video_id.isdecimal() or len(video_id) < 8:
            continue
        metadata = item.get("metadata") or {}
        output.append({
            "contract_version": version,
            "request_id": f"export_{video_id}",
            "video_id": video_id,
            "transcript": {key: transcript[key] for key in ("text", "language", "source", "completeness")},
            "context": {"description": str(metadata.get("description") or "")[:4000]},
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
