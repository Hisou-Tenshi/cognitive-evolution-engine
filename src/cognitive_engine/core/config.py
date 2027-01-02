"""Configuration loading: YAML, env overrides, SecretStr keys, and privacy path checks."""

from __future__ import annotations

import importlib.util
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationError,
    model_validator,
)

from cognitive_engine.core.errors import ConfigError, PrivacyViolationError
from cognitive_engine.schemas.taxonomy import DisciplinesFile
from cognitive_engine.utils.jsonio import read_json

SCHEMA_NAMESPACE_KEYS = (
    "article_title",
    "article_summary",
    "concept_description",
    "topic_description",
)
WEIGHT_KEYS = ("w_long", "w_recent", "w_know", "w_inter", "w_nov", "w_mode")
MODE_KEYS = ("deepening", "adjacent", "interdisciplinary", "frontier")


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _validate_share_map(
    value: dict[str, float], expected_keys: tuple[str, ...], label: str
) -> dict[str, float]:
    if set(value.keys()) != set(expected_keys):
        raise ValueError(f"{label} keys must be {sorted(expected_keys)}")
    if any(v < 0 for v in value.values()):
        raise ValueError(f"{label} values must be non-negative")
    if abs(sum(value.values()) - 1.0) > 1e-6:
        raise ValueError(f"{label} values must sum to 1.0")
    return value


class RuntimeSettings(SettingsModel):
    timezone: str = "Asia/Shanghai"
    recent_window: int = Field(default=30, ge=1, le=1000)
    save_full_contexts: bool = True

    @model_validator(mode="after")
    def _check_tz(self) -> RuntimeSettings:
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown timezone: {self.timezone}") from exc
        return self


class PrivateStateSettings(SettingsModel):
    dir: str = ""
    repo: str = ""
    auto_push: bool = True
    git_sync_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    git_max_retries: int = Field(default=2, ge=0, le=5)


class PricingSettings(SettingsModel):
    input_per_million: float | None = Field(default=None, ge=0)
    output_per_million: float | None = Field(default=None, ge=0)


_ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")


