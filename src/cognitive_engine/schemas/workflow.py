"""Phase 4 Agent workflow schemas (LLM structured I/O contracts).

Every LLM-facing workflow model lives here and is exported to Draft 2020-12 JSON Schema.
Deterministic IDs, code verification, cross-field checks and budgets are applied by code.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from cognitive_engine.schemas.article import DraftQuestion
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import ExplorationMode
from cognitive_engine.schemas.difficulty import TeachingSpec
from cognitive_engine.schemas.visuals import DraftVisual, validate_slots

_DISCIPLINE_RE = r"^[a-z][a-z0-9_]{1,63}$"


class ExplorationDirection(StrictModel):
    discipline_id: str = Field(pattern=_DISCIPLINE_RE)
    angle: str = Field(min_length=4, max_length=200)


class ExplorationHints(StrictModel):
    """Explorer step-0 exploration hints (discipline IDs and mode keys cleaned by code)."""

    direction_suggestions: list[ExplorationDirection] = Field(default_factory=list, max_length=12)
    mode_hints: dict[str, str] = Field(default_factory=dict)
    avoid_directions: list[str] = Field(default_factory=list, max_length=8)


class RawCandidateItem(StrictModel):
    """Explorer proposed topic item BEFORE code taxonomy validation and ID assignment."""

    title: str = Field(min_length=2, max_length=120)
    topic_description: str = Field(min_length=30, max_length=600)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    subdiscipline_ids: list[str] = Field(default_factory=list, max_length=8)
    keywords: list[str] = Field(min_length=3, max_length=8)
    slug_hint: str = Field(default="", max_length=80)
    exploration_mode: ExplorationMode


class CandidateBatch(StrictModel):
    candidates: list[RawCandidateItem] = Field(min_length=1, max_length=20)


class LearningPlan(StrictModel):
    """Planner teaching/learning plan (never alters candidate tags or exploration_score)."""

    core_thesis: str = Field(min_length=20, max_length=300)
    core_questions: list[str] = Field(min_length=2, max_length=5)
    learning_objectives: list[str] = Field(min_length=3, max_length=5)
    research_focus: list[str] = Field(min_length=3, max_length=8)
    causal_chain_sketch: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _check_learning_plan(self) -> LearningPlan:
        for name, items, lo, hi in (
            ("core_questions", self.core_questions, 5, 150),
            ("learning_objectives", self.learning_objectives, 5, 120),
            ("research_focus", self.research_focus, 4, 120),
        ):
            for item in items:
                if not (lo <= len(item) <= hi):
                    raise ValueError(f"{name} item length must be {lo}..{hi}: {item!r}")
            if len(set(items)) != len(items):
                raise ValueError(f"{name} items must be unique")
        return self


class PlanAmendment(StrictModel):
    """Complete replacement learning plan + teaching spec after evidence review.

    The pre-research plan is intentionally generated before sources are available. Once a
    Reviewer identifies that its thesis, objectives or teaching constraints claim more than
    the evidence supports, a dedicated Writer-role call must return both replacement objects.
    Keeping this contract small avoids relying on an optional nested field in the much larger
    DraftArticle response, which models frequently emit as ``null`` under revision pressure.
    """

    learning_plan: LearningPlan
    teaching_spec: TeachingSpec

    @model_validator(mode="before")
    @classmethod
    def _fill_missing_research_focus(cls, value: Any) -> Any:
        """Rebuild omitted pre-research retrieval metadata during evidence recalibration.

        ``research_focus`` guides the initial search before evidence exists. Models returning a
        compact PlanAmendment after the review sometimes omit this field even though the full
        LearningPlan still requires at least three entries. A real run failed twice on the
        primary model and fell back solely because of ``learning_plan.research_focus:missing``.
        Missing/None values are derived deterministically from the replacement's own questions
        and objectives (with safe fixed fallbacks). Explicit malformed values remain strict.
        """
        if not isinstance(value, Mapping):
            return value
        plan = value.get("learning_plan")
        if not isinstance(plan, Mapping) or plan.get("research_focus") is not None:
            return value
        normalized_plan = dict(plan)
        focus: list[str] = []
        for key in ("core_questions", "learning_objectives"):
            seeds = plan.get(key)
            if not isinstance(seeds, list):
                continue
            for seed in seeds:
                if not isinstance(seed, str):
                    continue
                item = seed.strip()[:120]
                if len(item) >= 4 and item not in focus:
                    focus.append(item)
                if len(focus) >= 3:
                    break
            if len(focus) >= 3:
                break
        for fallback in ("核心事实与证据边界", "关键机制及因果证据", "例外条件与常见误解"):
            if len(focus) >= 3:
                break
            if fallback not in focus:
                focus.append(fallback)
        normalized_plan["research_focus"] = focus
        normalized = dict(value)
        normalized["learning_plan"] = normalized_plan
        return normalized

    @field_validator("teaching_spec", mode="before")
    @classmethod
    def _trim_overlong_teaching_lists(cls, value: Any) -> Any:
        """Trim harmless list overruns instead of burning retries on a long replacement plan.

        A real recalibration response returned more than five
        ``misconceptions_to_preempt`` entries, failed strict validation twice on the primary
        model and twice on fallback, and exhausted the learning-plan call budget without ever
        replacing the stale thesis. Keep all scalar/cross-field constraints strict, but bound
        the three advisory list fields to the same maxima as TeachingSpec, preserving model
        order (most important first). Prerequisite bridge hints are clipped to their limit.
        """
        if not isinstance(value, Mapping):
            return value
        normalized = dict(value)
        maxima = {
            "prerequisites_to_bridge": 12,
            "intuition_anchors": 8,
            "misconceptions_to_preempt": 5,
        }
        for field, cap in maxima.items():
            items = normalized.get(field)
            if isinstance(items, list) and len(items) > cap:
                normalized[field] = items[:cap]
        prerequisites = normalized.get("prerequisites_to_bridge")
        if isinstance(prerequisites, list):
            clipped: list[Any] = []
            for item in prerequisites:
                if isinstance(item, Mapping):
                    item = dict(item)
                    hint = item.get("bridge_hint")
                    if isinstance(hint, str) and len(hint) > 300:
                        item["bridge_hint"] = hint[:300]
                clipped.append(item)
            normalized["prerequisites_to_bridge"] = clipped
        return normalized


class ResearchPlan(StrictModel):
    """Researcher step 1 LLM search plan (code enforces query/domain/URL budgets)."""

    queries: list[str] = Field(min_length=2, max_length=10)
    foundational_focus: list[str] = Field(min_length=1, max_length=5)
    evidence_focus: list[str] = Field(min_length=1, max_length=5)
    priority_domains: list[str] = Field(default_factory=list, max_length=10)
    seed_urls: list[str] = Field(default_factory=list, max_length=5)


class SourcedPoint(StrictModel):
    """A statement backed by source_ids; code drops items left without verified sources."""

    statement: str = Field(min_length=5, max_length=400)
    source_ids: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="before")
    @classmethod
    def _accept_text_as_statement(cls, value: Any) -> Any:
        """Accept the common ``text`` synonym without relaxing the required statement.

        Some JSON generators rename ``statement`` to ``text`` inside SourcedPoint. We
        map only that exact synonym and preserve all content validation (length, type,
        and verified source IDs). If both are supplied, the canonical field wins.
        """
        if not isinstance(value, dict) or "text" not in value:
            return value
        normalized = dict(value)
        text = normalized.pop("text")
        if "statement" not in normalized and isinstance(text, str):
            normalized["statement"] = text
        return normalized


def _coerce_str_items(value: Any) -> Any:
    """Normalize LLM-provided list[str] items: objects/numbers become plain strings.

    Real OpenAI-compatible models sometimes return structured objects where a schema declares
    ``list[str]`` (e.g. ``{"analogy": "...", "boundary": "..."}``). Joining their scalar values
    preserves the content without weakening required-field or source-id validation.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    out.append(item)
            elif isinstance(item, dict):
                parts = [
                    str(v).strip()
                    for v in item.values()
                    if isinstance(v, (str, int, float)) and str(v).strip()
                ]
                if parts:
                    out.append("；".join(parts))
            elif isinstance(item, (int, float, bool)):
                out.append(str(item))
        return out
    return value


