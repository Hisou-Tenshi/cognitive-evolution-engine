#!/usr/bin/env python3
"""Print a tiny, private-path-free Actions step summary and output IDs from CLI JSON."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")


def _safe(value: object) -> str:
    text = str(value or "").strip()
    return text if _SAFE_ID.fullmatch(text) else ""


def _short_error(value: object) -> str:
    """One-line, markdown-safe failure label; CLI output is already secret-redacted."""
    return " ".join(str(value or "").split()).replace("`", "'")[:400]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=["run", "feedback"], required=True)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--format", choices=["both", "outputs", "summary"], default="both")
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.file.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if args.kind == "run":
        run_id = _safe(data.get("run_id"))
        mode = _safe(data.get("mode"))
        status = _safe(data.get("status"))
        failed_stage = _safe(data.get("failed_stage"))
        error_summary = _short_error(data.get("error_summary"))
        if args.format in {"both", "outputs"}:
            print(f"run_id={run_id}")
            print(f"status={status}")
            print(f"mode={mode}")
            print(f"failed_stage={failed_stage}")
        if args.format in {"both", "summary"}:
            print("## Pipeline run\n")
            print(f"- Status: `{status or 'unknown'}`")
            print(f"- Run: `{run_id or 'unknown'}`")
            print(f"- Mode: `{mode or 'unknown'}`")
            if failed_stage:
                print(f"- Failed stage: `{failed_stage}`")
            if error_summary:
                print(f"- Failure: `{error_summary}`")
            print(
                "- Private contexts, review history and audit files are stored only in the "
                "private state repository."
            )
    else:
        feedback_id = _safe(data.get("feedback_id"))
        article_id = _safe(data.get("article_id"))
        applied = data.get("applied_new")
        if args.format in {"both", "outputs"}:
            print(f"feedback_id={feedback_id}")
            print(f"article_id={article_id}")
        if args.format in {"both", "summary"}:
            print("## Feedback ingest\n")
            print(f"- Feedback record: `{feedback_id or 'unknown'}`")
            print(f"- Article: `{article_id or 'unknown'}`")
            print(
                f"- Applied as new signal: `{bool(applied) if applied is not None else 'unknown'}`"
            )
            print(
                "- Responses and grading details remain in the private state repository and are "
                "not echoed in logs."
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
