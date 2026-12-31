"""Pure-code constraints converting (ZPDReport + DomainProfile) into a TeachingSpec.

This module belongs to difficulty adjustment, NOT topic selection. It reads DomainProfile
and applies deterministic caps/signals; the LLM ZPD Assessor agent itself is Phase 4.
"""

from __future__ import annotations

from dataclasses import dataclass

from cognitive_engine.core.config import FeedbackSettings
from cognitive_engine.feedback.learner_profile import (
    KNOWLEDGE_EASY_THRESHOLD,
    KNOWLEDGE_HARD_THRESHOLD,
    KNOWLEDGE_VERY_HARD_THRESHOLD,
    LANGUAGE_HARD_THRESHOLD,
    LANGUAGE_VERY_HARD_THRESHOLD,
    LearnerDifficultyHints,
)
from cognitive_engine.schemas.common import ConfidenceBand
from cognitive_engine.schemas.difficulty import TeachingSpec, ZPDReport
from cognitive_engine.schemas.feedback import DomainProfile, DomainProfileStore


@dataclass(frozen=True)
class ProfileSignals:
    discipline_id: str
    mean_overall: float
    confidence_overall: float
    guessing_ratio: float
    unreadable_ratio: float
    signal_sample_size: int
    top_misconceptions: list[str]


def compute_profile_signals(
    profile: DomainProfile | None,
    *,
    discipline_id: str,
    recent_window: int = 20,
) -> ProfileSignals:
    """Compute windowed guessing/unreadable ratios and summary metrics from profile."""
    if profile is None:
        return ProfileSignals(
            discipline_id=discipline_id,
            mean_overall=0.5,
            confidence_overall=0.0,
            guessing_ratio=0.0,
            unreadable_ratio=0.0,
            signal_sample_size=0,
            top_misconceptions=[],
        )
    events = profile.response_signals.recent_events[-recent_window:]
    n = len(events)
    guessing_ratio = (
        sum(1 for e in events if e.confidence_state.value == "guessing") / n if n else 0.0
    )
    unreadable_ratio = (
        sum(1 for e in events if e.confidence_state.value == "unknown_unreadable") / n if n else 0.0
    )
    return ProfileSignals(
        discipline_id=discipline_id,
        mean_overall=profile.mean_overall,
        confidence_overall=profile.confidence_overall,
        guessing_ratio=round(guessing_ratio, 12),
        unreadable_ratio=round(unreadable_ratio, 12),
        signal_sample_size=n,
        top_misconceptions=[m.text for m in profile.misconceptions[:5]],
    )


def signal_ratios_from_store(
    store: DomainProfileStore,
    discipline_id: str,
    *,
    recent_window: int = 20,
) -> ProfileSignals:
    return compute_profile_signals(
        store.profiles.get(discipline_id),
        discipline_id=discipline_id,
        recent_window=recent_window,
    )


