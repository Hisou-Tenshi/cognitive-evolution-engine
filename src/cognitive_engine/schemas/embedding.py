"""Embedding index manifest schema for the FAISS + SQLite backend."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import ALL_EMBEDDING_NAMESPACES


class NamespaceStat(StrictModel):
    count: int = Field(ge=0)
    entity_type: str
    faiss_file: str = Field(pattern=r"^[a-z_]+\.faiss$")


class EmbeddingManifest(StrictModel):
    schema_version: Literal[1] = 1
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    dim: int = Field(ge=1, le=8192)
    normalize: Literal[True] = True
    distance: Literal["cosine"] = "cosine"
    backend: Literal["faiss_sqlite"] = "faiss_sqlite"
    format_version: Literal[2] = 2
    revision: int = Field(default=0, ge=0)
    updated_at: str
    namespaces: dict[str, NamespaceStat]

    @model_validator(mode="after")
    def _check_namespaces(self) -> EmbeddingManifest:
        expected = {ns.value for ns in ALL_EMBEDDING_NAMESPACES}
        if set(self.namespaces) != expected:
            raise ValueError(f"namespaces must be exactly {sorted(expected)}")
        for key, stat in self.namespaces.items():
            if stat.faiss_file != f"{key}.faiss":
                raise ValueError(f"faiss_file for {key} must be '{key}.faiss'")
        return self
