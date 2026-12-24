#!/usr/bin/env python3
"""Derive the small normalized private learner context from curated self-report.

The raw profile stays untouched as provenance. Re-running preserves feedback calibration
unless --reset-calibration is supplied. Output is written only inside the private state repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cognitive_engine.feedback.learner_profile import (  # noqa: E402
    LEARNER_CONTEXT_RELPATH,
    empty_learner_context,
    load_learner_context,
    normalize_learner_source,
    write_learner_context,
)
from cognitive_engine.utils.time import utc_now_iso  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    env_state_dir = os.environ.get("CE_PRIVATE_STATE_DIR")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(env_state_dir) if env_state_dir else None,
    )
    parser.add_argument("--source", default="profile/learner_profile.json")
    parser.add_argument("--output", default=str(LEARNER_CONTEXT_RELPATH))
    parser.add_argument("--now-iso", default=None)
    parser.add_argument("--reset-calibration", action="store_true")
    args = parser.parse_args(argv)
    if args.state_dir is None:
        parser.error("--state-dir is required (or set CE_PRIVATE_STATE_DIR)")
    state_dir = args.state_dir.expanduser().resolve()
    source = (state_dir / args.source).resolve()
    output = (state_dir / args.output).resolve()
    if not source.is_relative_to(state_dir) or not output.is_relative_to(state_dir):
        parser.error("source and output must resolve inside the private state directory")
    raw_bytes = source.read_bytes()
    raw = json.loads(raw_bytes.decode("utf-8"))
    previous = None
    if (
        output.is_file()
        and output == state_dir / LEARNER_CONTEXT_RELPATH
        and not args.reset_calibration
    ):
        previous = load_learner_context(state_dir)
    context = normalize_learner_source(
        raw,
        source_profile=args.source,
        source_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        now_iso=args.now_iso or utc_now_iso(),
        previous=previous,
    )
    if args.reset_calibration:
        fresh = empty_learner_context(now_iso=context.updated_at).difficulty_calibration
        context = context.model_copy(update={"difficulty_calibration": fresh})
    # Custom output path is supported for review; normal path goes through the guarded writer.
    if output == state_dir / LEARNER_CONTEXT_RELPATH:
        write_learner_context(state_dir, context)
    else:
        from cognitive_engine.utils.jsonio import atomic_write_json

        atomic_write_json(output, context, private=True)
    print(
        json.dumps(
            {
                "ok": True,
                "context": str(output.relative_to(state_dir)),
                "source_sha256": context.source_sha256,
                "preferences": len(context.learning_preferences),
                "prior_hypotheses": len(context.prior_knowledge),
                "interest_anchors": len(context.interest_anchors),
                "calibration_samples": context.difficulty_calibration.overall.sample_count,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
