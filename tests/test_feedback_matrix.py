from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.factories import make_article, make_question

from cognitive_engine.core.errors import PrivacyViolationError
from cognitive_engine.feedback.explain import build_pre_generated_review
from cognitive_engine.feedback.grading import (
    FeedbackValidationError,
    score_selection,
    validate_submission_against_article,
)
from cognitive_engine.feedback.store import FeedbackStore
from cognitive_engine.feedback.update import (
    apply_feedback_to_profile_store,
    make_empty_domain_profile_store,
)
from cognitive_engine.schemas.common import (
    AbilityDimension,
    ConfidenceState,
    QuestionType,
)
from cognitive_engine.schemas.feedback import FeedbackResponse, FeedbackSubmission


def _sub(article, responses, exported_at="2026-12-25T03:00:00Z") -> FeedbackSubmission:
    return FeedbackSubmission(
        article_id=article.article_id,
        exported_at=exported_at,
        responses=responses,
    )


def test_doc_example_exact_reproduction_and_guessing_zero_weight(settings) -> None:
    """Reproduce docs/data-schemas-draft.md §4.10 exact Beta values.

    Sequence: q1 concept sure-correct (w=0.8), q4 concept guessing-correct (w=0),
    q3 mechanism unknown_unsolvable (w=0.4).
    Expected: concept alpha=2.8 beta=2.0, mechanism beta=2.4, mean_overall≈0.5404040404,
    confidence_overall≈0.1935483871, guessing_count=1, unreadable_count=0.
    """
    fb = settings.feedback
    art = make_article(discipline_ids=["math_natural_sciences"])
    store0 = make_empty_domain_profile_store(fb)

    # Verify q1 is concept; build explicit questions so q4 is also concept:
    assert art.questions[0].dimension == AbilityDimension.CONCEPT  # q1 concept
    # Build explicit questions so q4 is also concept:
    qs = [
        make_question("q1", dim=AbilityDimension.CONCEPT, correct_ids=["o2"]),
        make_question("q2", dim=AbilityDimension.MECHANISM),
        make_question("q3", dim=AbilityDimension.MECHANISM),
        make_question("q4", dim=AbilityDimension.CONCEPT, correct_ids=["o2"]),
        make_question("q5", dim=AbilityDimension.TRANSFER),
    ]
    art = make_article(discipline_ids=["math_natural_sciences"], questions=qs)
    sub = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o2"],
            ),
            FeedbackResponse(
                question_id="q4",
                confidence_state=ConfidenceState.GUESSING,
                selected_option_ids=["o2"],  # guessing CORRECT on concept!
            ),
            FeedbackResponse(
                question_id="q3",
                confidence_state=ConfidenceState.UNKNOWN_UNSOLVABLE,
                selected_option_ids=["o2"],  # option ignored for unknown_*
            ),
        ],
    )
    store1, rec = apply_feedback_to_profile_store(
        store0, art, sub, fb, now_iso="2026-12-25T03:00:00Z"
    )
    p = store1.profiles["math_natural_sciences"]
    assert p.dimensions.concept.alpha == pytest.approx(2.8, abs=1e-12)
    assert p.dimensions.concept.beta == pytest.approx(2.0, abs=1e-12)
    assert p.dimensions.concept.mean == pytest.approx(0.5833333333, abs=1e-9)
    assert p.dimensions.concept.confidence == pytest.approx(0.1379310345, abs=1e-9)
    assert p.dimensions.concept.evidence_count == 1

    assert p.dimensions.mechanism.beta == pytest.approx(2.4, abs=1e-12)
    assert p.dimensions.mechanism.mean == pytest.approx(0.4545454545, abs=1e-9)
    assert p.mean_overall == pytest.approx(0.5404040404, abs=1e-9)
    assert p.confidence_overall == pytest.approx(0.1935483871, abs=1e-9)
    assert p.response_signals.guessing_count == 1
    assert p.response_signals.unreadable_count == 0
    assert len(p.response_signals.recent_events) == 3

    results_by_q = {r.question_id: r for r in rec.results}
    # Lucky guess still gets graded for user display, but NEVER applied to profile.
    assert results_by_q["q4"].is_correct is True
    assert results_by_q["q4"].weight_applied == 0.0
    assert results_by_q["q4"].applied_to_profile is False
    # unknown_unsolvable forces effective options empty -> is_correct None.
    assert results_by_q["q3"].effective_selected_option_ids == []
    assert results_by_q["q3"].is_correct is None
    assert results_by_q["q3"].applied_to_profile is True
    assert rec.profile_updated is True
    # Original input store untouched (pure function).
    assert store0.profiles == {}


