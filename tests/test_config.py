from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from cognitive_engine.core.config import (
    assert_private_state_outside_public,
    load_disciplines,
    load_settings,
)
from cognitive_engine.core.errors import ConfigError, PrivacyViolationError


def test_default_settings_load(settings) -> None:
    assert settings.assessment.target_count == 6
    assert settings.assessment.min_count == 4
    assert settings.assessment.max_count == 8
    assert settings.assessment.multiple_choice_probability == pytest.approx(0.35)
    assert settings.assessment.multi_select_partial_credit is False
    assert settings.review.max_revision_rounds == 3
    assert settings.planner.max_replan == 1
    assert settings.research.web_search_provider == "tavily"
    assert settings.research.tavily_search_depth == "basic"
    assert settings.embedding.dim == 2560
    assert settings.embedding.send_dimensions is True
    assert abs(sum(settings.selection.weights.values()) - 1.0) < 1e-9


def test_disciplines_yaml_valid_and_unique(config_dir: Path) -> None:
    taxonomy = load_disciplines(config_dir=config_dir)
    assert taxonomy.version == 2
    assert len(taxonomy.disciplines) == 14
    sub_count = sum(len(d.subdisciplines) for d in taxonomy.disciplines)
    assert sub_count == 113
    eng = next(
        d for d in taxonomy.disciplines
        if d.discipline_id == "engineering_technology_information"
    )
    ai_sub = next(
        s for s in eng.subdisciplines if s.subdiscipline_id == "artificial_intelligence_llm"
    )
    assert ai_sub.name_zh == "人工智能与大语言模型"
    assert [d.discipline_id for d in taxonomy.disciplines if d.accepts_unlisted_tags] == [
        "buffer_emerging"
    ]
    assert next(d for d in taxonomy.disciplines if d.accepts_unlisted_tags).subdisciplines == []
    shares = taxonomy.effective_target_shares()
    assert abs(sum(shares.values()) - 1.0) < 1e-9
    assert shares["buffer_emerging"] == 0.0
    for did, val in shares.items():
        if did != "buffer_emerging":
            assert abs(val - 1.0 / 13) < 1e-9


def test_closed_discipline_requires_subdisciplines_but_buffer_is_open() -> None:
    import yaml

    from cognitive_engine.schemas.taxonomy import DisciplinesFile

    raw = yaml.safe_load(Path("config/disciplines.yaml").read_text(encoding="utf-8"))
    formal = next(
        d for d in raw["disciplines"] if d["discipline_id"] == "philosophy_religion_thought"
    )
    formal["subdisciplines"] = []
    with pytest.raises(ValueError, match="unless accepts_unlisted_tags is true"):
        DisciplinesFile.model_validate(raw)
    formal["accepts_unlisted_tags"] = True
    DisciplinesFile.model_validate(raw)


def test_disciplines_reject_duplicate_subdiscipline_id(config_dir: Path) -> None:
    import yaml

    from cognitive_engine.schemas.taxonomy import DisciplinesFile

    raw = yaml.safe_load((config_dir / "disciplines.yaml").read_text(encoding="utf-8"))
    first_sub = raw["disciplines"][0]["subdisciplines"][0]["subdiscipline_id"]
    raw["disciplines"][1]["subdisciplines"][0]["subdiscipline_id"] = first_sub
    with pytest.raises(ValueError, match="globally unique"):
        DisciplinesFile.model_validate(raw)


def test_env_overrides_applied(config_dir: Path) -> None:
    environ = {
        "LLM_MODEL": "my-model",
        "LLM_BASE_URL": "https://gateway.example.test/v1",
        "LLM_TEMPERATURE": "null",
        "LLM_SUPPORTS_JSON_SCHEMA": "false",
        "LLM_MAX_RETRIES": "4",
        "LLM_TIMEOUT_SECONDS": "420",
        "CE_MAX_COST_USD": "0.5",
        "EMBEDDING_DIM": "768",
        "CE_TIMEZONE": "UTC",
        "CE_PRIVATE_STATE_DIR": "/tmp/private-state-override",
    }
    s = load_settings(config_dir=config_dir, environ=environ)
    assert s.llm.model == "my-model"
    assert s.llm.base_url == "https://gateway.example.test/v1"
    assert s.llm.temperature is None
    assert s.llm.supports_json_schema is False
    assert s.llm.max_retries == 4
    assert s.llm.timeout_seconds == pytest.approx(420.0)
    assert s.budgets.max_cost_usd == pytest.approx(0.5)
    assert s.embedding.dim == 768
    assert s.runtime.timezone == "UTC"
    assert s.private_state.dir == "/tmp/private-state-override"


@pytest.mark.parametrize("bad_value", ["abc", "-5", "0"])
def test_invalid_env_value_rejected(config_dir: Path, bad_value: str) -> None:
    with pytest.raises(ConfigError):
        load_settings(
            config_dir=config_dir,
            environ={"LLM_MAX_OUTPUT_TOKENS": bad_value},
        )


def test_secret_str_never_serialized_or_in_repr(config_dir: Path) -> None:
    secret = "sk-live-canary-1234567890abcdef"
    emb_secret = "emb-live-canary-abcdef1234567890"
    s = load_settings(
        config_dir=config_dir,
        environ={"LLM_API_KEY": secret, "EMBEDDING_API_KEY": emb_secret},
    )
    assert s.llm.api_key is not None
    assert s.llm.api_key.get_secret_value() == secret
    for rendered in (repr(s), str(s), s.model_dump_json(), str(s.model_dump())):
        assert secret not in rendered
        assert emb_secret not in rendered


