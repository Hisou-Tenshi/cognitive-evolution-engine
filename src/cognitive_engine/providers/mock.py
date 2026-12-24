"""Offline, deterministic mock providers for testing without real API calls."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.providers.base import EmbeddingProvider, LLMResult, LLMUsage, l2_normalize
from cognitive_engine.utils.text import estimate_tokens

T = TypeVar("T", bound=BaseModel)

# Handler signature: (call_index_1based, stage, messages, response_model) -> Any
MockHandler = Callable[[int, str, list[dict[str, str]], type[BaseModel]], Any]


@dataclass
class RecordedMockCall:
    call_index: int
    stage: str
    schema_name: str
    messages: list[dict[str, str]] = field(default_factory=list)


class ScriptedMockLLM:
    """Returns scripted responses (or handler outputs) and records every prompt it receives."""

    def __init__(
        self,
        responses: Sequence[Any] | MockHandler | None = None,
        *,
        budget: BudgetGuard | None = None,
        model_name: str = "mock-llm",
    ) -> None:
        self._responses = list(responses) if isinstance(responses, Sequence) else None
        self._handler: MockHandler | None = responses if callable(responses) else None
        self._cursor = 0
        self.budget = budget
        self.model_name = model_name
        self.calls: list[RecordedMockCall] = []

    def calls_for_stage(self, stage: str) -> list[RecordedMockCall]:
        return [call for call in self.calls if call.stage == stage]

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[T],
        *,
        stage: str,
        temperature: float | None | Any = None,
        max_output_tokens: int | None = None,
    ) -> LLMResult[T]:
        self._cursor += 1
        call_index = self._cursor

        next_messages = [dict(m) for m in messages]
        # Simulate format-repair loops: queue items may be exceptions (RetryableError, etc.).
        prompt_est = estimate_tokens(json.dumps(next_messages, ensure_ascii=False))
        output_cap = max_output_tokens or 1024
        if self.budget is not None:
            self.budget.pre_check_llm(stage, prompt_est, output_cap)

        if self._handler is not None:
            produced = self._handler(call_index, stage, next_messages, response_model)
        elif self._responses is not None:
            queue_index = self._cursor - 1
            if queue_index >= len(self._responses):
                raise AssertionError(
                    f"ScriptedMockLLM exhausted at call {call_index} (stage={stage}); "
                    f"only {len(self._responses)} response(s) scripted"
                )
            produced = self._responses[queue_index]
        else:
            raise AssertionError("ScriptedMockLLM has neither responses nor handler")

        self.calls.append(
            RecordedMockCall(
                call_index=call_index,
                stage=stage,
                schema_name=response_model.__name__,
                messages=next_messages,
            )
        )

        if isinstance(produced, BaseException):
            raise produced

        validated: T
        if isinstance(produced, response_model):
            validated = produced
        else:
            try:
                validated = response_model.model_validate(produced)
            except ValidationError as exc:
                raise SchemaValidationError(
                    f"Mock response failed schema: {len(exc.errors())} error(s)"
                ) from exc

        raw_text = validated.model_dump_json()
        usage = LLMUsage(
            prompt_tokens=prompt_est,
            completion_tokens=estimate_tokens(raw_text),
            total_tokens=prompt_est + estimate_tokens(raw_text),
            estimated=True,
        )
        if self.budget is not None:
            self.budget.record_llm_usage(
                stage,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
            )
        return LLMResult(
            data=validated,
            raw_text=raw_text,
            usage=usage,
            model=self.model_name,
            response_format_mode="mock",
        )


class HashingMockEmbedding(EmbeddingProvider):
    """Deterministic character/word n-gram hashing embeddings.

    Shares more vector mass for texts with overlapping substrings/words, which lets offline tests
    verify semantic recall ordering without calling a real embedding API.
    """

    def __init__(self, dim: int = 512, *, seed_salt: str = "ce-mock-emb") -> None:
        if dim < 8:
            raise ValueError("dim must be >= 8")
        self._dim = int(dim)
        self.seed_salt = seed_salt
        self.embed_calls = 0
        self.texts_embedded = 0

    @property
    def model_name(self) -> str:
        return f"{self.seed_salt}-v1"

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        self.texts_embedded += len(texts)
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        normalized = unicodedata.normalize("NFKC", text).lower().strip()
        vector = [0.0] * self._dim
        tokens = [tok for tok in normalized.split(" ") if tok]
        features = list(tokens)
        for n in (2, 3):
            features.extend(normalized[i : i + n] for i in range(max(0, len(normalized) - n + 1)))
        for feature in features:
            digest = hashlib.sha256(f"{self.seed_salt}:{feature}".encode()).digest()
            index = int.from_bytes(digest[:4], "big") % self._dim
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vector[index] += sign
        return l2_normalize(vector, decimals=6)
