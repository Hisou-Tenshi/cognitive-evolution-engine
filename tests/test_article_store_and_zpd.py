from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.factories import make_article, make_question, make_zpd_report

from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.feedback.update import (
    apply_feedback_to_profile_store,
    make_empty_domain_profile_store,
)
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.zpd import build_teaching_spec, compute_profile_signals
from cognitive_engine.schemas.common import AbilityDimension, ConfidenceState
from cognitive_engine.schemas.feedback import FeedbackResponse, FeedbackSubmission
from cognitive_engine.utils.jsonio import atomic_write_json


def test_article_cross_field_invariants_and_article_store(tmp_path: Path) -> None:
    a1 = make_article(
        article_id="20261224-alpha-topic",
        publish_date="2026-12-24",
        title="第一篇文章标题",
        slug="alpha-topic",
    )
    a2 = make_article(
        article_id="20261223-beta-topic",
        publish_date="2026-12-23",
        title="第二篇文章标题",
        slug="beta-topic",
    )
    data_dir = tmp_path / "public-data"
    store = ArticleStore(data_dir)
    index = store.write_articles_and_index([a1, a2])
    assert [s.article_id for s in index.articles] == [a2.article_id, a1.article_id]
    store.verify_index_consistency()
    assert store.load_article(a1.article_id) == a1
    assert store.published_run_ids() == {a1.run_id}

    # Tamper with an article file -> consistency check detects mismatch with index.
    tampered = a1.model_copy(update={"title": "被外部修改过的标题"})
    atomic_write_json(data_dir / "articles" / f"{a1.article_id}.json", tampered)
    with pytest.raises(SchemaValidationError, match="differs"):
        store.verify_index_consistency()

    with pytest.raises(ValueError, match="Invalid article_id"):
        store.load_article("../../etc/passwd")

    with pytest.raises(ValidationError, match="discipline_weights"):
        make_article(discipline_weights={"math_natural_sciences": 0.5})

    q_all_concept = [make_question(f"q{i}", dim=AbilityDimension.CONCEPT) for i in range(1, 5)]
    with pytest.raises(ValidationError, match="dimensions"):
        make_article(questions=q_all_concept)


def test_zpd_teaching_spec_signal_constraints(settings) -> None:
    report = make_zpd_report()
    fb_cfg = settings.feedback

    cold_sig = compute_profile_signals(None, discipline_id="math_natural_sciences")
    spec_cold = build_teaching_spec(report, signals=cold_sig, settings=fb_cfg)
    assert spec_cold.profile_confidence_band == "low"
    assert spec_cold.formalism_level == 3 and spec_cold.concept_intro_rate == 3
    assert spec_cold.plain_language_emphasis is False

    art = make_article(discipline_ids=["math_natural_sciences"])
    store0 = make_empty_domain_profile_store(fb_cfg)
    sub = FeedbackSubmission(
        article_id=art.article_id,
        exported_at="2026-12-24T06:00:00Z",
        responses=[
            FeedbackResponse(
                question_id=f"q{i}",
                confidence_state=ConfidenceState.UNKNOWN_UNREADABLE,
                selected_option_ids=["o2"],
            )
            for i in range(1, 6)
        ],
    )
    store1, rec = apply_feedback_to_profile_store(
        store0, art, sub, fb_cfg, now_iso="2026-12-24T06:05:00Z"
    )
    assert rec.profile_updated is False
    prof = store1.profiles["math_natural_sciences"]
    assert prof.mean_overall == pytest.approx(0.5)
    assert prof.response_signals.unreadable_count == 5

    sig = compute_profile_signals(prof, discipline_id="math_natural_sciences")
    assert sig.unreadable_ratio == pytest.approx(1.0) and sig.signal_sample_size == 5
    spec = build_teaching_spec(report, signals=sig, settings=fb_cfg)
    assert spec.plain_language_emphasis is True

    few_sig = replace(sig, signal_sample_size=3)
    spec_few = build_teaching_spec(report, signals=few_sig, settings=fb_cfg)
    assert spec_few.plain_language_emphasis is False
