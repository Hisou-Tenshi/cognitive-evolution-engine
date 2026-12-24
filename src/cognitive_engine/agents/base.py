"""Shared base wrapper for Phase 4 Agents.

Budget & accounting contract (critical):
- Budget pre-check and usage recording happen INSIDE the underlying LLM provider on every
  HTTP attempt (or inside ScriptedMockLLM on every successful call), keyed by the fine-grained
  ``stage_key`` passed to ``complete_structured(stage=stage_key)``.
- Therefore this wrapper NEVER calls ``budget.record_llm_usage`` again (would double count).
  When an injected ``client_factory`` returns a provider exposing a ``budget`` attribute, we
  bind ``provider.budget = self.budget`` so accounting always lands on the run's ledger.
- Every LLMSettings is resolved via ``settings.resolve_stage_llm(stage_key)`` (call-level
  ``stage_overrides[stage_key]`` -> role-level fallback -> default llm config).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import LLMSettings, Settings, _default_repo_root
from cognitive_engine.core.context import context_to_json
from cognitive_engine.core.errors import RetryableError, SchemaValidationError
from cognitive_engine.core.retry import run_with_retries
from cognitive_engine.providers.openai_compatible import OpenAICompatibleLLMProvider
from cognitive_engine.utils.ids import sha256_text

TOut = TypeVar("TOut")

# Factory receives (resolved stage LLMSettings, fine-grained stage_key) and returns a provider.
ClientFactory = Callable[[LLMSettings, str], Any]
PostValidator = Callable[[BaseModel], Any]

_MAX_OUTER_SCHEMA_ATTEMPTS = 2


class AgentStage:
    """Base class for structured-output LLM agents with bounded correction retries."""

    def __init__(
        self,
        settings: Settings,
        budget: BudgetGuard,
        *,
        client_factory: ClientFactory | None = None,
        prompts_dir: str | Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.budget = budget
        self._client_factory = client_factory
        self.prompts_dir = (
            Path(prompts_dir)
            if prompts_dir is not None
            else _default_repo_root() / "config" / "prompts"
        )
        self._sleep = sleep
        self._default_clients: dict[tuple[Any, ...], OpenAICompatibleLLMProvider] = {}
        self._prompt_cache: dict[str, str] = {}
        self.call_log: list[dict[str, Any]] = []
        # Optional hook set by the orchestrator to persist context snapshots privately.
        self.context_sink: Callable[[str, Mapping[str, Any]], None] | None = None

    def _load_prompt(self, prompt_name: str) -> str:
        if prompt_name not in self._prompt_cache:
            path = self.prompts_dir / f"{prompt_name}.md"
            if not path.is_file():
                raise FileNotFoundError(f"Prompt file not found: {path}")
            self._prompt_cache[prompt_name] = path.read_text(encoding="utf-8")
        return self._prompt_cache[prompt_name]

    @staticmethod
    def _client_cache_key(cfg: LLMSettings) -> tuple[Any, ...]:
        key_hash = (
            sha256_text(cfg.api_key.get_secret_value())[:16] if cfg.api_key is not None else None
        )
        return (cfg.provider, cfg.base_url, cfg.model, key_hash, cfg.max_output_tokens)

    def _get_client(self, llm_cfg: LLMSettings, stage_key: str) -> Any:
        if self._client_factory is not None:
            provider = self._client_factory(llm_cfg, stage_key)
            if hasattr(provider, "budget"):
                provider.budget = self.budget
            return provider
        key = self._client_cache_key(llm_cfg)
        if key not in self._default_clients:
            self._default_clients[key] = OpenAICompatibleLLMProvider(
                llm_cfg, budget=self.budget, sleep=self._sleep
            )
        return self._default_clients[key]

    def run_structured(
        self,
        stage_key: str,
        prompt_name: str,
        instruction: str,
        response_model: type[BaseModel],
        payload: Mapping[str, Any],
        *,
        post_validator: PostValidator | None = None,
        max_output_tokens: int | None = None,
    ) -> Any:
        """Call LLM with schema + optional code contract check and bounded retries.

        - ``BudgetExceededError`` and ``FatalError`` propagate immediately (never retried).
        - ``RetryableError`` gets at most 1 extra bounded retry with backoff via run_with_retries.
        - ``SchemaValidationError`` (Pydantic format or code post-contract failure) gets at most
          1 outer correction retry (``_MAX_OUTER_SCHEMA_ATTEMPTS`` = 2 total outer attempts).
          The underlying provider's own internal HTTP format-repair loop is separate and still
          subject to BudgetGuard pre-checks on every HTTP call.
        """
        llm_cfg = self.settings.resolve_stage_llm(stage_key)
        system_content = (
            f"{self._load_prompt(prompt_name).rstrip()}\n\n## 本次子任务\n{instruction}"
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": context_to_json(payload)},
        ]
        max_tokens = max_output_tokens or llm_cfg.max_output_tokens
        if self.context_sink is not None:
            self.context_sink(stage_key, payload)
        last_error: SchemaValidationError | None = None

        for attempt in range(_MAX_OUTER_SCHEMA_ATTEMPTS):
            client = self._get_client(llm_cfg, stage_key)

            def _call(client: Any = client, messages: list[dict[str, str]] = messages) -> Any:
                return client.complete_structured(
                    messages,
                    response_model,
                    stage=stage_key,
                    temperature=llm_cfg.temperature,
                    max_output_tokens=max_tokens,
                )

            result = run_with_retries(
                _call,
                max_retries=1,
                base_delay_seconds=0.5,
                max_delay_seconds=2.0,
                retry_on=(RetryableError,),
                sleep=self._sleep,
            )
            self.call_log.append(
                {
                    "stage": stage_key,
                    "model": llm_cfg.model,
                    "base_url": llm_cfg.base_url,
                    "attempt": attempt + 1,
                    "model_used": getattr(result, "model", llm_cfg.model),
                }
            )
            try:
                data = result.data
                if post_validator is not None:
                    return post_validator(data)
                return data
            except (SchemaValidationError, ValueError) as exc:
                if isinstance(exc, ValidationError):
                    reason = f"PydanticValidationError({exc.error_count()})"
                else:
                    reason = f"{type(exc).__name__}: {str(exc)[:240]}"
                last_error = (
                    exc if isinstance(exc, SchemaValidationError) else SchemaValidationError(reason)
                )
                if attempt + 1 < _MAX_OUTER_SCHEMA_ATTEMPTS:
                    messages = [
                        *messages,
                        {
                            "role": "user",
                            "content": (
                                "上一次输出未通过字段契约/代码规则校验（"
                                f"{reason}）。请仅重新输出符合要求的完整 JSON 对象，"
                                "不要遗漏任何必填字段，不要解释。"
                            ),
                        },
                    ]

        raise SchemaValidationError(
            f"Agent '{stage_key}' failed structured/contract validation after "
            f"{_MAX_OUTER_SCHEMA_ATTEMPTS} attempts: {last_error}"
        ) from last_error

    def close(self) -> None:
        for client in self._default_clients.values():
            client.close()
        self._default_clients.clear()
