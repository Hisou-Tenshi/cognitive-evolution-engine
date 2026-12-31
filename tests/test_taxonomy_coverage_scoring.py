from __future__ import annotations

import ast
import random
from datetime import date, timedelta
from pathlib import Path

import pytest
from tests.factories import make_article

from cognitive_engine.core.config import load_disciplines, load_settings
from cognitive_engine.schemas.common import ExplorationMode
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.knowledge import ExplorationState
from cognitive_engine.selection.coverage import compute_coverage
from cognitive_engine.selection.keywords import (
    canonicalize_keywords,
    keyword_jaccard,
    suggest_keyword_merges,
)
from cognitive_engine.selection.scoring import (
    compute_candidate_score,
    deterministic_novelty,
    discipline_undercoverage,
    mode_deficit,
    score_candidate,
)
from cognitive_engine.selection.taxonomy import Taxonomy


@pytest.fixture
def taxonomy() -> Taxonomy:
    return Taxonomy(load_disciplines())


def _candidate(
    cid_hex: str,
    *,
    discipline_ids: list[str],
    mode: ExplorationMode = ExplorationMode.ADJACENT,
) -> TopicCandidate:
    cid = f"cand_{cid_hex.zfill(12)[:12]}"
    return TopicCandidate(
        candidate_id=cid,
        run_id="20261224T053000Z-abc123",
        created_at="2026-12-24T05:30:00Z",
        title="测试候选主题",
        topic_description="这是一个用于确定性选题算法测试的候选主题描述文本，长度满足约束。",
        discipline_ids=discipline_ids,
        primary_discipline_id=discipline_ids[0],
        keywords=["信息熵", "概率", "模型"],
        slug_hint="test-candidate",
        exploration_mode=mode,
        llm_scores={
            "knowledge_value": 0.8,
            "interdisciplinary_value": 0.6,
            "novelty_value": 0.7,
            "reasons": "测试价值评估",
        },
    )


def test_taxonomy_tag_validation_and_weights(taxonomy: Taxonomy) -> None:
    assert len(taxonomy.discipline_ids()) == 14
    assert abs(sum(taxonomy.target_shares().values()) - 1.0) < 1e-9

    taxonomy.validate_tags(
        ["math_natural_sciences", "engineering_technology_information"], ["physics"]
    )
    with pytest.raises(ValueError, match="parent"):
        taxonomy.validate_tags(["engineering_technology_information"], ["physics"])
    with pytest.raises(ValueError, match="Unknown controlled discipline_ids"):
        taxonomy.validate_tags(["astrology_fake"])
    with pytest.raises(ValueError, match="interdisciplinary"):
        taxonomy.validate_tags(
            ["math_natural_sciences"], exploration_mode=ExplorationMode.INTERDISCIPLINARY
        )

    w3 = taxonomy.normalize_discipline_weights(
        ["math_natural_sciences", "engineering_technology_information", "medicine_health"]
    )
    assert sum(w3.values()) == pytest.approx(1.0, abs=1e-12)
    custom = taxonomy.normalize_discipline_weights(
        ["math_natural_sciences", "medicine_health"],
        {"math_natural_sciences": 3.0, "medicine_health": 1.0},
    )
    assert custom == pytest.approx({"math_natural_sciences": 0.75, "medicine_health": 0.25})


def test_buffer_accepts_new_tags_but_formal_disciplines_stay_closed(taxonomy: Taxonomy) -> None:
    assert taxonomy.accepts_unlisted_tags("buffer_emerging")
    assert not taxonomy.accepts_unlisted_tags("math_natural_sciences")
    assert taxonomy.target_shares()["buffer_emerging"] == 0.0
    assert taxonomy.target_shares()["engineering_technology_information"] == pytest.approx(1.0 / 13)
    # Buffer never requires creating a new tag; empty subdisciplines are valid.
    taxonomy.validate_tags(["buffer_emerging"], [])
    taxonomy.validate_tags(["buffer_emerging"], ["ai_governance_emerging"])
    with pytest.raises(ValueError, match="Unknown controlled subdiscipline_id"):
        taxonomy.validate_tags(["math_natural_sciences"], ["ai_governance_emerging"])
    with pytest.raises(ValueError, match="New buffer subdiscipline_id"):
        taxonomy.validate_tags(["buffer_emerging"], ["Not-A-Tag"])
    # Buffer is last-resort only: never mixed with formal disciplines or fixed tags.
    with pytest.raises(ValueError, match="must be used alone"):
        taxonomy.validate_tags(["buffer_emerging", "math_natural_sciences"], [])
    with pytest.raises(ValueError, match="must be used alone"):
        taxonomy.validate_tags(
            ["math_natural_sciences", "buffer_emerging"], ["ai_governance_emerging"]
        )
    with pytest.raises(ValueError, match="fixed subdiscipline_id"):
        taxonomy.validate_tags(["buffer_emerging"], ["physics"])
    # New fixed AI tag belongs to engineering_technology_information.
    taxonomy.validate_tags(["engineering_technology_information"], ["artificial_intelligence_llm"])
    with pytest.raises(ValueError, match="parent"):
        taxonomy.validate_tags(["math_natural_sciences"], ["artificial_intelligence_llm"])


