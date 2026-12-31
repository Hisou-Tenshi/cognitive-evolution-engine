"""Command-line entry point for implemented operations (Phase 2-5).

Commands:
- validate-config / export-schemas / check-privacy-boundary (Phase 2)
- run (Phase 4/5: offline mock dry-run by default; --live-llm real dry-run; --no-dry-run publish)
- build-site / serve (Phase 5 static site)
- feedback submit / list / review (Phase 3/5 objective feedback workflow)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from cognitive_engine import __version__
from cognitive_engine.core.config import (
    Settings,
    assert_private_state_outside_public,
    load_disciplines,
    load_settings,
)
from cognitive_engine.core.errors import ConfigError, EngineError
from cognitive_engine.core.privacy import PrivacyGuard
from cognitive_engine.schemas.export import export_json_schemas


def _repo_root() -> Path:
    # cli.py is at <repo>/src/cognitive_engine/cli.py -> repo root is parents[2].
    return Path(__file__).resolve().parents[2]


def _build_guard() -> PrivacyGuard:
    guard = PrivacyGuard()
    for name, value in os.environ.items():
        if value and any(
            h in name.upper() for h in ("API_KEY", "WIKIMEDIA_KEY", "TOKEN", "SECRET", "PASSWORD")
        ):
            guard.register_secret(value)
    return guard


def _register_settings_secrets(settings: Settings, guard: PrivacyGuard) -> None:
    if settings.llm.api_key is not None:
        guard.register_secret(settings.llm.api_key.get_secret_value())
    if settings.embedding.api_key is not None:
        guard.register_secret(settings.embedding.api_key.get_secret_value())
    for key, value in settings._environ.items():  # noqa: SLF001 - redaction registry only
        if value and any(
            h in key.upper() for h in ("API_KEY", "WIKIMEDIA_KEY", "TOKEN", "SECRET", "PASSWORD")
        ):
            guard.register_secret(value)
    if settings.private_state.dir:
        guard.register_private_path(settings.private_state.dir)


def _print_json(payload: dict, guard: PrivacyGuard) -> None:
    rendered = guard.redact(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    print(rendered)


def _resolve_private_dir(settings: Settings, cli_value: Path | None) -> Path:
    raw = cli_value or (Path(settings.private_state.dir) if settings.private_state.dir else None)
    if raw is None:
        raise ConfigError(
            "private_state_dir must be set via --private-state-dir or CE_PRIVATE_STATE_DIR"
        )
    return raw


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

    # ------------------------------------------------------------------ run
    p_run = sub.add_parser(
        "run",
        help=(
            "Run the daily finite DAG (default offline mock dry-run; "
            "never publishes unless --no-dry-run)"
        ),
    )
    p_run.add_argument("--config-dir", type=Path, default=None)
    p_run.add_argument("--public-repo-root", type=Path, default=None)
    p_run.add_argument("--private-state-dir", type=Path, default=None)
    p_run.add_argument(
        "--target-date", type=str, default=None, help="YYYY-MM-DD (default local today)"
    )
    p_run.add_argument("--resume", type=str, default=None, help="Existing run_id to resume")
    p_run.add_argument("--from-stage", type=str, default=None, help="Resume starting stage name")
    p_run.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Dry run (default): isolate all outputs privately; never write public directories",
    )
    p_run.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Actually publish atomically to public repo (uses real providers)",
    )
    p_run.add_argument(
        "--live-llm",
        action="store_true",
        help=(
            "With --dry-run: use real configured LLM/Embedding/search but isolate outputs privately"
        ),
    )

    # ------------------------------------------------------------- build-site
    p_build = sub.add_parser("build-site", help="Render the static site from public data")
    p_build.add_argument("--config-dir", type=Path, default=None)
    p_build.add_argument("--public-data-dir", type=Path, default=None)
    p_build.add_argument("--output-dir", type=Path, default=None)

    # ------------------------------------------------------------------ serve
    p_serve = sub.add_parser("serve", help="Serve the built site locally on 127.0.0.1 (read-only)")
    p_serve.add_argument("--site-dir", type=Path, default=None)
    p_serve.add_argument("--port", type=int, default=8000)

    # --------------------------------------------------------------- feedback
    p_fb = sub.add_parser("feedback", help="Reading surveys and legacy feedback")
    fb_sub = p_fb.add_subparsers(dest="feedback_command", required=True)

    def _add_fb_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config-dir", type=Path, default=None)
        p.add_argument("--public-repo-root", type=Path, default=None)
        p.add_argument("--public-data-dir", type=Path, default=None)
        p.add_argument("--private-state-dir", type=Path, default=None)

    p_fb_submit = fb_sub.add_parser(
        "submit", help="Save a reading survey or grade an archived quiz"
    )
    _add_fb_common(p_fb_submit)
    p_fb_submit.add_argument("--file", type=Path, required=True)
    p_fb_submit.add_argument(
        "--source",
        choices=["web_export", "cli"],
        default="cli",
        help="Record origin: web_export for the OAuth-gated relay, cli for local submission",
    )

    p_fb_list = fb_sub.add_parser("list", help="List stored feedback record ids")
    _add_fb_common(p_fb_list)

    p_fb_review = fb_sub.add_parser("review", help="Show pre-generated review for an article")
    _add_fb_common(p_fb_review)
    p_fb_review.add_argument("--article-id", type=str, required=True)

    return parser


def _cmd_validate(args: argparse.Namespace, guard: PrivacyGuard) -> int:
    settings = load_settings(
        config_dir=args.config_dir,
        require_private_state_dir=args.require_private_state,
    )
    _register_settings_secrets(settings, guard)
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
            "llm_fallback_to_default": settings.llm.fallback_to_default,
            "embedding_model_configured": bool(settings.embedding.model),
            "private_state_dir_configured": bool(settings.private_state.dir),
            "max_total_llm_calls": settings.budgets.max_total_llm_calls,
            "max_revision_rounds": settings.review.max_revision_rounds,
            "survey_item_count": 9,
            "web_search_provider": settings.research.web_search_provider,
            "deepseek_search_enabled": settings.research.deepseek_search_enabled,
        },
        guard,
    )
    return 0


def _cmd_run(args: argparse.Namespace, guard: PrivacyGuard) -> int:
    from cognitive_engine.core.pipeline import DailyPipeline
    from cognitive_engine.schemas.common import RunStatus

    settings = load_settings(config_dir=args.config_dir)
    _register_settings_secrets(settings, guard)
    public_root = (args.public_repo_root or _repo_root()).resolve()
    private_dir = _resolve_private_dir(settings, args.private_state_dir)
    guard.register_private_path(private_dir)
    offline = bool(args.dry_run and not args.live_llm)
    pipe_kwargs: dict = {}
    if os.environ.get("CE_SYNC_AGENT_CHECKPOINTS") == "true":

        def sync_checkpoint(run_id: str) -> None:
            # Keep stdout reserved for the CLI JSON result. The workflow also
            # runs its final sync on failure, including a failed checkpoint push.
            subprocess.run(
                [
                    sys.executable,
                    str(_repo_root() / "scripts/sync_private_state.py"),
                    "--state-dir",
                    str(private_dir),
                    "--push",
                    "--message",
                    f"chore(state): agent checkpoint {run_id}",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        pipe_kwargs["checkpoint_sync"] = sync_checkpoint
    if offline:
        from cognitive_engine.providers.offline import build_offline_pipeline_kwargs

        kw = build_offline_pipeline_kwargs()
        kw.pop("_offline_router", None)
        pipe_kwargs.update(kw)
    pipe = DailyPipeline(
        settings,
        public_repo_root=public_root,
        private_state_dir=private_dir,
        **pipe_kwargs,
    )
    out = pipe.run(
        target_date=args.target_date,
        dry_run=args.dry_run,
        resume_run_id=args.resume,
        from_stage=args.from_stage,
    )
    payload = out.model_dump(mode="json")
    if offline:
        payload["mode"] = "offline_mock_dry_run"
    elif args.dry_run:
        payload["mode"] = "live_llm_dry_run"
    else:
        payload["mode"] = "live_publish"
    if args.dry_run:
        preview_site = pipe.run_store.run_dir(out.run_id) / "dry_run_preview" / "site"
        if preview_site.is_dir():
            # Relative to private state dir; never print absolute private paths.
            payload["preview_site_relpath"] = f"runtime/runs/{out.run_id}/dry_run_preview/site"
    _print_json(payload, guard)
    return 0 if out.status in {RunStatus.COMPLETED, RunStatus.SKIPPED} else 1


def _cmd_build_site(args: argparse.Namespace, guard: PrivacyGuard) -> int:
    from cognitive_engine.knowledge.articles import ArticleStore
    from cognitive_engine.knowledge.store import KnowledgeStore
    from cognitive_engine.publishing.publication import (
        PublicationGateError,
        validate_public_data_gates,
    )
    from cognitive_engine.publishing.renderer import SiteRenderer
    from cognitive_engine.selection.taxonomy import Taxonomy

    settings = load_settings(config_dir=args.config_dir)
    _register_settings_secrets(settings, guard)
    taxonomy = Taxonomy(load_disciplines(config_dir=args.config_dir))
    data_dir = (args.public_data_dir or (_repo_root() / "data")).resolve()
    out_dir = (args.output_dir or (_repo_root() / "site")).resolve()
    art_store = ArticleStore(data_dir)
    articles = [art_store.load_article(aid) for aid in art_store.list_article_ids_on_disk()]
    ks = KnowledgeStore(data_dir)
    issues = validate_public_data_gates(
        articles=articles,
        concepts=ks.load_concepts(),
        theories=ks.load_theories(),
        keywords=ks.load_keywords(),
        taxonomy=taxonomy,
        settings=settings,
    )
    if issues:
        raise PublicationGateError("Public data gates failed: " + "; ".join(issues[:6]))
    result = SiteRenderer(settings, taxonomy).render(data_dir, out_dir, check_links=True)
    _print_json(
        {
            "ok": True,
            "article_count": result.article_count,
            "pages_written": len(result.pages),
            "output_dir": str(result.output_dir),
            "broken_links": result.broken_links,
        },
        guard,
    )
    return 0


def _cmd_serve(args: argparse.Namespace, guard: PrivacyGuard) -> int:
    from cognitive_engine.publishing.server import make_server

    site_dir = (args.site_dir or (_repo_root() / "site")).resolve()
    server = make_server(site_dir, port=args.port)
    host, port = server.server_address[:2]
    print(
        guard.redact(
            json.dumps(
                {"ok": True, "url": f"http://{host}:{port}/", "site_dir": str(site_dir)},
                ensure_ascii=False,
            )
        )
    )
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _cmd_feedback(args: argparse.Namespace, guard: PrivacyGuard) -> int:
    from pydantic import ValidationError

    from cognitive_engine.core.errors import SchemaValidationError
    from cognitive_engine.feedback.explain import build_pre_generated_review
    from cognitive_engine.feedback.store import FeedbackStore
    from cognitive_engine.feedback.survey import load_surveys
    from cognitive_engine.knowledge.articles import ArticleStore
    from cognitive_engine.schemas.feedback import FeedbackSubmission
    from cognitive_engine.schemas.survey import SurveySubmission
    from cognitive_engine.utils.jsonio import read_json

    settings = load_settings(config_dir=args.config_dir)
    _register_settings_secrets(settings, guard)
    public_root = (args.public_repo_root or _repo_root()).resolve()
    data_dir = (
        Path(args.public_data_dir).resolve() if args.public_data_dir else public_root / "data"
    )
    private_dir = _resolve_private_dir(settings, args.private_state_dir)
    guard.register_private_path(private_dir)
    store = FeedbackStore(private_dir, public_root)

    if args.feedback_command == "list":
        ids = store.list_record_ids() + [r.feedback_id for r in load_surveys(store.base_dir)]
        _print_json({"ok": True, "count": len(ids), "feedback_ids": ids}, guard)
        return 0

    art_store = ArticleStore(data_dir)
    if args.feedback_command == "review":
        article = art_store.load_article(args.article_id)
        bundles = build_pre_generated_review(article, None)
        _print_json(
            {
                "ok": True,
                "article_id": article.article_id,
                "review": [b.model_dump(mode="json") for b in bundles],
            },
            guard,
        )
        return 0

    # submit
    raw = read_json(args.file)
    if isinstance(raw, dict) and raw.get("format_version") == 2:
        try:
            survey = SurveySubmission.model_validate(raw)
        except ValidationError:
            raise SchemaValidationError("Invalid reading survey format or choices") from None
        saved, changed = store.submit_survey(
            survey, art_store.load_article(survey.article_id), source=args.source
        )
        _print_json(
            {
                "ok": True,
                "feedback_id": saved.feedback_id,
                "article_id": saved.article_id,
                "applied_new": changed,
                "format_version": 2,
            },
            guard,
        )
        return 0
    try:
        submission = FeedbackSubmission.model_validate(raw)
    except ValidationError:
        raise SchemaValidationError("Invalid legacy feedback") from None
    article = art_store.load_article(submission.article_id)
    record, applied_new = store.submit(
        submission,
        article,
        settings.feedback,
        source=args.source,
        partial_credit=settings.assessment.multi_select_partial_credit,
    )
    bundles = build_pre_generated_review(article, record)
    _print_json(
        {
            "ok": True,
            "feedback_id": record.feedback_id,
            "article_id": record.article_id,
            "applied_new": applied_new,
            "profile_updated": record.profile_updated,
            "results": [
                {
                    "question_id": r.question_id,
                    "is_correct": r.is_correct,
                    "confidence_state": r.confidence_state.value,
                    "weight_applied": r.weight_applied,
                    "applied_to_profile": r.applied_to_profile,
                    "skipped_reason": r.skipped_reason,
                }
                for r in record.results
            ],
            "review": [b.model_dump(mode="json") for b in bundles],
        },
        guard,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    guard = _build_guard()

    try:
        if args.command == "validate-config":
            return _cmd_validate(args, guard)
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
        if args.command == "run":
            return _cmd_run(args, guard)
        if args.command == "build-site":
            return _cmd_build_site(args, guard)
        if args.command == "serve":
            return _cmd_serve(args, guard)
        if args.command == "feedback":
            return _cmd_feedback(args, guard)
    except EngineError as exc:
        print(guard.redact(f"error: {exc}"), file=sys.stderr)
        return 1

    parser.error(f"Unhandled command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
