"""Tests for curated learner context, self-rated difficulty and feedback integration."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.factories import make_article, make_zpd_report

from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.feedback.learner_profile import (
    empty_learner_context,
    learner_prompt_context,
    load_learner_context,
    normalize_learner_source,
    update_difficulty_calibration,
    write_learner_context,
)
from cognitive_engine.feedback.store import FeedbackStore
from cognitive_engine.feedback.update import compute_feedback_id
from cognitive_engine.knowledge.zpd import ProfileSignals, build_teaching_spec
from cognitive_engine.schemas.common import ConfidenceState
from cognitive_engine.schemas.feedback import (
    DifficultyRatings,
    FeedbackResponse,
    FeedbackSubmission,
)
from cognitive_engine.schemas.learner import DifficultyAxis, LearnerContext
from cognitive_engine.selection.taxonomy import Taxonomy

PREF_IDS = [
    "zpd_guided_stretch",
    "deep_understanding",
    "cases_questions_cross_domain",
    "principles_before_solutions",
    "proactive_correction_and_uncertainty",
]


def _raw_profile() -> dict:
    return {
        "is_system_inference": False,
        "source_registry": [{"path": "private/source", "sha256": "secret"}],
        "evidence": [{"quote": "should never enter runtime"}],
        "language_and_output": {
            "default_language": "zh-CN",
            "conversation_tone": "warm",
            "do_not_copy": "tone and output format are not teaching preferences",
        },
        "learning_preferences": [
            {"id": pid, "preference": "raw text", "confidence": "high", "evidence": ["private"]}
            for pid in PREF_IDS
        ]
        + [{"id": "unknown_engine_design_preference", "confidence": "high"}],
        "prior_knowledge_hypotheses": [
            {
                "id": "cardiac_cell_bio_background",
                "claim": "有心脏组织工程的研究背景",
                "possible_use": "可用心脏泵血类比",
                "confidence": "high",
                "taxonomy_refs": {
                    "disciplines": ["medicine_health"],
                    "subdisciplines": ["bioengineering_biomedical_engineering"],
                },
                "evidence": ["private evidence"],
            },
            {
                "id": "physics_low_prior",
                "claim": "对经典力学只有早期接触",
                "possible_use": "仅在力学主题提示前先修",
                "confidence": "low",
                "taxonomy_refs": {
                    "disciplines": ["medicine_health", "math_natural_sciences"],
                    "subdisciplines": [],
                },
                "evidence": ["low confidence should be filtered from prompt"],
            },
        ],
        "interest_anchors": {
            "well_attested": [
                {"domain": "音乐", "taxonomy_hint": ["art_design"], "evidence": ["private"]},
                {"domain": "医学与健康", "taxonomy_hint": ["medicine_health"]},
            ],
            "low_confidence_additional_anchors": [
                {"domain": "猜测的兴趣", "taxonomy_hint": ["medicine_health"]}
            ],
        },
    }


def test_normalize_whitelists_qualitative_teaching_fields() -> None:
    raw = _raw_profile()
    context = normalize_learner_source(
        raw,
        source_profile="profile/learner_profile.json",
        source_sha256="a" * 64,
        now_iso="2026-12-24T15:00:00Z",
    )
    assert context.is_system_inference is False
    assert context.output_language == "zh-CN"
    assert [p.id for p in context.learning_preferences] == PREF_IDS
    assert all(p.guidance and "raw text" not in p.guidance for p in context.learning_preferences)
    assert [p.id for p in context.prior_knowledge] == [
        "cardiac_cell_bio_background",
        "physics_low_prior",
    ]
    assert [a.domain for a in context.interest_anchors] == ["音乐", "医学与健康"]
    assert context.difficulty_calibration.overall.sample_count == 0
    dumped = context.model_dump()
    assert "evidence" not in dumped
    assert "source_registry" not in dumped
    assert "conversation_tone" not in dumped
    serialized = json.dumps(dumped, ensure_ascii=False)
    assert "private evidence" not in serialized
    assert "unknown_engine_design_preference" not in serialized
    assert "猜测的兴趣" not in serialized


def test_learner_prompt_projection_is_relevant_minimal_and_excludes_low_confidence() -> None:
    context = normalize_learner_source(
        _raw_profile(),
        source_profile="profile/learner_profile.json",
        source_sha256="a" * 64,
        now_iso="2026-12-24T15:00:00Z",
    )
    view = learner_prompt_context(
        context,
        discipline_ids=["medicine_health"],
        subdiscipline_ids=["bioengineering_biomedical_engineering"],
    )
    assert view is not None
    assert view["output_language"] == "zh-CN"
    assert len(view["learning_guidance"]) == 5
    assert [p["id"] for p in view["relevant_prior_knowledge"]] == [
        "cardiac_cell_bio_background"
    ]
    assert [a["domain"] for a in view["optional_interest_anchors"]] == ["医学与健康"]
    serialized = json.dumps(view, ensure_ascii=False)
    for forbidden in ("evidence", "source_sha256", "source_registry", "private evidence"):
        assert forbidden not in serialized
    assert "physics_low_prior" not in serialized
    # Unrelated topic receives no prior/interest anchors, but keeps general guidance.
    other = learner_prompt_context(context, discipline_ids=["art_design"])
    assert other is not None
    assert other["relevant_prior_knowledge"] == []
    assert [a["domain"] for a in other["optional_interest_anchors"]] == ["音乐"]
    # Non-ZPD / non-writer contexts do not know about the learner context API.
    import inspect

    zpd_keys = inspect.signature(ContextAssembler.zpd_context).parameters
    writer_keys = inspect.signature(ContextAssembler.writer_context).parameters
    explorer_keys = inspect.signature(ContextAssembler.explorer_context).parameters
    assert "learner_context" in zpd_keys and "learner_context" in writer_keys
    assert "learner_context" not in explorer_keys


def test_calibration_ewma_discipline_scope_and_fallback() -> None:
    base = empty_learner_context(now_iso="2026-12-24T15:00:00Z")
    first = update_difficulty_calibration(
        base,
        DifficultyRatings(knowledge_difficulty=5, language_difficulty=2),
        discipline_weights={"engineering_technology_information": 0.5, "medicine_health": 0.5},
        now_iso="2026-12-24T15:01:00Z",
    )
    overall_first = first.difficulty_calibration.overall
    assert overall_first.knowledge == DifficultyAxis(mean=5.0, sample_count=1)
    assert overall_first.language == DifficultyAxis(mean=2.0, sample_count=1)
    assert first.difficulty_calibration.by_discipline["medicine_health"].knowledge.mean == 5.0
    # A shared article informs every attached category on its first observation.
    eng_first = first.difficulty_calibration.by_discipline["engineering_technology_information"]
    assert eng_first.language.mean == 2.0
    second = update_difficulty_calibration(
        first,
        DifficultyRatings(knowledge_difficulty=3, language_difficulty=4),
        discipline_weights={"engineering_technology_information": 0.5, "social_human_culture": 0.5},
        now_iso="2026-12-24T16:00:00Z",
    )
    cal = second.difficulty_calibration
    assert cal.overall.knowledge == DifficultyAxis(mean=4.3, sample_count=2)
    assert cal.overall.language == DifficultyAxis(mean=2.7, sample_count=2)
    eng = cal.by_discipline["engineering_technology_information"]
    assert eng.knowledge == DifficultyAxis(mean=4.65, sample_count=2)
    assert eng.language == DifficultyAxis(mean=2.35, sample_count=2)
    assert cal.by_discipline["medicine_health"].sample_count == 1
    social = cal.by_discipline["social_human_culture"]
    assert social.knowledge == DifficultyAxis(mean=3.0, sample_count=1)
    from cognitive_engine.feedback.learner_profile import difficulty_hints_for

    eng_hint = difficulty_hints_for(second, ["engineering_technology_information"])
    assert (eng_hint.scope, eng_hint.knowledge, eng_hint.language, eng_hint.samples) == (
        "discipline",
        4.65,
        2.35,
        2,
    )
    no_bucket = difficulty_hints_for(second, ["art_design"])
    assert (no_bucket.scope, no_bucket.knowledge, no_bucket.language, no_bucket.samples) == (
        "overall",
        4.3,
        2.7,
        2,
    )


def test_self_ratings_adjust_teaching_spec_and_never_change_selection() -> None:
    report = make_zpd_report()
    signals = ProfileSignals(
        discipline_id="engineering_technology_information",
        mean_overall=0.7,
        confidence_overall=0.6,
        guessing_ratio=0.0,
        unreadable_ratio=0.0,
        signal_sample_size=5,
        top_misconceptions=[],
    )
    cfg = make_settings_feedback()
    base = build_teaching_spec(report, signals=signals, settings=cfg)
    hard = base.model_copy(
        update={
            "concept_intro_rate": 5,
            "prereq_explanation_depth": 3,
            "formalism_level": 5,
            "case_complexity": 3,
        }
    )
    from cognitive_engine.feedback.learner_profile import LearnerDifficultyHints

    spec = build_teaching_spec(
        report,
        signals=signals,
        settings=cfg,
        learner_hints=LearnerDifficultyHints(
            knowledge=4.5, language=2.0, samples=1, scope="discipline"
        ),
    )
    # Hard knowledge self-rating: slower intro, deeper prerequisites, lower formalism,
    # simpler cases, plain-language emphasis. It does not touch topic selection coverage.
    assert spec.concept_intro_rate == 2
    assert spec.prereq_explanation_depth == 1
    assert spec.formalism_level == 2
    assert spec.case_complexity == 2
    assert spec.plain_language_emphasis is True
    assert hard.case_complexity == 3
    # LearnerContext schema rejects malformed calibration inputs.
    from pydantic import ValidationError

    context = empty_learner_context(now_iso="2026-12-24T15:00:00Z")
    assert isinstance(context, LearnerContext)
    with pytest.raises(ValidationError):
        DifficultyRatings(knowledge_difficulty=0, language_difficulty=3)


def make_settings_feedback():
    from cognitive_engine.core.config import FeedbackSettings

    return FeedbackSettings()


def test_feedback_store_persists_ratings_and_normalized_calibration(tmp_path: Path) -> None:
    public = tmp_path / "public"
    private = tmp_path / "private"
    public.mkdir()
    store = FeedbackStore(private, public)
    article = make_article(
        discipline_ids=["math_natural_sciences", "engineering_technology_information"],
    )
    context = normalize_learner_source(
        _raw_profile(),
        source_profile="profile/learner_profile.json",
        source_sha256="b" * 64,
        now_iso="2026-12-24T15:00:00Z",
    )
    write_learner_context(private, context)
    assert os.stat(private / "profile" / "learner_context.json").st_mode & 0o777 == 0o600
    response = FeedbackResponse(
        question_id="q1",
        confidence_state=ConfidenceState.SURE,
        selected_option_ids=["o2"],
    )
    ratings = DifficultyRatings(knowledge_difficulty=5, language_difficulty=2)
    submission = FeedbackSubmission(
        article_id=article.article_id,
        exported_at="2026-12-24T16:00:00Z",
        responses=[response],
        difficulty_ratings=ratings,
    )
    from cognitive_engine.core.config import FeedbackSettings

    record, applied = store.submit(
        submission,
        article,
        FeedbackSettings(),
        source="cli",
        now_iso="2026-12-24T16:00:00Z",
    )
    assert applied is True
    assert record.learner_profile_updated is True
    assert record.difficulty_ratings == ratings
    assert record.feedback_id == compute_feedback_id(
        article.article_id, submission.responses, ratings
    )
    updated = load_learner_context(private)
    assert updated is not None
    assert updated.difficulty_calibration.overall.knowledge.mean == 5.0
    assert updated.difficulty_calibration.overall.language.mean == 2.0
    assert updated.difficulty_calibration.by_discipline["math_natural_sciences"].sample_count == 1
    saved_record = json.loads(
        (store.records_dir / f"{record.feedback_id}.json").read_text(encoding="utf-8")
    )
    assert saved_record["difficulty_ratings"] == {
        "knowledge_difficulty": 5,
        "language_difficulty": 2,
    }
    assert saved_record["learner_profile_updated"] is True
    # Same content again is idempotent and does not increment calibration.
    again, applied_again = store.submit(
        submission, article, FeedbackSettings(), source="cli", now_iso="2026-12-26T16:00:00Z"
    )
    assert applied_again is False
    assert again.feedback_id == record.feedback_id
    assert load_learner_context(private).difficulty_calibration.overall.sample_count == 1
    # Legacy unrated payload keeps its original content-hash ID and does not touch calibration.
    legacy = FeedbackSubmission(
        article_id=article.article_id,
        exported_at="2026-12-24T16:00:00Z",
        responses=[response],
    )
    legacy_id = compute_feedback_id(article.article_id, legacy.responses)
    assert legacy_id != record.feedback_id
    legacy_record, applied_legacy = store.submit(
        legacy, article, FeedbackSettings(), source="cli", now_iso="2026-12-27T16:00:00Z"
    )
    assert applied_legacy is True
    assert legacy_record.feedback_id == legacy_id
    assert legacy_record.learner_profile_updated is False
    assert legacy_record.difficulty_ratings is None
    assert load_learner_context(private).difficulty_calibration.overall.sample_count == 1


def test_taxonomy_14_categories_and_113_tags_validate() -> None:
    from cognitive_engine.core.config import load_disciplines

    tax = Taxonomy(load_disciplines())
    assert len(tax.file.disciplines) == 14
    assert sum(len(d.subdisciplines) for d in tax.file.disciplines) == 112
    buffer_disc = tax.file.disciplines[-1]
    assert buffer_disc.accepts_unlisted_tags is True
    assert tax.accepts_unlisted_tags(buffer_disc.discipline_id) is True
    tax.validate_tags([buffer_disc.discipline_id], ["new_unreviewed_topic"])
    with pytest.raises(ValueError):
        tax.validate_tags(["math_natural_sciences"], ["new_unreviewed_topic"])