class LLMStageOverride(SettingsModel):
    """Per-stage model/provider routing override.

    Never carries a raw API key: use ``api_key_env`` to name an environment variable.
    """

    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(default=None, gt=0, le=128000)
    api_key_env: str | None = None

    @model_validator(mode="after")
    def _check_api_key_env(self) -> LLMStageOverride:
        if self.api_key_env is not None and not _ENV_VAR_NAME_RE.match(self.api_key_env):
            raise ValueError("api_key_env must be an UPPERCASE environment variable name")
        if self.base_url is not None:
            parsed = urlparse(self.base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("stage override base_url must be a valid http(s) URL")
        return self


# Call-level stage keys fall back to role-level override keys (Phase 4 multi-provider split).
STAGE_ROLE_FALLBACKS: dict[str, str] = {
    "explorer_hints": "explorer",
    "explorer_candidates": "explorer",
    "value_assess": "planner",
    "dedup_judge": "planner",
    "learning_plan": "planner",
    "zpd": "zpd",
    "research_plan": "researcher",
    "research_synthesize": "researcher",
    "writer": "writer",
    "reviewer": "reviewer",
    "knowledge_updater": "knowledge_updater",
}


class LLMSettings(SettingsModel):
    provider: str = "openai_compatible"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    temperature: float | None = Field(default=0.4, ge=0.0, le=2.0)
    max_output_tokens: int = Field(default=8192, gt=0, le=128000)
    timeout_seconds: float = Field(default=300.0, gt=0)
    # Prefer OpenAI-compatible SSE streaming.  A gateway that explicitly rejects the
    # stream parameter/stream_options still gets a normal JSON-completion fallback.
    stream: bool = True
    # Abort and retry when no visible output token arrives within this many seconds.
    first_token_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    max_retries: int = Field(default=2, ge=0, le=5)
    schema_parse_retries: int = Field(default=1, ge=0, le=3)
    supports_json_schema: bool = True
    # When True, the base ``llm`` config (e.g. DeepSeek) is the first fallback for every
    # stage: unset stage overrides already resolve to it, and stage overrides that are
    # misconfigured (ConfigError) or fail at runtime (FatalError / retries exhausted /
    # schema validation exhausted) automatically retry once against the base llm config.
    # BudgetExceededError never falls back (hard cap always wins).
    fallback_to_default: bool = True
    # Optional emergency role follows the secondary fallback and precedes official DeepSeek.
    emergency_fallback_role: str | None = None
    stage_overrides: dict[str, LLMStageOverride] = Field(default_factory=dict)
    pricing: PricingSettings = Field(default_factory=PricingSettings)
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)

    def _override(self, stage: str) -> LLMStageOverride | None:
        direct = self.stage_overrides.get(stage)
        if direct is not None:
            return direct
        role_key = STAGE_ROLE_FALLBACKS.get(stage)
        if role_key and role_key != stage:
            return self.stage_overrides.get(role_key)
        return None

    def stage_params(self, stage: str) -> tuple[str, float | None]:
        override = self._override(stage)
        model = self.model
        temperature = self.temperature
        if override is not None:
            if override.model:
                model = override.model
            if "temperature" in override.model_fields_set:
                temperature = override.temperature
        return model, temperature

    def stage_max_output_tokens(self, stage: str) -> int:
        override = self._override(stage)
        if override is not None and override.max_output_tokens is not None:
            return override.max_output_tokens
        return self.max_output_tokens

    def resolve_for_stage(
        self, stage: str, environ: Mapping[str, str] | None = None
    ) -> LLMSettings:
        """Return a new LLMSettings with per-stage provider/base_url/model/key resolved.

        Resolution order: exact ``stage_overrides[stage]`` -> role-level fallback key (e.g.
        ``explorer_candidates`` falls back to ``explorer``) -> base ``llm`` settings.
        The returned copy has ``stage_overrides={}`` so downstream calls never double-apply.
        """
        override = self._override(stage)
        if override is None:
            return self.model_copy(deep=True, update={"stage_overrides": {}})

        base_url = override.base_url or self.base_url
        base_host = urlparse(self.base_url).hostname
        target_host = urlparse(base_url).hostname
        if target_host != base_host and not override.api_key_env:
            raise ConfigError(
                f"LLM stage override for '{stage}' changes base_url host; "
                "set api_key_env explicitly to avoid sending the default key to another host"
            )

        api_key = self.api_key
        if override.api_key_env:
            env = os.environ if environ is None else environ
            raw_key = (env.get(override.api_key_env) or "").strip()
            if not raw_key:
                raise ConfigError(
                    f"LLM stage override for '{stage}' requires environment variable "
                    f"{override.api_key_env} to be set (value never logged)"
                )
            api_key = SecretStr(raw_key)

        return self.model_copy(
            deep=True,
            update={
                "provider": override.provider or self.provider,
                "base_url": base_url,
                "model": override.model or self.model,
                "temperature": override.temperature
                if "temperature" in override.model_fields_set
                else self.temperature,
                "max_output_tokens": override.max_output_tokens
                if override.max_output_tokens is not None
                else self.max_output_tokens,
                "api_key": api_key,
                "stage_overrides": {},
            },
        )


class EmbeddingSettings(SettingsModel):
    provider: str = "openai_compatible"
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = ""
    dim: int = Field(default=1024, gt=0, le=8192)
    # When True, send ``dimensions: dim`` in /embeddings requests (e.g. Qwen text-embedding
    # accepts explicit dimensions such as 1536/2048/2560; verified against the real API).
    # Default False keeps compatibility with OpenAI-compatible servers that reject unknown fields.
    send_dimensions: bool = False
    batch_size: int = Field(default=32, gt=0, le=256)
    timeout_seconds: float = Field(default=60.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    inherit_llm_key: bool = False
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)


class BudgetSettings(SettingsModel):
    max_total_llm_calls: int = Field(default=30, gt=0)
    max_total_tokens: int = Field(default=400000, gt=0)
    max_cost_usd: float = Field(default=2.0, gt=0)