def test_keywords_normalization_jaccard_and_suggestions() -> None:
    kws = canonicalize_keywords([" Information  Entropy ", "information entropy", "信息熵"])
    assert kws == ["information entropy", "信息熵"]
    assert keyword_jaccard(["a", "b"], ["b", "c"]) == pytest.approx(1 / 3)
    assert keyword_jaccard([], []) == 0.0

    # Exact duplicate is never proposed as a merge pair.
    assert suggest_keyword_merges(["information entropy"], ["information entropy"]) == []

    # Near-synonym / containment variants ARE proposed for LLM confirmation.
    sugg = suggest_keyword_merges(
        ["information entropy theory"], ["information entropy"], min_similarity=0.3
    )
    assert len(sugg) == 1
    assert sugg[0].existing == "information entropy"
    assert 0.3 <= sugg[0].similarity <= 1.0


def test_fractional_credit_conservation_and_recent_window(taxonomy: Taxonomy) -> None:
    base_day = date(2026, 11, 1)
    articles = []
    for i in range(40):
        pd = (base_day + timedelta(days=i)).isoformat()
        d_ids = (
            ["math_natural_sciences", "engineering_technology_information"]
            if i % 2 == 0
            else ["medicine_health"]
        )
        w = (
            {"math_natural_sciences": 0.25, "engineering_technology_information": 0.75}
            if len(d_ids) == 2
            else {"medicine_health": 1.0}
        )
        articles.append(
            make_article(
                article_id=f"{pd.replace('-', '')}-topic-{i:02d}",
                publish_date=pd,
                title=f"主题 {i}",
                slug=f"topic-{i}",
                discipline_ids=d_ids,
                discipline_weights=w,
                keywords=[f"关键词{i % 5}", "共同词", f"子主题{i % 3}"],
            )
        )

    snap = compute_coverage(articles, taxonomy, recent_window=30)
    assert snap.total_articles == 40 and snap.recent_count == 30
    assert sum(snap.long_term_counts.values()) == pytest.approx(40.0, abs=1e-9)
    assert sum(snap.long_term_shares.values()) == pytest.approx(1.0, abs=1e-9)
    assert sum(snap.recent_counts.values()) == pytest.approx(30.0, abs=1e-9)
    assert sum(snap.mode_shares.values()) == pytest.approx(1.0, abs=1e-9)

    # Order invariance under permutation.
    shuffled = list(articles)
    random.Random(42).shuffle(shuffled)
    snap2 = compute_coverage(shuffled, taxonomy, recent_window=30)
    assert snap2.long_term_counts == snap.long_term_counts
    assert snap2.recent_counts == snap.recent_counts

    # Physics gets 20 * 0.25 = 5.0 fractional articles; math gets 20 * 0.75 = 15.0.
    assert snap.long_term_counts["math_natural_sciences"] == pytest.approx(5.0)
    assert snap.long_term_counts["engineering_technology_information"] == pytest.approx(15.0)

    # Cold-start (zero history) shares sum to 0.0, never divide by zero.
    cold = compute_coverage([], taxonomy, recent_window=30)
    assert cold.total_articles == 0 and sum(cold.long_term_shares.values()) == 0.0

    state = snap.to_exploration_state("2026-12-24T06:00:00Z")
    assert isinstance(state, ExplorationState)


