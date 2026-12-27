from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from tests.factories import make_article, make_concept

from cognitive_engine.core.config import (
    ConfigError,
    load_settings,
    parse_dotenv,
)
from cognitive_engine.feedback.update import (
    apply_feedback_to_profile_store,
    make_empty_domain_profile_store,
)
from cognitive_engine.knowledge.apply import apply_knowledge_delta
from cognitive_engine.retrieval.store import EmbeddingIndex
from cognitive_engine.schemas.common import EmbeddingNamespace
from cognitive_engine.schemas.embedding import EmbeddingManifest
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.feedback import FeedbackResponse, FeedbackSubmission
from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    KeywordRegistry,
    KnowledgeDelta,
    TheoryRegistry,
)


def test_parse_dotenv_and_loading_precedence(tmp_path: Path, config_dir: Path, monkeypatch) -> None:
    parsed = parse_dotenv(
        "\n".join(
            [
                "# comment line",
                "export LLM_MODEL='model-from-dotenv'",
                'LLM_API_KEY="sk-dotenv-secret-123456"',
                "EMBEDDING_DIM=2560  # inline comment stripped",
                "CUSTOM_STAGE_KEY = stage-secret-987654",
                "1BAD_KEY=ignored",
                "NOT_A_VALID_LINE",
            ]
        )
    )
    assert parsed["LLM_MODEL"] == "model-from-dotenv"
    assert parsed["EMBEDDING_DIM"] == "2560"
    assert parsed["CUSTOM_STAGE_KEY"] == "stage-secret-987654"
    assert "1BAD_KEY" not in parsed

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "LLM_MODEL=dotenv-model\n"
        "LLM_API_KEY=sk-dotenv-secret-123456\n"
        "CUSTOM_STAGE_KEY=stage-secret-987654\n"
        "CE_PRIVATE_STATE_DIR=/tmp/ce-phase3-test-private\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    # environ=None reads dotenv; process env overrides dotenv.
    s = load_settings(config_dir=config_dir, dotenv_path=dotenv_file)
    assert s.llm.model == "dotenv-model"
    assert (
        s.llm.api_key is not None and s.llm.api_key.get_secret_value() == "sk-dotenv-secret-123456"
    )
    assert s.private_state.dir == "/tmp/ce-phase3-test-private"

    monkeypatch.setenv("LLM_MODEL", "process-env-model")
    s_proc = load_settings(config_dir=config_dir, dotenv_path=dotenv_file)
    assert s_proc.llm.model == "process-env-model"

    # Explicit environ={} completely isolates from .env and process env.
    s_iso = load_settings(config_dir=config_dir, environ={}, dotenv_path=dotenv_file)
    assert s_iso.llm.model == "" and s_iso.llm.api_key is None


def test_per_stage_llm_provider_routing_and_key_safety(
    tmp_path: Path, config_dir: Path, monkeypatch
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "LLM_API_KEY=base-llm-secret-12345\nDEEPSEEK_STAGE_KEY=stage-deepseek-secret-999\n",
        encoding="utf-8",
    )
    overrides = {
        "llm": {
            "model": "base-model",
            "base_url": "https://relay.example.test/v1",
            "stage_overrides": {
                "writer": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "temperature": None,
                    "api_key_env": "DEEPSEEK_STAGE_KEY",
                },
                "reviewer": {"model": "reviewer-model"},
                "zpd": {
                    "base_url": "https://other-host.example.test/v1",
                    "model": "other-model",
                },
            },
        }
    }
    s = load_settings(config_dir=config_dir, dotenv_path=dotenv_file, overrides=overrides)
    w_cfg = s.resolve_stage_llm("writer")
    assert w_cfg.model == "deepseek-chat"
    assert w_cfg.base_url == "https://api.deepseek.com/v1"
    assert w_cfg.provider == "deepseek"
    assert w_cfg.temperature is None  # explicit null temperature preserved (omit param)
    assert (
        w_cfg.api_key is not None
        and w_cfg.api_key.get_secret_value() == "stage-deepseek-secret-999"
    )

    # Secrets NEVER leak via repr or serialization of Settings or resolved LLMSettings.
    assert "stage-deepseek-secret-999" not in repr(s)
    assert "stage-deepseek-secret-999" not in s.model_dump_json()
    assert "stage-deepseek-secret-999" not in w_cfg.model_dump_json()
    assert "base-llm-secret-12345" not in w_cfg.model_dump_json()

    # Un-overridden stage inherits base model/provider/key.
    r_cfg = s.resolve_stage_llm("reviewer")
    assert r_cfg.model == "reviewer-model" and r_cfg.base_url == "https://relay.example.test/v1"

    # Different base_url host WITHOUT explicit api_key_env is blocked (key-leak guard).
    with pytest.raises(ConfigError, match="api_key_env"):
        s.resolve_stage_llm("zpd")

    # Missing api_key_env value in environment raises ConfigError naming the env var (not secret).
    s_missing = load_settings(
        config_dir=config_dir,
        environ={"LLM_API_KEY": "base-key-12345678"},
        overrides={
            "llm": {
                "model": "m",
                "stage_overrides": {
                    "research": {
                        "base_url": "https://other.example.test/v1",
                        "model": "m2",
                        "api_key_env": "MISSING_ENV_SECRET_VAR",
                    }
                },
            }
        },
    )
    with pytest.raises(ConfigError, match="MISSING_ENV_SECRET_VAR"):
        s_missing.resolve_stage_llm("research")

    # Raw api_key inside stage_overrides rejected by extra='forbid'.
    with pytest.raises(ConfigError, match="validation failed"):
        load_settings(
            config_dir=config_dir,
            environ={},
            overrides={"llm": {"stage_overrides": {"writer": {"api_key": "plaintext-key"}}}},
        )


