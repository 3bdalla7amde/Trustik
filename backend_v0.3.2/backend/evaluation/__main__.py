"""Validate annotations, collect predictions, and score frozen human-reviewed cohorts."""
from __future__ import annotations

import argparse
import os
import json
import sys
from pathlib import Path

import httpx
from pydantic import BaseModel, ValidationError

from .annotations import AnnotationDataset, fingerprint, load_annotations, read_json
from .metrics import Alignments, alignment_template, score
from .runs import WIRE_VERSIONS, PredictionRun, capture


def _json_output(result, path: Path | None = None) -> None:
    if isinstance(result, BaseModel):
        result = result.model_dump(mode="json")
    content = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if path is None:
        print(content, end="")
    else:
        with path.open("x", encoding="utf-8") as file:
            file.write(content)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("schema", help="print the JSON Schema for completed annotations")
    validate = commands.add_parser("validate", help="validate a completed annotation file")
    validate.add_argument("annotations", type=Path)
    collect = commands.add_parser("capture", help="submit the frozen inputs to one running checker")
    collect.add_argument("annotations", type=Path)
    collect.add_argument("--checker", choices=list(WIRE_VERSIONS), required=True)
    collect.add_argument("--endpoint", required=True, help="base URL of the checker backend")
    collect.add_argument("--out", type=Path, required=True)
    collect.add_argument("--timeout", type=float, help="HTTP timeout in seconds per video")
    llm = commands.add_parser("llm-only", help="ablation: the same Gemini model alone, no search or policy")
    llm.add_argument("annotations", type=Path)
    llm.add_argument("--model", default=os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite"))
    llm.add_argument("--out", type=Path, required=True)
    align = commands.add_parser("align-template", help="prepare a blank claim alignment file for one run")
    align.add_argument("annotations", type=Path)
    align.add_argument("predictions", type=Path)
    align.add_argument("--out", type=Path, required=True)
    report = commands.add_parser("score", help="score one or more runs on the same frozen annotations")
    report.add_argument("annotations", type=Path)
    report.add_argument("--run", action="append", nargs=2, required=True, type=Path, metavar=("PREDICTIONS", "ALIGNMENTS"))
    report.add_argument("--out", type=Path)
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "schema":
            _json_output({"$schema": "https://json-schema.org/draft/2020-12/schema", **AnnotationDataset.model_json_schema()})
            return 0
        dataset = load_annotations(args.annotations)
        if args.command == "validate":
            _json_output({
                "dataset_id": dataset.dataset_id, "purpose": dataset.purpose,
                "dataset_sha256": fingerprint(dataset), "videos": len(dataset.videos),
            })
        elif args.command == "capture":
            if args.out.exists():
                raise ValueError("capture output already exists, choose a new path")
            timeout = 2 * dataset.request_options.deadline_ms / 1000 + 60 if args.timeout is None else args.timeout
            if not 0 < timeout < float("inf"):
                raise ValueError("timeout must be a positive finite number")
            with httpx.Client(timeout=timeout) as client:
                run = capture(dataset, args.checker, args.endpoint, client)
            _json_output(run, args.out)
        elif args.command == "llm-only":
            if args.out.exists():
                raise ValueError("output already exists, choose a new path")
            from .llm_only import capture_llm_only
            key = os.getenv("GEMINI_CHECKING_API_KEY") or os.getenv("GEMINI_API_KEY", "")
            with httpx.Client(timeout=60) as client:
                _json_output(capture_llm_only(dataset, args.model, key, client), args.out)
        elif args.command == "align-template":
            run = PredictionRun.model_validate(read_json(args.predictions))
            _json_output(alignment_template(dataset, run), args.out)
        else:
            reports = []
            for predictions, alignment in args.run:
                run = PredictionRun.model_validate(read_json(predictions))
                matches = Alignments.model_validate(read_json(alignment))
                reports.append(score(dataset, run, matches))
            _json_output({
                "dataset_id": dataset.dataset_id, "dataset_sha256": fingerprint(dataset),
                "paired_videos": len(dataset.videos), "reports": reports,
            }, args.out)
    except ValidationError as exc:
        for item in exc.errors(include_input=False, include_context=False, include_url=False):
            location = ".".join(str(part) for part in item["loc"]) or "file"
            print(f"{location}: {item['msg']}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
