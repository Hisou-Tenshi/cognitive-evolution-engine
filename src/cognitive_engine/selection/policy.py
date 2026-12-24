"""Deterministic selection ranking and score attachment (never reads user profile)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from cognitive_engine.retrieval.dedup import (
    apply_dedup_decisions,
    dedup_status_for_category,
)
from cognitive_engine.schemas.common import CandidateStatus
from cognitive_engine.schemas.exploration import DedupDecision, TopicCandidate
from cognitive_engine.selection.scoring import ScoreBreakdown

__all__ = [
    "DedupDecision",
    "apply_dedup_decisions",
    "attach_scores",
    "dedup_status_for_category",
    "next_ranked_candidate",
    "rank_eligible_candidates",
]


def attach_scores(
    candidates: Iterable[TopicCandidate],
    breakdowns: Mapping[str, ScoreBreakdown],
) -> list[TopicCandidate]:
    """Attach computed exploration_score and scoring_features to candidates."""
    out: list[TopicCandidate] = []
    for cand in candidates:
        updated = cand.model_copy(deep=True)
        bd = breakdowns.get(cand.candidate_id)
        if bd is not None:
            updated.exploration_score = bd.score
            updated.scoring_features = {
                "u_long": bd.u_long,
                "u_recent": bd.u_recent,
                "v_know": bd.v_know,
                "v_inter": bd.v_inter,
                "n_llm": bd.n_llm,
                "n_det": bd.n_det,
                "b_mode": bd.b_mode,
            }
        out.append(updated)
    return out


def rank_eligible_candidates(candidates: Iterable[TopicCandidate]) -> list[TopicCandidate]:
    """Deterministic ordering: eligible with highest score first, tie-broken by candidate_id."""
    eligible = [c for c in candidates if c.status == CandidateStatus.ELIGIBLE]
    return sorted(
        eligible,
        key=lambda c: (-(c.exploration_score or 0.0), c.candidate_id),
    )


def next_ranked_candidate(
    candidates: Iterable[TopicCandidate], excluded_ids: Iterable[str] = ()
) -> TopicCandidate | None:
    """Pick top-ranked eligible candidate not already attempted (bounded replan support)."""
    excluded = set(excluded_ids)
    ranked = [c for c in rank_eligible_candidates(candidates) if c.candidate_id not in excluded]
    return ranked[0] if ranked else None
