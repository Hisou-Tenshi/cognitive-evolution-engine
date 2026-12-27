"""Phase 6 delivery contracts: Horizons settings, static community context, safe publishing."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cognitive_engine.core.config import load_disciplines, load_settings
from cognitive_engine.core.errors import ConfigError
from cognitive_engine.publishing.renderer import SiteRenderer
from cognitive_engine.selection.taxonomy import Taxonomy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import prepare_public_root as prep  # noqa: E402
import publish_horizons as pages  # noqa: E402
import sync_private_state as private  # noqa: E402

AUTHOR = "Hisou-Tenshi"
EMAIL = "97383295+Hisou-Tenshi@users.noreply.github.com"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], text=True, capture_output=True, check=True
    ).stdout.strip()


def _init_repo_with_main(tmp_path: Path, name: str) -> tuple[Path, Path]:
    remote = tmp_path / f"{name}.git"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(remote)],
        check=True,
        capture_output=True,
    )
    seed = tmp_path / f"{name}-seed"
    seed.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(seed)], check=True, capture_output=True
    )
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    subprocess.run(
        [
            "git",
            "-C",
            str(seed),
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            f"user.email={EMAIL}",
            "commit",
            "-m",
            "initial",
        ],
        check=True,
        capture_output=True,
    )
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")
    work = tmp_path / f"{name}-work"
    subprocess.run(
        ["git", "clone", "-b", "main", str(remote), str(work)], check=True, capture_output=True
    )
    return remote, work


def test_horizons_settings_and_feedback_env_override() -> None:
    base = load_settings(config_dir=ROOT / "config", environ={})
    assert base.site.base_path == "/horizons"
    assert base.site.base_url == "https://hisoutenshi.uk/horizons/"
    assert base.site.feedback_api_base == (
        "https://cee-horizons-feedback.shiki-no-omusubi.workers.dev"
    )
    assert base.private_state.repo == "Hisou-Tenshi/cognitive-evolution-engine-state"
    s = load_settings(
        config_dir=ROOT / "config",
        environ={"CE_FEEDBACK_API_BASE": "https://cee-feedback.example.workers.dev/"},
    )
    assert s.site.feedback_api_base == "https://cee-feedback.example.workers.dev"
    with pytest.raises(ConfigError):
        load_settings(
            config_dir=ROOT / "config", environ={"CE_FEEDBACK_API_BASE": "http://insecure.example"}
        )


def test_community_context_is_optional_and_never_embeds_secrets() -> None:
    taxonomy = Taxonomy(load_disciplines(config_dir=ROOT / "config"))
    off = load_settings(
        config_dir=ROOT / "config",
        overrides={"site": {"feedback_api_base": ""}},
        environ={},
    )
    ctx = SiteRenderer(off, taxonomy)._community_context()
    assert ctx == {
        "enabled": False,
        "api_base": "",
        "oauth_login_url": "",
        "site_origin": "https://hisoutenshi.uk",
    }
    default_ctx = SiteRenderer(
        load_settings(config_dir=ROOT / "config", environ={}), taxonomy
    )._community_context()
    assert default_ctx["enabled"] is True
    assert default_ctx["oauth_login_url"].endswith("/api/auth/login")
    on = load_settings(
        config_dir=ROOT / "config",
        environ={"CE_FEEDBACK_API_BASE": "https://cee-feedback.example.workers.dev"},
    )
    ctx = SiteRenderer(on, taxonomy)._community_context()
    assert ctx["enabled"] is True
    assert ctx["api_base"] == "https://cee-feedback.example.workers.dev"
    assert ctx["oauth_login_url"] == "https://cee-feedback.example.workers.dev/api/auth/login"
    assert "token" not in json.dumps(ctx).lower()
    assert "secret" not in json.dumps(ctx).lower()


def test_prepare_public_root_filters_private_and_runtime_artifacts(tmp_path: Path) -> None:
    pages_repo = tmp_path / "pages"
    live = pages_repo / "horizons" / "data"
    (live / "articles" / "20260101-topic").mkdir(parents=True)
    (live / "articles" / "20260101-topic" / "article.json").write_text("{}", encoding="utf-8")
    (live / "articles" / "20260101-topic" / ".DS_Store").write_text("junk", encoding="utf-8")
    (live / "knowledge").mkdir()
    (live / "knowledge" / "k.json").write_text("{}", encoding="utf-8")
    (live / "knowledge" / "k.lock").write_text("lock", encoding="utf-8")
    (live / "embeddings").mkdir()
    (live / "embeddings" / "vectors.json").write_text("[]", encoding="utf-8")
    (live / "runtime").mkdir()
    (live / "runtime" / "secret.json").write_text("{}", encoding="utf-8")
    seed = tmp_path / "seed"
    (seed / "exploration").mkdir(parents=True)
    (seed / "exploration" / "seed.json").write_text("{}", encoding="utf-8")
    # A skeleton file with the same name must never replace the current live registry.
    (seed / "knowledge").mkdir(parents=True)
    (seed / "knowledge" / "k.json").write_text('{"empty": true}', encoding="utf-8")
    (seed / "knowledge" / "new.json").write_text('{"seed": true}', encoding="utf-8")
    out = tmp_path / "public-root"
    result = prep.prepare_public_root(pages_repo=pages_repo, output=out, seed_data_dir=seed)
    assert result["status"] == "prepared" and result["live_data_present"] is True
    assert (out / "data" / "articles" / "20260101-topic" / "article.json").is_file()
    assert (out / "data" / "knowledge" / "k.json").is_file()
    assert (out / "data" / "knowledge" / "k.json").read_text("utf-8") == "{}"
    assert (out / "data" / "knowledge" / "new.json").read_text("utf-8") == '{"seed": true}'
    assert (out / "data" / "exploration" / "seed.json").is_file()
    assert not (out / "data" / "articles" / "20260101-topic" / ".DS_Store").exists()
    assert not (out / "data" / "knowledge" / "k.lock").exists()
    assert not (out / "data" / "runtime").exists()
    assert list((out / "data" / "embeddings").iterdir()) == []
    with pytest.raises(ValueError):
        prep.prepare_public_root(pages_repo=pages_repo, output=Path("/"))


def test_publish_horizons_atomic_subpath_push_preserves_legacy(tmp_path: Path) -> None:
    remote, work = _init_repo_with_main(tmp_path, "pages")
    (work / "index.html").write_text("legacy homepage\n", encoding="utf-8")
    (work / "CNAME").write_text("hisoutenshi.uk\n", encoding="utf-8")
    (work / "horizons").mkdir()
    (work / "horizons" / "stale.html").write_text("old\n", encoding="utf-8")
    _git(work, "add", "-A")
    subprocess.run(
        [
            "git",
            "-C",
            str(work),
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            f"user.email={EMAIL}",
            "commit",
            "-m",
            "legacy",
        ],
        check=True,
        capture_output=True,
    )
    _git(work, "push", "origin", "main")

    site_dir = tmp_path / "built-site"
    static = site_dir / "static"
    static.mkdir(parents=True)
    (site_dir / "index.html").write_text("horizons new\n", encoding="utf-8")
    (static / "app.css").write_text("body{}\n", encoding="utf-8")
    data_dir = tmp_path / "built-data"
    (data_dir / "articles" / "a1").mkdir(parents=True)
    (data_dir / "articles" / "a1" / "article.json").write_text('{"id":"a1"}', encoding="utf-8")
    (data_dir / "embeddings").mkdir(parents=True)
    (data_dir / "embeddings" / "v.json").write_text("[]", encoding="utf-8")
    (data_dir / "knowledge").mkdir()
    (data_dir / "knowledge" / "k.lock").write_text("x", encoding="utf-8")

    result = pages.sync_pages_repo(
        pages_repo=work,
        site_dir=site_dir,
        data_dir=data_dir,
        push=True,
        run_id="testrun",
        message="chore(horizons): test publish",
    )
    assert result["status"] == "pushed"
    assert result["commit"]
    # The remote received exactly one commit and only the horizons subpath changed.
    check = tmp_path / "check"
    subprocess.run(
        ["git", "clone", "-b", "main", str(remote), str(check)], check=True, capture_output=True
    )
    assert (check / "index.html").read_text(encoding="utf-8") == "legacy homepage\n"
    assert (check / "CNAME").read_text(encoding="utf-8") == "hisoutenshi.uk\n"
    assert (check / "horizons" / "index.html").read_text(encoding="utf-8") == "horizons new\n"
    assert not (check / "horizons" / "stale.html").exists()
    assert (check / "horizons" / "articles" / "a1" / "article.json").is_file() or (
        check / "horizons" / "data" / "articles" / "a1" / "article.json"
    ).is_file()
    assert not (check / "horizons" / "data" / "embeddings").exists()
    assert not (check / "horizons" / "data" / "knowledge" / "k.lock").exists()
    names = _git(check, "show", "--pretty=format:", "--name-only", "HEAD").splitlines()
    assert names and all(n.startswith("horizons/") for n in names if n)
    who = _git(check, "show", "-s", "--format=%an <%ae>|%cn <%ce>", "HEAD")
    assert who == f"{AUTHOR} <{EMAIL}>|{AUTHOR} <{EMAIL}>"
    # Idempotent: identical content produces no new commit and leaves unrelated files untouched.
    (work / "README.md").write_text("local draft not to be committed\n", encoding="utf-8")
    again = pages.sync_pages_repo(pages_repo=work, site_dir=site_dir, data_dir=data_dir, push=True)
    assert again["status"] == "no_changes"
    assert "README.md" in _git(work, "status", "--porcelain", "--", "README.md")
    assert "README.md" not in _git(work, "show", "--pretty=format:", "--name-only", "HEAD")
    assert _git(work, "rev-list", "--count", "HEAD") == "3"


def test_publish_recovers_interrupted_swap(tmp_path: Path) -> None:
    _remote, work = _init_repo_with_main(tmp_path, "pages-recover")
    backup = work / ".cee-horizons-backup-deadbeef"
    backup.mkdir()
    (backup / "index.html").write_text("previous live\n", encoding="utf-8")
    state = work / ".cee-horizons-swap.json"
    state.write_text(
        json.dumps(
            {"target": "horizons", "stage": ".cee-horizons-stage-deadbeef", "backup": backup.name}
        ),
        encoding="utf-8",
    )
    site_dir = tmp_path / "site-recover"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("recovered new\n", encoding="utf-8")
    result = pages.sync_pages_repo(pages_repo=work, site_dir=site_dir, data_dir=None, push=False)
    assert result["status"] == "committed"
    assert (work / "horizons" / "index.html").read_text(encoding="utf-8") == "recovered new\n"
    assert not backup.exists() and not state.exists()


def test_sync_private_state_commits_with_identity_and_pushes(tmp_path: Path) -> None:
    remote, work = _init_repo_with_main(tmp_path, "state")
    (work / "runtime").mkdir()
    (work / "runtime" / "state.json").write_text('{"x":1}', encoding="utf-8")
    res = private.sync_private_state(state_dir=work, push=True, message="chore(state): test")
    assert res["status"] == "pushed" and res["pushed"] is True
    assert _git(work, "show", "-s", "--format=%s", "HEAD") == "chore(state): test"
    assert (
        _git(work, "show", "-s", "--format=%an <%ae>|%cn <%ce>", "HEAD")
        == f"{AUTHOR} <{EMAIL}>|{AUTHOR} <{EMAIL}>"
    )
    again = private.sync_private_state(state_dir=work, push=True)
    assert again["status"] == "no_changes"


def test_community_frontend_honours_worker_queued_flag() -> None:
    """The Worker accepts feedback asynchronously with `queued: true`; the UI must say so."""
    script = (ROOT / "static" / "js" / "community.js").read_text(encoding="utf-8")
    worker = (ROOT / "cloudflare" / "src" / "index.js").read_text(encoding="utf-8")
    assert "queued: true" in worker
    assert "data.queued === true" in script
    assert "已安全入队" in script


def test_article_template_places_export_after_online_submit() -> None:
    template = (ROOT / "templates" / "article.html").read_text(encoding="utf-8")
    assert template.index('id="community-feedback"') < template.index(
        'id="feedback-export"'
    )


def test_workflows_expose_cloudflare_dispatch_and_manual_dry_run_default() -> None:
    daily_path = ROOT / ".github" / "workflows" / "daily-run.yml"
    feedback_path = ROOT / ".github" / "workflows" / "feedback.yml"
    daily_text = daily_path.read_text(encoding="utf-8")
    feedback_text = feedback_path.read_text(encoding="utf-8")
    daily = yaml.safe_load(daily_text)
    feedback = yaml.safe_load(feedback_text)
    assert isinstance(daily, dict) and isinstance(feedback, dict)
    # Cron lives in Cloudflare, not GitHub: no schedule trigger that would double-run.
    assert "schedule:" not in daily_text
    assert "repository_dispatch:" in daily_text and "daily-run" in daily_text
    assert "workflow_dispatch:" in daily_text and "default: true" in daily_text
    assert "repository_dispatch:" in feedback_text and "feedback-submitted" in feedback_text
    for secret in [
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_PROVIDER",
        "DEEPSEEK_OFFICIAL_API_KEY",
        "DEEPSEEK_OFFICIAL_MODEL",
        "LLM_MAX_RETRIES",
        "LLM_TIMEOUT_SECONDS",
        "EMBEDDING_API_KEY",
        "EMBEDDING_BASE_URL",
        "EMBEDDING_MODEL",
        "EMBEDDING_DIM",
        "EMBEDDING_SEND_DIMENSIONS",
        "TAVILY_API_KEY",
        "WIKIMEDIA_KEY",
        "WIKIMEDIA_SECRET",
        "PRIVATE_STATE_REPO_TOKEN",
        "PAGES_REPO_TOKEN",
    ]:
        assert f"secrets.{secret}" in daily_text, secret
    # A failed production run can be resumed from private state without re-running completed stages.
    assert "resume_run_id:" in daily_text and "from_stage:" in daily_text
    assert "--resume" in daily_text and "--from-stage" in daily_text
    # Optional per-agent LLM routing variables must also reach the scheduled runner.
    for role in (
        "LLM_SECONDARY",
        "EXPLORER",
        "PLANNER",
        "ZPD",
        "RESEARCHER",
        "WRITER",
        "REVIEWER",
        "KNOWLEDGE_UPDATER",
    ):
        for field in (
            "PROVIDER",
            "BASE_URL",
            "MODEL",
            "API_KEY",
            "TEMPERATURE",
            "MAX_OUTPUT_TOKENS",
        ):
            env_name = f"{role}_{field}"
            assert env_name in daily_text, env_name
            assert f"secrets.{env_name}" in daily_text, env_name
    assert "--no-dry-run" in daily_text and "publish_horizons.py" in daily_text
    assert "if: always()" in daily_text and "sync_private_state.py" in daily_text
    assert "--source web_export" in feedback_text
    assert "owner-only feedback dispatch" in feedback_text
    # actions/checkout rejects paths outside GITHUB_WORKSPACE; both workflows stage
    # isolated checkouts inside the workspace and then move them to RUNNER_TEMP.
    for workflow_text in (daily_text, feedback_text):
        workflow = yaml.safe_load(workflow_text)
        steps = list(workflow["jobs"].values())[0]["steps"]
        checkout_steps = [
            step
            for step in steps
            if str(step.get("uses", "")).startswith("actions/checkout@")
            and "path" in step.get("with", {})
        ]
        assert len(checkout_steps) == 2
        assert all(step["with"]["path"].startswith(".cee-runner/") for step in checkout_steps)
        assert "Move isolated checkouts outside the public workspace" in workflow_text
        assert 'test ! -e "$RUNNER_TEMP/pages"' in workflow_text