class ResearchDossier(StrictModel):
    """Researcher step 3 LLM evidence synthesis over code-verified sources only."""

    topic_summary: str = Field(min_length=30, max_length=600)
    core_mechanism_summary: str = Field(min_length=30, max_length=1200)
    mechanisms: list[SourcedPoint] = Field(min_length=1, max_length=8)
    causal_chains: list[SourcedPoint] = Field(min_length=1, max_length=8)
    key_facts: list[SourcedPoint] = Field(default_factory=list, max_length=10)
    data_points: list[SourcedPoint] = Field(default_factory=list, max_length=12)
    intuitive_analogies: list[str] = Field(default_factory=list, max_length=5)
    controversies: list[str] = Field(default_factory=list, max_length=5)
    boundary_conditions: list[str] = Field(min_length=1, max_length=6)
    common_misconceptions: list[str] = Field(default_factory=list, max_length=6)
    foundational_source_ids: list[str] = Field(default_factory=list, max_length=12)
    evidence_source_ids: list[str] = Field(default_factory=list, max_length=12)

    @field_validator(
        "intuitive_analogies",
        "controversies",
        "boundary_conditions",
        "common_misconceptions",
        mode="before",
    )
    @classmethod
    def _normalize_str_lists(cls, value: Any) -> Any:
        return _coerce_str_items(value)

    @model_validator(mode="before")
    @classmethod
    def _trim_excess_list_items(cls, value: Any) -> Any:
        """Trim surplus items before enforcing documented per-list maxima.

        Real models sometimes add one or two helpful analogies/misconceptions beyond
        the requested count and then repeat the entire expensive synthesis merely for
        ``too_long``. Trim only the tail of these bounded evidence lists; item types,
        required fields, minimum counts and verified-ID checks remain fully enforced.
        """
        if not isinstance(value, dict):
            return value
        caps = {
            "mechanisms": 8,
            "causal_chains": 8,
            "key_facts": 10,
            "data_points": 12,
            "intuitive_analogies": 5,
            "controversies": 5,
            "boundary_conditions": 6,
            "common_misconceptions": 6,
            "foundational_source_ids": 12,
            "evidence_source_ids": 12,
        }
        normalized = value
        for field_name, cap in caps.items():
            items = value.get(field_name)
            if isinstance(items, list) and len(items) > cap:
                if normalized is value:
                    normalized = dict(value)
                normalized[field_name] = items[:cap]
        return normalized