def test_flat_per_agent_env_overrides_routing_merging_and_secret_safety(
    config_dir: Path,
) -> None:
    roles = {
        "explorer": "EXPLORER",
        "planner": "PLANNER",
        "zpd": "ZPD",
        "researcher": "RESEARCHER",
        "writer": "WRITER",
        "reviewer": "REVIEWER",
        "knowledge_updater": "KNOWLEDGE_UPDATER",
    }
    env = {
        "LLM_API_KEY": "base-secret-123456",
        "LLM_BASE_URL": "https://base.example.test/v1",
        "LLM_MODEL": "base-model",
        "EMBEDDING_API_KEY": "embed-secret-123456",
    }
    for role, prefix in roles.items():
        env.update(
            {
                f"{prefix}_PROVIDER": "openai_compatible",
                f"{prefix}_BASE_URL": f"https://{role}.example.test/v1",
                f"{prefix}_MODEL": f"{role}-model",
                f"{prefix}_API_KEY": f"{role}-secret-123456",
                f"{prefix}_TEMPERATURE": "0.25",
                f"{prefix}_MAX_OUTPUT_TOKENS": "4321",
            }
        )
    s = load_settings(config_dir=config_dir, environ=env)
    # Every role is resolved to its dedicated endpoint and key, without the raw secret
    # ever entering the Settings/YAML model.
    for role, prefix in roles.items():
        cfg = s.resolve_stage_llm(role)
        assert cfg.base_url == f"https://{role}.example.test/v1"
        assert cfg.model == f"{role}-model"
        assert cfg.temperature == 0.25
        assert cfg.max_output_tokens == 4321
        assert cfg.api_key is not None
        assert cfg.api_key.get_secret_value() == f"{role}-secret-123456"
        assert s.llm.stage_overrides[role].api_key_env == f"{prefix}_API_KEY"
        assert f"{role}-secret-123456" not in repr(s)
        assert f"{role}-secret-123456" not in s.model_dump_json()
    # Fine-grained call keys fall back to their role override.
    hints = s.resolve_stage_llm("explorer_hints")
    assert hints.model == "explorer-model" and hints.base_url == "https://explorer.example.test/v1"
    plan = s.resolve_stage_llm("research_synthesize")
    assert plan.model == "researcher-model"
    assert s.resolve_stage_llm("value_assess").model == "planner-model"
    assert s.resolve_stage_llm("learning_plan").model == "planner-model"
    assert s.resolve_stage_llm("research_plan").model == "researcher-model"

    # Template-style blanks are ignored and never create overrides.
    blank_env = {"LLM_API_KEY": "base-secret-123456", "LLM_MODEL": "base-model"}
    for _, prefix in roles.items():
        for suffix in (
            "PROVIDER",
            "BASE_URL",
            "MODEL",
            "API_KEY",
            "TEMPERATURE",
            "MAX_OUTPUT_TOKENS",
        ):
            blank_env[f"{prefix}_{suffix}"] = ""
    s_blank = load_settings(config_dir=config_dir, environ=blank_env)
    assert s_blank.llm.stage_overrides == {}

    # Key-only override reuses base endpoint/model with a dedicated credential.
    s_key = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_API_KEY": "base-secret-123456",
            "LLM_BASE_URL": "https://base.example.test/v1",
            "LLM_MODEL": "base-model",
            "WRITER_API_KEY": "writer-only-secret-123456",
        },
    )
    w_only = s_key.resolve_stage_llm("writer")
    assert w_only.base_url == "https://base.example.test/v1"
    assert w_only.model == "base-model"
    assert w_only.api_key is not None
    assert w_only.api_key.get_secret_value() == "writer-only-secret-123456"

    # Explicit "null" temperature is preserved (used to omit the parameter).
    s_null = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_API_KEY": "base-secret-123456",
            "LLM_BASE_URL": "https://base.example.test/v1",
            "LLM_MODEL": "base-model",
            "REVIEWER_API_KEY": "reviewer-secret-123456",
            "REVIEWER_TEMPERATURE": "null",
        },
    )
    assert "temperature" in s_null.llm.stage_overrides["reviewer"].model_fields_set
    assert s_null.resolve_stage_llm("reviewer").temperature is None

    # Malformed numeric env values fail loudly naming the variable, never the secret.
    with pytest.raises(ConfigError, match="WRITER_MAX_OUTPUT_TOKENS"):
        load_settings(
            config_dir=config_dir,
            environ={
                "LLM_API_KEY": "base-secret-123456",
                "WRITER_API_KEY": "writer-secret-123456",
                "WRITER_MAX_OUTPUT_TOKENS": "not-an-int",
            },
        )


