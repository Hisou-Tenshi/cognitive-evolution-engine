"""OpenAI-compatible Chat Completions and Embeddings thin HTTP client (httpx).

Design guarantees:
- Base URL, model, temperature, max tokens, timeout, and retries all come from Settings.
- temperature=None omits the parameter entirely (for reasoning models that reject it).
- Structured output fallback chain: json_schema -> json_object -> prompt-only JSON (bounded).
- Pydantic validation on every response; bounded format-repair retries (counted in budget).
- HTTP/network failures retry with exponential backoff; a natural-language model refusal
  raises ``ModelRefusalError`` immediately so the Agent layer can fall back without retrying.
- Never includes HTTP error response bodies in exceptions (they may echo prompts or secrets).
- Integrates directly with BudgetGuard (pre-check before each attempt; record on each HTTP 200).
"""

from __future__ import annotations

import json
import logging
import queue
import random
import re
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, Union, get_args, get_origin

import httpx
from pydantic import BaseModel, ValidationError

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import EmbeddingSettings, LLMSettings
from cognitive_engine.core.errors import (
    ConfigError,
    FatalError,
    ModelRefusalError,
    RetryableError,
    SchemaValidationError,
)
from cognitive_engine.core.retry import run_with_retries
from cognitive_engine.providers.base import EmbeddingProvider, LLMResult, LLMUsage, l2_normalize
from cognitive_engine.providers.raw_log import RawExchangeLog, open_raw_exchange_log
from cognitive_engine.utils.text import estimate_tokens

T = TypeVar("T", bound=BaseModel)
_UNSET: Any = object()
logger = logging.getLogger(__name__)
_FENCE_RE = re.compile(r"^```(?:json|JSON)?\s*(.*?)\s*```$", re.DOTALL)
_SCHEMA_FALLBACK_STATUSES = frozenset({400, 422})
_SCHEMA_ERROR_HINTS = ("response_format", "response format", "json_schema", "json_object")
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 409, 425, 429})
_REFUSAL_PATTERNS = (
    # Chinese refusals: apology / “cannot comply” phrasing at the start of a non-JSON reply.
    re.compile(
        r"^(?:很|非常|十分)?(?:抱歉|对不起|不好意思|遗憾)"
        r"(?:[，,。.!！\s]|$).{0,80}(?:无法|不能|不便|没法|不会|拒绝)"
    ),
    re.compile(
        r"^(?:我|本(?:ai|模型|助手)|作为.{0,24}(?:ai|人工智能|语言模型|智能助手))"
        r".{0,24}(?:无法|不能|不便|没法|拒绝|不会)"
        r".{0,30}(?:协助|帮助|提供|完成|满足|遵循|遵守|输出|生成|回答|处理|参与|"
        r"撰写|编写|创作|执行|讨论|回应|继续)"
    ),
    re.compile(
        r"^(?:无法|不能|不便|没法)(?:协助|帮助|提供|完成|满足|遵循|遵守|输出|生成|回答|"
        r"处理|参与|撰写|编写|创作|执行|讨论|回应|继续)"
    ),
    # English refusals: apology prefix, direct “I cannot/am unable to”, or AI-policy framing.
    re.compile(
        r"^(?:i'?m sorry|i am sorry|i'?m afraid|i am afraid|i apologize|sorry)[,.! ]+"
        r"(?:but )?(?:i )?(?:can'?t|can ?not|am unable to|won'?t|will not|cannot)\b"
    ),
    re.compile(
        r"^(?:i|we) (?:can'?t|cannot|can ?not|am unable to|won'?t|will not|"
        r"must(?: respectfully)? decline|am not able to)\b.{0,80}\b"
        r"(?:assist|help|provide|comply|complete|fulfill|create|write|generate|answer|"
        r"process|discuss|continue|produce|do)"
    ),
    re.compile(
        r"^(?:as an ai|as a language model|as an assistant|as a helpful assistant)\b"
        r".{0,80}\b(?:can'?t|cannot|unable|won'?t|decline)"
    ),
    re.compile(
        r"^(?:i'?m unable to|i am unable to|i'?m not able to|i am not able to|"
        r"i must(?: respectfully)? decline)\b"
    ),
)


def _is_transient_http_status(status_code: int) -> bool:
    """Retry rate limits/timeouts and every server-side (5xx) relay failure."""
    return status_code in _TRANSIENT_CLIENT_STATUSES or 500 <= status_code <= 599


