"""OpenAI-compatible Chat Completions and Embeddings thin HTTP client (httpx).

Design guarantees:
- Base URL, model, temperature, max tokens, timeout, and retries all come from Settings.
- temperature=None omits the parameter entirely (for reasoning models that reject it).
- Structured output fallback chain: json_schema -> json_object -> prompt-only JSON (bounded).
- Pydantic validation on every response; bounded format-repair retries (counted in budget).
- Never includes HTTP error response bodies in exceptions (they may echo prompts or secrets).
- Integrates directly with BudgetGuard (pre-check before each attempt; record on each HTTP 200).
"""

from __future__ import annotations

import json
import re
import time
import types
from collections.abc import Callable
from typing import Any, TypeVar, Union, get_args, get_origin

import httpx
from pydantic import BaseModel, ValidationError

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import EmbeddingSettings, LLMSettings
from cognitive_engine.core.errors import (
    ConfigError,
    FatalError,
    RetryableError,
    SchemaValidationError,
)
from cognitive_engine.core.retry import run_with_retries
from cognitive_engine.providers.base import EmbeddingProvider, LLMResult, LLMUsage, l2_normalize
from cognitive_engine.utils.text import estimate_tokens

T = TypeVar("T", bound=BaseModel)
_UNSET: Any = object()
_FENCE_RE = re.compile(r"^```(?:json|JSON)?\s*(.*?)\s*```$", re.DOTALL)
_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
_SCHEMA_FALLBACK_STATUSES = frozenset({400, 422})
_SCHEMA_ERROR_HINTS = ("response_format", "response format", "json_schema", "json_object")


class _ProviderHTTPError(Exception):
    def __init__(
        self,
        status_code: int,
        request_id: str | None,
        retry_after: float | None = None,
        *,
        schema_fallback_eligible: bool = False,
    ) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.request_id = request_id
        self.retry_after = retry_after
        self.schema_fallback_eligible = schema_fallback_eligible


def _extract_content(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


def _strip_markdown_fence(text: str) -> str:
    stripped = text.strip()
    match = _FENCE_RE.match(stripped)
    return match.group(1).strip() if match else stripped


def _summarize_validation_error(exc: ValidationError) -> str:
    items: list[str] = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ()))
        items.append(f"{loc}:{err.get('type', 'invalid')}")
    return ", ".join(items) or "schema_mismatch"


def _strip_extra_for_model(data: Any, model_cls: type[BaseModel]) -> Any:
    """Drop keys not declared on ``model_cls`` (recursively) for real-model extra fields."""
    if not isinstance(data, dict):
        return data
    out: dict[str, Any] = {}
    for name, field in model_cls.model_fields.items():
        if name in data:
            out[name] = _strip_extra_for_annotation(data[name], field.annotation)
    return out


def _strip_extra_for_annotation(value: Any, annotation: Any) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _strip_extra_for_annotation(value, non_none[0])
        return value
    if origin in (list, tuple) and isinstance(value, list):
        item_type = args[0] if args else Any
        return [_strip_extra_for_annotation(v, item_type) for v in value]
    if origin is dict and isinstance(value, dict):
        val_type = args[1] if len(args) == 2 else Any
        return {k: _strip_extra_for_annotation(v, val_type) for k, v in value.items()}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _strip_extra_for_model(value, annotation)
    return value


