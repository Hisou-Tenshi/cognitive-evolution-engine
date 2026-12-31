"""End-to-end private survey contract and independent teaching controls."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.factories import make_article, make_zpd_report

from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.feedback.learner_profile import (
    difficulty_hints_for,
    learner_prompt_context,
    load_learner_context,
)
from cognitive_engine.feedback.store import FeedbackStore
from cognitive_engine.feedback.survey import survey_summary
from cognitive_engine.knowledge.zpd import build_teaching_spec, compute_profile_signals
from cognitive_engine.schemas.survey import SURVEY, SurveySubmission
from cognitive_engine.schemas.workflow import DraftArticle, ReviewReport

DOMAINS = ["agriculture_food_veterinary", "math_natural_sciences"]


def submission(**changes):
    return SurveySubmission(
        format_version=2,
        article_id="20261231-cow",
        exported_at="2026-12-31T12:00:00Z",
        survey={
            "familiarity": dict(zip(DOMAINS, [1, 5], strict=True)),
            "knowledge": 5,
            "language": 5,
            "understanding": 4,
            "gain": 2,
            "depth": 5,
            "curiosity": 5,
            "issues": ["logic", "evidence"],
            "changes": ["transfer"],
            **changes,
        },
    )


def test_no_generated_quiz_or_alignment():
    assert "questions" not in DraftArticle.model_fields
    assert "questions_alignment" not in ReviewReport.model_fields
    assert len(SURVEY["scales"]) == 7
    assert all(len(scale) == 6 for scale in SURVEY["scales"].values())


@pytest.mark.parametrize(
    "invalid",
    [
        {"issues": ["none", "logic"]},
        {"changes": ["facts", "none"]},
        {"changes": ["not_a_change"]},
        {"issues": []},
        {"issues": ["logic", "logic"]},
        {"knowledge": True},
        {"language": 6},
        {"gain": 0},
        {"depth": 1.5},
        {"familiarity": {}},
        {"score": 10},
    ],
)
def test_invalid_survey(invalid):
    with pytest.raises(ValidationError):
        submission(**invalid)


def test_private_survey_replaces_without_double_counting(tmp_path: Path, settings):
    private = tmp_path / "state"
    public = tmp_path / "public"
    public.mkdir()
    store = FeedbackStore(private, public)
    art = make_article(article_id="20261231-cow", discipline_ids=DOMAINS)
    with pytest.raises(SchemaValidationError):
        store.submit_survey(submission(familiarity={DOMAINS[0]: 5}), art)
    record, new = store.submit_survey(submission(), art)
    assert new and not store.profiles_path.exists()
    duplicate = submission(issues=["evidence", "logic"])
    duplicate.exported_at = "2027-01-01T12:00:00Z"
    assert store.submit_survey(duplicate, art) == (record, False)
    ctx = load_learner_context(private)
    assert ctx is not None and record.article_id not in ctx.model_dump_json()
    assert list(public.iterdir()) == []
    view = learner_prompt_context(ctx, discipline_ids=DOMAINS)
    assert record.article_id not in json.dumps(view)
    assert record.feedback_id not in json.dumps(view)
    assert "difficulty_calibration" not in view
    fallback = learner_prompt_context(ctx, discipline_ids=["medicine_health"])
    assert "difficulty_calibration" in fallback
    summary = view["reading_survey"]
    assert summary["samples"] == 1
    assert summary["familiarity"][DOMAINS[0]]["mean"] == 1
    assert summary["familiarity"][DOMAINS[1]]["mean"] == 5
    assert "证据不足" in summary["teaching_focus"]
    assert summary["reported_changes"] == [SURVEY["changes"]["transfer"]]
    assert "证据不足" not in survey_summary(ctx, ["medicine_health"]).get("teaching_focus", [])

    def spec():
        current = load_learner_context(private)
        hints = difficulty_hints_for(current, DOMAINS)
        assert hints.samples == 1 and hints.familiarity == 1
        return build_teaching_spec(
            make_zpd_report(),
            signals=compute_profile_signals(None, discipline_id=DOMAINS[0]),
            settings=settings.feedback,
            learner_hints=hints,
        )

    challenging = spec()
    assert challenging.derivation_depth == 5
    assert challenging.plain_language_emphasis
    assert challenging.prereq_explanation_depth <= 2
    assert challenging.case_complexity == 3
    _, new = store.submit_survey(submission(understanding=1, changes=["none"]), art)
    assert new and spec().derivation_depth == 4
    store.submit_survey(submission(depth=1, language=2, issues=["none"]), art)
    assert spec().derivation_depth == 3 and not spec().plain_language_emphasis
    assert len(list((private / "feedback/surveys").glob("*.json"))) == 1