def test_env_example_lists_every_per_agent_variable(repo_root: Path) -> None:
    template = (repo_root / ".env.example").read_text(encoding="utf-8")
    for prefix in (
        "LLM_SECONDARY",
        "EXPLORER",
        "PLANNER",
        "ZPD",
        "RESEARCHER",
        "WRITER",
        "REVIEWER",
        "KNOWLEDGE_UPDATER",
    ):
        for suffix in (
            "PROVIDER",
            "BASE_URL",
            "MODEL",
            "API_KEY",
            "TEMPERATURE",
            "MAX_OUTPUT_TOKENS",
        ):
            assert f"{prefix}_{suffix}=" in template
    for key in ("TAVILY_API_KEY", "LLM_SECONDARY_API_KEY", "DEEPSEEK_OFFICIAL_API_KEY"):
        assert f"\n{key}=\n" in template


def _validate_with_exported(repo_root: Path, filename: str, payload: dict) -> None:
    schema = json.loads((repo_root / "schemas" / filename).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = list(validator.iter_errors(payload))
    assert errors == [], f"{filename} validation failed: {errors[:3]}"


def test_new_json_schemas_validate_real_instances(repo_root: Path, tmp_path: Path) -> None:
    # All exported JSON Schema files exist and are valid Draft 2020-12 schemas.
    schema_files = sorted((repo_root / "schemas").glob("*.schema.json"))
    assert len(schema_files) >= 22
    for path in schema_files:
        Draft202012Validator.check_schema(json.loads(path.read_text(encoding="utf-8")))

    settings = load_settings(config_dir=None, environ={})
    art = make_article()
    _validate_with_exported(repo_root, "article.schema.json", art.model_dump(mode="json"))

    sub = FeedbackSubmission(
        article_id=art.article_id,
        exported_at="2026-12-24T08:00:00Z",
        responses=[
            FeedbackResponse(question_id="q1", confidence_state="sure", selected_option_ids=["o2"])
        ],
    )
    _validate_with_exported(
        repo_root, "feedback_submission.schema.json", sub.model_dump(mode="json")
    )

    store, rec = apply_feedback_to_profile_store(
        make_empty_domain_profile_store(settings.feedback),
        art,
        sub,
        settings.feedback,
        now_iso="2026-12-24T08:05:00Z",
    )
    _validate_with_exported(repo_root, "domain_profiles.schema.json", store.model_dump(mode="json"))
    _validate_with_exported(repo_root, "feedback_record.schema.json", rec.model_dump(mode="json"))

    cpt = make_concept("信息熵")
    c_reg = ConceptRegistry(updated_at="2026-12-24T05:00:00Z", concepts={cpt.concept_id: cpt})
    _validate_with_exported(
        repo_root, "concept_registry.schema.json", c_reg.model_dump(mode="json")
    )

    t_reg = TheoryRegistry(updated_at="2026-12-24T05:00:00Z", theories={})
    k_reg = KeywordRegistry(updated_at="2026-12-24T05:00:00Z", keywords={})
    delta = KnowledgeDelta(
        covered_topic_statement="本文系统梳理了信息熵的统计定义及其与热力学第二定律的对应关系。",
        future_exploration_leads=["最大熵原理的变分推导", "统计系综的等价性条件"],
    )
    nc, nt, nk, archive = apply_knowledge_delta(
        concepts=c_reg,
        theories=t_reg,
        keywords=k_reg,
        article=art,
        delta=delta,
        now_iso="2026-12-24T08:10:00Z",
    )
    assert archive.article_id == art.article_id
    _validate_with_exported(repo_root, "knowledge_delta.schema.json", delta.model_dump(mode="json"))
    _validate_with_exported(repo_root, "keyword_registry.schema.json", nk.model_dump(mode="json"))
    _validate_with_exported(repo_root, "theory_registry.schema.json", nt.model_dump(mode="json"))
    _validate_with_exported(repo_root, "concept_registry.schema.json", nc.model_dump(mode="json"))

    cand = TopicCandidate(
        candidate_id="cand_0000000000aa",
        run_id="20261224T053000Z-abc123",
        created_at="2026-12-24T05:30:00Z",
        title="信息熵与最大熵原理",
        topic_description="讨论给定约束条件下最大熵分布的变分推导过程，以及它与统计物理系综之间的联系。",
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["信息熵", "最大熵", "变分法"],
        slug_hint="max-entropy-principle",
        exploration_mode="deepening",
    )
    _validate_with_exported(repo_root, "topic_candidate.schema.json", cand.model_dump(mode="json"))

    idx = EmbeddingIndex(
        tmp_path / "emb",
        model=settings.embedding.model or "mock-emb",
        dim=settings.embedding.dim,
    )
    m: EmbeddingManifest = idx.manifest()
    _validate_with_exported(repo_root, "embedding_manifest.schema.json", m.model_dump(mode="json"))
    assert EmbeddingNamespace.ARTICLE_TITLE.value in m.namespaces