class SelectionSettings(SettingsModel):
    weights: dict[str, float]
    nov_beta: float = Field(default=0.6, ge=0.0, le=1.0)
    det_novelty_alpha: dict[str, float]
    mode_targets: dict[str, float]
    cold_discipline_threshold: float = Field(default=0.03, ge=0.0, le=1.0)
    allow_new_case_only: bool = False

    @model_validator(mode="after")
    def _check_weights(self) -> SelectionSettings:
        _validate_share_map(self.weights, WEIGHT_KEYS, "selection.weights")
        _validate_share_map(self.det_novelty_alpha, ("sem", "kw", "dom"), "det_novelty_alpha")
        _validate_share_map(self.mode_targets, MODE_KEYS, "mode_targets")
        return self


class CandidatesSettings(SettingsModel):
    target_count: int = Field(default=10, ge=1, le=50)
    min_valid_count: int = Field(default=3, ge=1, le=50)
    dedup_max_judge: int = Field(default=10, ge=1, le=50)
    recall_top_k: dict[str, int]
    zpd_top_k: int = Field(default=3, ge=1, le=20)

    @model_validator(mode="after")
    def _check_candidates(self) -> CandidatesSettings:
        if self.min_valid_count > self.target_count:
            raise ValueError("candidates.min_valid_count must be <= target_count")
        if set(self.recall_top_k.keys()) != set(SCHEMA_NAMESPACE_KEYS):
            raise ValueError(f"recall_top_k keys must be {sorted(SCHEMA_NAMESPACE_KEYS)}")
        if any(v < 1 for v in self.recall_top_k.values()):
            raise ValueError("recall_top_k values must be >= 1")
        if self.zpd_top_k > self.dedup_max_judge:
            raise ValueError("candidates.zpd_top_k must be <= dedup_max_judge")
        return self


class PlannerSettings(SettingsModel):
    max_replan: int = Field(default=1, ge=0, le=1)


class AssessmentSettings(SettingsModel):
    min_count: int = Field(default=4, ge=4, le=8)
    max_count: int = Field(default=8, ge=4, le=8)
    target_count: int = Field(default=6, ge=4, le=8)
    dimension_weights: dict[str, float]
    multiple_choice_probability: float = Field(default=0.35, ge=0.0, le=1.0)
    multi_select_partial_credit: bool = False

    @model_validator(mode="after")
    def _check_assessment(self) -> AssessmentSettings:
        if not (self.min_count <= self.target_count <= self.max_count):
            raise ValueError(
                "assessment counts must satisfy min_count <= target_count <= max_count"
            )
        _validate_share_map(
            self.dimension_weights,
            ("concept", "mechanism", "transfer"),
            "assessment.dimension_weights",
        )
        return self


class FeedbackSettings(SettingsModel):
    prior_alpha: float = Field(default=2.0, gt=0)
    prior_beta: float = Field(default=2.0, gt=0)
    base_weight: float = Field(default=0.8, gt=0)
    unknown_unsolvable_weight_factor: float = Field(default=0.5, gt=0, le=1.0)
    max_weight_per_question: float = Field(default=0.8, gt=0)
    max_weight_per_article: float = Field(default=2.0, gt=0)
    confidence_half_saturation: float = Field(default=5.0, gt=0)
    recent_signal_window: int = Field(default=20, ge=5, le=500)
    unreadable_ratio_threshold: float = Field(default=0.3, ge=0.0, le=1.0)
    guessing_ratio_threshold: float = Field(default=0.4, ge=0.0, le=1.0)
    signal_min_samples: int = Field(default=5, ge=1, le=500)
    low_confidence_band_ceiling: float = Field(default=0.2, gt=0.0, lt=1.0)
    # 成本守卫：连续 N 天（按站点时区）没有任何反馈时，DailyPipeline 跳过当天新文章 run；
    # 站点主提交任意反馈后下一次 run 自动恢复。设为 null 关闭；从未有过反馈时不暂停（冷启动）。
    pause_after_idle_days: int | None = Field(default=7, ge=1)

    @model_validator(mode="after")
    def _check_feedback(self) -> FeedbackSettings:
        if self.base_weight > self.max_weight_per_question:
            raise ValueError("feedback.base_weight must be <= max_weight_per_question")
        if self.max_weight_per_question > self.max_weight_per_article:
            raise ValueError("feedback.max_weight_per_question must be <= max_weight_per_article")
        return self