def test_api_key_in_yaml_explicitly_rejected(config_dir: Path, tmp_path: Path) -> None:
    tmp_cfg = tmp_path / "cfg"
    shutil.copytree(config_dir, tmp_cfg)
    text = (tmp_cfg / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace("llm:\n", 'llm:\n  api_key: "should-not-be-allowed"\n', 1)
    (tmp_cfg / "settings.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="environment variables only"):
        load_settings(config_dir=tmp_cfg, environ={})


def test_invalid_weights_and_bounds_rejected(config_dir: Path) -> None:
    bad_weights = {
        "w_long": 0.6,
        "w_recent": 0.1,
        "w_know": 0.1,
        "w_inter": 0.1,
        "w_nov": 0.1,
        "w_mode": 0.1,
    }
    with pytest.raises(ConfigError, match="sum to 1.0"):
        load_settings(
            config_dir=config_dir, environ={}, overrides={"selection": {"weights": bad_weights}}
        )

    with pytest.raises(ConfigError, match="min_count <= target_count <= max_count"):
        load_settings(
            config_dir=config_dir,
            environ={},
            overrides={"assessment": {"min_count": 7, "target_count": 5, "max_count": 8}},
        )

    with pytest.raises(ConfigError):
        load_settings(
            config_dir=config_dir, environ={}, overrides={"review": {"max_revision_rounds": 4}}
        )

    with pytest.raises(ConfigError):
        load_settings(config_dir=config_dir, environ={}, overrides={"planner": {"max_replan": 2}})


def test_embedding_inherit_key_host_rule(config_dir: Path) -> None:
    llm_key = "llm-shared-key-12345678"
    ok = load_settings(
        config_dir=config_dir,
        environ={"LLM_API_KEY": llm_key, "EMBEDDING_BASE_URL": "https://api.openai.com/v1"},
        overrides={"embedding": {"inherit_llm_key": True}},
    )
    assert ok.embedding.api_key is not None
    assert ok.embedding.api_key.get_secret_value() == llm_key

    with pytest.raises(ConfigError, match="same host"):
        load_settings(
            config_dir=config_dir,
            environ={"LLM_API_KEY": llm_key},
            overrides={
                "embedding": {
                    "inherit_llm_key": True,
                    "base_url": "http://localhost:11434/v1",
                }
            },
        )


def test_stage_overrides(config_dir: Path) -> None:
    s = load_settings(config_dir=config_dir, environ={})
    s2 = load_settings(
        config_dir=config_dir,
        environ={},
        overrides={
            "llm": {
                "model": "base-model",
                "temperature": 0.3,
                "stage_overrides": {"writer": {"model": "w-model", "temperature": 0.8}},
            }
        },
    )
    assert s2.llm.stage_params("reviewer") == ("base-model", 0.3)
    assert s2.llm.stage_params("writer") == ("w-model", 0.8)
    assert s.llm.stage_params("writer") != ("w-model", 0.8)  # base config untouched

    # Deep merge keeps sibling keys inside nested mappings (e.g. pricing).
    merged = load_settings(
        config_dir=config_dir,
        environ={},
        overrides={"llm": {"pricing": {"input_per_million": 1.25}}},
    )
    assert merged.llm.pricing.input_per_million == 1.25
    assert merged.llm.pricing.output_per_million is None


def test_private_state_isolation_boundary(tmp_path: Path, public_repo_dir: Path) -> None:
    outside = tmp_path / "outside-private"
    assert assert_private_state_outside_public(outside, public_repo_dir) == outside.resolve()

    inside = public_repo_dir / "data" / "feedback"
    with pytest.raises(PrivacyViolationError):
        assert_private_state_outside_public(inside, public_repo_dir)

    # Symlink pointing inside public repo must also be caught via resolve().
    link = tmp_path / "sneaky-link"
    link.symlink_to(inside, target_is_directory=True)
    inside.mkdir(parents=True)
    link.unlink()
    link.symlink_to(inside, target_is_directory=True)
    with pytest.raises(PrivacyViolationError):
        assert_private_state_outside_public(link, public_repo_dir)

    # CI explicit git-exclusion mode requires .git/info/exclude entry.
    ci_dir = public_repo_dir / ".private-state"
    with pytest.raises(PrivacyViolationError):
        assert_private_state_outside_public(
            ci_dir, public_repo_dir, allow_inside_public_with_git_exclusion=True
        )
    exclude = public_repo_dir / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text(".private-state/\n", encoding="utf-8")
    assert (
        assert_private_state_outside_public(
            ci_dir, public_repo_dir, allow_inside_public_with_git_exclusion=True
        )
        == ci_dir.resolve()
    )


def test_private_dir_via_env_enforces_isolation(config_dir: Path) -> None:
    bad_env = {"CE_PRIVATE_STATE_DIR": str(config_dir.parent / "data" / "feedback")}
    # env isolation check runs against real public repo root (config_dir.parent).
    with pytest.raises(PrivacyViolationError):
        load_settings(config_dir=config_dir, environ=bad_env)