class OpenAICompatibleLLMProvider:
    def __init__(
        self,
        settings: LLMSettings,
        *,
        budget: BudgetGuard | None = None,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.budget = budget
        self._sleep = sleep
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=settings.timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _base_url(self) -> str:
        base = self.settings.base_url.rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ConfigError("llm.base_url must be a valid http(s) URL")
        return base

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.settings.api_key is not None:
            headers["Authorization"] = f"Bearer {self.settings.api_key.get_secret_value()}"
        return headers

    def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url()}/chat/completions"

        def _once() -> dict[str, Any]:
            try:
                response = self._client.post(url, json=payload, headers=self._headers())
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise RetryableError("LLM network or timeout error") from exc
            request_id = response.headers.get("x-request-id")
            if response.status_code in _TRANSIENT_STATUSES:
                retry_after_raw = response.headers.get("retry-after")
                retry_after: float | None = None
                if retry_after_raw:
                    try:
                        retry_after = min(20.0, max(0.0, float(retry_after_raw)))
                    except ValueError:
                        retry_after = None
                raise RetryableError(
                    f"LLM transient HTTP {response.status_code}"
                ) from _ProviderHTTPError(response.status_code, request_id, retry_after)
            if response.status_code != 200:
                fallback_eligible = False
                if response.status_code in _SCHEMA_FALLBACK_STATUSES:
                    # Inspect body in memory ONLY to detect response_format incompatibility;
                    # never copy body text into exceptions or logs (may contain secrets/prompts).
                    body_hint = (response.text or "")[:8192].lower()
                    fallback_eligible = any(h in body_hint for h in _SCHEMA_ERROR_HINTS)
                raise _ProviderHTTPError(
                    response.status_code,
                    request_id,
                    schema_fallback_eligible=fallback_eligible,
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise SchemaValidationError("LLM HTTP 200 returned non-JSON body") from exc
            if not isinstance(data, dict):
                raise SchemaValidationError("LLM HTTP 200 JSON body is not an object")
            return data

        try:
            return run_with_retries(
                _once,
                max_retries=self.settings.max_retries,
                base_delay_seconds=1.0,
                max_delay_seconds=20.0,
                retry_on=(RetryableError,),
                sleep=self._sleep,
            )
        except RetryableError as exc:
            raise RetryableError(str(exc)) from None

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[T],
        *,
        stage: str,
        temperature: float | None | Any = _UNSET,
        max_output_tokens: int | None = None,
    ) -> LLMResult[T]:
        if not isinstance(response_model, type) or not issubclass(response_model, BaseModel):
            raise ConfigError("response_model must be a Pydantic BaseModel subclass")

        model, default_temp = self.settings.stage_params(stage)
        if not model:
            raise ConfigError(f"LLM model is not configured (stage={stage})")
        temp = default_temp if temperature is _UNSET else temperature
        max_out = max_output_tokens or self.settings.max_output_tokens

        schema_dict = response_model.model_json_schema()
        schema_json = json.dumps(schema_dict, ensure_ascii=False)
        schema_instruction = (
            "You must respond with a single valid JSON object matching this JSON Schema. "
            f"Do not wrap it in markdown fences or add commentary.\nJSON Schema:\n{schema_json}"
        )

        mode = "json_schema" if self.settings.supports_json_schema else "json_object"
        format_attempt = 0
        current_messages = list(messages)
        last_usage = LLMUsage()

        while True:
            payload_messages = list(current_messages)
            if mode in {"json_object", "prompt"}:
                payload_messages = [
                    {"role": "system", "content": schema_instruction},
                    *payload_messages,
                ]

            payload: dict[str, Any] = {
                "model": model,
                "messages": payload_messages,
                "max_tokens": max_out,
            }
            if temp is not None:
                payload["temperature"] = temp

            if mode == "json_schema":
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": response_model.__name__[:64],
                        "strict": False,
                        "schema": schema_dict,
                    },
                }
            elif mode == "json_object":
                payload["response_format"] = {"type": "json_object"}

            prompt_est = estimate_tokens(json.dumps(payload_messages, ensure_ascii=False))
            if self.budget is not None:
                self.budget.pre_check_llm(stage, prompt_est, max_out)

            try:
                data = self._post_chat(payload)
            except _ProviderHTTPError as http_err:
                if (
                    http_err.status_code in _SCHEMA_FALLBACK_STATUSES
                    and http_err.schema_fallback_eligible
                    and mode == "json_schema"
                ):
                    mode = "json_object"
                    continue
                if (
                    http_err.status_code in _SCHEMA_FALLBACK_STATUSES
                    and http_err.schema_fallback_eligible
                    and mode == "json_object"
                ):
                    mode = "prompt"
                    continue
                if http_err.status_code in {401, 403}:
                    raise FatalError(
                        f"LLM authentication/permission error (HTTP {http_err.status_code})"
                    ) from None
                if http_err.status_code == 404:
                    raise FatalError("LLM endpoint or model not found (HTTP 404)") from None
                raise FatalError(f"LLM request rejected with HTTP {http_err.status_code}") from None

            choices = data.get("choices")
            content = ""
            finish_reason = ""
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                finish_reason = str(choices[0].get("finish_reason") or "")
                message = choices[0].get("message")
                if isinstance(message, dict):
                    content = _extract_content(message)

            raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            prompt_tokens = int(raw_usage.get("prompt_tokens") or prompt_est)
            completion_tokens = int(raw_usage.get("completion_tokens") or estimate_tokens(content))
            total_tokens = raw_usage.get("total_tokens")
            last_usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=int(total_tokens)
                if total_tokens
                else prompt_tokens + completion_tokens,
                estimated=not bool(raw_usage),
            )
            if self.budget is not None:
                self.budget.record_llm_usage(
                    stage,
                    prompt_tokens=last_usage.prompt_tokens,
                    completion_tokens=last_usage.completion_tokens,
                    total_tokens=last_usage.total_tokens,
                )

            parse_error_summary = "empty_or_non_json"
            try:
                # strict=False tolerates raw control characters (e.g. unescaped newlines inside
                # JSON strings) that real models occasionally emit.
                parsed_json = json.loads(
                    _strip_markdown_fence(content).lstrip("\ufeff"), strict=False
                )
                try:
                    validated = response_model.model_validate(parsed_json)
                except ValidationError as exc:
                    # Real models occasionally include extra keys despite the JSON Schema,
                    # sometimes alongside a genuine missing/type error. Strip only unknown
                    # keys, then re-validate so missing/type/length errors are never masked.
                    # (A missing field that was merely misnamed still fails after stripping;
                    # explicit schema aliases/normalizers handle known synonyms separately.)
                    if any(e.get("type") == "extra_forbidden" for e in exc.errors()):
                        stripped = _strip_extra_for_model(parsed_json, response_model)
                        validated = response_model.model_validate(stripped)
                    else:
                        raise
                return LLMResult(
                    data=validated,
                    raw_text=content,
                    usage=last_usage,
                    model=str(data.get("model") or model),
                    response_format_mode=mode,
                )
            except json.JSONDecodeError:
                if finish_reason == "length":
                    # Reasoning models count thinking tokens against max_tokens; an empty or
                    # truncated JSON body means the limit was consumed before output finished.
                    raise FatalError(
                        "LLM output truncated by max_output_tokens (finish_reason=length); "
                        "increase llm.max_output_tokens"
                    ) from None
                parse_error_summary = "json_decode_error"
            except ValidationError as exc:
                parse_error_summary = _summarize_validation_error(exc)

            if format_attempt >= self.settings.schema_parse_retries:
                raise SchemaValidationError(
                    f"LLM structured output failed validation after "
                    f"{format_attempt + 1} attempt(s): {parse_error_summary}"
                )
            format_attempt += 1
            current_messages = [
                *current_messages,
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": (
                        f"Your previous JSON output failed validation ({parse_error_summary}). "
                        "Return ONLY a corrected JSON object conforming to the required schema."
                    ),
                },
            ]