class ReviewSettings(SettingsModel):
    max_revision_rounds: int = Field(default=3, ge=0, le=3)
    on_exhausted: Literal["abort", "awaiting_approval"] = "abort"
    min_article_chars: int = Field(default=2200, ge=500)
    max_article_chars: int = Field(default=12000, ge=1000)

    @model_validator(mode="after")
    def _check_review(self) -> ReviewSettings:
        if self.min_article_chars > self.max_article_chars:
            raise ValueError("review.min_article_chars must be <= max_article_chars")
        return self


class ResearchSettings(SettingsModel):
    web_search_provider: Literal["none", "tavily", "brave"] = "none"
    tavily_search_depth: Literal["basic", "advanced"] = "basic"
    # Reserved final general-search fallback: DeepSeek built-in paid search (disabled by default;
    # enable after configuring the endpoint URL/model/API key env). Appended LAST in search chain.
    deepseek_search_enabled: bool = False
    deepseek_search_endpoint_url: str = ""
    deepseek_search_model: str = ""
    deepseek_search_api_key_env: str = "LLM_API_KEY"
    max_search_queries: int = Field(default=8, ge=1, le=50)
    max_run_search_queries: int = Field(default=24, ge=1, le=500)
    max_results_per_query: int = Field(default=8, ge=1, le=50)
    max_pages_to_fetch: int = Field(default=15, ge=1, le=100)
    max_run_pages_fetched: int = Field(default=45, ge=1, le=2000)
    max_kept_sources: int = Field(default=12, ge=1, le=50)
    min_verified_sources: int = Field(default=4, ge=1, le=50)
    min_foundational_sources: int = Field(default=1, ge=0, le=50)
    min_evidence_sources: int = Field(default=1, ge=0, le=50)
    max_chars_per_source: int = Field(default=8000, ge=500)
    max_total_material_chars: int = Field(default=60000, ge=2000)
    fetch_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    crossref_mailto: str = ""
    allowed_domains_priority: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_research(self) -> ResearchSettings:
        if self.min_foundational_sources > self.min_verified_sources:
            raise ValueError("min_foundational_sources must be <= min_verified_sources")
        if self.min_evidence_sources > self.min_verified_sources:
            raise ValueError("min_evidence_sources must be <= min_verified_sources")
        if self.min_foundational_sources + self.min_evidence_sources > self.min_verified_sources:
            raise ValueError(
                "min_foundational_sources + min_evidence_sources must be <= min_verified_sources"
            )
        if self.min_verified_sources > self.max_kept_sources:
            raise ValueError("min_verified_sources must be <= max_kept_sources")
        if self.max_run_search_queries < self.max_search_queries:
            raise ValueError("max_run_search_queries must be >= max_search_queries")
        if self.max_run_pages_fetched < self.max_pages_to_fetch:
            raise ValueError("max_run_pages_fetched must be >= max_pages_to_fetch")
        if self.deepseek_search_enabled and not self.deepseek_search_endpoint_url.strip():
            raise ValueError(
                "deepseek_search_enabled requires deepseek_search_endpoint_url to be set"
            )
        if self.deepseek_search_endpoint_url.strip():
            parsed = urlparse(self.deepseek_search_endpoint_url.strip())
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("deepseek_search_endpoint_url must be a valid http(s) URL")
        if not _ENV_VAR_NAME_RE.match(self.deepseek_search_api_key_env):
            raise ValueError("deepseek_search_api_key_env must be an UPPERCASE env var name")
        return self


