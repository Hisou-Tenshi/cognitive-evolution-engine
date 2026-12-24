"""Abstract interfaces for LLM and Embedding providers."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class LLMUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    estimated: bool = False


@dataclass(frozen=True)
class LLMResult[T]:
    data: T
    raw_text: str
    usage: LLMUsage
    model: str
    response_format_mode: str


@runtime_checkable
class LLMProvider(Protocol):
    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[T],
        *,
        stage: str,
        temperature: float | None | Any = ...,
        max_output_tokens: int | None = None,
    ) -> LLMResult[T]: ...


class EmbeddingProvider(ABC):
    """Abstract embedding interface. Providers must return L2-normalized vectors of self.dim."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def dim(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


def l2_normalize(vector: list[float], decimals: int | None = None) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    normalized = list(vector) if norm == 0.0 else [x / norm for x in vector]
    if decimals is not None:
        normalized = [round(x, decimals) for x in normalized]
    return normalized