def test_undercoverage_mode_deficit_and_novelty_formulas() -> None:
    assert discipline_undercoverage(0.0, 0.1) == pytest.approx(1.0)
    assert discipline_undercoverage(0.1, 0.1) == pytest.approx(0.5)
    assert discipline_undercoverage(0.15, 0.1) == pytest.approx(0.25)
    assert discipline_undercoverage(0.3, 0.1) == pytest.approx(0.0)
    # Zero-target buffer never receives undercoverage bonus.
    assert discipline_undercoverage(0.0, 0.0) == 0.0
    assert discipline_undercoverage(0.05, 0.0) == 0.0

    targets = {
        "deepening": 0.25,
        "adjacent": 0.25,
        "interdisciplinary": 0.25,
        "frontier": 0.25,
    }
    cold = mode_deficit(None, targets)
    assert all(v == pytest.approx(0.5) for v in cold.values())
    starved_frontier = mode_deficit(
        {"deepening": 0.25, "adjacent": 0.25, "interdisciplinary": 0.25, "frontier": 0.0},
        targets,
    )
    assert starved_frontier["frontier"] > 0.5  # under-covered mode gets boost

    n_det = deterministic_novelty(0.5, 0.4, 0.2, {"sem": 0.5, "kw": 0.2, "dom": 0.3})
    assert n_det == pytest.approx(1.0 - (0.25 + 0.08 + 0.06))

    settings = load_settings(config_dir=None, environ={}).selection
    bd = compute_candidate_score(
        u_long=0.6,
        u_recent=0.4,
        knowledge_value=0.9,
        interdisciplinary_value=0.7,
        novelty_llm=0.8,
        n_det=n_det,
        mode_bonus=0.5,
        s_dom=0.2,
        j_kw=0.4,
        semantic_max=0.5,
        weights=settings.weights,
        nov_beta=settings.nov_beta,
    )
    expected = (
        0.16 * 0.6
        + 0.20 * 0.4
        + 0.20 * 0.9
        + 0.10 * 0.7
        + 0.20 * (0.6 * 0.8 + 0.4 * n_det)
        + 0.14 * 0.5
    )
    assert bd.score == pytest.approx(expected)

    with pytest.raises(ValueError, match="knowledge_value"):
        compute_candidate_score(
            u_long=0.5,
            u_recent=0.5,
            knowledge_value=1.5,  # out of range LLM score rejected
            interdisciplinary_value=0.5,
            novelty_llm=0.5,
            n_det=0.5,
            mode_bonus=0.5,
            s_dom=0.5,
            j_kw=0.5,
            semantic_max=0.5,
            weights=settings.weights,
            nov_beta=0.6,
        )


def test_score_candidate_bounds_and_selection_isolation(
    taxonomy: Taxonomy, repo_root: Path
) -> None:
    arts = [make_article()]
    snap = compute_coverage(arts, taxonomy)
    settings = load_settings(config_dir=None, environ={}).selection
    cand = _candidate("abc001", discipline_ids=["math_natural_sciences"])
    bd = score_candidate(cand, snap, taxonomy.target_shares(), settings=settings)
    assert 0.0 <= bd.score <= 1.0
    raw_cand = cand.model_copy(update={"llm_scores": None})
    with pytest.raises(ValueError, match="missing llm_scores"):
        score_candidate(raw_cand, snap, taxonomy.target_shares(), settings=settings)

    forbidden_names = {
        "DomainProfile",
        "DomainProfileStore",
        "FeedbackRecord",
        "FeedbackSubmission",
        "TeachingSpec",
    }
    for py_file in (repo_root / "src/cognitive_engine/selection").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert not any("feedback" in n or "zpd" in n for n in names), (
                    f"{py_file} imports forbidden feedback module"
                )
            elif isinstance(node, ast.Name):
                assert node.id not in forbidden_names


def test_review_adds_only_valid_tags_within_limits(taxonomy: Taxonomy) -> None:
    article = make_article(
        discipline_ids=["agriculture_food_veterinary"],
        subdiscipline_ids=["animal_husbandry"],
        exploration_mode=ExplorationMode.FRONTIER,
    )
    assert taxonomy.extend_article_tags(article, []) is article
    reviewed = taxonomy.extend_article_tags(
        article, ["biology", "unknown", "biology", "chemistry", "animal_husbandry"]
    )
    assert reviewed.topic == article.topic
    assert reviewed.exploration_mode == ExplorationMode.FRONTIER
    assert reviewed.subdiscipline_ids == ["animal_husbandry", "biology", "chemistry"]
    assert reviewed.discipline_weights == {
        "agriculture_food_veterinary": 0.5,
        "math_natural_sciences": 0.5,
    }
    full = taxonomy.extend_article_tags(
        reviewed,
        ["law", "linguistics", "philosophy", "physics", "statistics", "mathematics", "biology"],
    )
    assert len(full.discipline_ids) == 4 and len(full.subdiscipline_ids) == 8
    assert "philosophy" not in full.subdiscipline_ids
    assert full.subdiscipline_ids[-1] == "mathematics"
    buffer = make_article(discipline_ids=["buffer_emerging"])
    assert taxonomy.extend_article_tags(buffer, ["biology"]) is buffer
