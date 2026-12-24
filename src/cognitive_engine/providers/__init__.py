"""Pluggable LLM, Embedding, and external service provider abstractions."""

from cognitive_engine.providers.base import (
    EmbeddingProvider,
    LLMProvider,
    LLMResult,
    LLMUsage,
    l2_normalize,
)
from cognitive_engine.providers.mock import HashingMockEmbedding, ScriptedMockLLM
from cognitive_engine.providers.openai_compatible import (
    OpenAICompatibleEmbeddingProvider,
    OpenAICompatibleLLMProvider,
)

__all__ = [
    "EmbeddingProvider",
    "HashingMockEmbedding",
    "LLMProvider",
    "LLMResult",
    "LLMUsage",
    "OpenAICompatibleEmbeddingProvider",
    "OpenAICompatibleLLMProvider",
    "ScriptedMockLLM",
    "l2_normalize",
]
