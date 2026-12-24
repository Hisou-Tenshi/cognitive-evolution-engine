"""Objective multiple-choice grading and input validation (pure code, never LLM)."""

from __future__ import annotations

from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.schemas.article import Article, Question
from cognitive_engine.schemas.common import ConfidenceState, QuestionType
from cognitive_engine.schemas.feedback import FeedbackSubmission


class FeedbackValidationError(SchemaValidationError):
    """Feedback submission failed article/option consistency validation."""


def validate_submission_against_article(
    submission: FeedbackSubmission, article: Article
) -> dict[str, Question]:
    """Validate all references BEFORE any state change (all-or-nothing preflight).

    - article_id must match.
    - question_id must belong to this article.
    - selected_option_ids must be real option_ids of that question.
    - single_choice allows at most 1 raw selected_option_id.
    - ``unknown_*`` states MAY carry option IDs (e.g. JS disabled): they are NOT rejected;
      instead update.py forcibly clears ``effective_selected_option_ids`` for them.
    """
    if submission.article_id != article.article_id:
        raise FeedbackValidationError(
            f"Submission article_id {submission.article_id} != article {article.article_id}"
        )
    qmap = {q.question_id: q for q in article.questions}
    for resp in submission.responses:
        q = qmap.get(resp.question_id)
        if q is None:
            raise FeedbackValidationError(
                f"question_id {resp.question_id} does not belong to article {article.article_id}"
            )
        valid_opts = {o.option_id for o in q.options}
        bad_opts = [o for o in resp.selected_option_ids if o not in valid_opts]
        if bad_opts:
            raise FeedbackValidationError(
                f"{resp.question_id} invalid option_ids {bad_opts}; valid: {sorted(valid_opts)}"
            )
        if q.question_type == QuestionType.SINGLE_CHOICE and len(resp.selected_option_ids) > 1:
            raise FeedbackValidationError(
                f"{resp.question_id} is single_choice; at most 1 option may be selected"
            )
    return qmap


def effective_selected_for(
    confidence_state: ConfidenceState | str, selected_option_ids: list[str]
) -> list[str]:
    """Force-clear option selection for unknown_unreadable and unknown_unsolvable."""
    cs = ConfidenceState(confidence_state)
    if cs in {ConfidenceState.UNKNOWN_UNREADABLE, ConfidenceState.UNKNOWN_UNSOLVABLE}:
        return []
    return list(selected_option_ids)


def score_selection(
    question: Question,
    effective_selected_option_ids: list[str],
    *,
    partial_credit: bool = False,
) -> tuple[bool | None, float]:
    """Return ``(is_correct, q_score)`` where ``q_score`` is 1.0 / 0.0 (or 0.5 partial).

    ``is_correct`` is ``None`` when no effective option is selected (never graded).
    Multiple-choice strict rule (default): exact set equality with correct_option_ids.
    """
    selected = set(effective_selected_option_ids)
    if not selected:
        return None, 0.0
    correct = set(question.correct_option_ids)
    if question.question_type == QuestionType.SINGLE_CHOICE:
        ok = len(effective_selected_option_ids) == 1 and selected == correct
        return ok, 1.0 if ok else 0.0
    if selected == correct:
        return True, 1.0
    if partial_credit and selected.issubset(correct):
        # Missed some correct options but chose NO wrong distractor -> half credit.
        return False, 0.5
    return False, 0.0