def _looks_like_refusal(content: str) -> bool:
    """Return True when a short non-JSON completion is a policy/safety refusal.

    Structured JSON is never classified here: a legitimate article/quiz/feedback payload may
    quote refusal wording in a field. A whole non-JSON answer that starts like a refusal is
    different from a malformed JSON payload and must not consume schema-repair retries.
    """
    text = _strip_markdown_fence(content).lstrip("\ufeff").strip()
    if not text or len(text) > 1200 or text.startswith(("{", "[")):
        return False
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    return any(pattern.search(normalized) for pattern in _REFUSAL_PATTERNS)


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


class _StreamOptionsUnsupported(Exception):
    """Gateway rejected stream_options while the streaming endpoint itself is usable."""


class _StreamUnsupported(Exception):
    """Gateway explicitly rejected streaming; retry this attempt as a plain JSON request."""


class _ConnectRetryableError(RetryableError):
    """TCP/TLS connect failure before HTTP request delivery; costs zero tokens and budget calls."""


def _response_text(response: httpx.Response) -> str:
    """Return body text safely, reading an unread streaming error body first.

    Inside ``client.stream(...)``, a real network response has not loaded its body yet;
    touching ``response.text`` raises ``httpx.ResponseNotRead`` (an unretried RuntimeError).
    """
    try:
        response.read()
        return response.text or ""
    except Exception:
        return ""


def _extract_delta_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            part.get("text", "")
            for part in value
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _stream_error_category(body: str) -> str | None:
    """Classify an in-memory 400/422 body without ever echoing its contents into errors/logs."""
    lower = (body or "")[:8192].lower()
    if "stream_options" in lower:
        return "stream_options"
    # A response_format incompatibility is handled by complete_structured's mode fallback.
    if "response_format" in lower:
        return None
    rejection_hints = (
        "not support",
        "unsupported",
        "unknown field",
        "unknown parameter",
        "invalid value",
        "invalid parameter",
    )
    if ("stream" in lower or "流式" in lower) and any(hint in lower for hint in rejection_hints):
        return "stream"
    return None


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


def _escape_inner_json_quotes(text: str) -> str:
    """Escape unescaped double quotes that appear inside JSON string values.

    Some real models put literal ASCII double quotes inside Chinese prose (for example
    ``"读者弄懂"粮食自燃"这件事"``). Strict JSON forbids that. A quote inside a string is
    treated as the closing delimiter only when the next non-whitespace character is a
    structural JSON character; otherwise it is content and gets escaped. This is a narrow
    salvage path used only after strict parsing fails, never a replacement for it.
    """
    out: list[str] = []
    in_string = False
    i = 0
    while i < len(text):
        char = text[i]
        if not in_string:
            out.append(char)
            if char == '"':
                in_string = True
            i += 1
            continue
        if char == "\\":
            out.append(char)
            if i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if char != '"':
            out.append(char)
            i += 1
            continue
        lookahead = i + 1
        while lookahead < len(text) and text[lookahead] in " \t\r\n":
            lookahead += 1
        is_closing = lookahead >= len(text) or text[lookahead] in ",}]:"
        if is_closing:
            out.append(char)
            in_string = False
        else:
            out.append('\\"')
        i += 1
    return "".join(out)


