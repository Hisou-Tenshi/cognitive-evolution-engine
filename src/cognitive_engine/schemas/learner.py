"""Normalized, private learner context used only for teaching/scaffolding.

The original ``profile/learner_profile.json`` is a provenance source, not a prompt.
``profile/learner_context.json`` keeps a small curated view for ZPD/writer prompts and
aggregated, feedback-driven difficulty calibration. It is NEVER used for topic choice.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, PrivateAttr

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.survey import SurveyRecord

SHA256_RE = r"^[0-9a-f]{64}$"
TAG_RE = r"^[a-z][a-z0-9_]{1,63}$"


class DifficultyAxis(StrictModel):
    """Aggregate rating on the same 1..5 scale shown to the learner."""

    mean: float = Field(ge=1.0, le=5.0)
    sample_count: int = Field(ge=1)


class CalibrationBucket(StrictModel):
    knowledge: DifficultyAxis | None = None
    language: DifficultyAxis | None = None
    sample_count: int = Field(default=0, ge=0)
    last_rated_at: str | None = None


class DifficultyCalibration(StrictModel):
    """Exponentially weighted self-ratings. Not a system-measured ability score."""

    overall: CalibrationBucket = Field(default_factory=CalibrationBucket)
    by_discipline: dict[str, CalibrationBucket] = Field(default_factory=dict)


class LearnerPreference(StrictModel):
    id: str = Field(pattern=TAG_RE)
    guidance: str = Field(min_length=1, max_length=240)
    confidence: Literal["high", "medium", "low"]


class PriorKnowledgeHypothesis(StrictModel):
    id: str = Field(pattern=TAG_RE)
    summary: str = Field(min_length=1, max_length=400)
    use: str = Field(min_length=1, max_length=280)
    confidence: Literal["high", "medium", "low"]
    disciplines: list[str] = Field(default_factory=list)
    subdisciplines: list[str] = Field(default_factory=list)


class InterestAnchor(StrictModel):
    domain: str = Field(min_length=1, max_length=180)
    confidence: Literal["well_attested"]
    disciplines: list[str] = Field(default_factory=list)


class LearnerContext(StrictModel):
    """One normalized JSON file; static qualitative context + dynamic calibration."""

    _surveys: list[SurveyRecord] = PrivateAttr(default_factory=list)
    schema_version: Literal[1] = 1
    profile_kind: Literal["normalized_learner_context"] = "normalized_learner_context"
    is_system_inference: Literal[False] = False
    updated_at: str
    source_profile: str = Field(min_length=1, max_length=200)
    source_sha256: str = Field(pattern=SHA256_RE)
    output_language: str = Field(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$")
    learning_preferences: list[LearnerPreference] = Field(default_factory=list, max_length=12)
    prior_knowledge: list[PriorKnowledgeHypothesis] = Field(default_factory=list, max_length=12)
    interest_anchors: list[InterestAnchor] = Field(default_factory=list, max_length=12)
    difficulty_calibration: DifficultyCalibration = Field(default_factory=DifficultyCalibration)