def test_unreadable_and_sure_unanswered_never_touch_profile(settings) -> None:
    fb = settings.feedback
    art = make_article()
    store0 = make_empty_domain_profile_store(fb)

    # Warm up with one sure-correct answer so prior profile has non-zero alpha/C.
    warm_sub = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o2"],
            )
        ],
    )
    warm_store, _ = apply_feedback_to_profile_store(store0, art, warm_sub, fb)
    before_prof = warm_store.profiles["math_natural_sciences"]
    alpha0, beta0, c0 = (
        before_prof.dimensions.concept.alpha,
        before_prof.dimensions.concept.beta,
        before_prof.dimensions.concept.confidence,
    )

    # unreadable with options + sure unanswered -> both leave alpha/beta/C unchanged.
    sub2 = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.UNKNOWN_UNREADABLE,
                selected_option_ids=["o2"],
            ),
            FeedbackResponse(
                question_id="q2",
                confidence_state=ConfidenceState.UNKNOWN_UNREADABLE,
                selected_option_ids=[],
            ),
            FeedbackResponse(
                question_id="q3",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=[],
            ),
        ],
    )
    store2, rec2 = apply_feedback_to_profile_store(warm_store, art, sub2, fb)
    p2 = store2.profiles["math_natural_sciences"]
    assert p2.dimensions.concept.alpha == alpha0
    assert p2.dimensions.concept.beta == beta0
    assert p2.dimensions.concept.confidence == c0
    assert p2.response_signals.unreadable_count == 2
    assert p2.response_signals.guessing_count == 0
    # sure unanswered skipped from recent_events; two unreadable events added.
    assert (
        len(p2.response_signals.recent_events)
        == len(before_prof.response_signals.recent_events) + 2
    )
    for r in rec2.results:
        assert r.applied_to_profile is False

    # Pure sure-unanswered leaves the ENTIRE profile object identical.
    sub_sure_skip = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=[],
            )
        ],
    )
    store3, rec3 = apply_feedback_to_profile_store(store2, art, sub_sure_skip, fb)
    assert store3.profiles["math_natural_sciences"] == store2.profiles["math_natural_sciences"]
    assert rec3.profile_updated is False


def test_misconceptions_multidiscipline_conservation_and_caps(settings) -> None:
    fb = settings.feedback
    # Single discipline: 4 sure-wrong questions all on concept -> total weight capped at 2.0.
    qs = [
        make_question(f"q{i}", dim=AbilityDimension.CONCEPT, correct_ids=["o2"])
        for i in range(1, 5)
    ] + [
        make_question("q5", dim=AbilityDimension.MECHANISM),
        make_question("q6", dim=AbilityDimension.TRANSFER),
    ]
    art = make_article(discipline_ids=["math_natural_sciences"], questions=qs)
    store0 = make_empty_domain_profile_store(fb)
    sub = _sub(
        art,
        [
            FeedbackResponse(
                question_id=f"q{i}",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o1"],  # wrong distractor for all
            )
            for i in range(1, 5)
        ],
    )
    store1, rec = apply_feedback_to_profile_store(store0, art, sub, fb)
    p = store1.profiles["math_natural_sciences"]
    # beta increment is exactly max_weight_per_article = 2.0 (not 3.2).
    assert p.dimensions.concept.beta == pytest.approx(2.0 + 2.0, abs=1e-9)
    assert p.dimensions.concept.alpha == pytest.approx(2.0, abs=1e-12)
    w_sum = sum(r.weight_applied for r in rec.results if r.dimension == AbilityDimension.CONCEPT)
    assert w_sum == pytest.approx(2.0, abs=1e-9)
    fourth_concept = next(r for r in rec.results if r.question_id == "q4")
    assert fourth_concept.applied_to_profile is False
    assert fourth_concept.weight_applied == 0.0
    assert fourth_concept.skipped_reason == "article_weight_cap_reached"

    # Misconceptions from selected distractors recorded and counted.
    assert len(p.misconceptions) >= 1
    assert all(len(m.text) <= 120 for m in p.misconceptions)

    # Multi-discipline weight splitting sums to question weight (conservation).
    art_multi = make_article(
        discipline_ids=["math_natural_sciences", "engineering_technology_information"],
        discipline_weights={
            "math_natural_sciences": 0.6,
            "engineering_technology_information": 0.4,
        },
    )
    sub_multi = _sub(
        art_multi,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o2"],
            )
        ],
    )
    _, rec_m = apply_feedback_to_profile_store(store0, art_multi, sub_multi, fb)
    rm = rec_m.results[0]
    assert rm.per_discipline_weights["math_natural_sciences"] == pytest.approx(0.8 * 0.6)
    assert rm.per_discipline_weights["engineering_technology_information"] == pytest.approx(
        0.8 * 0.4
    )
    assert sum(rm.per_discipline_weights.values()) == pytest.approx(rm.weight_applied)