class OpenAICompatibleEmbeddingProvider(EmbeddingProvider):
    """Batching OpenAI-compatible /embeddings client with dimension and L2 checks."""

    def __init__(
        self,
        settings: EmbeddingSettings,
        *,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=settings.timeout_seconds)

    @property
    def model_name(self) -> str:
        return self.settings.model

    @property
    def dim(self) -> int:
        return self.settings.dim

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _base_url(self) -> str:
        base = self.settings.base_url.rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ConfigError("embedding.base_url must be a valid http(s) URL")
        return base

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.settings.api_key is not None:
            headers["Authorization"] = f"Bearer {self.settings.api_key.get_secret_value()}"
        return headers

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        if not self.settings.model:
            raise ConfigError("embedding.model is not configured")
        url = f"{self._base_url()}/embeddings"
        payload: dict[str, Any] = {"model": self.settings.model, "input": batch}
        if self.settings.send_dimensions:
            payload["dimensions"] = self.settings.dim

        def _once() -> list[list[float]]:
            try:
                response = self._client.post(url, json=payload, headers=self._headers())
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise RetryableError("Embedding network or timeout error") from exc
            if response.status_code in _TRANSIENT_STATUSES:
                raise RetryableError(f"Embedding transient HTTP {response.status_code}")
            if response.status_code != 200:
                raise FatalError(f"Embedding request failed with HTTP {response.status_code}")
            try:
                data = response.json()
            except ValueError as exc:
                raise SchemaValidationError("Embedding HTTP 200 returned non-JSON body") from exc
            items = data.get("data") if isinstance(data, dict) else None
            if not isinstance(items, list) or len(items) != len(batch):
                raise SchemaValidationError("Embedding response count does not match input batch")
            ordered = sorted(items, key=lambda item: int(item.get("index", 0)))
            vectors: list[list[float]] = []
            for item in ordered:
                vec = item.get("embedding") if isinstance(item, dict) else None
                if not isinstance(vec, list) or len(vec) != self.settings.dim:
                    actual_dim = len(vec) if isinstance(vec, list) else -1
                    raise SchemaValidationError(
                        f"Embedding dimension mismatch: "
                        f"expected {self.settings.dim}, got {actual_dim}"
                    )
                vectors.append(l2_normalize([float(v) for v in vec], decimals=6))
            return vectors

        try:
            return run_with_retries(
                _once,
                max_retries=self.settings.max_retries,
                base_delay_seconds=1.0,
                max_delay_seconds=10.0,
                retry_on=(RetryableError,),
                sleep=self._sleep,
            )
        except RetryableError as exc:
            raise RetryableError(str(exc)) from None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        result: list[list[float]] = []
        step = self.settings.batch_size
        for start in range(0, len(texts), step):
            result.extend(self._embed_batch(texts[start : start + step]))
        return result
