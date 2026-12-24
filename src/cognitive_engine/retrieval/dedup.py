"""Duplicate judgement code-side policy: map LLM 5-class verdicts, never similarity alone."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from cognitive_engine.schemas.common import (
    CandidateStatus,
    DedupCategory,
    VerdictStatus,
)
from cognitive_engine.schemas.exploration import DedupDecision, DedupVerdict, TopicCandidate


def dedup_status_for_category(
    category: DedupCategory | str,
    *,
    allow_new_case_only: bool = False,
) -> VerdictStatus:
    """Map LLM 5-category judgement to eligibility (``fully_covered`` always excluded)."""
    cat = DedupCategory(category)
    if cat == DedupCategory.FULLY_COVERED:
        return VerdictStatus.EXCLUDED
    if allow_new_case_only and cat != DedupCategory.NEW_CASE:
        return VerdictStatus.EXCLUDED
    return VerdictStatus.ELIGIBLE


def apply_dedup_decisions(
    candidates: Iterable[TopicCandidate],
    decisions: Iterable[DedupDecision],
    recalled_article_ids_by_candidate: Mapping[str, Iterable[str]],
    *,
    allow_new_case_only: bool = False,
) -> list[TopicCandidate]:
    """Apply LLM dedup verdicts to candidates with strict code-side verification.

    - LLM-cited ``overlapping_article_ids`` outside the candidate's RecallPacket are stripped.
    - Candidates without a decision stay untouched (status remains as-is).
    - Embedding similarity alone NEVER excludes a candidate here.
    """
    decision_map = {d.candidate_id: d for d in decisions}
    output: list[TopicCandidate] = []
    for cand in candidates:
        updated = cand.model_copy(deep=True)
        decision = decision_map.get(cand.candidate_id)
        if decision is None:
            output.append(updated)
            continue
        allowed_ids = set(recalled_article_ids_by_candidate.get(cand.candidate_id, ()))
        verified_ids = sorted(
            {aid for aid in decision.overlapping_article_ids if aid in allowed_ids}
        )
        status = dedup_status_for_category(
            decision.category, allow_new_case_only=allow_new_case_only
        )
        updated.dedup_verdict = DedupVerdict(
            category=decision.category,
            overlapping_article_ids=verified_ids,
            reason=decision.reason,
            angle=decision.angle,
            status=status,
        )
        updated.status = (
            CandidateStatus.ELIGIBLE
            if status == VerdictStatus.ELIGIBLE
            else CandidateStatus.EXCLUDED
        )
        output.append(updated)
    return output