class SiteSettings(SettingsModel):
    title: str = "Cognitive Evolution Engine"
    domain: str = ""
    base_url: str = ""
    base_path: str = ""
    # Base URL of the Cloudflare feedback relay. Empty disables the community form.
    feedback_api_base: str = ""

    @model_validator(mode="after")
    def _check_base_path(self) -> SiteSettings:
        if self.base_path and not self.base_path.startswith("/"):
            raise ValueError("site.base_path must start with '/' when non-empty")
        if self.feedback_api_base:
            if not self.feedback_api_base.startswith("https://"):
                raise ValueError("site.feedback_api_base must be an https:// origin")
            self.feedback_api_base = self.feedback_api_base.rstrip("/")
        return self


class GitSettings(SettingsModel):
    public_auto_commit: bool = False
    public_push: bool = False


class Settings(SettingsModel):
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    private_state: PrivateStateSettings = Field(default_factory=PrivateStateSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    budgets: BudgetSettings = Field(default_factory=BudgetSettings)
    selection: SelectionSettings
    candidates: CandidatesSettings = Field(default_factory=CandidatesSettings)
    planner: PlannerSettings = Field(default_factory=PlannerSettings)
    assessment: AssessmentSettings
    feedback: FeedbackSettings = Field(default_factory=FeedbackSettings)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    research: ResearchSettings = Field(default_factory=ResearchSettings)
    site: SiteSettings = Field(default_factory=SiteSettings)
    git: GitSettings = Field(default_factory=GitSettings)
    _environ: dict[str, str] = PrivateAttr(default_factory=dict)

    def resolve_stage_llm(self, stage: str) -> LLMSettings:
        """Resolve stage-specific LLM settings using the environment captured at load time."""
        return self.llm.resolve_for_stage(stage, self._environ)

    def resolve_official_deepseek(self) -> LLMSettings | None:
        """Reserve this key for the official API, independent of all relay/role overrides."""
        key = self._environ.get("DEEPSEEK_OFFICIAL_API_KEY", "").strip()
        if not key:
            return None
        model = self._environ.get("DEEPSEEK_OFFICIAL_MODEL", "").strip() or "deepseek-v4-pro"
        return self.llm.model_copy(
            deep=True,
            update={
                "provider": "openai_compatible",
                "base_url": "https://api.deepseek.com",
                "api_key": SecretStr(key),
                "model": model,
                "supports_json_schema": False,
                "stage_overrides": {},
            },
        )

    @model_validator(mode="after")
    def _check_cross_section_rules(self) -> Settings:
        if self.embedding.inherit_llm_key:
            llm_host = urlparse(self.llm.base_url).hostname
            emb_host = urlparse(self.embedding.base_url).hostname
            if not llm_host or llm_host != emb_host:
                raise ValueError(
                    "embedding.inherit_llm_key requires embedding.base_url to have the "
                    "same host as llm.base_url"
                )
        return self


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_env_module(config_dir: Path) -> Any:
    env_path = config_dir / "env.py"
    if not env_path.is_file():
        raise ConfigError(f"Missing environment registry file: {env_path}")
    spec = importlib.util.spec_from_file_location("_ce_config_env_registry", env_path)
    if spec is None or spec.loader is None:
        raise ConfigError(f"Could not load env registry module: {env_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _deep_set(dotted_path: str, value: Any, target: dict[str, Any]) -> None:
    parts = dotted_path.split(".")
    cursor = target
    for part in parts[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[parts[-1]] = value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge mapping values without mutating either input."""
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def assert_private_state_outside_public(
    private_state_dir: str | Path,
    public_repo_root: str | Path,
    *,
    allow_inside_public_with_git_exclusion: bool = False,
) -> Path:
    """Resolve and enforce privacy boundary for private state storage.

    Local default: private directory must NOT be inside the public repository working tree.
    CI exception (explicitly enabled): directory inside public workspace is allowed only if it
    is listed in ``.git/info/exclude`` (checked by caller/workflow before use).
    """
    private_resolved = Path(private_state_dir).expanduser().resolve()
    public_resolved = Path(public_repo_root).expanduser().resolve()
    inside = private_resolved == public_resolved or public_resolved in private_resolved.parents
    if not inside:
        return private_resolved
    if not allow_inside_public_with_git_exclusion:
        raise PrivacyViolationError(
            "private_state.dir must resolve outside the public repository working tree"
        )
    rel = private_resolved.relative_to(public_resolved).as_posix().rstrip("/")
    exclude_file = public_resolved / ".git" / "info" / "exclude"
    if not exclude_file.is_file():
        raise PrivacyViolationError(f"Missing git exclude file: {exclude_file}")
    entries = {
        line.strip().rstrip("/")
        for line in exclude_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    if not (rel in entries or f"/{rel}" in entries):
        raise PrivacyViolationError(
            f"Private state directory '{rel}' is not excluded in .git/info/exclude"
        )
    return private_resolved


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines with stdlib only (supports quotes and optional 'export ')."""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_VAR_NAME_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        else:
            # Strip trailing unquoted inline comment introduced by whitespace + '#'.
            hash_idx = value.find(" #")
            if hash_idx != -1:
                value = value[:hash_idx].rstrip()
        result[key] = value
    return result


def load_dotenv_values(path: str | Path) -> dict[str, str]:
    dotenv_file = Path(path)
    if not dotenv_file.is_file():
        return {}
    return parse_dotenv(dotenv_file.read_text(encoding="utf-8"))


def _apply_stage_env_overrides(
    raw: dict[str, Any], env_map: Mapping[str, str], env_module: Any
) -> None:
    """Merge flat per-agent ``<PREFIX>_*`` variables into ``llm.stage_overrides``.

    Empty values are ignored so an untouched template or an unset GitHub Secret never
    creates a broken override. ``<PREFIX>_API_KEY`` contributes only the variable *name*
    to ``api_key_env``; the secret value stays in the environment map.
    """
    prefixes = getattr(env_module, "STAGE_ENV_PREFIXES", {})
    fields = getattr(env_module, "STAGE_ENV_FIELDS", {})
    if not prefixes:
        return

    llm_raw = raw.setdefault("llm", {})
    if not isinstance(llm_raw, dict):
        raise ConfigError("settings.yaml llm section must be a mapping")
    stage_overrides = llm_raw.setdefault("stage_overrides", {})
    if stage_overrides is None:
        stage_overrides = {}
    if not isinstance(stage_overrides, dict):
        raise ConfigError("settings.yaml llm.stage_overrides must be a mapping")

    for role, prefix in prefixes.items():
        # A partial secondary config must never implicitly reuse the base credential.
        if role in {"secondary_fallback", "explorer_secondary"} and not env_map.get(
            f"{prefix}_API_KEY", ""
        ).strip():
            continue
        parsed: dict[str, Any] = {}
        for suffix, (field_name, caster_name) in fields.items():
            env_name = f"{prefix}_{suffix}"
            raw_value = env_map.get(env_name)
            if raw_value is None or raw_value.strip() == "":
                continue
            if suffix == "API_KEY":
                # Never copy the secret itself into settings/YAML. Resolution reads it
                # from the environment map via api_key_env.
                parsed["api_key_env"] = env_name
                continue
            try:
                parsed[field_name] = env_module.CASTERS[caster_name](raw_value)
            except ValueError as exc:
                raise ConfigError(f"Invalid value for environment variable {env_name}") from exc
        if not parsed:
            continue
        existing = stage_overrides.get(role)
        if existing is None:
            existing = {}
        elif not isinstance(existing, dict):
            raise ConfigError(f"settings.yaml llm.stage_overrides.{role} must be a mapping")
        stage_overrides[role] = {**existing, **parsed}

    llm_raw["stage_overrides"] = stage_overrides


def load_settings(
    *,
    config_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    overrides: dict[str, Any] | None = None,
    require_private_state_dir: bool = False,
    allow_inside_public_with_git_exclusion: bool = False,
    load_dotenv: bool = True,
    dotenv_path: str | Path | None = None,
) -> Settings:
    config_path = Path(config_dir) if config_dir is not None else _default_repo_root() / "config"
    settings_file = config_path / "settings.yaml"
    if not settings_file.is_file():
        raise ConfigError(f"Missing settings file: {settings_file}")

    try:
        raw = yaml.safe_load(settings_file.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in settings.yaml: {type(exc).__name__}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("settings.yaml root must be a mapping")

    for section, key_label in (("llm", "api_key"), ("embedding", "api_key")):
        section_dict = raw.get(section)
        if isinstance(section_dict, dict) and key_label in section_dict:
            raise ConfigError(
                f"Do not put {section}.{key_label} in settings.yaml; use environment variables only"
            )

    env_module = _load_env_module(config_path)
    if environ is not None:
        # Explicit mapping always wins and never mixes in process env or .env (test isolation).
        env_map: Mapping[str, str] = environ
    else:
        dotenv_values: dict[str, str] = {}
        if load_dotenv:
            dotenv_file = (
                Path(dotenv_path) if dotenv_path is not None else config_path.parent / ".env"
            )
            dotenv_values = load_dotenv_values(dotenv_file)
        # Process environment variables take precedence over .env entries.
        env_map = {**dotenv_values, **os.environ}

    for env_name, (dotted_path, caster_name) in env_module.ENV_OVERRIDES.items():
        raw_value = env_map.get(env_name)
        if raw_value is None or raw_value == "":
            continue
        caster = env_module.CASTERS[caster_name]
        try:
            cast_value = caster(raw_value)
        except ValueError as exc:
            raise ConfigError(f"Invalid value for environment variable {env_name}") from exc
        _deep_set(dotted_path, cast_value, raw)

    _apply_stage_env_overrides(raw, env_map, env_module)

    if overrides:
        for section, values in overrides.items():
            if not isinstance(values, dict):
                raise ConfigError(f"Override section must be a mapping: {section}")
            merged = raw.get(section, {}) or {}
            if not isinstance(merged, dict):
                merged = {}
            raw[section] = _deep_merge(merged, values)

    llm_key_raw = (env_map.get(env_module.LLM_API_KEY_ENV) or "").strip()
    emb_key_raw = (env_map.get(env_module.EMBEDDING_API_KEY_ENV) or "").strip()
    raw.setdefault("llm", {})["api_key"] = SecretStr(llm_key_raw) if llm_key_raw else None
    emb_section = raw.setdefault("embedding", {})
    if emb_key_raw:
        emb_section["api_key"] = SecretStr(emb_key_raw)
    elif emb_section.get("inherit_llm_key") and llm_key_raw:
        emb_section["api_key"] = SecretStr(llm_key_raw)
    else:
        emb_section["api_key"] = None

    try:
        settings = Settings.model_validate(raw)
    except ValidationError as exc:
        messages = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()[:10]
        )
        raise ConfigError(f"settings.yaml validation failed: {messages}") from exc
    settings._environ = {str(k): str(v) for k, v in env_map.items()}

    if settings.private_state.dir:
        assert_private_state_outside_public(
            settings.private_state.dir,
            config_path.parent,
            allow_inside_public_with_git_exclusion=allow_inside_public_with_git_exclusion,
        )
    elif require_private_state_dir:
        raise ConfigError(
            "Private state directory is required but not set; provide CE_PRIVATE_STATE_DIR"
        )

    return settings


def load_disciplines(
    *,
    config_dir: str | Path | None = None,
) -> DisciplinesFile:
    config_path = Path(config_dir) if config_dir is not None else _default_repo_root() / "config"
    file_path = config_path / "disciplines.yaml"
    if not file_path.is_file():
        raise ConfigError(f"Missing disciplines file: {file_path}")
    try:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        return DisciplinesFile.model_validate(raw)
    except (yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"Invalid disciplines.yaml: {type(exc).__name__}") from exc


__all__ = [
    "Settings",
    "assert_private_state_outside_public",
    "load_disciplines",
    "load_settings",
    "read_json",
]
