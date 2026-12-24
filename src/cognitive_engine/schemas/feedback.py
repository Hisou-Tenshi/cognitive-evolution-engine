"""Objective feedback, grading result and DomainProfile schemas (PRIVATE storage only)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import AbilityDimension, ConfidenceState

ART_RE = r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"
Q_RE = r"^q[1-8]$"
O_RE = r"^o[1-5]$"
FB_RE = r"^fb_[0-9a-f]{16}$"
DISC_RE = r"^[a-z][a-z0-9_]{1,63}$"
OPTION_ID_RE = re.compile(r"^o[1-5]$")


class FeedbackResponse(StrictModel):
    question_id: str = Field(pattern=Q_RE)
    confidence_state: ConfidenceState
    selected_option_ids: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def _check_options(self) -> FeedbackResponse:
        for oid in self.selected_option_ids:
            if not OPTION_ID_RE.match(oid):
                raise ValueError(f"Invalid option_id format: {oid}")
        if len(self.selected_option_ids) != len(set(self.selected_option_ids)):
            raise ValueError("selected_option_ids must not contain duplicates")
        return self


class DifficultyRatings(StrictModel):
    """Optional article-level self-report on two 1..5 scales.

    1 = easy / already familiar, 5 = hard / no useful background. (For language:
    1 = very plain, 5 = very difficult language.) Higher is always more difficult.
    """

    knowledge_difficulty: int = Field(ge=1, le=5)
    language_difficulty: int = Field(ge=1, le=5)


class FeedbackSubmission(StrictModel):
    """Web export / CLI input. extra='forbid' rejects any injected is_correct or score."""

    format_version: Literal[1] = 1
    article_id: str = Field(pattern=ART_RE)
    exported_at: str
    responses: list[FeedbackResponse] = Field(min_length=1, max_length=8)
    difficulty_ratings: DifficultyRatings | None = None

    @model_validator(mode="after")
    def _check_submission(self) -> FeedbackSubmission:
        try:
            datetime.fromisoformat(self.exported_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("exported_at must be an ISO-8601 datetime string") from exc
        q_ids = [r.question_id for r in self.responses]
        if len(q_ids) != len(set(q_ids)):
            raise ValueError("responses contain duplicate question_id")
        return self


class FeedbackItemResult(StrictModel):
    question_id: str = Field(pattern=Q_RE)
    dimension: AbilityDimension
    confidence_state: ConfidenceState
    selected_option_ids: list[str]
    effective_selected_option_ids: list[str]
    is_correct: bool | None
    weight_applied: float = Field(ge=0.0)
    per_discipline_weights: dict[str, float]
    applied_to_profile: bool
    skipped_reason: str | None = None


class FeedbackRecord(StrictModel):
    feedback_id: str = Field(pattern=FB_RE)
    article_id: str = Field(pattern=ART_RE)
    received_at: str
    source: Literal["web_export", "cli"]
    results: list[FeedbackItemResult]
    profile_updated: bool
    difficulty_ratings: DifficultyRatings | None = None
    learner_profile_updated: bool = False


class PriorParams(StrictModel):
    alpha: float = Field(gt=0.0)
    beta: float = Field(gt=0.0)


class DimensionProfile(StrictModel):
    alpha: float = Field(gt=0.0)
    beta: float = Field(gt=0.0)
    mean: float = Field(ge=0.0, le=1.0)
    evidence_weight: float = Field(ge=0.0)
    confidence: float = Field(ge=0.0, lt=1.0)
    evidence_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_mean(self) -> DimensionProfile:
        expected_mean = self.alpha / (self.alpha + self.beta)
        if abs(self.mean - expected_mean) > 1e-9:
            raise ValueError("DimensionProfile.mean must equal alpha/(alpha+beta)")
        return self


class DimensionsMap(StrictModel):
    concept: DimensionProfile
    mechanism: DimensionProfile
    transfer: DimensionProfile

    def get(self, dim: AbilityDimension | str) -> DimensionProfile:
        key = AbilityDimension(dim).value
        return getattr(self, key)


class MisconceptionEntry(StrictModel):
    text: str = Field(min_length=1, max_length=120)
    count: int = Field(ge=1)
    last_source_article_id: str
    last_question_id: str
    last_seen_at: str


class KnowledgeGapEntry(StrictModel):
    topic_hint: str = Field(min_length=1, max_length=120)
    source_article_id: str
    question_id: str
    recorded_at: str


class SignalEvent(StrictModel):
    confidence_state: ConfidenceState
    is_correct: bool | None
    article_id: str
    question_id: str
    at: str


class ResponseSignals(StrictModel):
    guessing_count: int = Field(default=0, ge=0)
    unreadable_count: int = Field(default=0, ge=0)
    recent_events: list[SignalEvent] = Field(default_factory=list)


class DomainProfile(StrictModel):
    discipline_id: str = Field(pattern=DISC_RE)
    updated_at: str
    dimensions: DimensionsMap
    mean_overall: float = Field(ge=0.0, le=1.0)
    confidence_overall: float = Field(ge=0.0, lt=1.0)
    misconceptions: list[MisconceptionEntry] = Field(default_factory=list, max_length=20)
    knowledge_gaps: list[KnowledgeGapEntry] = Field(default_factory=list, max_length=20)
    response_signals: ResponseSignals = Field(default_factory=ResponseSignals)


class DomainProfileStore(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    is_system_inference: Literal[True] = True
    prior: PriorParams
    profiles: dict[str, DomainProfile] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_store(self) -> DomainProfileStore:
        prior_sum = self.prior.alpha + self.prior.beta
        for key, prof in self.profiles.items():
            if key != prof.discipline_id:
                raise ValueError(f"profiles key '{key}' != discipline_id '{prof.discipline_id}'")
            dims = (
                prof.dimensions.concept,
                prof.dimensions.mechanism,
                prof.dimensions.transfer,
            )
            for dim in dims:
                expected_ew = (dim.alpha + dim.beta) - prior_sum
                if abs(dim.evidence_weight - expected_ew) > 1e-6:
                    raise ValueError("evidence_weight inconsistent with alpha/beta minus prior")
        return self
