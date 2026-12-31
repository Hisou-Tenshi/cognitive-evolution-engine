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

Universal fallback:
- Stage -> role secondary (e.g. EXPLORER_SECONDARY_*) -> base (if enabled) -> global secondary
  -> optional emergency role -> official DeepSeek.
  Skip unconfigured routes and reserve the official credential for the last position.
- Unset stage overrides already resolve to the base ``llm`` config.
- Misconfigured stage overrides (``ConfigError`` while resolving, e.g. missing ``api_key_env``)
  or stage-specific endpoints failing at runtime (``FatalError``, retries exhausted
  ``RetryableError``, model refusal ``ModelRefusalError``, contract/schema validation exhausted)
  fall back once to the base ``llm`` config with its own bounded attempt loop.
- ``BudgetExceededError`` NEVER falls back: the run-level/per-stage hard budget cap always wins.
- Transient HTTP/network retries live ONLY in the HTTP provider (``llm.max_retries`` with
  exponential backoff). This wrapper adds no second retry layer; a refusal raises immediately
  and consumes zero retry attempts before falling back.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import (
    STAGE_ROLE_FALLBACKS,
    LLMSettings,
    Settings,
    _default_repo_root,
)
from cognitive_engine.core.context import context_to_json
from cognitive_engine.core.errors import (
    BudgetExceededError,
    ConfigError,
    FatalError,
    RetryableError,
    SchemaValidationError,
)
from cognitive_engine.providers.openai_compatible import OpenAICompatibleLLMProvider
from cognitive_engine.utils.ids import sha256_text

TOut = TypeVar("TOut")

# Factory receives (resolved stage LLMSettings, fine-grained stage_key) and returns a provider.
ClientFactory = Callable[[LLMSettings, str], Any]
PostValidator = Callable[[BaseModel], Any]

