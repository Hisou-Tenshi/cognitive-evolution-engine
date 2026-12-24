"""Beta profile updates driven by the fixed four-state confidence matrix (zero LLM).

Matrix (v1.1 §10.3):
- sure + empty selection      : no update (skipped).
- guessing (any selection)    : w_mastery = 0 -> mu and C never change; guessing_count += 1;
                                is_correct still computed for user display when answered.
- unknown_unreadable          : mu and C never change; unreadable_count += 1.
- unknown_unsolvable          : w = base_weight * factor (default 0.8*0.5 = 0.4), beta += w.
- sure + answered             : w = base_weight; alpha += w*q, beta += w*(1-q); wrong answers
                                merge the chosen distractors' pre-generated misconception.

Multi-discipline articles split weight by ``article.discipline_weights`` (sum = 1, so credit
is conserved across disciplines), with per-(discipline, dimension) article caps and
per-question caps from settings.
"""

from __future__ import annotations

from typing import Literal

from cognitive_engine.core.config import FeedbackSettings
from cognitive_engine.feedback.grading import (
    effective_selected_for,
    score_selection,
    validate_submission_against_article,
)
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import AbilityDimension, ConfidenceState
from cognitive_engine.schemas.feedback import (
    DifficultyRatings,
    DimensionProfile,
    DimensionsMap,
    DomainProfile,
    DomainProfileStore,
    FeedbackItemResult,
    FeedbackRecord,
    FeedbackSubmission,
    KnowledgeGapEntry,
    MisconceptionEntry,
    PriorParams,
    SignalEvent,
)
from cognitive_engine.utils.jsonio import hash_object
from cognitive_engine.utils.time import utc_now_iso

_DIMENSION_HINT_LABEL = {
    AbilityDimension.CONCEPT: "概念理解",
    AbilityDimension.MECHANISM: "原理解释",
    AbilityDimension.TRANSFER: "知识迁移",
}

_DIMENSION_ATTR = {
    AbilityDimension.CONCEPT: "concept",
    AbilityDimension.MECHANISM: "mechanism",
    AbilityDimension.TRANSFER: "transfer",
}

CONFIDENCE_MATRIX_HARD_ZERO: frozenset[ConfidenceState] = frozenset(
    {ConfidenceState.GUESSING, ConfidenceState.UNKNOWN_UNREADABLE}
)


def compute_feedback_id(
    article_id: str,
    responses: list | tuple,
    difficulty_ratings: DifficultyRatings | None = None,
) -> str:
    """Timestamp-free content hash; legacy submissions without ratings keep their old ID."""
    canonical_responses = [
        {
            "confidence_state": str(r.confidence_state),
            "question_id": str(r.question_id),
            "selected_option_ids": sorted(r.selected_option_ids),
        }
        for r in sorted(responses, key=lambda x: x.question_id)
    ]
    payload: dict = {"article_id": article_id, "responses": canonical_responses}
    if difficulty_ratings is not None:
        payload["difficulty_ratings"] = {
            "knowledge_difficulty": difficulty_ratings.knowledge_difficulty,
            "language_difficulty": difficulty_ratings.language_difficulty,
        }
    digest = hash_object(payload)
    return f"fb_{digest[:16]}"


def _finalize_dimension(
    dim: DimensionProfile, prior_sum: float, half_sat: float
) -> DimensionProfile:
    alpha = round(dim.alpha, 12)
    beta = round(dim.beta, 12)
    ew = max(0.0, round(alpha + beta - prior_sum, 12))
    conf = ew / (ew + half_sat) if half_sat > 0 else 1.0
    return dim.model_copy(
        update={
            "alpha": alpha,
            "beta": beta,
            "mean": round(alpha / (alpha + beta), 12),
            "evidence_weight": ew,
            "confidence": round(min(max(conf, 0.0), 0.999999999999), 12),
        }
    )


