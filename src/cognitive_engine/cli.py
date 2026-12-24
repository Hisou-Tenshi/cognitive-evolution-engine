"""Command-line entry point for Phase 2 infrastructure operations.

Only commands whose underlying functionality is actually implemented are exposed here.
Run/feedback/site serving commands are added in their respective phases (Phase 3-6).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from cognitive_engine import __version__
from cognitive_engine.core.config import (
    assert_private_state_outside_public,
    load_disciplines,
    load_settings,
)
from cognitive_engine.core.errors import EngineError
from cognitive_engine.core.privacy import PrivacyGuard
from cognitive_engine.schemas.export import export_json_schemas


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _build_guard() -> PrivacyGuard:
    guard = PrivacyGuard()
    for name, value in os.environ.items():
        if value and any(h in name.upper() for h in ("API_KEY", "TOKEN", "SECRET", "PASSWORD")):
            guard.register_secret(value)
    return guard


def _print_json(payload: dict, guard: PrivacyGuard) -> None:
    rendered = guard.redact(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    print(rendered)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cognitive-engine")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_validate = sub.add_parser("validate-config", help="Validate settings and controlled taxonomy")
    p_validate.add_argument("--config-dir", type=Path, default=None)
    p_validate.add_argument("--require-private-state", action="store_true")

    p_export = sub.add_parser("export-schemas", help="Export current JSON Schema files")
    p_export.add_argument("--output-dir", type=Path, default=_repo_root() / "schemas")

    p_boundary = sub.add_parser(
        "check-privacy-boundary",
        help="Verify private state directory is isolated from public repository",
    )
    p_boundary.add_argument("--private-state-dir", type=Path, required=True)
    p_boundary.add_argument("--public-repo-root", type=Path, default=_repo_root())
    p_boundary.add_argument("--allow-git-exclusion", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    guard = _build_guard()

    try:
        if args.command == "validate-config":
            settings = load_settings(
                config_dir=args.config_dir,
                require_private_state_dir=args.require_private_state,
            )
            if settings.llm.api_key is not None:
                guard.register_secret(settings.llm.api_key.get_secret_value())
            if settings.embedding.api_key is not None:
                guard.register_secret(settings.embedding.api_key.get_secret_value())
            if settings.private_state.dir:
                guard.register_private_path(settings.private_state.dir)

            taxonomy = load_disciplines(config_dir=args.config_dir)
            sub_count = sum(len(d.subdisciplines) for d in taxonomy.disciplines)
            _print_json(
                {
                    "ok": True,
                    "disciplines_count": len(taxonomy.disciplines),
                    "subdisciplines_count": sub_count,
                    "llm_provider": settings.llm.provider,
                    "llm_model_configured": bool(settings.llm.model),
                    "llm_api_key_configured": settings.llm.api_key is not None,
                    "embedding_model_configured": bool(settings.embedding.model),
                    "private_state_dir_configured": bool(settings.private_state.dir),
                    "max_total_llm_calls": settings.budgets.max_total_llm_calls,
                    "max_revision_rounds": settings.review.max_revision_rounds,
                    "assessment_target_count": settings.assessment.target_count,
                },
                guard,
            )
            return 0

        if args.command == "export-schemas":
            written = export_json_schemas(args.output_dir)
            _print_json({"ok": True, "files": [p.name for p in written]}, guard)
            return 0

        if args.command == "check-privacy-boundary":
            resolved = assert_private_state_outside_public(
                args.private_state_dir,
                args.public_repo_root,
                allow_inside_public_with_git_exclusion=args.allow_git_exclusion,
            )
            guard.register_private_path(resolved)
            _print_json({"ok": True, "isolated_from_public_repo": True}, guard)
            return 0
    except EngineError as exc:
        print(guard.redact(f"error: {exc}"), file=sys.stderr)
        return 1

    parser.error(f"Unhandled command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
