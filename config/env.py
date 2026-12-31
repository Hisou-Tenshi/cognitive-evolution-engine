"""Central registry for environment variable names and non-secret configuration overrides.

This module is intentionally dependency-free (stdlib only) so it can be loaded both as a
namespace module and via ``importlib.util.spec_from_file_location`` from any working directory.

Rules:
- Secret values (API keys, tokens) are read ONLY from environment variables here, never from YAML.
- General non-secret overrides map an environment variable name to a dotted key in
  settings.yaml.
- Business code never calls ``os.getenv`` directly; it goes through
  ``cognitive_engine.core.config``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Secret environment variable names (never serialize, never print raw).
LLM_API_KEY_ENV = "LLM_API_KEY"
EMBEDDING_API_KEY_ENV = "EMBEDDING_API_KEY"
TAVILY_API_KEY_ENV = "TAVILY_API_KEY"
BRAVE_API_KEY_ENV = "BRAVE_API_KEY"
PRIVATE_STATE_REPO_TOKEN_ENV = "PRIVATE_STATE_REPO_TOKEN"

SECRET_ENV_NAMES: frozenset[str] = frozenset(
    {
        LLM_API_KEY_ENV,
        "LLM_SECONDARY_API_KEY",
        "EXPLORER_SECONDARY_API_KEY",
        "DEEPSEEK_OFFICIAL_API_KEY",
        EMBEDDING_API_KEY_ENV,
        TAVILY_API_KEY_ENV,
        "WIKIMEDIA_KEY",
        "WIKIMEDIA_SECRET",
        BRAVE_API_KEY_ENV,
        PRIVATE_STATE_REPO_TOKEN_ENV,
    }
)


def _to_str(raw: str) -> str:
    return raw.strip()


def _to_int(raw: str) -> int:
    return int(raw.strip())


def _to_float(raw: str) -> float:
    return float(raw.strip())


def _to_nullable_float(raw: str) -> float | None:
    if raw.strip().lower() in {"", "null", "none", "nil"}:
        return None
    return float(raw.strip())


def _to_bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


CASTERS: dict[str, Callable[[str], Any]] = {
    "str": _to_str,
    "int": _to_int,
    "float": _to_float,
    "nullable_float": _to_nullable_float,
    "bool": _to_bool,
}

# (environment variable name) -> (dotted path in settings.yaml, caster name in CASTERS)
ENV_OVERRIDES: dict[str, tuple[str, str]] = {
    "LLM_BASE_URL": ("llm.base_url", "str"),
    "LLM_MODEL": ("llm.model", "str"),
    "LLM_PROVIDER": ("llm.provider", "str"),
    "LLM_TEMPERATURE": ("llm.temperature", "nullable_float"),
    "LLM_MAX_OUTPUT_TOKENS": ("llm.max_output_tokens", "int"),
    "LLM_MAX_RETRIES": ("llm.max_retries", "int"),
    "LLM_TIMEOUT_SECONDS": ("llm.timeout_seconds", "float"),
    "LLM_STREAM": ("llm.stream", "bool"),
    "LLM_FIRST_TOKEN_TIMEOUT_SECONDS": ("llm.first_token_timeout_seconds", "float"),
    "LLM_SUPPORTS_JSON_SCHEMA": ("llm.supports_json_schema", "bool"),
    "LLM_FALLBACK_TO_DEFAULT": ("llm.fallback_to_default", "bool"),
    "LLM_EMERGENCY_FALLBACK_ROLE": ("llm.emergency_fallback_role", "str"),
    "EMBEDDING_BASE_URL": ("embedding.base_url", "str"),
    "EMBEDDING_MODEL": ("embedding.model", "str"),
    "EMBEDDING_DIM": ("embedding.dim", "int"),
    "EMBEDDING_SEND_DIMENSIONS": ("embedding.send_dimensions", "bool"),
    "CE_TIMEZONE": ("runtime.timezone", "str"),
    "CE_PRIVATE_STATE_DIR": ("private_state.dir", "str"),
    "CE_PRIVATE_STATE_REPO": ("private_state.repo", "str"),
    "CE_MAX_COST_USD": ("budgets.max_cost_usd", "float"),
    "CE_MAX_TOTAL_TOKENS": ("budgets.max_total_tokens", "int"),
    "CE_CROSSREF_MAILTO": ("research.crossref_mailto", "str"),
    "CE_FEEDBACK_API_BASE": ("site.feedback_api_base", "str"),
}

# Per-agent role overrides exposed as flat environment variables. Each prefix maps to an
# ``llm.stage_overrides.<role>`` entry; sub-calls fall back to that role automatically
# (for example ``explorer_hints`` / ``explorer_candidates`` -> ``explorer``).
# ``<PREFIX>_API_KEY`` is special: only its *variable name* is stored in ``api_key_env``;
# the secret value itself stays in the environment map and is never written to YAML.
STAGE_ENV_PREFIXES: dict[str, str] = {
    "secondary_fallback": "LLM_SECONDARY",
    "explorer": "EXPLORER",
    "explorer_secondary": "EXPLORER_SECONDARY",
    "planner": "PLANNER",
    "zpd": "ZPD",
    "researcher": "RESEARCHER",
    "writer": "WRITER",
    "reviewer": "REVIEWER",
    "knowledge_updater": "KNOWLEDGE_UPDATER",
}

# Environment suffix -> (LLMStageOverride field, caster in CASTERS).
STAGE_ENV_FIELDS: dict[str, tuple[str, str]] = {
    "PROVIDER": ("provider", "str"),
    "BASE_URL": ("base_url", "str"),
    "MODEL": ("model", "str"),
    "TEMPERATURE": ("temperature", "nullable_float"),
    "MAX_OUTPUT_TOKENS": ("max_output_tokens", "int"),
    "API_KEY": ("api_key_env", "str"),
}


def collect_secret_values(environ: dict[str, str]) -> list[str]:
    """Return non-empty secret values present in the environment (for redaction registry)."""
    secrets: list[str] = []
    for name in sorted(SECRET_ENV_NAMES):
        value = environ.get(name)
        if value and value.strip():
            secrets.append(value.strip())
    return secrets