def test_partial_credit_multi_choice_mode() -> None:
    q_multi = make_question("q2", qtype=QuestionType.MULTIPLE_CHOICE, correct_ids=["o1", "o3"])
    # Subset {o1} without wrong distractors:
    assert score_selection(q_multi, ["o1"], partial_credit=False) == (False, 0.0)
    is_c, q_score = score_selection(q_multi, ["o1"], partial_credit=True)
    assert is_c is False and q_score == 0.5
    # Selecting ALL options fails (no 全选投机).
    assert score_selection(q_multi, ["o1", "o2", "o3", "o4"], partial_credit=False) == (
        False,
        0.0,
    )


def test_idempotency_timestamp_free_and_private_store_safety(
    settings, tmp_path: Path, public_repo_dir: Path
) -> None:
    fb = settings.feedback
    art = make_article()
    fs = FeedbackStore(tmp_path / "private-state", public_repo_dir)
    sub1 = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q2",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o3", "o1"],  # multi-choice correct set {o1,o3}
            )
        ],
        exported_at="2026-12-25T01:00:00Z",
    )
    rec1, new1 = fs.submit(sub1, art, fb, now_iso="2026-12-25T02:00:00Z")
    assert new1 is True and rec1.profile_updated is True
    assert fs.profiles_path.stat().st_mode & 0o777 == 0o600
    profile_bytes_after_first = fs.profiles_path.read_bytes()

    # Resubmit same answer content with different export time, received time and option order:
    sub2 = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q2",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o1", "o3"],
            )
        ],
        exported_at="2026-12-26T09:59:59Z",
    )
    rec2, new2 = fs.submit(sub2, art, fb, now_iso="2026-12-26T10:00:00Z")
    assert new2 is False
    assert rec2.feedback_id == rec1.feedback_id
    assert rec2.received_at == rec1.received_at  # original record preserved
    assert fs.profiles_path.read_bytes() == profile_bytes_after_first  # byte-for-byte unchanged!
    assert len(fs.list_record_ids()) == 1

    # Forged is_correct / extra score in JSON rejected by extra='forbid'.
    raw_tampered = {
        "format_version": 1,
        "article_id": art.article_id,
        "exported_at": "2026-12-25T03:00:00Z",
        "responses": [
            {
                "question_id": "q1",
                "confidence_state": "sure",
                "selected_option_ids": ["o2"],
                "is_correct": True,  # forged!
            }
        ],
    }
    with pytest.raises(ValidationError):
        FeedbackSubmission.model_validate(raw_tampered)

    # Single-choice with 2 options rejected and ZERO files written on invalid preflight.
    fs_invalid = FeedbackStore(tmp_path / "private-state-2", public_repo_dir)
    bad_multi_single = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o1", "o2"],
            )
        ],
    )
    with pytest.raises(FeedbackValidationError):
        fs_invalid.submit(bad_multi_single, art, fb)
    assert not fs_invalid.feedback_dir.exists()

    # Invalid option_id belonging to another question/nonexistent rejected.
    bad_opt = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o5"],
            )
        ],
    )
    with pytest.raises(FeedbackValidationError):
        validate_submission_against_article(bad_opt, art)

    # FeedbackStore refuses to live inside public repo.
    with pytest.raises(PrivacyViolationError):
        FeedbackStore(public_repo_dir / "data" / "feedback", public_repo_dir)
    # Nothing created inside public repo data/feedback.
    assert not (public_repo_dir / "data" / "feedback").exists()


def test_pre_generated_explanation_review_no_llm(settings) -> None:
    fb = settings.feedback
    art = make_article()
    store0 = make_empty_domain_profile_store(fb)
    sub = _sub(
        art,
        [
            FeedbackResponse(
                question_id="q1",
                confidence_state=ConfidenceState.SURE,
                selected_option_ids=["o1"],  # wrong -> o2 correct
            ),
            FeedbackResponse(
                question_id="q2",
                confidence_state=ConfidenceState.GUESSING,
                selected_option_ids=["o1"],
            ),
        ],
    )
    _, rec = apply_feedback_to_profile_store(store0, art, sub, fb)
    bundles = build_pre_generated_review(art, rec)
    assert len(bundles) == 2  # only responded questions
    b1 = bundles[0]
    assert b1.explanation_source == "pre_generated_at_question_time"
    assert b1.correct_option_texts
    assert b1.explanation.startswith("q1")
    assert len(b1.wrong_choice_notes) == 1
    assert b1.misconceptions_hit  # distractor's pre-generated misconception note included
    # All options' pre-generated notes included for self-study without another LLM call.
    assert all(o.note for o in b1.options)

    # Full-article static preview (None record) returns all 6 questions with explanations.
    all_bundles = build_pre_generated_review(art, None)
    assert len(all_bundles) == len(art.questions)
    assert all(b.explanation for b in all_bundles)
