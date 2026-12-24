"""Pure-code constraints converting (ZPDReport + DomainProfile) into a TeachingSpec.

This module belongs to difficulty adjustment, NOT topic selection. It reads DomainProfile
and applies deterministic caps/signals; the LLM ZPD Assessor agent itself is Phase 4.
"""

from __future__ import annotations

from dataclasses import dataclass

from cognitive_engine.core.config import FeedbackSettings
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
    max_new_concepts = max(3, min(10, report.new_concept_budget))

    return TeachingSpec(
        concept_intro_rate=concept_intro_rate,
        prereq_explanation_depth=dims.prereq_explanation_depth,
        derivation_depth=dims.derivation_depth,
        formalism_level=formalism_level,
        case_complexity=dims.case_complexity,
        interdisciplinary_extension_depth=dims.interdisciplinary_extension_depth,
        prerequisites_to_bridge=list(report.prerequisites_to_bridge)[:12],
        intuition_anchors=list(report.intuition_anchors)[:8],
        misconceptions_to_preempt=list(signals.top_misconceptions)[:5],
        max_new_concepts=max_new_concepts,
        profile_confidence_band=band,
        plain_language_emphasis=plain_emphasis,
    )
