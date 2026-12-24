"""Teaching difficulty and ZPD schemas (TeachingSpec and LLM ZPDReport)."""

from __future__ import annotations

from pydantic import Field

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import ConfidenceBand


class BridgePrereq(StrictModel):
    name: str = Field(min_length=1)
    why_needed: str = Field(min_length=2)
    bridge_hint: str = Field(min_length=2, max_length=300)


class TeachingDimensions(StrictModel):
    """Six integer dimensions in [1, 5]; 1 on prereq_explanation_depth = explain most fully."""

    concept_intro_rate: int = Field(ge=1, le=5)
    prereq_explanation_depth: int = Field(ge=1, le=5)
    derivation_depth: int = Field(ge=1, le=5)
    formalism_level: int = Field(ge=1, le=5)
    case_complexity: int = Field(ge=1, le=5)
    interdisciplinary_extension_depth: int = Field(ge=1, le=5)


class TeachingSpec(TeachingDimensions):
    prerequisites_to_bridge: list[BridgePrereq] = Field(default_factory=list, max_length=12)
    intuition_anchors: list[str] = Field(default_factory=list, max_length=8)
    misconceptions_to_preempt: list[str] = Field(default_factory=list, max_length=5)
    max_new_concepts: int = Field(ge=3, le=10)
    profile_confidence_band: ConfidenceBand
    plain_language_emphasis: bool = False


class ZPDReport(StrictModel):
    """LLM ZPD assessment proposal (Phase 4); code wraps it into a TeachingSpec."""

    in_zpd: bool
    rationale: str = Field(min_length=1)
    prerequisites_mastered: list[str] = Field(default_factory=list)
    prerequisites_to_bridge: list[BridgePrereq] = Field(default_factory=list, max_length=12)
    intuition_anchors: list[str] = Field(default_factory=list, max_length=8)
    scaffold_suggestions: list[str] = Field(default_factory=list)
    new_concept_budget: int = Field(ge=1, le=10)
    teaching_dimensions: TeachingDimensions
