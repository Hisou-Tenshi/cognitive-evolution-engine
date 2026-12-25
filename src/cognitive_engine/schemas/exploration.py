"""TopicCandidate, candidate pool, recall and dedup verdict schemas (public, profile-free)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import (
    CandidateStatus,
    DedupCategory,
    EmbeddingNamespace,
    ExplorationMode,
    VerdictStatus,
)

ART_RE = r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"
CAND_RE = r"^cand_[0-9a-f]{12}$"
RUN_RE = r"^\d{8}T\d{6}Z-[0-9a-f]{6}$"


class LLMCandidateScores(StrictModel):
    knowledge_value: float = Field(ge=0.0, le=1.0)
    interdisciplinary_value: float = Field(ge=0.0, le=1.0)
    novelty_value: float = Field(ge=0.0, le=1.0)
    reasons: str = Field(default="", max_length=500)


class DedupVerdict(StrictModel):
    category: DedupCategory
    overlapping_article_ids: list[str] = Field(default_factory=list)
    reason: str = ""
    angle: str = ""
    status: VerdictStatus


class TopicCandidate(StrictModel):
    candidate_id: str = Field(pattern=CAND_RE)
    run_id: str = Field(pattern=RUN_RE)
    created_at: str
    title: str = Field(min_length=2, max_length=120)
    topic_description: str = Field(min_length=30, max_length=600)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    subdiscipline_ids: list[str] = Field(default_factory=list, max_length=8)
    primary_discipline_id: str
    keywords: list[str] = Field(min_length=3, max_length=8)
    slug_hint: str = Field(pattern=r"^[a-z0-9-]*$")
    exploration_mode: ExplorationMode
    llm_scores: LLMCandidateScores | None = None
    scoring_features: dict[str, float] | None = None
    exploration_score: float | None = Field(default=None, ge=0.0, le=1.0)
    dedup_verdict: DedupVerdict | None = None
    status: CandidateStatus = CandidateStatus.PROPOSED

    @model_validator(mode="after")
    def _check_candidate(self) -> TopicCandidate:
        if len(self.discipline_ids) != len(set(self.discipline_ids)):
            raise ValueError("TopicCandidate discipline_ids must be unique")
        if self.primary_discipline_id != self.discipline_ids[0]:
            raise ValueError("primary_discipline_id must equal discipline_ids[0]")
        if (
            self.exploration_mode == ExplorationMode.INTERDISCIPLINARY
            and len(self.discipline_ids) < 2
        ):
            raise ValueError("interdisciplinary candidate requires >= 2 discipline_ids")
        if len(self.keywords) != len(set(self.keywords)):
            raise ValueError("TopicCandidate keywords must be unique")
        return self


class TopicCandidatePool(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    candidates: list[TopicCandidate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_pool(self) -> TopicCandidatePool:
        ids = [c.candidate_id for c in self.candidates]
        if len(ids) != len(set(ids)):
            raise ValueError("TopicCandidatePool contains duplicate candidate_id")
        return self


class DedupDecision(StrictModel):
    """Raw LLM duplicate-judgement item before code validation and mapping."""

    candidate_id: str = Field(pattern=CAND_RE)
    category: DedupCategory
    overlapping_article_ids: list[str] = Field(default_factory=list)
    reason: str = Field(default="", max_length=500)
    angle: str = Field(default="", max_length=300)


class DedupDecisionBatch(StrictModel):
    decisions: list[DedupDecision]


class CandidateValueAssessment(StrictModel):
    candidate_id: str = Field(pattern=CAND_RE)
    scores: LLMCandidateScores

    @model_validator(mode="before")
    @classmethod
    def _accept_flat_scores(cls, data: object) -> object:
        """Accept the flat score fields emitted by some models instead of ``scores``.

        The canonical stored contract stays nested (``candidate_id`` + ``scores``), while
        real providers sometimes follow the prompt's field list literally and place
        ``knowledge_value`` / ``interdisciplinary_value`` / ``novelty_value`` / ``reasons``
        at the assessment's top level. Normalizing that equivalent shape here prevents a
        mere presentation difference from consuming a full repair/fallback cycle.
        """
        if not isinstance(data, dict) or "scores" in data:
            return data
        flat_keys = (
            "knowledge_value",
            "interdisciplinary_value",
            "novelty_value",
            "reasons",
        )
        if not any(key in data for key in flat_keys):
            return data
        normalized = {key: value for key, value in data.items() if key not in flat_keys}
        normalized["scores"] = {key: data[key] for key in flat_keys if key in data}
        return normalized


class CandidateValueBatch(StrictModel):
    assessments: list[CandidateValueAssessment]


class SearchHit(StrictModel):
    namespace: EmbeddingNamespace
    entity_type: str
    entity_id: str
    article_id: str | None = None
    score: float = Field(ge=-1.000001, le=1.000001)
    text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecallPacket(StrictModel):
    """Aggregated retrieval result sent to LLM judge (retrieval NEVER deletes candidates)."""

    candidate_id: str = Field(pattern=CAND_RE)
    query_text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    hits_by_namespace: dict[str, list[SearchHit]] = Field(default_factory=dict)
    recalled_article_ids: list[str] = Field(default_factory=list)
    recalled_entity_ids: list[str] = Field(default_factory=list)
