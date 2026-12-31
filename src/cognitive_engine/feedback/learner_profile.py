"""Private learner-profile normalization, calibration and safe prompt projection.

Raw curated self-report lives in ``profile/learner_profile.json``. The engine loads the normalized
``profile/learner_context.json`` and private surveys. Topic selection never sees it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitive_engine.core.config import assert_private_state_outside_public
from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.feedback.survey import load_surveys, survey_summary
from cognitive_engine.schemas.feedback import DifficultyRatings
from cognitive_engine.schemas.learner import (
    CalibrationBucket,
    DifficultyAxis,
    DifficultyCalibration,
    InterestAnchor,
    LearnerContext,
    LearnerPreference,
    PriorKnowledgeHypothesis,
)
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.time import utc_now_iso

LEARNER_CONTEXT_RELPATH = Path("profile/learner_context.json")
RATING_ALPHA = 0.35
KNOWLEDGE_HARD_THRESHOLD = 3.5
KNOWLEDGE_VERY_HARD_THRESHOLD = 4.25
KNOWLEDGE_EASY_THRESHOLD = 2.0
LANGUAGE_HARD_THRESHOLD = 3.5
LANGUAGE_VERY_HARD_THRESHOLD = 4.25

# Curated, concise runtime wording. The raw preference/evidence text stays out of prompts.
_PREFERENCE_GUIDANCE: dict[str, str] = {
    "zpd_guided_stretch": (
        "难度略高于当前水平，以先修桥接和脚手架引导至独立理解；随真实答题反馈逐步校准，"
        "冷启动不预设永久难度。"
    ),
    "deep_understanding": "重视机制、边界条件与迁移，避免只堆事实或只给结论。",
    "cases_questions_cross_domain": (
        "在主题自然相关时用案例、反问和跨学科联结；不为了趣味牺牲准确度或强行跨域。"
    ),
    "principles_before_solutions": (
        "先讲原理与机制，再谈应用和方案；说明假设、代价、边界与可执行步骤。"
    ),
    "proactive_correction_and_uncertainty": (
        "主动指出可能的理解漏洞，明确证据强弱与不确定性，不以自述替代核验。"
    ),
}


@dataclass(frozen=True)
class LearnerDifficultyHints:
    """Aggregated self-ratings offered to deterministic TeachingSpec rules."""

    knowledge: float | None = None
    language: float | None = None
    samples: int = 0
    scope: str = "none"
    understanding: float | None = None
    depth: float | None = None
    familiarity: float | None = None


def normalize_learner_source(
    raw: Mapping[str, Any],
    *,
    source_profile: str,
    source_sha256: str,
    now_iso: str | None = None,
    previous: LearnerContext | None = None,
) -> LearnerContext:
    """Select only teaching-relevant qualitative fields from the curated source.

    Deliberately excluded: source registry, evidence lists, conversation tone/format rules,
    engine-design nostalgia, deliberate-exclusion inventory and low-confidence interests.
    """
    if raw.get("is_system_inference") is not False:
        raise ValueError("learner source must be explicitly not a system assessment")
    try:
        raw_prefs = raw["learning_preferences"]
        raw_prior = raw["prior_knowledge_hypotheses"]
        raw_interests = raw["interest_anchors"]["well_attested"]
        language = raw["language_and_output"]["default_language"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"learner source is missing required section: {exc}") from exc

    preferences: list[LearnerPreference] = []
    for item in raw_prefs:
        pid = str(item["id"])
        guidance = _PREFERENCE_GUIDANCE.get(pid)
        if guidance is None:
            continue
        preferences.append(
            LearnerPreference(
                id=pid,
                guidance=guidance,
                confidence=item.get("confidence", "medium"),
            )
        )

    prior: list[PriorKnowledgeHypothesis] = []
    for item in raw_prior:
        refs = item.get("taxonomy_refs", {})
        prior.append(
            PriorKnowledgeHypothesis(
                id=str(item["id"]),
                summary=str(item["claim"]),
                use=str(item["possible_use"]),
                confidence=item.get("confidence", "low"),
                disciplines=[str(x) for x in refs.get("disciplines", [])],
                subdisciplines=[str(x) for x in refs.get("subdisciplines", [])],
            )
        )

    interests = [
        InterestAnchor(
            domain=str(item["domain"]),
            confidence="well_attested",
            disciplines=[str(x) for x in item.get("taxonomy_hint", [])],
        )
        for item in raw_interests
    ]
    calibration = (
        previous.difficulty_calibration if previous is not None else DifficultyCalibration()
    )
    return LearnerContext(
        updated_at=now_iso or utc_now_iso(),
        source_profile=source_profile,
        source_sha256=source_sha256,
        output_language=str(language),
        learning_preferences=preferences,
        prior_knowledge=prior,
        interest_anchors=interests,
        difficulty_calibration=calibration,
    )


def _context_path(private_state_dir: str | Path) -> Path:
    return Path(private_state_dir) / LEARNER_CONTEXT_RELPATH


def empty_learner_context(now_iso: str | None = None) -> LearnerContext:
    """Safe fallback for rating-only tests; production always ships the normalized sidecar."""
    return LearnerContext(
        updated_at=now_iso or utc_now_iso(),
        source_profile="profile/learner_profile.json",
        source_sha256="0" * 64,
        output_language="zh-CN",
    )


def load_learner_context(
    private_state_dir: str | Path, *, public_repo_root: str | Path | None = None
) -> LearnerContext | None:
    root = Path(private_state_dir)
    if public_repo_root is not None:
        root = assert_private_state_outside_public(root, public_repo_root)
    path = _context_path(root)
    try:
        surveys = load_surveys(root)
        if not path.is_file() and not surveys:
            return None
        context = (
            LearnerContext.model_validate(read_json(path))
            if path.is_file()
            else empty_learner_context()
        )
        context._surveys = surveys
        return context
    except Exception:  # noqa: BLE001 - normalize all validation failures
        raise SchemaValidationError("Invalid private learner context or survey") from None


def write_learner_context(private_state_dir: str | Path, context: LearnerContext) -> Path:
    path = _context_path(private_state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, context, private=True)
    return path


def _update_axis(axis: DifficultyAxis | None, value: int, *, step: float) -> DifficultyAxis:
    if axis is None:
        mean = float(value)
        count = 1
    else:
        mean = axis.mean + step * (float(value) - axis.mean)
        count = axis.sample_count + 1
    return DifficultyAxis(mean=round(min(5.0, max(1.0, mean)), 4), sample_count=count)


def _update_bucket(
    bucket: CalibrationBucket,
    ratings: DifficultyRatings,
    *,
    step: float,
    now_iso: str,
) -> CalibrationBucket:
    return CalibrationBucket(
        knowledge=_update_axis(bucket.knowledge, ratings.knowledge_difficulty, step=step),
        language=_update_axis(bucket.language, ratings.language_difficulty, step=step),
        sample_count=bucket.sample_count + 1,
        last_rated_at=now_iso,
    )


def update_difficulty_calibration(
    context: LearnerContext,
    ratings: DifficultyRatings,
    *,
    discipline_weights: Mapping[str, float],
    now_iso: str | None = None,
    alpha: float = RATING_ALPHA,
) -> LearnerContext:
    """Return context copy with EWMA calibration updated from one article's ratings."""
    ts = now_iso or utc_now_iso()
    cal = context.difficulty_calibration
    overall = _update_bucket(cal.overall, ratings, step=alpha, now_iso=ts)
    by_discipline = dict(cal.by_discipline)
    for discipline_id, weight in discipline_weights.items():
        if weight <= 0:
            continue
        # Multi-disciplinary articles inform each attached category more gently.
        step = alpha * max(0.25, min(1.0, float(weight)))
        previous = by_discipline.get(discipline_id, CalibrationBucket())
        by_discipline[discipline_id] = _update_bucket(previous, ratings, step=step, now_iso=ts)
    return context.model_copy(
        update={
            "updated_at": ts,
            "difficulty_calibration": DifficultyCalibration(
                overall=overall, by_discipline=by_discipline
            ),
        }
    )