class DraftArticle(StrictModel):
    """Writer draft output before code hard gates, option normalization and shuffling."""

    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=80, max_length=400)
    visuals: list[DraftVisual] = Field(default_factory=list, max_length=4)
    body_markdown: str = Field(min_length=200, max_length=40000)
    core_concept_names: list[str] = Field(min_length=1, max_length=12)
    questions: list[DraftQuestion] = Field(min_length=4, max_length=8)
    revised_learning_plan: LearningPlan | None = Field(
        default=None,
        description=(
            "仅当研究证据表明原学习计划的论点/目标/问题需要修正时，输出完整替换案；"
            "否则省略。不得借此改变题目数量、题型或维度。"
        ),
    )
    revised_teaching_spec: TeachingSpec | None = Field(
        default=None,
        description=("仅当原教学规格把假说写成定论或与证据边界冲突时，输出完整替换案；否则省略。"),
    )

    @model_validator(mode="after")
    def _check_visuals(self) -> DraftArticle:
        validate_slots(self.body_markdown, self.visuals)
        return self


class ReviewChecks(StrictModel):
    """12 binary review checks; True = check passes."""

    facts_supported_by_sources: bool
    no_factual_errors: bool
    logically_coherent: bool
    no_concept_substitution: bool
    causality_valid: bool
    boundary_conditions_included: bool
    no_oversimplification: bool
    matches_teaching_spec: bool
    explains_principles: bool
    not_literature_review: bool
    sources_real_and_cited: bool
    questions_aligned_with_objectives: bool


class ReviewIssue(StrictModel):
    severity: Literal["critical", "major", "minor"]
    category: str = Field(min_length=1, max_length=40)
    description: str = Field(min_length=2, max_length=300)
    suggestion: str = Field(default="", max_length=300)


class QuestionAlignment(StrictModel):
    question_id: str = Field(pattern=r"^q[1-8]$")
    aligned: bool
    comment: str = Field(default="", max_length=200)


class ReviewReport(StrictModel):
    """Reviewer output after code override enforcement."""

    verdict: Literal["pass", "revise"]
    checks: ReviewChecks
    literature_review_tendency: Literal["none", "weak", "medium", "strong"]
    issues: list[ReviewIssue] = Field(default_factory=list, max_length=15)
    questions_alignment: list[QuestionAlignment] = Field(default_factory=list)
    summary: str = Field(min_length=2, max_length=500)
    code_override_reason: str = Field(default="", max_length=300)
