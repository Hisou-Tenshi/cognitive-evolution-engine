"""Deterministic article/question hard gates (pure code, zero LLM calls).

Used in Phase 4's bounded Writer <-> Reviewer loop and in Phase 5 publication. Failures
return a list of concrete issue strings so Writer can repair them within max revisions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from cognitive_engine.core.config import AssessmentSettings, ReviewSettings
from cognitive_engine.knowledge.question_plan import finalize_draft_question
from cognitive_engine.publishing.markdown_render import valid_visual_paragraphs
from cognitive_engine.schemas.article import DraftQuestion, Question, QuestionPlanItem
from cognitive_engine.schemas.common import AbilityDimension
from cognitive_engine.schemas.visuals import prose_length
from cognitive_engine.schemas.workflow import DraftArticle

_CITATION_RE = re.compile(r"\[\^(src_[0-9a-f]{12})\]")
_EXPECTED_DIMS = {
    AbilityDimension.CONCEPT,
    AbilityDimension.MECHANISM,
    AbilityDimension.TRANSFER,
}


def check_draft_hard_gates(
    draft: DraftArticle,
    question_plan: list[QuestionPlanItem],
    *,
    article_id: str,
    learning_objectives: list[str],
    allowed_source_ids: Iterable[str],
    review_settings: ReviewSettings,
    assessment_settings: AssessmentSettings,
    forbidden_substrings: Iterable[str] = (),
) -> list[str]:
    """Return all hard-gate violations (empty list means draft passes code gates)."""
    issues: list[str] = []
    allowed = set(allowed_source_ids)

    if draft.visuals and not valid_visual_paragraphs(draft.body_markdown):
        issues.append("visual_gate: use standalone visual paragraphs outside code and HTML")
    body_len = prose_length(draft.body_markdown)
    if not (review_settings.min_article_chars <= body_len <= review_settings.max_article_chars):
        issues.append(
            f"article_length_gate: body_markdown length {body_len} outside "
            f"[{review_settings.min_article_chars}, {review_settings.max_article_chars}] chars"
        )

    if not (assessment_settings.min_count <= len(draft.questions) <= assessment_settings.max_count):
        issues.append(
            f"question_count_gate: {len(draft.questions)} questions outside configured "
            f"[{assessment_settings.min_count}, {assessment_settings.max_count}]"
        )

    plan_ids = [p.question_id for p in question_plan]
    draft_by_qid: dict[str, DraftQuestion] = {}
    for q in draft.questions:
        if q.question_id in draft_by_qid:
            issues.append(f"duplicate question_id: {q.question_id}")
        draft_by_qid[q.question_id] = q
    if set(draft_by_qid) != set(plan_ids) or len(question_plan) != len(draft.questions):
        issues.append(
            f"question_plan_mismatch_gate: expected {sorted(plan_ids)}, got {sorted(draft_by_qid)}"
        )
    else:
        seen_dims: set[AbilityDimension] = set()
        for item in question_plan:
            dq = draft_by_qid[item.question_id]
            try:
                fq = finalize_draft_question(
                    dq,
                    item,
                    article_id=article_id,
                    objective_count=len(learning_objectives),
                )
                seen_dims.add(fq.dimension)
            except ValueError as exc:
                issues.append(f"question_gate[{item.question_id}]: {exc}")
        if seen_dims != _EXPECTED_DIMS:
            issues.append(
                "dimension_coverage_gate: questions must cover concept/mechanism/transfer"
            )

    cited = set(_CITATION_RE.findall(draft.body_markdown))
    if not cited:
        issues.append("citation_gate: body_markdown has no [^src_xxxxxxxxxxxx] source citations")
    unknown_cited = sorted(cited - allowed)
    if unknown_cited:
        issues.append(f"source_whitelist_gate: citations not in verified sources: {unknown_cited}")

    visual_text = " ".join(v.model_dump_json() for v in draft.visuals)
    for bad in forbidden_substrings:
        needle = bad.strip()
        if needle and len(needle) >= 4 and (needle in draft.body_markdown or needle in visual_text):
            issues.append("privacy_gate: draft contains a forbidden private path/token string")
            break

    return issues


def build_final_questions(
    draft: DraftArticle,
    question_plan: list[QuestionPlanItem],
    *,
    article_id: str,
    learning_objectives: list[str],
) -> list[Question]:
    """Produce finalized (validated + option-ID normalized + deterministically shuffled) Questions
    ordered by ``question_plan`` order. Raises ValueError if hard gates fail."""
    by_qid = {q.question_id: q for q in draft.questions}
    if set(by_qid) != {p.question_id for p in question_plan} or len(by_qid) != len(draft.questions):
        raise ValueError("draft question_ids do not match question_plan")
    return [
        finalize_draft_question(
            by_qid[item.question_id],
            item,
            article_id=article_id,
            objective_count=len(learning_objectives),
        )
        for item in question_plan
    ]
