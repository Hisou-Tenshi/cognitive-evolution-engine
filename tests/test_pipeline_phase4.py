"""End-to-end Mock tests for DailyPipeline (Phase 4 finite DAG).

All tests run offline using ScriptedMockLLM + HashingMockEmbedding + offline MockTransport.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.factories import make_article
from tests.workflow_helpers import (
    default_candidate_batch,
    make_dedup_batch,
    make_dossier,
    make_draft,
    make_hints,
    make_knowledge_delta,
    make_learning_plan,
    make_offline_http_client,
    make_research_plan,
    make_review_report,
    make_teaching_spec,
    make_value_batch,
    normal_search_fn,
    raw_item,
    user_json,
)

from cognitive_engine.agents.writer import INSTRUCTION_RECALIBRATE_PLAN
from cognitive_engine.core.budget import default_per_stage_limits
from cognitive_engine.core.config import Settings, load_disciplines, load_settings
from cognitive_engine.core.errors import BudgetExceededError, StateTransitionError
from cognitive_engine.core.pipeline import DailyPipeline, review_requires_plan_recalibration
from cognitive_engine.feedback.store import FeedbackStore
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.providers.mock import HashingMockEmbedding, ScriptedMockLLM
from cognitive_engine.schemas.common import (
    DAILY_STAGE_NAMES,
    DedupCategory,
    RunStatus,
    StageStatus,
)
from cognitive_engine.schemas.feedback import (
    DimensionProfile,
    DimensionsMap,
    DomainProfile,
    SignalEvent,
)
from cognitive_engine.schemas.survey import SurveyAnswers, SurveyRecord
from cognitive_engine.schemas.workflow import CandidateBatch, PlanAmendment, ReviewIssue
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.jsonio import atomic_write_json
from cognitive_engine.utils.time import utc_now_iso

DATE = "2026-12-24"


def alt_candidate_batch() -> CandidateBatch:
    return CandidateBatch(
        candidates=[
            raw_item(
                f"Alternative refractive index topology {i}",
                [d],
                keywords=[f"k{i}x", f"k{i}y", f"k{i}z"],
                slug=f"alt-{i}",
            )
            for i, d in enumerate(
                [
                    "math_natural_sciences",
                    "medicine_health",
                    "engineering_technology_information",
                    "philosophy_religion_thought",
                    "agriculture_food_veterinary",
                ]
            )
        ]
    )


def build_profile_store_with_extreme_physics(settings: Settings):
    from cognitive_engine.feedback.update import make_empty_domain_profile_store

    store = make_empty_domain_profile_store(settings.feedback)
    # Strong mastery alpha/beta with exact evidence_weight invariant.
    dim = DimensionProfile(
        alpha=40.0,
        beta=4.0,
        mean=round(40.0 / 44.0, 12),
        evidence_weight=40.0,
        confidence=0.8,
        evidence_count=40,
    )
    # Fix mean exactness tolerance: alpha/(alpha+beta) exact float division.
    dim.mean = dim.alpha / (dim.alpha + dim.beta)
    prof = DomainProfile(
        discipline_id="math_natural_sciences",
        updated_at=utc_now_iso(),
        dimensions=DimensionsMap(concept=dim, mechanism=dim, transfer=dim),
        mean_overall=round(dim.mean, 6),
        confidence_overall=0.85,
        misconceptions=[],
        knowledge_gaps=[],
        response_signals={
            "guessing_count": 0,
            "unreadable_count": 8,
            "recent_events": [
                SignalEvent(
                    confidence_state="unknown_unreadable",
                    is_correct=False,
                    article_id="20261224-old",
                    question_id=f"q{(i % 4) + 1}",
                    at=utc_now_iso(),
                )
                for i in range(8)
            ],
        },
    )
    # Recompute mean_overall to exact alpha/(alpha+beta) (within 1e-6 check not enforced, fine).
    for did in load_disciplines().discipline_ids():
        store.profiles[did] = prof.model_copy(update={"discipline_id": did})
    return store


class MockRouter:
    """Stage-aware mock LLM router (adapts responses to the actual input context JSON)."""

    def __init__(self) -> None:
        self.stage_calls: dict[str, int] = {}
        self.history: list[str] = []
        self.dedup_category: DedupCategory = DedupCategory.BRAND_NEW
        self.dedup_first_fully_covered: bool = False
        self.zpd_in_zpd: bool = True
        self.review_mode: str = "pass"  # pass | always_revise | two_revise
        self.writer_bad_first: int = 0  # first N writer calls produce hard-gate-failing body
        self.research_shortfall_first: bool = False
        self.research_fail_with_fatal: bool = False

    def factory(self, cfg, stage_key: str):
        # Shared underlying mock instance across stages is fine: handler routes by stage.
        return self._shared_mock

    def build_shared_mock(self) -> ScriptedMockLLM:
        self._shared_mock = ScriptedMockLLM(self._handle)
        return self._shared_mock

    def _handle(self, call_index: int, stage: str, messages, response_model):
        self.stage_calls[stage] = self.stage_calls.get(stage, 0) + 1
        n = self.stage_calls[stage]
        self.history.append(stage)
        p = user_json(messages)

        if stage == "explorer_hints":
            return make_hints()
        if stage == "explorer_candidates":
            return default_candidate_batch() if n == 1 else alt_candidate_batch()
        if stage == "value_assess":
            return make_value_batch(p["candidates"])
        if stage == "dedup_judge":
            cat = self.dedup_category
            if self.dedup_first_fully_covered and n == 1:
                cat = DedupCategory.FULLY_COVERED
            elif self.dedup_first_fully_covered and n > 1:
                cat = DedupCategory.BRAND_NEW
            return make_dedup_batch(p["candidates"], cat, extra_overlap=True)
        if stage == "zpd":
            from tests.factories import make_zpd_report

            return make_zpd_report().model_copy(update={"in_zpd": self.zpd_in_zpd})
        if stage == "learning_plan":
            if response_model is PlanAmendment:
                # Forced evidence calibration before a revision replaces both plan and spec.
                return PlanAmendment(
                    learning_plan=make_learning_plan(),
                    teaching_spec=make_teaching_spec(),
                )
            return make_learning_plan()
        if stage == "research_plan":
            if self.research_fail_with_fatal and n == 1:
                from cognitive_engine.core.errors import FatalError

                raise FatalError("simulated provider 404 model unavailable")
            if self.research_shortfall_first and n == 1:
                return make_research_plan("SHORTFALL")
            return make_research_plan(f"topic{n}")
        if stage == "research_synthesize":
            sids = [s["source_id"] for s in p["verified_sources"]]
            return make_dossier(sids)
        if stage == "writer":
            assert "question_plan" not in p
            sids = [s["source_id"] for s in p["allowed_sources"]]
            chars = 800 if n <= self.writer_bad_first else 2700
            return make_draft(sids, target_chars=chars, marker=f"v{n}")
        if stage == "reviewer":
            if self.review_mode == "always_revise":
                # Claim pass, but failed check forces code override to revise.
                return make_review_report("pass", failed_check="no_factual_errors")
            if self.review_mode == "two_revise":
                if n <= 2:
                    return make_review_report("revise", failed_check="article_covers_objectives")
                return make_review_report("pass")
            return make_review_report("pass")
        if stage == "knowledge_updater":
            return make_knowledge_delta()
        raise AssertionError(f"Unexpected LLM stage {stage}")


@pytest.fixture
def seeded_public(public_repo_dir: Path, settings: Settings, taxonomy_file=None):
    """Seed public repo with read-only baseline article/knowledge/embeddings and snapshot it."""
    from cognitive_engine.retrieval.service import RetrievalService
    from cognitive_engine.retrieval.store import EmbeddingIndex

    data_dir = public_repo_dir / "data"
    base_art = make_article(article_id="20261220-baseline-entropy", publish_date="2026-12-20")
    art_store = ArticleStore(data_dir)
    art_store.write_articles_and_index([base_art])

    ks = KnowledgeStore(data_dir)
    from cognitive_engine.schemas.knowledge import ConceptRegistry

    # Baseline article references concept hash of "信息熵"; keep registry/reverse links consistent.
    c0 = __import__("tests.factories", fromlist=["make_concept"]).make_concept("信息熵", 0)
    c0 = c0.model_copy(update={"article_ids": ["20261220-baseline-entropy"]})
    concepts = ConceptRegistry(updated_at=utc_now_iso(), concepts={c0.concept_id: c0})
    ks.save_all(concepts, ks.load_theories(), ks.load_keywords())

    # Seed public embeddings cache using same HashingMockEmbedding fingerprint as pipeline.
    emb = HashingMockEmbedding(dim=512)
    index = EmbeddingIndex(data_dir / "embeddings", model=emb.model_name, dim=emb.dim)
    rs = RetrievalService(index, emb)
    rs.sync_articles([base_art])
    rs.sync_concepts([c0])
    index.close()

    snap = snapshot_tree(public_repo_dir)
    return data_dir, snap


def snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            # Exclude lock files if any linger? No: pipeline must not even touch public locks.
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


@pytest.fixture
def taxonomy() -> Taxonomy:
    return Taxonomy(load_disciplines())


def make_pipeline(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    router: MockRouter,
    *,
    search_fn=normal_search_fn,
) -> DailyPipeline:
    from cognitive_engine.research.search import StaticSearchProvider

    router.build_shared_mock()
    http_client = make_offline_http_client()
    return DailyPipeline(
        settings,
        public_repo_root=public_repo_dir,
        private_state_dir=private_state_dir,
        client_factory=router.factory,
        embedder=HashingMockEmbedding(dim=512),
        search_providers=[StaticSearchProvider(search_fn)],
        research_http_client=http_client,
        sleep=lambda s: None,
    )


def _assert_run_invariants(public_repo_dir: Path, run_dir: Path, state: dict[str, Any]) -> None:
    # All 9 workflow stages COMPLETED, publish SKIPPED.
    for name in DAILY_STAGE_NAMES[:-1]:
        assert state["stages"][name]["status"] == StageStatus.COMPLETED.value, name
    assert state["stages"]["publish"]["status"] == StageStatus.SKIPPED.value
    assert state["status"] == RunStatus.COMPLETED.value

    # Staged article & registries only exist in private run dir and satisfy Article invariants.
    from cognitive_engine.schemas.article import Article
    from cognitive_engine.schemas.knowledge import ConceptRegistry

    art = Article.model_validate(
        json.loads((run_dir / "artifacts" / "staged_article.json").read_text("utf-8"))
    )
    regs = ConceptRegistry.model_validate(
        json.loads((run_dir / "artifacts" / "staged_concepts.json").read_text("utf-8"))
    )
    assert art.questions == []
    assert all(cid in regs.concepts for cid in art.concept_ids)
    assert art.foundational_source_ids and art.evidence_source_ids
    assert set(art.foundational_source_ids).isdisjoint(art.evidence_source_ids)
    assert len(art.sources) == len(art.foundational_source_ids) + len(art.evidence_source_ids)
    # All body citations resolve to sources.
    import re

    cited = set(re.findall(r"\[\^(src_[0-9a-f]{12})\]", art.body_markdown))
    assert cited.issubset({s.source_id for s in art.sources})

    # Context snapshots are stored only under private run contexts/, never leak profile_summary.
    ctx_files = list((run_dir / "contexts").glob("*.json"))
    assert ctx_files
    for cf in ctx_files:
        txt = cf.read_text("utf-8")
        if not cf.name.startswith("zpd_"):
            assert '"profile_summary"' not in txt


# --------------------------------------------------------------------- Tests
def test_happy_path_dry_run_exact_calls_and_zero_public_write(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    _, pub_before = seeded_public
    # Seed official domain profile in private dir and assert byte-identity afterwards.
    fb = FeedbackStore(private_state_dir, public_repo_dir)
    prof_store = build_profile_store_with_extreme_physics(settings)
    atomic_write_json(fb.profiles_path, prof_store, private=True)
    profile_bytes_before = fb.profiles_path.read_bytes()

    router = MockRouter()
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED
    assert out.published is False
    assert out.publish_stage_status == StageStatus.SKIPPED
    assert out.llm_calls == 13  # exact typical passing run budget
    assert router.stage_calls == {
        "explorer_hints": 1,
        "explorer_candidates": 1,
        "value_assess": 1,
        "dedup_judge": 1,
        "zpd": 3,
        "learning_plan": 1,
        "research_plan": 1,
        "research_synthesize": 1,
        "writer": 1,
        "reviewer": 1,
        "knowledge_updater": 1,
    }

    # Public repo completely untouched (articles, knowledge, embeddings cache).
    assert snapshot_tree(public_repo_dir) == pub_before
    # Official private domain_profiles.json untouched.
    assert fb.profiles_path.read_bytes() == profile_bytes_before
    # Per-stage hard ceilings respected.
    state = pipe.run_store.load_run(out.run_id)
    for k, calls in state.budget.llm_calls_by_stage.items():
        assert calls <= default_per_stage_limits()[k]
    assert state.budget.total_llm_calls > 0
    assert state.budget.total_tokens > 0

    run_dir = pipe.run_store.run_dir(out.run_id)
    engine_log = run_dir / "engine.log"
    assert engine_log.is_file()
    assert engine_log.stat().st_mode & 0o777 == 0o600
    log_text = engine_log.read_text("utf-8")
    assert f"pipeline run start run_id={out.run_id}" in log_text
    assert "stage=writer" in log_text
    assert f"pipeline stage loop complete run_id={out.run_id}" in log_text
    # Raw exchange capture belongs to this run's private directory even for mocked providers.
    assert (run_dir / "llm_raw").is_dir()

    _assert_run_invariants(public_repo_dir, run_dir, state.model_dump(mode="json"))


def test_non_dry_run_publishes_atomically_and_daily_skip_guard(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
):
    _, pub_before = seeded_public

    class QuotedTitleRouter(MockRouter):
        def _handle(self, call_index, stage, messages, response_model):
            result = super()._handle(call_index, stage, messages, response_model)
            if stage == "writer":
                return result.model_copy(update={"title": '物理中的"熵"与信息 & 不确定性'})
            if stage == "knowledge_updater":
                payload = user_json(messages)
                assert "subdiscipline_ids" in payload["article"]
                assert "animal_husbandry" in payload["formal_subdisciplines"][
                    "agriculture_food_veterinary"
                ]
                assert "buffer_emerging" not in payload["formal_subdisciplines"]
                return result.model_copy(
                    update={"additional_subdiscipline_ids": ["animal_husbandry", "invalid_id"]}
                )
            return result

    router = QuotedTitleRouter()
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=False)
    assert out.status == RunStatus.COMPLETED
    assert out.published is True
    assert out.publish_stage_status == StageStatus.COMPLETED
    assert out.selected_article_id is not None

    # Public data now includes the new article and rebuilt site; baseline untouched otherwise.
    art_store = ArticleStore(public_repo_dir / "data")
    assert art_store.published_dates() == {"2026-12-20", DATE}
    index_ids = {a.article_id for a in art_store.load_index().articles}
    assert out.selected_article_id in index_ids
    published = art_store.load_article(out.selected_article_id)
    assert published.subdiscipline_ids == ["animal_husbandry"]
    assert published.discipline_ids[-1] == "agriculture_food_veterinary"
    assert published.topic.primary_discipline_id == published.discipline_ids[0]
    assert sum(published.discipline_weights.values()) == pytest.approx(1.0)
    archived = pipe.run_store.load_artifact(out.run_id, "delta_archive.json")
    assert archived["delta"]["additional_subdiscipline_ids"] == ["animal_husbandry"]
    assert router.stage_calls["knowledge_updater"] == 1
    site_dir = public_repo_dir / "site"
    homepage = (site_dir / "index.html").read_text(encoding="utf-8")
    assert "物理中的&#34;熵&#34;与信息 &amp; 不确定性" in homepage
    assert (site_dir / "articles" / out.selected_article_id / "index.html").is_file()
    assert (site_dir / "static" / "vendor" / "katex" / "katex.min.css").is_file()
    assert not (public_repo_dir / ".staging").exists() or not any(
        (public_repo_dir / ".staging").iterdir()
    )
    assert not (public_repo_dir / ".backup").exists() or not any(
        (public_repo_dir / ".backup").iterdir()
    )
    receipt = json.loads(
        (pipe.run_store.run_dir(out.run_id) / "artifacts" / "publish_receipt.json").read_text(
            "utf-8"
        )
    )
    assert receipt["status"] == "completed" and receipt["staging_cleaned"] is True
    # Baseline public file still present and untouched in content.
    assert (public_repo_dir / "data" / "articles" / "20261220-baseline-entropy.json").is_file()

    # Already-published date: second non-dry run returns SKIPPED with 0 LLM calls and no writes.
    pub_after_publish = snapshot_tree(public_repo_dir)
    r2 = MockRouter()
    pipe2 = make_pipeline(settings, public_repo_dir, private_state_dir, r2)
    out2 = pipe2.run(target_date=DATE, dry_run=False)
    assert out2.status == RunStatus.SKIPPED
    assert out2.skipped_reason == "already_published_for_date"
    assert r2.stage_calls == {}
    assert snapshot_tree(public_repo_dir) == pub_after_publish


def test_feedback_idle_pause_skips_new_article_until_feedback_returns(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
):
    """连续七天无反馈则暂停新文章（feedback.pause_after_idle_days=7）。

    最近反馈距目标日期 >= 7 天时，非 dry-run 新 run 直接 SKIPPED 且零 LLM 调用；
    Dry-run 不受影响；提交新反馈后下一次 run 自动恢复。
    """
    feedback_surveys = private_state_dir / "feedback" / "surveys"

    def survey_record(article_id: str, received_at: str) -> SurveyRecord:
        return SurveyRecord(
            feedback_id="fb_" + hashlib.sha256(received_at.encode()).hexdigest()[:16],
            article_id=article_id,
            received_at=received_at,
            source="cli",
            weights={"math_natural_sciences": 1.0},
            survey=SurveyAnswers(
                familiarity={"math_natural_sciences": 3},
                knowledge=3,
                language=3,
                understanding=3,
                gain=3,
                depth=3,
                curiosity=3,
                issues=["none"],
                changes=["none"],
            ),
        )

    # 最近一次反馈在 DATE 前第 9 天 -> 触发暂停。
    atomic_write_json(
        feedback_surveys / "20261220-baseline-entropy.json",
        survey_record("20261220-baseline-entropy", "2026-12-15T12:00:00Z"),
    )
    paused_router = MockRouter()
    paused_pipe = make_pipeline(settings, public_repo_dir, private_state_dir, paused_router)
    paused = paused_pipe.run(target_date=DATE, dry_run=False)
    assert paused.status == RunStatus.SKIPPED
    assert paused.skipped_reason == "feedback_idle_pause:last=2026-12-15"
    assert paused_router.stage_calls == {}

    # Dry-run 调试不受暂停影响，照常跑完全部阶段。
    dry_router = MockRouter()
    dry_pipe = make_pipeline(settings, public_repo_dir, private_state_dir, dry_router)
    dry = dry_pipe.run(target_date=DATE, dry_run=True)
    assert dry.status == RunStatus.COMPLETED

    # 反馈恢复（昨天收到）-> 下一次正式 run 正常生成并发布。
    atomic_write_json(
        feedback_surveys / "20261220-baseline-entropy.json",
        survey_record("20261220-baseline-entropy", "2026-12-23T20:00:00Z"),
    )
    live_pipe = make_pipeline(settings, public_repo_dir, private_state_dir, MockRouter())
    live = live_pipe.run(target_date=DATE, dry_run=False)
    assert live.status == RunStatus.COMPLETED
    assert live.selected_article_id is not None


def test_hard_gate_and_llm_two_revision_rounds_then_pass(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    # Draft 1 fails length hard gate -> synthetic ReviewReport (no reviewer call).
    # Draft 2 passes hard gates -> reviewer misaligns -> Writer revise #2 -> Reviewer pass.
    router = MockRouter()
    router.writer_bad_first = 1
    orig_handle = router._handle
    rev_seen = {"n": 0}

    def _two_review_handle(call_index, stage, messages, response_model):
        if stage == "reviewer":
            rev_seen["n"] += 1
            if rev_seen["n"] == 1:
                return make_review_report("revise", failed_check="explains_principles")
            return make_review_report("pass")
        return orig_handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    router._shared_mock._handler = _two_review_handle

    # Also make draft #2 pass hard gates (writer_bad_first=1 only makes draft #1 short).
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED
    assert out.revision_count == 2
    assert router.stage_calls["writer"] == 3
    assert rev_seen["n"] == 2  # draft 1 skipped reviewer due to hard gate
    state = pipe.run_store.load_run(out.run_id)
    assert state.stages["knowledge_update"].status == StageStatus.COMPLETED


def test_review_cap_accepts_third_revision_without_a_fourth_review(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    router = MockRouter()
    router.review_mode = "always_revise"
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    seen_reviews: list[str] = []
    orig_handle = router._handle

    def _review_handle(call_index, stage, messages, response_model):
        if stage == "reviewer":
            seen_reviews.append(json.dumps(messages, ensure_ascii=False))
        return orig_handle(call_index, stage, messages, response_model)

    router._shared_mock._handler = _review_handle
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 3
    assert router.stage_calls["writer"] == 4
    assert router.stage_calls["reviewer"] == 3
    assert all(f"第{i}/3次审稿" in s for i, s in enumerate(seen_reviews, 1))
    assert all("不是必须改满" in s or "返修只是备用上限" in s for s in seen_reviews)
    assert "上限内的最后一次返修前审稿" in seen_reviews[-1]
    st = pipe.run_store.load_run(out.run_id)
    assert st.stages["write_review"].status == StageStatus.COMPLETED
    assert st.stages["knowledge_update"].status == StageStatus.COMPLETED
    staged = pipe.run_store.load_artifact(out.run_id, "staged_article.json")
    credits = staged["credits"]
    assert (
        credits["author"]
        and len(credits["editors"]) == 1
        and len(set(credits["planners"])) == len(credits["planners"])
    )


def test_writer_plan_amendment_reaches_reviewer_and_persists(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    """A revised thesis from Writer must replace the pre-research plan used by Reviewer."""
    router = MockRouter()
    orig_handle = router._handle
    revised_thesis = "证据只支持把该现象解释为可调参数的累积，不证明普遍定向输运。"
    seen: dict[str, list[str]] = {"writer": [], "reviewer": []}

    def _amendment_handle(call_index, stage, messages, response_model):
        payload = user_json(messages)
        if stage == "writer":
            seen["writer"].append(payload["core_thesis"])
            draft = orig_handle(call_index, stage, messages, response_model)
            if router.stage_calls["writer"] == 1:
                new_plan = make_learning_plan().model_copy(update={"core_thesis": revised_thesis})
                return draft.model_copy(update={"revised_learning_plan": new_plan})
            return draft
        if stage == "reviewer":
            seen["reviewer"].append(payload["core_thesis"])
            if len(seen["reviewer"]) == 1:
                return make_review_report("revise", failed_check="no_factual_errors")
            return make_review_report("pass")
        return orig_handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    router._shared_mock._handler = _amendment_handle
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 1
    assert seen["reviewer"] == [revised_thesis, revised_thesis]
    assert seen["writer"][-1] == revised_thesis
    plan_doc = pipe.run_store.load_artifact(out.run_id, "selection_plan.json")
    assert plan_doc["learning_plan"]["core_thesis"] == revised_thesis
    final_draft = pipe.run_store.load_artifact(out.run_id, "draft_final.json")
    # A later revision need not repeat the amendment; the persisted selection plan keeps it.
    assert final_draft["revised_learning_plan"] is None
    assert (
        pipe.run_store.load_artifact(out.run_id, "selection_plan.json")["learning_plan"][
            "core_thesis"
        ]
        == revised_thesis
    )


def test_forced_plan_recalibration_before_revision_persists_and_reaches_reviewer(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    """An optional DraftArticle amendment returning null must not leave Reviewer on stale plan."""
    router = MockRouter()
    orig_handle = router._handle
    revised_thesis = (
        "现有材料只支持把路灯对落叶与昆虫的影响视为待检验假说，不能证明蓝光导致物候变化。"
    )
    old_thesis = make_learning_plan().core_thesis
    seen: dict[str, list[str]] = {"writer": [], "reviewer": [], "plan_revision": []}

    def _forced_recalibration_handle(call_index, stage, messages, response_model):
        payload = user_json(messages)
        if stage == "writer":
            seen["writer"].append(payload["core_thesis"])
        elif stage == "reviewer":
            seen["reviewer"].append(payload["core_thesis"])
        elif stage == "learning_plan" and response_model is PlanAmendment:
            seen["plan_revision"].append(payload["core_thesis"])
            plan = make_learning_plan().model_copy(update={"core_thesis": revised_thesis})
            return PlanAmendment(learning_plan=plan, teaching_spec=make_teaching_spec())
        if stage == "reviewer" and len(seen["reviewer"]) == 1:
            return make_review_report("revise", failed_check="no_factual_errors")
        return orig_handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    router._shared_mock._handler = _forced_recalibration_handle
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 1
    assert seen["plan_revision"] == [old_thesis]
    assert seen["writer"] == [old_thesis, revised_thesis]
    assert seen["reviewer"] == [old_thesis, revised_thesis]
    plan_doc = pipe.run_store.load_artifact(out.run_id, "selection_plan.json")
    assert plan_doc["learning_plan"]["core_thesis"] == revised_thesis
    assert plan_doc["plan_evidence_calibrated"] is True
    assert plan_doc["teaching_spec"] == make_teaching_spec().model_dump(mode="json")
    # This handler replaces the mock's main handler, so count the raw recorded calls rather
    # than MockRouter.stage_calls (which it bypasses only for the scripted override).
    assert len(router._shared_mock.calls_for_stage("learning_plan")) == 2
    # Initial draft + one revision; calibration is charged to learning_plan instead.
    assert router.stage_calls["writer"] == 2


def test_plan_amendment_rebuilds_omitted_research_focus_from_replacement_plan() -> None:
    """Real recalibration omitted this retrieval-only field and burned primary+fallback calls."""
    plan = make_learning_plan().model_dump(mode="json")
    expected = list(plan["core_questions"])
    plan.pop("research_focus")
    plan.pop("causal_chain_sketch")
    raw = {"learning_plan": plan, "teaching_spec": make_teaching_spec().model_dump(mode="json")}

    amendment = PlanAmendment.model_validate_json(json.dumps(raw))

    assert amendment.learning_plan.research_focus == expected
    assert amendment.learning_plan.causal_chain_sketch == ""
    null_focus = {**raw, "learning_plan": {**plan, "research_focus": None}}
    assert (
        PlanAmendment.model_validate_json(json.dumps(null_focus)).learning_plan.research_focus
        == expected
    )
    # Only the omitted retrieval metadata is rebuilt; explicit malformed values and other
    # required plan fields still follow the strict LearningPlan contract.
    raw["learning_plan"] = {**plan, "research_focus": []}
    with pytest.raises(ValidationError):
        PlanAmendment.model_validate_json(json.dumps(raw))
    raw["learning_plan"] = {**plan, "core_thesis": "太短"}
    with pytest.raises(ValidationError):
        PlanAmendment.model_validate_json(json.dumps(raw))

    assert "research_focus" in INSTRUCTION_RECALIBRATE_PLAN
    assert "绝不能省略" in INSTRUCTION_RECALIBRATE_PLAN


def test_later_review_conflict_forces_recalibration_after_initial_calibration(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    """A calibrated plan can still conflict with a later review; force a fresh amendment."""
    router = MockRouter()
    orig_handle = router._handle
    old_thesis = make_learning_plan().core_thesis
    calibrated_theses = [f"{old_thesis}（第{idx}版证据校准）" for idx in (1, 2)]
    seen: dict[str, list[Any]] = {
        "plan_inputs": [],
        "writer_theses": [],
        "reviewer_anchors": [],
    }

    def _later_conflict_handle(call_index, stage, messages, response_model):
        payload = user_json(messages)
        if stage == "learning_plan" and response_model is PlanAmendment:
            seen["plan_inputs"].append(payload["core_thesis"])
            idx = len(seen["plan_inputs"])
            plan = make_learning_plan().model_copy(
                update={"core_thesis": calibrated_theses[idx - 1]}
            )
            spec = make_teaching_spec().model_copy(
                update={"intuition_anchors": [f"仅用于读响应门槛的比喻（第{idx}版）"]}
            )
            return PlanAmendment(learning_plan=plan, teaching_spec=spec)
        if stage == "writer":
            seen["writer_theses"].append(payload["core_thesis"])
        if stage == "reviewer":
            seen["reviewer_anchors"].append(list(payload["teaching_spec"]["intuition_anchors"]))
            if len(seen["reviewer_anchors"]) <= 2:
                report = make_review_report("revise")
                issue = ReviewIssue(
                    severity="major",
                    category="临界夜长与计时机制",
                    description="沙漏段容易让读者误以为实验已证实植物靠累加连续黑暗计时。",
                    suggestion="用沙漏只说明如何读响应门槛，并说明内部计时机制仍未获验证。",
                )
                return report.model_copy(update={"issues": [issue]})
            return make_review_report("pass")
        return orig_handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    router._shared_mock._handler = _later_conflict_handle
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 2
    assert seen["plan_inputs"] == [old_thesis, calibrated_theses[0]]
    assert seen["writer_theses"] == [old_thesis, calibrated_theses[0], calibrated_theses[1]]
    assert seen["reviewer_anchors"] == [
        ["用地图比例尺理解尺度缩放"],
        ["仅用于读响应门槛的比喻（第1版）"],
        ["仅用于读响应门槛的比喻（第2版）"],
    ]
    # Initial plan + two compact amendments (the second happens despite calibrated=True).
    assert len(router._shared_mock.calls_for_stage("learning_plan")) == 3
    plan_doc = pipe.run_store.load_artifact(out.run_id, "selection_plan.json")
    assert plan_doc["learning_plan"]["core_thesis"] == calibrated_theses[1]
    assert plan_doc["teaching_spec"]["intuition_anchors"] == ["仅用于读响应门槛的比喻（第2版）"]
    assert plan_doc["plan_evidence_calibrated"] is True
    final_draft = pipe.run_store.load_artifact(out.run_id, "draft_final.json")
    assert final_draft["revised_teaching_spec"] is None


def test_plan_conflict_detector_targets_content_review_plan_issues() -> None:
    base = make_review_report("revise")
    spec_issue = ReviewIssue(
        severity="minor",
        category="教学提示超出证据",
        description="教学提示把待检验的比喻写成已证实机制。",
        suggestion="在 revised_teaching_spec 中删除该直觉锚点。",
    )
    body_issue = ReviewIssue(
        severity="minor",
        category="措辞",
        description="这句话读起来太长。",
        suggestion="拆成两句。",
    )
    major_without_keyword = ReviewIssue(
        severity="major",
        category="临界夜长与计时机制",
        description="沙漏段容易让读者误以为实验已证实植物靠累加连续黑暗计时。",
        suggestion="用沙漏只说明如何读响应门槛。",
    )
    assert review_requires_plan_recalibration(
        base.model_copy(update={"issues": [major_without_keyword]})
    )
    assert review_requires_plan_recalibration(base.model_copy(update={"issues": [spec_issue]}))
    assert review_requires_plan_recalibration(
        base.model_copy(
            update={
                "issues": [
                    ReviewIssue(
                        severity="major",
                        category="core_thesis",
                        description="The core thesis claims more than the sources support.",
                        suggestion="Revise the learning plan with the evidence boundary.",
                    )
                ]
            }
        )
    )
    assert not review_requires_plan_recalibration(base.model_copy(update={"issues": [body_issue]}))
    assert not review_requires_plan_recalibration(
        base.model_copy(
            update={
                "issues": [spec_issue],
                "code_override_reason": "code_hard_gate_failed",
            }
        )
    )
    assert not review_requires_plan_recalibration(
        make_review_report("pass").model_copy(update={"issues": [spec_issue]})
    )


def test_plan_amendment_normalizes_overlong_teaching_lists() -> None:
    """Recalibration must not burn retries when the model returns too many advisory items."""
    spec = make_teaching_spec().model_dump(mode="json")
    spec.update(
        {
            "misconceptions_to_preempt": [f"误区{i}" for i in range(9)],
            "intuition_anchors": [f"直觉{i}" for i in range(11)],
            "prerequisites_to_bridge": [
                {
                    "name": f"先修{i}",
                    "why_needed": "理解本文概念所需的前置知识。",
                    "bridge_hint": "桥" * 350,
                }
                for i in range(15)
            ],
        }
    )
    amendment = PlanAmendment.model_validate(
        {
            "learning_plan": make_learning_plan().model_dump(mode="json"),
            "teaching_spec": spec,
        }
    )
    assert len(amendment.teaching_spec.misconceptions_to_preempt) == 5
    assert len(amendment.teaching_spec.intuition_anchors) == 8
    assert len(amendment.teaching_spec.prerequisites_to_bridge) == 12
    assert len(amendment.teaching_spec.prerequisites_to_bridge[0].bridge_hint) == 300
    assert amendment.teaching_spec.derivation_depth == spec["derivation_depth"]


def test_writer_can_replace_conflicting_teaching_spec_and_reviewer_sees_revision(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    """A later Writer revision must be able to remove a misleading spec requirement.

    Real run: plan recalibration added an analogy/claim that the next Reviewer rejected.
    The Writer kept the DraftArticle amendment fields null while trying to satisfy both
    the stale spec and the review, so the same conflict kept resurfacing. Persisting a
    Writer-proposed replacement must make the very next Reviewer see the corrected spec.
    """
    bad_anchor = "把夜间沙漏写成已经被实验证实的内部计时机制"
    safe_anchor = "只用有来源支持的现象作比喻；待检验的机制必须明确标注为假说"
    bad_spec = make_teaching_spec().model_copy(update={"intuition_anchors": [bad_anchor]})
    safe_spec = make_teaching_spec().model_copy(update={"intuition_anchors": [safe_anchor]})
    router = MockRouter()
    orig_handle = router._handle
    seen: dict[str, list[list[str]]] = {"reviewer_anchors": [], "revision_anchors": []}

    def _spec_amendment_handle(call_index, stage, messages, response_model):
        payload = user_json(messages)
        if stage == "reviewer":
            seen["reviewer_anchors"].append(list(payload["teaching_spec"]["intuition_anchors"]))
        if stage == "writer" and seen["reviewer_anchors"]:
            # This is the revision call triggered by the first review report.
            seen["revision_anchors"].append(list(payload["teaching_spec"]["intuition_anchors"]))
        result = orig_handle(call_index, stage, messages, response_model)
        if stage == "learning_plan" and response_model is PlanAmendment:
            return result.model_copy(update={"teaching_spec": bad_spec})
        if stage == "writer" and seen["reviewer_anchors"]:
            return result.model_copy(update={"revised_teaching_spec": safe_spec})
        if stage == "reviewer":
            if len(seen["reviewer_anchors"]) == 1:
                return make_review_report("revise", failed_check="no_factual_errors")
            return make_review_report("pass")
        return result

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    router._shared_mock._handler = _spec_amendment_handle
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 1
    assert seen["revision_anchors"] == [[bad_anchor]]
    assert len(seen["reviewer_anchors"]) == 2
    assert seen["reviewer_anchors"][1] == [safe_anchor]
    plan_doc = pipe.run_store.load_artifact(out.run_id, "selection_plan.json")
    assert plan_doc["teaching_spec"]["intuition_anchors"] == [safe_anchor]
    assert plan_doc["plan_evidence_calibrated"] is True
    final_draft = pipe.run_store.load_artifact(out.run_id, "draft_final.json")
    assert final_draft["revised_teaching_spec"]["intuition_anchors"] == [safe_anchor]


def test_revision_limit_accepts_last_draft_without_extra_review(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    """The configured revision cap is a direct-accept boundary, not an abort condition."""
    tight = settings.model_copy(
        update={"review": settings.review.model_copy(update={"max_revision_rounds": 1})}
    )
    router = MockRouter()
    router.review_mode = "always_revise"
    pipe = make_pipeline(tight, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.revision_count == 1
    assert router.stage_calls["writer"] == 2 and router.stage_calls["reviewer"] == 1
    assert pipe.run_store.load_artifact(out.run_id, "draft_final.json")


def test_dedup_full_exclusion_replan_success_and_failure(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    # 1) Initial fully_covered -> 1 replan -> fresh eligible candidates -> COMPLETED.
    router = MockRouter()
    router.dedup_first_fully_covered = True
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED
    assert out.replan_count == 1
    assert router.stage_calls["explorer_candidates"] == 2
    assert router.stage_calls["value_assess"] == 2
    assert router.stage_calls["dedup_judge"] == 2

    # 2) All fully_covered on both initial and replan -> FAILED at dedup.
    r2 = MockRouter()
    r2.dedup_category = DedupCategory.FULLY_COVERED
    pipe2 = make_pipeline(settings, public_repo_dir, private_state_dir, r2)
    out2 = pipe2.run(target_date=DATE, dry_run=True)
    assert out2.status == RunStatus.FAILED
    assert out2.failed_stage == "dedup"
    assert out2.replan_count == 1
    assert r2.stage_calls["dedup_judge"] == 2
    assert "zpd" not in r2.stage_calls
    assert "writer" not in r2.stage_calls


def test_research_insufficient_replans_to_next_candidate_without_synthesize_call(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    router = MockRouter()
    router.research_shortfall_first = True
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED, out.error_summary
    assert out.replan_count == 1
    assert router.stage_calls["research_plan"] == 2
    assert router.stage_calls["learning_plan"] == 2
    assert router.stage_calls["research_synthesize"] == 1  # never called on insufficient materials

    run_dir = pipe.run_store.run_dir(out.run_id)
    plan_doc = json.loads((run_dir / "artifacts" / "selection_plan.json").read_text("utf-8"))
    elig = json.loads((run_dir / "artifacts" / "dedup_eligible.json").read_text("utf-8"))[
        "candidates"
    ]
    attempted = plan_doc["attempted_candidate_ids"]
    assert len(attempted) == 2
    assert plan_doc["candidate"]["candidate_id"] == attempted[-1]
    assert attempted[-1] != attempted[0]
    elig_ids = [c["candidate_id"] for c in elig]
    assert attempted[-1] in elig_ids
    assert elig_ids.index(attempted[-1]) > elig_ids.index(attempted[0])


def test_zpd_in_zpd_false_and_opposite_profiles_do_not_change_selection(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
    tmp_path: Path,
):
    # Run 1: cold empty profile, in_zpd=True
    r1 = MockRouter()
    p1 = make_pipeline(settings, public_repo_dir, private_state_dir, r1)
    out1 = p1.run(target_date=DATE, dry_run=True)
    assert out1.status == RunStatus.COMPLETED

    # Run 2: extreme high-mastery + unreadable profile, in_zpd=False, separate private dir.
    priv2 = tmp_path / "private-state-2"
    priv2.mkdir(parents=True, exist_ok=True)
    fb2 = FeedbackStore(priv2, public_repo_dir)
    atomic_write_json(
        fb2.profiles_path, build_profile_store_with_extreme_physics(settings), private=True
    )
    r2 = MockRouter()
    r2.zpd_in_zpd = False
    p2 = make_pipeline(settings, public_repo_dir, priv2, r2)
    out2 = p2.run(target_date=DATE, dry_run=True)
    assert out2.status == RunStatus.COMPLETED

    # Selected topic title identical, profile-free exploration scores identical.
    # (candidate_id embeds random run_id, so compare title + exploration_score.)
    rdir1 = p1.run_store.run_dir(out1.run_id) / "artifacts"
    rdir2 = p2.run_store.run_dir(out2.run_id) / "artifacts"
    sp1 = json.loads((rdir1 / "selection_plan.json").read_text("utf-8"))
    sp2 = json.loads((rdir2 / "selection_plan.json").read_text("utf-8"))
    assert sp1["candidate"]["title"] == sp2["candidate"]["title"]
    s1 = json.loads((rdir1 / "scored_candidates.json").read_text("utf-8"))["candidates"]
    s2 = json.loads((rdir2 / "scored_candidates.json").read_text("utf-8"))["candidates"]

    def key_scores(items: list[dict[str, Any]]) -> list[tuple[str, float]]:
        return sorted((c["title"], c["exploration_score"]) for c in items)

    assert key_scores(s1) == key_scores(s2)

    # TeachingSpec DID adapt to profile (difficulty layer differs while selection is identical).
    art1 = json.loads(
        (p1.run_store.run_dir(out1.run_id) / "artifacts" / "staged_article.json").read_text("utf-8")
    )
    art2 = json.loads(
        (p2.run_store.run_dir(out2.run_id) / "artifacts" / "staged_article.json").read_text("utf-8")
    )
    assert art1["teaching_spec"] != art2["teaching_spec"]
    assert art2["teaching_spec"]["plain_language_emphasis"] is True
    assert art2["teaching_spec"]["profile_confidence_band"] == "high"


def test_zpd_stage_clock_falls_back_to_deterministic_specs(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
    monkeypatch,
):
    """A format-repair retry may consume the 3-call ZPD clock; that must not fail the run."""
    from cognitive_engine.agents.zpd_assessor import ZPDAssessorAgent

    router = MockRouter()
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    real_assess = ZPDAssessorAgent.assess
    seen: list[str] = []

    def assess(self, cand, **kwargs):
        seen.append(cand.candidate_id)
        # Candidate 1 uses one call; candidate 2's bounded format repair consumes the last
        # two calls and still ends at the stage ceiling. Candidate 3 must be skipped, not call.
        self.budget.ledger.llm_calls_by_stage["zpd"] = 3 if len(seen) == 2 else len(seen)
        if len(seen) == 2:
            raise BudgetExceededError("Stage 'zpd' LLM call ceiling (3) reached", stage="zpd")
        return real_assess(self, cand, **kwargs)

    monkeypatch.setattr(ZPDAssessorAgent, "assess", assess)
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED
    assert len(seen) == 2  # third top-k candidate never attempted after clock exhausted
    artifacts = pipe.run_store.run_dir(out.run_id) / "artifacts"
    bundle = json.loads((artifacts / "zpd_bundle.json").read_text("utf-8"))
    diagnostics = json.loads((artifacts / "zpd_diagnostics.json").read_text("utf-8"))
    assert list(bundle) == [seen[0]]
    assert diagnostics["attempted"] == [seen[0]]
    skipped = diagnostics["skipped"]
    assert skipped[0]["candidate_id"] == seen[1]
    assert len(skipped) == diagnostics["requested_top_k"] - len(bundle)
    assert {item["reason"] for item in diagnostics["skipped"]} == {"stage_call_ceiling_reached"}
    # The selected candidate still receives a complete article using a deterministic spec.
    assert out.selected_candidate_id is not None
    assert (artifacts / "staged_article.json").is_file()


def test_pipeline_default_sleep_is_real_time_sleep(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path
):
    """Production default runs real sleeps; tests inject no-op sleeps explicitly."""
    import time

    pipe = DailyPipeline(
        settings,
        public_repo_root=public_repo_dir,
        private_state_dir=private_state_dir,
        embedder=HashingMockEmbedding(dim=512),
    )
    assert pipe.sleep is time.sleep


def test_zpd_provider_failure_degrades_to_deterministic_specs(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
    monkeypatch,
):
    """Transient provider failures on optional ZPD enrichment must not abort the run."""
    from cognitive_engine.agents.zpd_assessor import ZPDAssessorAgent
    from cognitive_engine.core.errors import RetryableError

    router = MockRouter()
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)

    def assess(self, cand, **kwargs):
        raise RetryableError("LLM stream connection/pool timeout (ConnectTimeout)")

    monkeypatch.setattr(ZPDAssessorAgent, "assess", assess)
    out = pipe.run(target_date=DATE, dry_run=True)

    assert out.status == RunStatus.COMPLETED
    artifacts = pipe.run_store.run_dir(out.run_id) / "artifacts"
    bundle = json.loads((artifacts / "zpd_bundle.json").read_text("utf-8"))
    diagnostics = json.loads((artifacts / "zpd_diagnostics.json").read_text("utf-8"))
    assert bundle == {}
    assert diagnostics["attempted"] == []
    assert diagnostics["skipped"]
    assert {item["reason"] for item in diagnostics["skipped"]} == {
        "zpd_provider_unavailable_after_retries"
    }
    assert (artifacts / "staged_article.json").is_file()


def test_zpd_does_not_swallow_non_stage_budget_cap(
    settings: Settings,
    public_repo_dir: Path,
    private_state_dir: Path,
    seeded_public,
    monkeypatch,
):
    from cognitive_engine.agents.zpd_assessor import ZPDAssessorAgent

    router = MockRouter()
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)

    def assess(self, cand, **kwargs):
        raise BudgetExceededError("Token budget exceeded: projected 500 > limit 400")

    monkeypatch.setattr(ZPDAssessorAgent, "assess", assess)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.FAILED
    assert out.failed_stage == "zpd"
    assert out.error_summary is not None and "Token budget exceeded" in out.error_summary


def test_budget_exhaustion_stops_immediately_and_never_exceeds_limits(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    s_tight = settings.model_copy(
        update={"budgets": settings.budgets.model_copy(update={"max_total_llm_calls": 5})}
    )
    router = MockRouter()
    pipe = make_pipeline(s_tight, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.FAILED
    assert out.error_summary is not None and "BudgetExceededError" in out.error_summary
    assert out.llm_calls == 5  # exactly 5 successful calls, never a 6th
    st = pipe.run_store.load_run(out.run_id)
    assert st.budget.total_llm_calls == 5
    assert st.stages["knowledge_update"].status == StageStatus.PENDING
    assert st.stages["publish"].status == StageStatus.PENDING

    # Token budget exhaustion also enforced before exceeding cap.
    s_tok = settings.model_copy(
        update={"budgets": settings.budgets.model_copy(update={"max_total_tokens": 22000})}
    )
    r_tok = MockRouter()
    pipe_tok = make_pipeline(s_tok, public_repo_dir, private_state_dir, r_tok)
    out_tok = pipe_tok.run(target_date=DATE, dry_run=True)
    assert out_tok.status == RunStatus.FAILED
    st_tok = pipe_tok.run_store.load_run(out_tok.run_id)
    assert st_tok.budget.total_tokens <= 22000


def test_stage_and_role_model_routing_in_e2e(
    config_dir: Path, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    s = load_settings(
        config_dir=config_dir,
        environ={"WRITER_KEY": "sk-writer-key-111122223333"},
        overrides={
            "llm": {
                "model": "default-model",
                "base_url": "https://base.example/v1",
                "api_key": None,
                "stage_overrides": {
                    "planner": {"model": "planner-role", "max_output_tokens": 5000},
                    "writer": {
                        "model": "writer-special",
                        "base_url": "https://writer.example/v1",
                        "api_key_env": "WRITER_KEY",
                    },
                    "reviewer": {"model": "reviewer-special"},
                },
            }
        },
    )
    seen: list[tuple[str, str, str]] = []
    router = MockRouter()
    router.build_shared_mock()
    base_factory = router.factory

    def _factory(cfg, stage_key: str):
        seen.append((stage_key, cfg.model, cfg.base_url))
        if cfg.model == "writer-special":
            assert cfg.api_key is not None
            assert cfg.api_key.get_secret_value() == "sk-writer-key-111122223333"
        return base_factory(cfg, stage_key)

    from cognitive_engine.research.search import StaticSearchProvider

    pipe = DailyPipeline(
        s,
        public_repo_root=public_repo_dir,
        private_state_dir=private_state_dir,
        client_factory=_factory,
        embedder=HashingMockEmbedding(dim=512),
        search_providers=[StaticSearchProvider(normal_search_fn)],
        research_http_client=make_offline_http_client(),
        sleep=lambda _: None,
    )
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.COMPLETED
    mapping = {(st, model) for st, model, _ in seen}
    # Role fallback for learning_plan; call overrides for writer/reviewer.
    assert ("learning_plan", "planner-role") in mapping
    assert ("value_assess", "planner-role") in mapping
    assert ("writer", "writer-special") in mapping
    assert ("reviewer", "reviewer-special") in mapping
    assert ("zpd", "default-model") in mapping
    writer_urls = {u for st, _, u in seen if st == "writer"}
    assert writer_urls == {"https://writer.example/v1"}


def test_resume_failed_run_from_stage_and_terminal_guard(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    # Fail research on first research_plan call via FatalError (not recorded as LLM success).
    router = MockRouter()
    router.research_fail_with_fatal = True
    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.status == RunStatus.FAILED and out.failed_stage == "research"

    prior_budget_calls = pipe.run_store.load_run(out.run_id).budget.total_llm_calls
    assert prior_budget_calls == 8  # 1+1+1+1+3+1 successful calls; FatalError not recorded
    attempts_before = {k: v.attempts for k, v in pipe.run_store.load_run(out.run_id).stages.items()}

    # Resume with fatal disabled -> resumes at research (earlier completed stages not re-run).
    router2 = MockRouter()
    pipe2 = make_pipeline(settings, public_repo_dir, private_state_dir, router2)
    out2 = pipe2.resume(out.run_id)
    assert out2.status == RunStatus.COMPLETED, out2.error_summary
    st_after = pipe2.run_store.load_run(out.run_id)
    assert st_after.budget.total_llm_calls > prior_budget_calls  # ledger inherited, not reset
    for name in DAILY_STAGE_NAMES[:6]:
        assert st_after.stages[name].attempts == attempts_before[name]  # not re-executed
    # explorer stages were NOT called in the resumed router.
    assert "explorer_candidates" not in router2.stage_calls
    assert "research_plan" in router2.stage_calls

    # Terminal COMPLETED run cannot be invalidated via from_stage.
    with pytest.raises(StateTransitionError):
        pipe2.resume(out.run_id, from_stage="write_review")


def test_agent_resume_reuses_writer_after_reviewer_failure(
    settings: Settings, public_repo_dir: Path, private_state_dir: Path, seeded_public
):
    class InterruptedRouter(MockRouter):
        def _handle(self, call_index, stage, messages, response_model):
            if stage == "reviewer":
                raise RuntimeError("simulated interruption")
            return super()._handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, InterruptedRouter())
    saved = []

    def record(run_id):
        state = pipe.run_store.load_run(run_id)
        checkpoint = pipe.run_store.load_agent_checkpoint(run_id, state.current_agent)
        saved.append(checkpoint["stage"])

    pipe.checkpoint_sync = record
    out = pipe.run(target_date=DATE, dry_run=True)
    assert out.failed_stage == "write_review"
    assert "explorer_candidates" in saved
    assert saved[-1] == "writer"
    router = MockRouter()
    resumed = make_pipeline(settings, public_repo_dir, private_state_dir, router)
    result = resumed.resume(out.run_id)
    assert result.status == RunStatus.COMPLETED, result.error_summary
    assert router.history == ["reviewer", "knowledge_updater"]
    assert result.llm_calls == out.llm_calls + 2


def test_survey_reaches_teaching_and_review_only(
    settings, public_repo_dir, private_state_dir, seeded_public
):
    from tests.test_reading_survey import DOMAINS, submission

    article = make_article(article_id="20261231-cow", discipline_ids=DOMAINS)
    record, _ = FeedbackStore(private_state_dir, public_repo_dir).submit_survey(
        submission(issues=["overclaim"]), article
    )
    payloads = {}

    class SurveyRouter(MockRouter):
        def _handle(self, call_index, stage, messages, response_model):
            payloads.setdefault(stage, []).append(user_json(messages))
            return super()._handle(call_index, stage, messages, response_model)

    pipe = make_pipeline(settings, public_repo_dir, private_state_dir, SurveyRouter())
    assert pipe.run(target_date=DATE, dry_run=True).status == RunStatus.COMPLETED
    assert record.feedback_id not in json.dumps(payloads)
    for stage in ("explorer_hints", "explorer_candidates", "value_assess", "dedup_judge"):
        assert "reading_survey" not in json.dumps(payloads[stage])
    assert any(p.get("learner_context", {}).get("reading_survey") for p in payloads["zpd"])
    summary = payloads["learning_plan"][0]["reading_survey"]
    assert summary["scores"]["curiosity"] == 5
    assert payloads["writer"][0]["learner_context"]["reading_survey"] == summary
    assert "推论过度" in payloads["reviewer"][0]["teaching_focus"]
    assert "推论边界" in payloads["research_plan"][0]["verification_focus"]