def _empty_dimension(prior: PriorParams, half_sat: float) -> DimensionProfile:
    return _finalize_dimension(
        DimensionProfile(
            alpha=prior.alpha,
            beta=prior.beta,
            mean=prior.alpha / (prior.alpha + prior.beta),
            evidence_weight=0.0,
            confidence=0.0,
            evidence_count=0,
        ),
        prior.alpha + prior.beta,
        half_sat,
    )


def make_empty_domain_profile_store(
    settings: FeedbackSettings, *, now_iso: str | None = None
) -> DomainProfileStore:
    return DomainProfileStore(
        updated_at=now_iso or utc_now_iso(),
        prior=PriorParams(alpha=settings.prior_alpha, beta=settings.prior_beta),
        profiles={},
    )


def _empty_domain_profile(
    discipline_id: str, prior: PriorParams, half_sat: float, now_iso: str
) -> DomainProfile:
    prior_sum = prior.alpha + prior.beta
    prior_mean = prior.alpha / prior_sum
    dim = _empty_dimension(prior, half_sat)
    return DomainProfile(
        discipline_id=discipline_id,
        updated_at=now_iso,
        dimensions=DimensionsMap(concept=dim, mechanism=dim, transfer=dim),
        mean_overall=round(prior_mean, 12),
        confidence_overall=0.0,
        misconceptions=[],
        knowledge_gaps=[],
        response_signals={"guessing_count": 0, "unreadable_count": 0, "recent_events": []},
    )


def _refresh_domain_profile_aggregates(
    prof: DomainProfile,
    *,
    prior_sum: float,
    prior_mean: float,
    half_sat: float,
) -> DomainProfile:
    dims = {
        "concept": _finalize_dimension(prof.dimensions.concept, prior_sum, half_sat),
        "mechanism": _finalize_dimension(prof.dimensions.mechanism, prior_sum, half_sat),
        "transfer": _finalize_dimension(prof.dimensions.transfer, prior_sum, half_sat),
    }
    w_total = sum(d.evidence_weight for d in dims.values())
    if w_total > 0:
        mean_overall = sum(d.mean * d.evidence_weight for d in dims.values()) / w_total
    else:
        mean_overall = prior_mean
    conf_overall = w_total / (w_total + half_sat) if half_sat > 0 else 1.0
    return prof.model_copy(
        update={
            "dimensions": DimensionsMap(**dims),
            "mean_overall": round(mean_overall, 12),
            "confidence_overall": round(min(max(conf_overall, 0.0), 0.999999999999), 12),
        }
    )


def _apply_delta_to_dimension(
    dim: DimensionProfile,
    alpha_inc: float,
    beta_inc: float,
    *,
    half_sat: float,
    prior_sum: float,
) -> DimensionProfile:
    updated = dim.model_copy(
        update={
            "alpha": dim.alpha + alpha_inc,
            "beta": dim.beta + beta_inc,
            "evidence_count": dim.evidence_count + 1,
        }
    )
    return _finalize_dimension(updated, prior_sum, half_sat)


def _merge_misconception(
    entries: list[MisconceptionEntry],
    text: str,
    *,
    article_id: str,
    question_id: str,
    now_iso: str,
) -> list[MisconceptionEntry]:
    trimmed = text.strip()[:120]
    if not trimmed:
        return entries
    by_text = {e.text: e for e in entries}
    if trimmed in by_text:
        e = by_text[trimmed]
        by_text[trimmed] = e.model_copy(
            update={
                "count": e.count + 1,
                "last_source_article_id": article_id,
                "last_question_id": question_id,
                "last_seen_at": now_iso,
            }
        )
    else:
        by_text[trimmed] = MisconceptionEntry(
            text=trimmed,
            count=1,
            last_source_article_id=article_id,
            last_question_id=question_id,
            last_seen_at=now_iso,
        )
    ordered = sorted(by_text.values(), key=lambda e: (-e.count, e.text))
    return ordered[:20]