def build_teaching_spec(
    report: ZPDReport,
    *,
    signals: ProfileSignals,
    settings: FeedbackSettings,
    learner_hints: LearnerDifficultyHints | None = None,
) -> TeachingSpec:
    """Wrap LLM ZPD proposal with deterministic cold-start and feedback-signal rules.

    Rules (v1.1 §9):
    1. ``plain_language_emphasis=True`` iff ``unreadable_ratio >= threshold`` and sample size
       >= ``signal_min_samples`` (never reduces mean mastery).
    2. Confidence band: ``low`` if ``confidence_overall < low_confidence_band_ceiling`` (or no
       profile sample, i.e. cold start), ``medium`` if < 0.5, else ``high``.
       In ``low`` band, ``formalism_level`` and ``concept_intro_rate`` are capped at 3.
    3. High ``guessing_ratio`` is surfaced by callers in the ZPD context; anchors proposed by
       LLM are preserved here (code does not invent text).
    4. Two article self-ratings (1 easy .. 5 hard) calibrate future scaffolds: high
       knowledge-difficulty lowers pace/formalism and deepens prerequisite explanation; high
       language-difficulty turns on plain language and caps formalism. Low knowledge-difficulty
       relaxes limits only within the ZPD proposal's range. Self-ratings never select topics.
    """
    cold_start = signals.signal_sample_size == 0 and signals.confidence_overall == 0.0
    if cold_start or signals.confidence_overall < settings.low_confidence_band_ceiling:
        band = ConfidenceBand.LOW
    elif signals.confidence_overall < 0.5:
        band = ConfidenceBand.MEDIUM
    else:
        band = ConfidenceBand.HIGH

    dims = report.teaching_dimensions
    concept_intro_rate = dims.concept_intro_rate
    formalism_level = dims.formalism_level
    if band == ConfidenceBand.LOW:
        concept_intro_rate = min(concept_intro_rate, 3)
        formalism_level = min(formalism_level, 3)

    plain_emphasis = (
        signals.signal_sample_size >= settings.signal_min_samples
        and signals.unreadable_ratio >= settings.unreadable_ratio_threshold
    )
    prereq_depth = dims.prereq_explanation_depth
    derivation_depth = dims.derivation_depth
    case_complexity = dims.case_complexity
    if learner_hints is not None and learner_hints.samples > 0:
        knowledge = learner_hints.knowledge
        language = learner_hints.language
        if learner_hints.depth is not None:
            # Self-reported challenge and requested depth are independent axes.
            depth = learner_hints.depth
            understood = learner_hints.understanding or 3
            familiar = learner_hints.familiarity or 3
            if (
                understood <= 2.5
                or familiar <= 2
                or (knowledge and knowledge >= 4 and understood < 4)
            ):
                prereq_depth = min(prereq_depth, 2)
                concept_intro_rate = min(concept_intro_rate, 3)
            elif familiar >= 4 and understood >= 4:
                prereq_depth = max(prereq_depth, 3)
            if depth >= 3.5 and understood >= 3.5:
                derivation_depth = min(5, derivation_depth + 1)
            elif depth <= 2.5:
                derivation_depth = max(1, derivation_depth - 1)
            if language and language >= LANGUAGE_HARD_THRESHOLD:
                plain_emphasis = True
        elif knowledge is not None:
            if knowledge >= KNOWLEDGE_VERY_HARD_THRESHOLD:
                concept_intro_rate = min(concept_intro_rate, 2)
                prereq_depth = 1  # 1 = most detailed prerequisite explanation
                formalism_level = min(formalism_level, 2)
                case_complexity = max(1, case_complexity - 1)
                plain_emphasis = True
            elif knowledge >= KNOWLEDGE_HARD_THRESHOLD:
                concept_intro_rate = min(concept_intro_rate, 3)
                prereq_depth = min(prereq_depth, 2)
                formalism_level = min(formalism_level, 3)
            elif knowledge <= KNOWLEDGE_EASY_THRESHOLD:
                concept_intro_rate = min(5, max(concept_intro_rate, 3))
                prereq_depth = max(prereq_depth, 3)
        if learner_hints.depth is None and language is not None:
            if language >= LANGUAGE_VERY_HARD_THRESHOLD:
                plain_emphasis = True
                concept_intro_rate = min(concept_intro_rate, 2)
                formalism_level = min(formalism_level, 2)
                case_complexity = max(1, case_complexity - 1)
            elif language >= LANGUAGE_HARD_THRESHOLD:
                plain_emphasis = True
                formalism_level = min(formalism_level, 3)
    max_new_concepts = max(3, min(10, report.new_concept_budget))

    return TeachingSpec(
        concept_intro_rate=concept_intro_rate,
        prereq_explanation_depth=prereq_depth,
        derivation_depth=derivation_depth,
        formalism_level=formalism_level,
        case_complexity=case_complexity,
        interdisciplinary_extension_depth=dims.interdisciplinary_extension_depth,
        prerequisites_to_bridge=list(report.prerequisites_to_bridge)[:12],
        intuition_anchors=list(report.intuition_anchors)[:8],
        misconceptions_to_preempt=list(signals.top_misconceptions)[:5],
        max_new_concepts=max_new_concepts,
        profile_confidence_band=band,
        plain_language_emphasis=plain_emphasis,
    )