_MAX_OUTER_SCHEMA_ATTEMPTS = 2
# When a stage-specific endpoint exhausts transient retries (timeouts, 429, 5xx) and falls
# back to the base model, skip re-probing that endpoint for subsequent calls in the same run
# for a short window instead of paying 3x first-token timeouts on every stage.
_RETRYABLE_FALLBACK_COOLDOWN_SECONDS = 900.0
logger = logging.getLogger(__name__)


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
        self.fallback_log: list[dict[str, Any]] = []
        # Optional hook set by the orchestrator to persist context snapshots privately.
        self.context_sink: Callable[[str, Mapping[str, Any]], None] | None = None
        self.checkpoint_load: Callable[[str], dict[str, Any] | None] | None = None
        self.checkpoint_save: Callable[[str, dict[str, Any]], None] | None = None
        # Set by the pipeline after run_dir is known. Raw exchanges stay private.
        self.raw_output_dir: Path | None = None
        # Cooldowns are scoped to a credential as well as an endpoint.
        self._endpoint_cooldowns: dict[tuple[str, str, str, str | None], float] = {}

    def _load_prompt(self, prompt_name: str) -> str:
        if prompt_name not in self._prompt_cache:
            path = self.prompts_dir / f"{prompt_name}.md"
            if not path.is_file():
                raise FileNotFoundError(f"Prompt file not found: {path}")
            self._prompt_cache[prompt_name] = path.read_text(encoding="utf-8")
        return self._prompt_cache[prompt_name]

    @staticmethod
    def _endpoint_key(cfg: LLMSettings) -> tuple[str, str, str, str | None]:
        key_hash = sha256_text(cfg.api_key.get_secret_value()) if cfg.api_key is not None else None
        return cfg.provider, cfg.base_url.rstrip("/"), cfg.model, key_hash

    def _client_cache_key(self, cfg: LLMSettings) -> tuple[Any, ...]:
        raw_dir = str(self.raw_output_dir) if self.raw_output_dir is not None else None
        return (*self._endpoint_key(cfg), cfg.max_output_tokens, cfg.supports_json_schema, raw_dir)

    def _get_client(self, llm_cfg: LLMSettings, stage_key: str) -> Any:
        if self._client_factory is not None:
            provider = self._client_factory(llm_cfg, stage_key)
            if hasattr(provider, "budget"):
                provider.budget = self.budget
            return provider
        key = self._client_cache_key(llm_cfg)
        if key not in self._default_clients:
            self._default_clients[key] = OpenAICompatibleLLMProvider(
                llm_cfg,
                budget=self.budget,
                sleep=self._sleep,
                raw_output_dir=self.raw_output_dir,
            )
        return self._default_clients[key]

    # ------------------------------------------------------------ fallback helpers
    def _default_llm_cfg(self) -> LLMSettings:
        """Base ``llm`` config (DeepSeek in .env) with overrides stripped."""
        return self.settings.llm.model_copy(deep=True, update={"stage_overrides": {}})

    def _resolve_primary_cfg(self, stage_key: str) -> tuple[LLMSettings, str | None]:
        """Resolve stage LLM config; on ConfigError fall back to default if enabled."""
        try:
            return self.settings.resolve_stage_llm(stage_key), None
        except ConfigError as exc:
            if not self.settings.llm.fallback_to_default:
                raise
            return self._default_llm_cfg(), f"ConfigError: {str(exc)[:200]}"

    def _record_fallback(
        self,
        stage_key: str,
        from_cfg: LLMSettings | None,
        to_cfg: LLMSettings,
        reason: str,
    ) -> None:
        self.fallback_log.append(
            {
                "stage": stage_key,
                "from_model": from_cfg.model if from_cfg is not None else None,
                "from_base_url": from_cfg.base_url if from_cfg is not None else None,
                "to_model": to_cfg.model,
                "to_base_url": to_cfg.base_url,
                "reason": reason,
            }
        )
        logger.warning(
            "LLM fallback stage=%s from_model=%s to_model=%s reason=%s",
            stage_key,
            from_cfg.model if from_cfg is not None else None,
            to_cfg.model,
            reason,
        )

    @staticmethod
    def _as_schema_error(exc: BaseException) -> tuple[SchemaValidationError, str]:
        if isinstance(exc, ValidationError):
            reason = f"PydanticValidationError({exc.error_count()})"
        else:
            reason = f"{type(exc).__name__}: {str(exc)[:240]}"
        err = exc if isinstance(exc, SchemaValidationError) else SchemaValidationError(reason)
        return err, reason

    # ------------------------------------------------------------ core call loop
    def _run_cfg_attempts(
        self,
        cfg: LLMSettings,
        stage_key: str,
        base_messages: list[dict[str, str]],
        response_model: type[BaseModel],
        post_validator: PostValidator | None,
        max_output_tokens: int | None,
        *,
        fallback_used: bool,
        fallback_reason: str | None,
    ) -> tuple[dict[str, Any], Any]:
        messages = list(base_messages)
        max_tokens = max_output_tokens or cfg.max_output_tokens
        last_error: SchemaValidationError | None = None
        last_reason = ""

        for attempt in range(_MAX_OUTER_SCHEMA_ATTEMPTS):
            client = self._get_client(cfg, stage_key)
            logger.info(
                "agent request start stage=%s model=%s outer_attempt=%d/%d fallback=%s",
                stage_key,
                cfg.model,
                attempt + 1,
                _MAX_OUTER_SCHEMA_ATTEMPTS,
                fallback_used,
            )

            def _call(client: Any = client, messages: list[dict[str, str]] = messages) -> Any:
                return client.complete_structured(
                    messages,
                    response_model,
                    stage=stage_key,
                    temperature=cfg.temperature,
                    max_output_tokens=max_tokens,
                )

            try:
                # The HTTP provider owns the bounded retry budget (settings.max_retries with
                # exponential backoff) per model config. Wrapping it in another retry loop here
                # would multiply gateway calls and restart the backoff for each outer retry.
                result = _call()
            except (SchemaValidationError, ValueError) as exc:
                last_error, last_reason = self._as_schema_error(exc)
                logger.warning(
                    "agent output contract failed stage=%s model=%s outer_attempt=%d/%d reason=%s",
                    stage_key,
                    cfg.model,
                    attempt + 1,
                    _MAX_OUTER_SCHEMA_ATTEMPTS,
                    last_reason[:240],
                )
            else:
                logger.info(
                    "agent request complete stage=%s model=%s model_used=%s "
                    "outer_attempt=%d/%d fallback=%s",
                    stage_key,
                    cfg.model,
                    getattr(result, "model", cfg.model),
                    attempt + 1,
                    _MAX_OUTER_SCHEMA_ATTEMPTS,
                    fallback_used,
                )
                self.call_log.append(
                    {
                        "stage": stage_key,
                        "model": cfg.model,
                        "base_url": cfg.base_url,
                        "attempt": attempt + 1,
                        "model_used": getattr(result, "model", cfg.model),
                        "fallback": fallback_used,
                        "fallback_reason": fallback_reason,
                    }
                )
                try:
                    data = result.data
                    # Validators may transform a batch into a list or mutate it.
                    # Save the original schema response only after validation succeeds.
                    raw = data.model_dump(mode="json")
                    return raw, post_validator(data) if post_validator else data
                except (SchemaValidationError, ValueError) as exc:
                    last_error, last_reason = self._as_schema_error(exc)
                    logger.warning(
                        "agent post-validation failed stage=%s model=%s outer_attempt=%d/%d "
                        "reason=%s",
                        stage_key,
                        cfg.model,
                        attempt + 1,
                        _MAX_OUTER_SCHEMA_ATTEMPTS,
                        last_reason[:240],
                    )

            if attempt + 1 < _MAX_OUTER_SCHEMA_ATTEMPTS:
                messages = [
                    *messages,
                    {
                        "role": "user",
                        "content": (
                            "上一次输出未通过字段契约/代码规则校验（"
                            f"{last_reason}）。请仅重新输出符合要求的完整 JSON 对象，"
                            "不要遗漏任何必填字段，不要解释。"
                        ),
                    },
                ]

        final_error = SchemaValidationError(
            f"Agent '{stage_key}' failed structured/contract validation after "
            f"{_MAX_OUTER_SCHEMA_ATTEMPTS} attempts: {last_error}"
        )
        logger.error(
            "agent output validation exhausted stage=%s model=%s attempts=%d reason=%s",
            stage_key,
            cfg.model,
            _MAX_OUTER_SCHEMA_ATTEMPTS,
            last_reason[:240],
        )
        raise final_error from last_error

    def _ordered_candidates(
        self, primary: LLMSettings, stage_key: str | None = None
    ) -> list[LLMSettings]:
        llm = self.settings.llm
        routes = [primary]
        role_key = STAGE_ROLE_FALLBACKS.get(stage_key, stage_key) if stage_key else None
        role_secondary = f"{role_key}_secondary" if role_key else ""
        if role_secondary and role_secondary in llm.stage_overrides:
            try:
                routes.append(self.settings.resolve_stage_llm(role_secondary))
            except ConfigError:
                logger.warning("Skipping misconfigured fallback role=%s", role_secondary)
        if llm.fallback_to_default:
            routes.append(self._default_llm_cfg())
        roles = []
        if "secondary_fallback" in llm.stage_overrides:
            roles.append("secondary_fallback")
        if llm.emergency_fallback_role:
            roles.append(llm.emergency_fallback_role)
        for role in roles:
            try:
                routes.append(self.settings.resolve_stage_llm(role))
            except ConfigError:
                logger.warning("Skipping misconfigured fallback role=%s", role)

        official = self.settings.resolve_official_deepseek()
        unique = {}
        for cfg in routes:
            # Even if the same key was assigned to a role or relay, only send it last,
            # to the pinned official URL. Different keys on the same model remain distinct.
            if official is not None and cfg.api_key == official.api_key:
                continue
            unique.setdefault(self._endpoint_key(cfg), cfg)
        candidates = list(unique.values())
        if official is not None:
            candidates.append(official)
        return candidates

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

        - ``BudgetExceededError`` propagates immediately (never retried, never falls back).
        - Transient HTTP/network failures are retried inside the provider with exponential
          backoff up to ``llm.max_retries``; after exhaustion ``RetryableError`` reaches this
          layer and advances to the next candidate without a second HTTP retry loop here.
        - A ``ModelRefusalError`` (HTTP 200 refusal text / refusal field / content filter) is
          never format-repaired or retried on the same model; it falls back immediately.
        - ``SchemaValidationError`` (Pydantic format or code post-contract failure) gets at most
          1 outer correction retry (``_MAX_OUTER_SCHEMA_ATTEMPTS`` = 2 total outer attempts).
        """
        primary_cfg, cfg_fallback_reason = self._resolve_primary_cfg(stage_key)
        system_content = (
            f"{self._load_prompt(prompt_name).rstrip()}\n\n## 本次子任务\n{instruction}"
        )
        base_messages: list[dict[str, str]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": context_to_json(payload)},
        ]
        if self.context_sink is not None:
            self.context_sink(stage_key, payload)

        checkpoint_key = sha256_text(
            context_to_json(
                {
                    "stage": stage_key,
                    "system_content": system_content,
                    "payload": payload,
                    "response_schema": response_model.model_json_schema(),
                    "provider": primary_cfg.provider,
                    "base_url": primary_cfg.base_url.rstrip("/"),
                    "model": primary_cfg.model,
                    "temperature": primary_cfg.temperature,
                    "max_output_tokens": max_output_tokens or primary_cfg.max_output_tokens,
                }
            )
        )
        if self.checkpoint_load is not None:
            cached = self.checkpoint_load(checkpoint_key)
            if cached is not None and cached.get("key") == checkpoint_key:
                try:
                    restored = response_model.model_validate(cached["response"])
                    result = post_validator(restored) if post_validator else restored
                    self.call_log.append({"stage": stage_key, "model_used": cached["model_used"]})
                    logger.info("agent restored stage=%s", stage_key)
                    return result
                except (KeyError, ValidationError, SchemaValidationError, ValueError):
                    logger.warning("agent checkpoint rejected stage=%s", stage_key)

        candidates = self._ordered_candidates(primary_cfg, stage_key)
        start_reason = cfg_fallback_reason
        start_from_cfg = None if cfg_fallback_reason else primary_cfg
        if candidates[0] is not primary_cfg:
            start_reason = start_reason or "Official DeepSeek key reserved for last fallback"
        elif len(candidates) > 1 and start_reason is None:
            cooldown_until = self._endpoint_cooldowns.get(self._endpoint_key(primary_cfg), 0.0)
            now = time.monotonic()
            if cooldown_until > now:
                candidates.pop(0)
                start_reason = (
                    "Primary endpoint cooling down after RetryableError "
                    f"({cooldown_until - now:.0f}s remaining)"
                )

        if start_reason is not None:
            self._record_fallback(stage_key, start_from_cfg, candidates[0], start_reason)

        current_reason = start_reason
        for idx, cfg in enumerate(candidates):
            try:
                raw, result = self._run_cfg_attempts(
                    cfg,
                    stage_key,
                    base_messages,
                    response_model,
                    post_validator,
                    max_output_tokens,
                    fallback_used=(idx > 0 or current_reason is not None),
                    fallback_reason=current_reason,
                )
            except BudgetExceededError:
                raise
            except (
                FatalError,
                RetryableError,
                ConfigError,
                SchemaValidationError,
            ) as exc:
                if idx + 1 >= len(candidates):
                    raise
                if isinstance(exc, RetryableError):
                    key = self._endpoint_key(cfg)
                    self._endpoint_cooldowns[key] = (
                        time.monotonic() + _RETRYABLE_FALLBACK_COOLDOWN_SECONDS
                    )
                current_reason = f"{type(exc).__name__}: {str(exc)[:200]}"
                self._record_fallback(stage_key, cfg, candidates[idx + 1], current_reason)
            else:
                if self.checkpoint_save is not None:
                    self.checkpoint_save(
                        checkpoint_key,
                        {
                            "key": checkpoint_key,
                            "stage": stage_key,
                            "model_used": self.call_log[-1]["model_used"],
                            "response": raw,
                        },
                    )
                return result

    def close(self) -> None:
        for client in self._default_clients.values():
            client.close()
        self._default_clients.clear()
