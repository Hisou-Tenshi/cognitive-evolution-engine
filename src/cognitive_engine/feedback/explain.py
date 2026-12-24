"""Pre-generated explanation review retrieval (ZERO runtime LLM calls).

Per the user's v1.2 decision, explanations are prepared ONCE during question generation
(Writer stage) and stored in Article's ``Question.explanation``, ``Option.note`` and
``Option.misconception``. After feedback submission, code simply assembles these stored
explanations relevant to the user's responses — never calling an LLM afterwards.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from cognitive_engine.schemas.article import Article, Question
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import AbilityDimension, QuestionType
from cognitive_engine.schemas.feedback import FeedbackItemResult, FeedbackRecord


class OptionReview(StrictModel):
    option_id: str
    text: str
    note: str  # Pre-generated per-option explanation from question generation time.
    is_correct_option: bool
    user_selected: bool
    misconception: str | None = None


class QuestionReviewBundle(StrictModel):
    question_id: str
    question: str
    question_type: QuestionType
    dimension: AbilityDimension
    confidence_state: str | None = None
    is_correct: bool | None = None
    selected_option_ids: list[str] = Field(default_factory=list)
    correct_option_ids: list[str]
    correct_option_texts: list[str]
    options: list[OptionReview]
    explanation: str  # Pre-generated overall principle summary.
    wrong_choice_notes: list[str] = Field(default_factory=list)
    misconceptions_hit: list[str] = Field(default_factory=list)
    explanation_source: Literal["pre_generated_at_question_time"] = "pre_generated_at_question_time"


def _build_one(question: Question, item: FeedbackItemResult | None) -> QuestionReviewBundle:
    effective_selected = set(item.effective_selected_option_ids) if item else set()
    correct_set = set(question.correct_option_ids)

    opt_reviews = [
        OptionReview(
            option_id=o.option_id,
            text=o.text,
            note=o.note,
            is_correct_option=o.option_id in correct_set,
            user_selected=(o.option_id in effective_selected) if item else False,
            misconception=o.misconception,
        )
        for o in question.options
    ]
    wrong_notes = [
        f"{o.text}：{o.note}"
        for o in question.options
        if o.option_id in effective_selected and o.option_id not in correct_set
    ]
    misconceptions = [
        o.misconception
        for o in question.options
        if o.option_id in effective_selected and o.option_id not in correct_set and o.misconception
    ]
    correct_texts = [o.text for o in question.options if o.option_id in correct_set]
    return QuestionReviewBundle(
        question_id=question.question_id,
        question=question.question,
        question_type=question.question_type,
        dimension=question.dimension,
        confidence_state=item.confidence_state.value if item else None,
        is_correct=item.is_correct if item else None,
        selected_option_ids=list(item.effective_selected_option_ids) if item else [],
        correct_option_ids=list(question.correct_option_ids),
        correct_option_texts=correct_texts,
        options=opt_reviews,
        explanation=question.explanation,
        wrong_choice_notes=wrong_notes,
        misconceptions_hit=misconceptions,
    )


def build_pre_generated_review(
    article: Article,
    record_or_results: FeedbackRecord | list[FeedbackItemResult] | None = None,
) -> list[QuestionReviewBundle]:
    """Assemble stored question explanations matched to user responses (pure code)."""
    if isinstance(record_or_results, FeedbackRecord):
        results = record_or_results.results
    elif record_or_results is None:
        results = []
    else:
        results = record_or_results
    by_qid = {r.question_id: r for r in results}

    bundles: list[QuestionReviewBundle] = []
    for q in article.questions:
        item = by_qid.get(q.question_id)
        # If a specific result list was supplied, only return reviewed questions unless
        # full-article review is requested via ``None``.
        if record_or_results is not None and item is None:
            continue
        bundles.append(_build_one(q, item))
    return bundles