def _summarize_validation_error(exc: ValidationError) -> str:
    items: list[str] = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ())) or "<model>"
        # Keep the constraint in the repair hint, not just an opaque error type. Models
        # cannot reliably fix a length/count violation when all they receive is
        # ``learning_plan:value_error``. Omit the offending value (and the input dump):
        # it can be large, and the same metadata is also used in redacted run logs.
        message = str(err.get("msg", "")).removeprefix("Value error, ")
        message = message.split(": '", 1)[0].replace("\n", " ").strip()[:180]
        detail = f":{message}" if message else ""
        items.append(f"{loc}:{err.get('type', 'invalid')}{detail}")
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
        raw_output_dir: str | Path | None = None,
    ) -> None:
        self.settings = settings
        self.budget = budget
        self._sleep = sleep
        self._raw_output_dir = Path(raw_output_dir) if raw_output_dir is not None else None
        self._raw_sequence = 0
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

    def _open_raw_log(
        self, *, stage: str, model: str, transport: str, attempt: int
    ) -> RawExchangeLog | None:
        if self._raw_output_dir is None:
            return None
        self._raw_sequence += 1
        log = open_raw_exchange_log(
            self._raw_output_dir,
            sequence=self._raw_sequence,
            stage=stage,
            model=model,
            transport=transport,
        )
        if log is not None:
            log.record(
                "request_meta",
                stage=stage,
                model=model,
                transport=transport,
                attempt=attempt,
                stream=self.settings.stream,
            )
        return log

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("retry-after")
        if not raw:
            return None
        try:
            return min(20.0, max(0.0, float(raw)))
        except ValueError:
            return None

    @staticmethod
    def _raise_transient(response: httpx.Response) -> None:
        raise RetryableError(f"LLM transient HTTP {response.status_code}") from _ProviderHTTPError(
            response.status_code,
            response.headers.get("x-request-id"),
            OpenAICompatibleLLMProvider._retry_after(response),
        )

    @staticmethod
    def _record_http_error(recorder: RawExchangeLog | None, response: httpx.Response) -> None:
        """Keep provider error bodies only in the private raw JSONL, with a bounded size."""
        if recorder is not None:
            recorder.record(
                "http_error",
                status_code=response.status_code,
                request_id=response.headers.get("x-request-id"),
                body=_response_text(response)[:8192],
            )

    def _error_response_details(self, response: httpx.Response) -> tuple[bool, str | None]:
        status = response.status_code
        fallback_eligible = False
        stream_category = None
        if status in _SCHEMA_FALLBACK_STATUSES:
            body = _response_text(response)[:8192]
            lower = body.lower()
            fallback_eligible = any(h in lower for h in _SCHEMA_ERROR_HINTS)
            stream_category = _stream_error_category(lower)
        return fallback_eligible, stream_category

    def _request_plain(
        self, url: str, payload: dict[str, Any], *, stage: str, model: str, attempt: int
    ) -> dict[str, Any]:
        recorder = self._open_raw_log(stage=stage, model=model, transport="json", attempt=attempt)
        started = time.monotonic()
        try:
            try:
                response = self._client.post(url, json=payload, headers=self._headers())
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise _ConnectRetryableError(
                    f"LLM connection failed ({type(exc).__name__})"
                ) from exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise RetryableError("LLM network or timeout error") from exc
            if response.status_code != 200:
                self._record_http_error(recorder, response)
            if _is_transient_http_status(response.status_code):
                self._raise_transient(response)
            if response.status_code != 200:
                fallback_eligible, _ = self._error_response_details(response)
                raise _ProviderHTTPError(
                    response.status_code,
                    response.headers.get("x-request-id"),
                    self._retry_after(response),
                    schema_fallback_eligible=fallback_eligible,
                )
            try:
                data = response.json()
            except ValueError as exc:
                if recorder is not None:
                    recorder.record("response_body", text=response.text)
                raise SchemaValidationError("LLM HTTP 200 returned non-JSON body") from exc
            if not isinstance(data, dict):
                raise SchemaValidationError("LLM HTTP 200 JSON body is not an object")
            if recorder is not None:
                recorder.record("response", data=data)
            logger.info(
                "llm response complete stage=%s model=%s transport=json attempt=%d "
                "status=%d elapsed_seconds=%.3f request_id=%s",
                stage,
                model,
                attempt,
                response.status_code,
                time.monotonic() - started,
                response.headers.get("x-request-id"),
            )
            return data
        except Exception as exc:
            if recorder is not None:
                recorder.record("error", error_type=type(exc).__name__, detail=str(exc)[:300])
            raise
        finally:
            if recorder is not None:
                recorder.close()

    def _request_stream(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        stage: str,
        model: str,
        attempt: int,
        include_usage: bool,
    ) -> dict[str, Any]:
        recorder = self._open_raw_log(stage=stage, model=model, transport="sse", attempt=attempt)
        started = time.monotonic()
        timeout_seconds = self.settings.timeout_seconds
        first_token_limit = min(timeout_seconds, self.settings.first_token_timeout_seconds)
        deadline = started + first_token_limit
        read_timeout = httpx.Timeout(
            timeout_seconds,
            connect=min(30.0, timeout_seconds),
            read=timeout_seconds,
            write=min(30.0, timeout_seconds),
            pool=min(30.0, timeout_seconds),
        )
        request_payload = dict(payload)
        request_payload["stream"] = True
        if include_usage:
            request_payload["stream_options"] = {"include_usage": True}
        if recorder is not None:
            recorder.record("request_meta", stream_options_included=include_usage)

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        refusal_parts: list[str] = []
        usage: dict[str, Any] | None = None
        response_id: str | None = None
        response_model = model
        finish_reason: str | None = None
        first_token_seen = False
        first_token_seconds: float | None = None
        chunk_count = 0
        done = False
        received_completion = False
        non_sse_lines: list[str] = []

        # Worker thread owns the blocking HTTP exchange (response headers + body). Some
        # relays hold HTTP headers until upstream first token is ready, so the caller
        # enforces both the first-token budget and post-token idle budget on out_queue.
        out_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        aborted = threading.Event()

        def _abort_error(
            exc: BaseException,
            detail: str,
            message: str,
            cls: type[RetryableError] = RetryableError,
        ) -> RetryableError:
            logger.warning(
                "llm stream aborted stage=%s model=%s attempt=%d detail=%s error_type=%s "
                "elapsed_seconds=%.3f chunks=%d partial_content_chars=%d "
                "partial_reasoning_chars=%d",
                stage,
                response_model,
                attempt,
                detail,
                type(exc).__name__,
                time.monotonic() - started,
                chunk_count,
                sum(len(p) for p in content_parts),
                sum(len(p) for p in reasoning_parts),
            )
            if recorder is not None:
                recorder.record(
                    "partial",
                    detail=detail,
                    content_chars=sum(len(p) for p in content_parts),
                    reasoning_chars=sum(len(p) for p in reasoning_parts),
                )
            return cls(message)

        def _consume_stream_payload(raw: str) -> bool:
            nonlocal usage, response_id, response_model, finish_reason
            nonlocal first_token_seen, first_token_seconds, chunk_count, received_completion
            if raw == "[DONE]":
                if recorder is not None:
                    recorder.record("stream_done", sentinel="[DONE]")
                return True
            try:
                chunk = json.loads(raw)
            except json.JSONDecodeError as exc:
                if recorder is not None:
                    recorder.record("invalid_chunk", text=raw[:8192])
                raise SchemaValidationError("LLM stream returned malformed JSON chunk") from exc
            if not isinstance(chunk, dict):
                if recorder is not None:
                    recorder.record("invalid_chunk", text=raw[:8192])
                raise SchemaValidationError("LLM stream chunk is not an object")
            chunk_count += 1
            out_queue.put(("progress", None))
            if recorder is not None:
                recorder.record("stream_chunk", index=chunk_count, data=chunk)
            if chunk.get("error") is not None:
                raise RetryableError("LLM stream returned an error event")
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            if isinstance(chunk.get("id"), str):
                response_id = chunk["id"]
            if isinstance(chunk.get("model"), str) and chunk["model"]:
                response_model = chunk["model"]
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices:
                return False
            choice = choices[0]
            if not isinstance(choice, dict):
                return False
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = {}
            content_delta = _extract_delta_text(delta.get("content"))
            reasoning_delta = _extract_delta_text(
                delta.get("reasoning_content", delta.get("reasoning"))
            )
            refusal_delta = _extract_delta_text(delta.get("refusal"))
            visible = bool(
                content_delta or reasoning_delta or refusal_delta or delta.get("tool_calls")
            )
            if visible:
                received_completion = True
            if visible and not first_token_seen:
                first_token_seen = True
                first_token_seconds = time.monotonic() - started
                logger.info(
                    "llm stream first_token stage=%s model=%s attempt=%d latency_seconds=%.3f",
                    stage,
                    response_model,
                    attempt,
                    first_token_seconds,
                )
                out_queue.put(("first_token", None))
            if content_delta:
                content_parts.append(content_delta)
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
            if refusal_delta:
                refusal_parts.append(refusal_delta)
            if isinstance(choice.get("finish_reason"), str):
                finish_reason = choice["finish_reason"]
            return False

        def _run_network() -> dict[str, Any]:
            nonlocal done
            try:
                with self._client.stream(
                    "POST",
                    url,
                    json=request_payload,
                    headers={**self._headers(), "Accept": "text/event-stream"},
                    timeout=read_timeout,
                ) as response:
                    if response.status_code != 200:
                        response.read()
                        self._record_http_error(recorder, response)
                    if _is_transient_http_status(response.status_code):
                        self._raise_transient(response)
                    if response.status_code != 200:
                        fallback_eligible, stream_category = self._error_response_details(response)
                        if stream_category == "stream_options":
                            raise _StreamOptionsUnsupported()
                        if stream_category == "stream":
                            raise _StreamUnsupported()
                        raise _ProviderHTTPError(
                            response.status_code,
                            response.headers.get("x-request-id"),
                            self._retry_after(response),
                            schema_fallback_eligible=fallback_eligible,
                        )
                    content_type = response.headers.get("content-type", "").lower()
                    if "text/event-stream" not in content_type:
                        # Some relays ignore stream=true and return a normal completion.
                        response.read()
                        text = response.text
                        try:
                            data = response.json()
                        except ValueError:
                            data = None
                        if isinstance(data, dict):
                            if recorder is not None:
                                recorder.record("response", data=data, ignored_stream=True)
                            logger.warning(
                                "llm stream fallback_to_json_response stage=%s model=%s attempt=%d",
                                stage,
                                model,
                                attempt,
                            )
                            return data
                        try:
                            for line in text.splitlines():
                                stripped = line.rstrip("\r")
                                if stripped.startswith("data:"):
                                    value = stripped[5:].lstrip(" ")
                                    if value and _consume_stream_payload(value):
                                        done = True
                                        break
                                elif stripped.startswith(":"):
                                    continue
                        except SchemaValidationError:
                            if recorder is not None:
                                recorder.record("response_body", text=text)
                            raise
                        if not (first_token_seen or finish_reason or done):
                            if recorder is not None:
                                recorder.record("response_body", text=text)
                            raise SchemaValidationError(
                                "LLM HTTP 200 returned an unrecognized streaming body"
                            )
                    else:
                        pending_data: list[str] = []

                        def _flush_event() -> bool:
                            if not pending_data:
                                return False
                            raw_event = "\n".join(pending_data)
                            pending_data.clear()
                            return _consume_stream_payload(raw_event)

                        for raw_line in response.iter_lines():
                            if aborted.is_set():
                                return {}
                            if not first_token_seen and time.monotonic() > deadline:
                                raise TimeoutError("first_token_deadline")
                            line = raw_line.rstrip("\r")
                            if line == "":
                                if _flush_event():
                                    done = True
                                    break
                                continue
                            if line.startswith(":"):
                                continue
                            if line.startswith("data:"):
                                pending_data.append(line[5:].lstrip(" "))
                                continue
                            if line.startswith(("event:", "id:", "retry:")):
                                continue
                            non_sse_lines.append(line)
                        if pending_data and not done:
                            done = _flush_event()
                        if non_sse_lines and not chunk_count:
                            try:
                                data = json.loads("\n".join(non_sse_lines))
                            except json.JSONDecodeError:
                                data = None
                            if isinstance(data, dict):
                                if recorder is not None:
                                    recorder.record("response", data=data, ignored_stream=True)
                                return data
            except (
                httpx.TimeoutException,
                httpx.TransportError,
                httpx.StreamError,
                TimeoutError,
            ) as exc:
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    detail = (
                        "connect_timeout"
                        if isinstance(exc, httpx.ConnectTimeout)
                        else "connect_error"
                    )
                    message = f"LLM connection failed ({type(exc).__name__})"
                    raise _abort_error(exc, detail, message, _ConnectRetryableError) from exc
                if isinstance(exc, httpx.PoolTimeout):
                    detail = "pool_timeout"
                    message = f"LLM stream pool timeout ({type(exc).__name__})"
                elif not first_token_seen:
                    detail = "first_token_timeout"
                    message = f"LLM stream first-token timeout after {first_token_limit:g}s"
                else:
                    detail = "stream_read_or_transport_error"
                    message = "LLM stream interrupted after first token"
                raise _abort_error(exc, detail, message) from exc
            if aborted.is_set():
                return {}
            if not done and finish_reason is None:
                raise RetryableError("LLM stream ended before finish_reason or [DONE]")
            if not received_completion and not finish_reason:
                raise RetryableError("LLM stream ended without any completion output")
            content = "".join(content_parts)
            reasoning = "".join(reasoning_parts)
            refusal = "".join(refusal_parts)
            message: dict[str, Any] = {"role": "assistant", "content": content}
            if reasoning:
                message["reasoning_content"] = reasoning
            if refusal:
                message["refusal"] = refusal
            completion: dict[str, Any] = {
                "id": response_id,
                "model": response_model,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            if usage is not None:
                completion["usage"] = usage
            if recorder is not None:
                recorder.record(
                    "stream_complete",
                    content_chars=len(content),
                    reasoning_chars=len(reasoning),
                    refusal_chars=len(refusal),
                    finish_reason=finish_reason,
                    chunks=chunk_count,
                    usage_recorded=usage is not None,
                    first_token_seconds=first_token_seconds,
                )
            logger.info(
                "llm stream complete stage=%s model=%s attempt=%d chunks=%d "
                "content_chars=%d reasoning_chars=%d finish_reason=%s usage_recorded=%s "
                "first_token_seconds=%s elapsed_seconds=%.3f request_id=%s",
                stage,
                response_model,
                attempt,
                chunk_count,
                len(content),
                len(reasoning),
                finish_reason,
                usage is not None,
                f"{first_token_seconds:.3f}" if first_token_seconds is not None else "none",
                time.monotonic() - started,
                response_id,
            )
            return completion

        def _worker_main() -> None:
            try:
                out_queue.put(("result", _run_network()))
            except Exception as exc:
                out_queue.put(("error", exc))

        worker = threading.Thread(
            target=_worker_main, name=f"llm-sse-{stage}-{attempt}", daemon=True
        )
        worker.start()
        try:
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise queue.Empty
                    kind, value = out_queue.get(timeout=remaining)
                    if kind == "progress":
                        continue
                    break
                if kind == "first_token":
                    while True:
                        kind, value = out_queue.get(timeout=timeout_seconds)
                        if kind == "progress":
                            continue
                        break
            except queue.Empty as exc:
                aborted.set()
                raise _abort_error(
                    exc,
                    "first_token_timeout" if not first_token_seen else "stream_idle_timeout",
                    (
                        f"LLM stream first-token timeout after {first_token_limit:g}s"
                        if not first_token_seen
                        else f"LLM stream idle timeout after {timeout_seconds:g}s"
                    ),
                ) from exc
            if kind == "error":
                raise value
            return value
        except Exception as exc:
            if recorder is not None:
                recorder.record("error", error_type=type(exc).__name__, detail=str(exc)[:300])
            raise
        finally:
            aborted.set()
            if recorder is not None:
                recorder.close()

    def _post_chat(self, payload: dict[str, Any], *, stage: str = "unknown") -> dict[str, Any]:
        url = f"{self._base_url()}/chat/completions"
        model = str(payload.get("model") or "")
        stream_enabled = self.settings.stream
        include_usage = True
        attempts = 0

        def _once() -> dict[str, Any]:
            nonlocal stream_enabled, include_usage, attempts
            attempts += 1
            logger.info(
                "llm request start stage=%s model=%s transport=%s attempt=%d",
                stage,
                model,
                "sse" if stream_enabled else "json",
                attempts,
            )
            if not stream_enabled:
                return self._request_plain(url, payload, stage=stage, model=model, attempt=attempts)
            try:
                return self._request_stream(
                    url,
                    payload,
                    stage=stage,
                    model=model,
                    attempt=attempts,
                    include_usage=include_usage,
                )
            except _StreamOptionsUnsupported:
                include_usage = False
                logger.warning(
                    "llm stream_options unsupported; retrying stream without usage option "
                    "stage=%s model=%s attempt=%d",
                    stage,
                    model,
                    attempts,
                )
                try:
                    return self._request_stream(
                        url,
                        payload,
                        stage=stage,
                        model=model,
                        attempt=attempts,
                        include_usage=False,
                    )
                except _StreamUnsupported:
                    stream_enabled = False
                    logger.warning(
                        "llm stream unsupported; retrying plain JSON stage=%s model=%s attempt=%d",
                        stage,
                        model,
                        attempts,
                    )
                    return self._request_plain(
                        url, payload, stage=stage, model=model, attempt=attempts
                    )
            except _StreamUnsupported:
                stream_enabled = False
                logger.warning(
                    "llm stream unsupported; retrying plain JSON stage=%s model=%s attempt=%d",
                    stage,
                    model,
                    attempts,
                )
                return self._request_plain(url, payload, stage=stage, model=model, attempt=attempts)

        def _on_retry(attempt: int, exc: BaseException, delay: float) -> None:
            logger.warning(
                "llm retry scheduled stage=%s model=%s retry=%d error_type=%s "
                "detail=%s delay_seconds=%.2f",
                stage,
                model,
                attempt,
                type(exc).__name__,
                str(exc)[:200],
                delay,
            )

        max_retries = self.settings.max_retries
        # Connect/TLS failures happen before an HTTP request reaches the model: zero token
        # spend and no budget usage recorded. Relays can drop TLS handshakes for 60-90s
        # windows, so span ~2 minutes of backoff (5/10/20/20/20s) instead of giving up in
        # ~25s (1/2s sleeps). max_retries=0 still disables all retries explicitly.
        max_connect_retries = max_retries + 3 if max_retries > 0 else 0
        retries_used = 0
        connect_retries_used = 0
        while True:
            try:
                return _once()
            except _ConnectRetryableError as exc:
                if connect_retries_used >= max_connect_retries:
                    logger.error(
                        "llm retries exhausted stage=%s model=%s detail=%s",
                        stage,
                        model,
                        str(exc)[:200],
                    )
                    raise RetryableError(str(exc)) from None
                connect_retries_used += 1
                backoff = min(20.0, 5.0 * (2 ** (connect_retries_used - 1)))
                jitter = backoff * 0.1 * (random.random() * 2 - 1)
                delay = max(0.0, backoff + jitter)
                _on_retry(connect_retries_used, exc, delay)
                self._sleep(delay)
            except RetryableError as exc:
                if retries_used >= max_retries:
                    logger.error(
                        "llm retries exhausted stage=%s model=%s detail=%s",
                        stage,
                        model,
                        str(exc)[:200],
                    )
                    raise RetryableError(str(exc)) from None
                retries_used += 1
                backoff = min(20.0, 1.0 * (2 ** (retries_used - 1)))
                jitter = backoff * 0.1 * (random.random() * 2 - 1)
                delay = max(0.0, backoff + jitter)
                _on_retry(retries_used, exc, delay)
                self._sleep(delay)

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
                data = self._post_chat(payload, stage=stage)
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
            refusal_field = ""
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                finish_reason = str(choices[0].get("finish_reason") or "")
                message = choices[0].get("message")
                if isinstance(message, dict):
                    content = _extract_content(message)
                    raw_refusal = message.get("refusal")
                    if isinstance(raw_refusal, str):
                        refusal_field = raw_refusal.strip()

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

            # Refusals are an intentional model answer, not a formatting failure. Never echo
            # the refusal text (it can repeat private prompt content) and never retry it on the
            # same primary model: raise a FatalError subclass so the Agent falls back at once.
            if refusal_field:
                raise ModelRefusalError("LLM model refused the request (message.refusal)")
            if finish_reason == "content_filter":
                raise ModelRefusalError(
                    "LLM model refused the request (finish_reason=content_filter)"
                )
            if _looks_like_refusal(content):
                raise ModelRefusalError("LLM model refused the request (natural-language refusal)")

            parse_error_summary = "empty_or_non_json"
            try:
                # strict=False tolerates raw control characters (e.g. unescaped newlines inside
                # JSON strings) that real models occasionally emit.
                json_text = _strip_markdown_fence(content).lstrip("\ufeff")
                try:
                    parsed_json = json.loads(json_text, strict=False)
                except json.JSONDecodeError:
                    # Narrow salvage for literal ASCII double quotes inside prose values.
                    parsed_json = json.loads(_escape_inner_json_quotes(json_text), strict=False)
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
            if _is_transient_http_status(response.status_code):
                raise RetryableError(f"Embedding transient HTTP {response.status_code}")
            if response.status_code != 200:
                # Never echo provider messages: some services include the input text.
                body = _response_text(response)[:8192].lower()
                category = next(
                    (
                        hint
                        for hint in ("batch size", "dimension", "token limit", "model")
                        if hint in body
                    ),
                    "unspecified",
                )
                raise FatalError(
                    f"Embedding request failed with HTTP {response.status_code} "
                    f"(category={category}, batch_size={len(batch)})"
                )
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