def _mean_axis(axes: Sequence[DifficultyAxis]) -> float | None:
    if not axes:
        return None
    total = sum(a.sample_count for a in axes)
    if total <= 0:
        return None
    value = sum(a.mean * a.sample_count for a in axes) / total
    return round(value, 4)


def difficulty_hints_for(
    context: LearnerContext | None, discipline_ids: Iterable[str] = ()
) -> LearnerDifficultyHints:
    """Prefer discipline-specific aggregate(s); fall back to overall self-rating."""
    if context is None:
        return LearnerDifficultyHints()
    ids = list(dict.fromkeys(discipline_ids))
    summary = survey_summary(context, ids)
    if summary and summary["scope"] == "discipline":
        scores = summary["scores"]
        return LearnerDifficultyHints(
            knowledge=scores["knowledge"],
            language=scores["language"],
            samples=summary["samples"],
            scope=summary["scope"],
            understanding=scores["understanding"],
            depth=scores["depth"],
            familiarity=summary["familiarity"].get(ids[0], {}).get("mean") if ids else None,
        )
    cal = context.difficulty_calibration
    buckets = [
        cal.by_discipline[d]
        for d in ids
        if d in cal.by_discipline and cal.by_discipline[d].sample_count > 0
    ]
    scope = "discipline" if buckets else "overall"
    pool = buckets if buckets else ([cal.overall] if cal.overall.sample_count > 0 else [])
    if not pool:
        return LearnerDifficultyHints()
    knowledge = _mean_axis([b.knowledge for b in pool if b.knowledge is not None])
    language = _mean_axis([b.language for b in pool if b.language is not None])
    samples = sum(b.sample_count for b in pool)
    return LearnerDifficultyHints(
        knowledge=knowledge, language=language, samples=samples, scope=scope
    )


