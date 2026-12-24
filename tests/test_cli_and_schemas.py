from __future__ import annotations

import json
import tomllib
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from cognitive_engine.cli import _repo_root, main
from cognitive_engine.schemas.export import export_json_schemas
from cognitive_engine.schemas.runtime import RunState


def test_exported_schemas_valid_and_synced(tmp_path: Path, repo_root: Path) -> None:
    written = export_json_schemas(tmp_path)
    assert len(written) >= 6
    by_name = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in written}
    for schema in by_name.values():
        Draft202012Validator.check_schema(schema)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"

    # Validate a real RunState instance and reject an invalid one.
    state = RunState(
        run_id="20261224T053000Z-abc123",
        target_date="2026-12-24",
        created_at="2026-12-24T05:30:00Z",
    )
    validator = Draft202012Validator(
        by_name["run_state.schema.json"], format_checker=FormatChecker()
    )
    validator.validate(state.model_dump(mode="json"))
    bad = state.model_dump(mode="json")
    bad["unexpected_field"] = True
    assert list(validator.iter_errors(bad)) != []

    # Repo-committed schemas must match freshly generated schemas (no stale drift).
    committed = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in (repo_root / "schemas").glob("*.schema.json")
    }
    assert committed == by_name


def test_requirements_txt_synced_with_pyproject(repo_root: Path) -> None:
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_deps = set(pyproject["project"]["dependencies"])
    txt_lines = {
        line.strip()
        for line in (repo_root / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert txt_lines == pyproject_deps
    assert pyproject["project"]["requires-python"] == ">=3.13,<3.14"


def test_cli_validate_config_and_export(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-cli-canary-1234567890abcdef")
    rc = main(["validate-config"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "sk-cli-canary-1234567890abcdef" not in captured.out
    assert "sk-cli-canary-1234567890abcdef" not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["disciplines_count"] == 12
    assert payload["llm_api_key_configured"] is True

    out_dir = tmp_path / "schemas"
    assert main(["export-schemas", "--output-dir", str(out_dir)]) == 0
    assert (out_dir / "run_state.schema.json").is_file()


def test_cli_privacy_boundary_and_error_paths(tmp_path: Path, public_repo_dir, capsys) -> None:
    outside = tmp_path / "outside"
    assert (
        main(
            [
                "check-privacy-boundary",
                "--private-state-dir",
                str(outside),
                "--public-repo-root",
                str(public_repo_dir),
            ]
        )
        == 0
    )
    capsys.readouterr()
    inside = public_repo_dir / "data" / "feedback"
    assert (
        main(
            [
                "check-privacy-boundary",
                "--private-state-dir",
                str(inside),
                "--public-repo-root",
                str(public_repo_dir),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "outside the public repository" in err


def test_cli_repo_root_points_to_repository_root(repo_root: Path) -> None:
    assert _repo_root().resolve() == repo_root.resolve()