def _merge_knowledge_gap(
    entries: list[KnowledgeGapEntry], new_entry: KnowledgeGapEntry
) -> list[KnowledgeGapEntry]:
    # Deduplicate identical (topic_hint, question_id, source_article_id); cap at 20 most recent.
    seen: dict[tuple[str, str, str], KnowledgeGapEntry] = {}
    for g in [*entries, new_entry]:
        seen[(g.topic_hint, g.question_id, g.source_article_id)] = g
    merged = list(seen.values())
    return merged[-20:]


def apply_feedback_to_profile_store(
    store: DomainProfileStore,
    article: Article,
    submission: FeedbackSubmission,
    settings: FeedbackSettings,
    *,
    source: Literal["web_export", "cli"] = "web_export",
    partial_credit: bool = False,
    now_iso: str | None = None,
) -> tuple[DomainProfileStore, FeedbackRecord]:
    """Pure in-memory update: validates all inputs first, never mutates ``store`` in place."""
    qmap = validate_submission_against_article(submission, article)
    ts = now_iso or utc_now_iso()

    prior = store.prior
    prior_sum = prior.alpha + prior.beta
    prior_mean = prior.alpha / prior_sum
    half_sat = settings.confidence_half_saturation
    recent_window = settings.recent_signal_window
    base_w = min(settings.base_weight, settings.max_weight_per_question)

    profiles: dict[str, DomainProfile] = {
        k: v.model_copy(deep=True) for k, v in store.profiles.items()
    }
    used_article_dim_weight: dict[tuple[str, AbilityDimension], float] = {}
    results: list[FeedbackItemResult] = []

    for resp in submission.responses:
        q = qmap[resp.question_id]
        cs = resp.confidence_state
        effective = effective_selected_for(cs, resp.selected_option_ids)
        is_correct, q_score = score_selection(q, effective, partial_credit=partial_credit)

        raw_w = 0.0
        skipped_reason: str | None = None
        is_skipped_sure = False

        if cs == ConfidenceState.SURE and not effective:
            skipped_reason = "unanswered_sure"
            is_skipped_sure = True
        elif cs in CONFIDENCE_MATRIX_HARD_ZERO:
            skipped_reason = (
                "guessing_zero_weight"
                if cs == ConfidenceState.GUESSING
                else "unreadable_question_zero_mastery_weight"
            )
        elif cs == ConfidenceState.UNKNOWN_UNSOLVABLE:
            raw_w = base_w * settings.unknown_unsolvable_weight_factor
        else:  # sure with non-empty effective selection
            raw_w = base_w

        per_discipline_applied: dict[str, float] = {}

        for d in article.discipline_ids:
            if d not in profiles:
                profiles[d] = _empty_domain_profile(d, prior, half_sat, ts)
            prof = profiles[d]

            raw_w_d = raw_w * float(article.discipline_weights[d])
            key = (d, q.dimension)
            used_so_far = used_article_dim_weight.get(key, 0.0)
            cap_remaining = max(0.0, settings.max_weight_per_article - used_so_far)
            applied_w_d = min(raw_w_d, cap_remaining) if raw_w_d > 0.0 else 0.0
            used_article_dim_weight[key] = used_so_far + applied_w_d
            applied_w_d_r = round(applied_w_d, 12)
            per_discipline_applied[d] = applied_w_d_r

            if is_skipped_sure:
                continue  # leave profile 100% untouched for sure-unanswered

            # 1. Beta alpha/beta updates when positive weight remains after caps.
            new_dim = getattr(prof.dimensions, _DIMENSION_ATTR[q.dimension])
            if applied_w_d > 0.0:
                if cs == ConfidenceState.UNKNOWN_UNSOLVABLE:
                    alpha_inc, beta_inc = 0.0, applied_w_d
                else:
                    alpha_inc = applied_w_d * q_score
                    beta_inc = applied_w_d * (1.0 - q_score)
                new_dim = _apply_delta_to_dimension(
                    new_dim,
                    alpha_inc,
                    beta_inc,
                    half_sat=half_sat,
                    prior_sum=prior_sum,
                )
            dim_key = _DIMENSION_ATTR[q.dimension]

            # 2. Auxiliary signals (never affect alpha/beta of hard-zero states).
            signals = prof.response_signals
            guessing_inc = 1 if cs == ConfidenceState.GUESSING else 0
            unreadable_inc = 1 if cs == ConfidenceState.UNKNOWN_UNREADABLE else 0
            event_correct = None if cs == ConfidenceState.UNKNOWN_UNREADABLE else is_correct
            recent_events = [
                *signals.recent_events,
                SignalEvent(
                    confidence_state=cs,
                    is_correct=event_correct,
                    article_id=article.article_id,
                    question_id=q.question_id,
                    at=ts,
                ),
            ][-recent_window:]

            misconceptions = list(prof.misconceptions)
            if cs == ConfidenceState.SURE and is_correct is False and applied_w_d > 0.0:
                correct_set = set(q.correct_option_ids)
                for opt in q.options:
                    if (
                        opt.option_id in effective
                        and opt.option_id not in correct_set
                        and opt.misconception
                    ):
                        misconceptions = _merge_misconception(
                            misconceptions,
                            opt.misconception,
                            article_id=article.article_id,
                            question_id=q.question_id,
                            now_iso=ts,
                        )

            gaps = list(prof.knowledge_gaps)
            if cs == ConfidenceState.UNKNOWN_UNSOLVABLE:
                gaps = _merge_knowledge_gap(
                    gaps,
                    KnowledgeGapEntry(
                        topic_hint=(
                            f"{_DIMENSION_HINT_LABEL[q.dimension]}维度：看懂题干但暂时不会做"
                        )[:120],
                        source_article_id=article.article_id,
                        question_id=q.question_id,
                        recorded_at=ts,
                    ),
                )

            updated_prof = prof.model_copy(
                update={
                    "dimensions": prof.dimensions.model_copy(update={dim_key: new_dim}),
                    "updated_at": ts,
                    "misconceptions": misconceptions,
                    "knowledge_gaps": gaps,
                    "response_signals": signals.model_copy(
                        update={
                            "guessing_count": signals.guessing_count + guessing_inc,
                            "unreadable_count": signals.unreadable_count + unreadable_inc,
                            "recent_events": recent_events,
                        }
                    ),
                }
            )
            profiles[d] = _refresh_domain_profile_aggregates(
                updated_prof,
                prior_sum=prior_sum,
                prior_mean=prior_mean,
                half_sat=half_sat,
            )

        item_weight_sum = round(sum(per_discipline_applied.values()), 12)
        item_applied = any(v > 0.0 for v in per_discipline_applied.values())
        if (
            skipped_reason is None
            and not item_applied
            and cs
            in {
                ConfidenceState.SURE,
                ConfidenceState.UNKNOWN_UNSOLVABLE,
            }
        ):
            skipped_reason = "article_weight_cap_reached"

        results.append(
            FeedbackItemResult(
                question_id=q.question_id,
                dimension=q.dimension,
                confidence_state=cs,
                selected_option_ids=list(resp.selected_option_ids),
                effective_selected_option_ids=list(effective),
                is_correct=is_correct,
                weight_applied=item_weight_sum,
                per_discipline_weights=per_discipline_applied,
                applied_to_profile=item_applied
                and cs in {ConfidenceState.SURE, ConfidenceState.UNKNOWN_UNSOLVABLE},
                skipped_reason=skipped_reason,
            )
        )

    next_store = DomainProfileStore(updated_at=ts, prior=prior, profiles=profiles)
    record = FeedbackRecord(
        feedback_id=compute_feedback_id(
            article.article_id, submission.responses, submission.difficulty_ratings
        ),
        article_id=article.article_id,
        received_at=ts,
        source=source,
        results=results,
        profile_updated=any(r.applied_to_profile for r in results),
        difficulty_ratings=submission.difficulty_ratings,
    )
    return next_store, record