def learner_prompt_context(
    context: LearnerContext | None,
    *,
    discipline_ids: Iterable[str] = (),
    subdiscipline_ids: Iterable[str] = (),
    include_prior: bool = True,
) -> dict[str, Any] | None:
    """Project minimal relevant qualitative fields for ZPD/writer prompts.

    Never emits raw evidence, source hashes/registry, excluded sections or other disciplines'
    calibration details. Selection/exploration code must not call this.
    """
    if context is None:
        return None
    disciplines = set(discipline_ids)
    subdisciplines = set(subdiscipline_ids)
    prior = [
        {
            "id": p.id,
            "summary": p.summary,
            "confidence": p.confidence,
            "use": p.use,
        }
        for p in context.prior_knowledge
        if p.confidence != "low"
        and (
            disciplines.intersection(p.disciplines) or subdisciplines.intersection(p.subdisciplines)
        )
    ]
    anchors = [
        {"domain": a.domain, "disciplines": a.disciplines}
        for a in context.interest_anchors
        if disciplines.intersection(a.disciplines)
    ]
    view: dict[str, Any] = {
        "reading_survey": survey_summary(context, disciplines),
        "output_language": context.output_language,
        "learning_guidance": [p.guidance for p in context.learning_preferences],
        "relevant_prior_knowledge": prior if include_prior else [],
        "optional_interest_anchors": anchors,
    }
    if "scores" in view["reading_survey"]:
        return view
    hints = difficulty_hints_for(context, disciplines)
    view["difficulty_calibration"] = {
        "scope": hints.scope,
        "knowledge_difficulty": hints.knowledge,
        "language_difficulty": hints.language,
        "samples": hints.samples,
        "meaning": (
            "自评均值，1=很容易/已有基础，5=很难/几无背景；"
            "knowledge_difficulty 高表示知识点生疏，language_difficulty 高表示语言讲解难懂。"
            "它只是自评校准而非测评分数。"
        ),
    }
    return view
