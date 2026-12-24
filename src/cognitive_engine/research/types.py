"""Internal deterministic models for Researcher step 2 (search -> verify -> materials)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from cognitive_engine.schemas.article import Source
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import (
    AccessLevel,
    SourceCategory,
    SourceKind,
)


class SearchResultCandidate(StrictModel):
    """Unverified candidate hit returned by a search provider."""

    title: str = Field(min_length=1, max_length=500)
    url: str = Field(pattern=r"^https?://")
    doi: str | None = None
    authors: list[str] = Field(default_factory=list, max_length=20)
    published_year: int | None = None
    container_title: str | None = None
    source_kind: SourceKind = SourceKind.JOURNAL_PAPER
    access_level: AccessLevel = AccessLevel.ABSTRACT_AND_METADATA
    source_category: SourceCategory = SourceCategory.EVIDENCE
    abstract: str = ""
    search_provider: str = "openalex"


class VerifiedMaterial(StrictModel):
    source: Source
    text: str
    text_origin: Literal["abstract", "page_text", "landing_text"]


class ResearchMaterials(StrictModel):
    """Output of Researcher step 2 (pure code). Persisted as private run artifact."""

    sources: list[Source] = Field(default_factory=list)
    materials: list[VerifiedMaterial] = Field(default_factory=list)
    foundational_source_ids: list[str] = Field(default_factory=list)
    evidence_source_ids: list[str] = Field(default_factory=list)
    sufficient: bool = False
    shortfall_reason: str = ""

    def llm_sources_payload(self) -> list[dict]:
        by_id = {s.source_id: s for s in self.sources}
        out: list[dict] = []
        for m in self.materials:
            s = by_id[m.source.source_id]
            out.append(
                {
                    "source_id": s.source_id,
                    "title": s.title,
                    "url": s.url,
                    "doi": s.doi,
                    "authors": list(s.authors[:5]),
                    "published_year": s.published_year,
                    "container_title": s.container_title,
                    "source_category": s.source_category.value,
                    "source_kind": s.source_kind.value,
                    "access_level": s.access_level.value,
                    "verified_doi": s.verified_doi,
                    "url_reachable": s.url_reachable,
                    "text": m.text,
                }
            )
        return out

    def review_sources_payload(self) -> list[dict]:
        return [{**item, "excerpt": item["text"][:1200]} for item in self.llm_sources_payload()]
