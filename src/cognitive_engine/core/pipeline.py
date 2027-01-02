"""Phase 4 finite DAG orchestrator for the daily Cognitive Evolution pipeline.

Scope & isolation guarantees:
- Orchestrates the 7 Agents across the fixed 10 ``DAILY_STAGE_NAMES``; ``publish`` is marked
  ``SKIPPED`` because HTML rendering, public atomic publish and Git push belong to Phase 5/6.
- NEVER writes public ``data/`` and NEVER mutates official ``feedback/domain_profiles.json``.
  New registries, staged Article and KnowledgeDeltaArchive are written ONLY inside the private
  ``runtime/runs/<run_id>/artifacts/`` directory.
- Budget ledger is persisted with RunState and inherited on resume (never reset).
- Topic selection and difficulty are physically separated: DomainProfile is read ONLY in the
  ``zpd`` stage to build TeachingSpec. ``in_zpd`` never eliminates candidates.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cognitive_engine.agents import (
    ExplorerAgent,
    KnowledgeUpdaterAgent,
    PlannerAgent,
    ResearcherAgent,
    ReviewerAgent,
    WriterAgent,
    ZPDAssessorAgent,
)
from cognitive_engine.agents.base import ClientFactory
from cognitive_engine.agents.knowledge_updater import apply_clean_delta
from cognitive_engine.core.budget import BudgetGuard, BudgetLimits
from cognitive_engine.core.config import (
    Settings,
    _default_repo_root,
    assert_private_state_outside_public,
    load_disciplines,
)
from cognitive_engine.core.context import context_to_json
from cognitive_engine.core.errors import (
    BudgetExceededError,
    RetryableError,
    SchemaValidationError,
    StateTransitionError,
)
from cognitive_engine.core.privacy import PrivacyGuard
from cognitive_engine.core.state import RunStore
from cognitive_engine.feedback.learner_profile import (
    difficulty_hints_for,
    load_learner_context,
)
from cognitive_engine.feedback.store import FeedbackStore
from cognitive_engine.feedback.survey import survey_summary
from cognitive_engine.knowledge.articles import ArticleStore
from cognitive_engine.knowledge.graph import related_subgraph
from cognitive_engine.knowledge.store import KnowledgeStore
from cognitive_engine.knowledge.zpd import (
    build_teaching_spec,
    signal_ratios_from_store,
)
from cognitive_engine.providers.base import EmbeddingProvider
from cognitive_engine.providers.openai_compatible import OpenAICompatibleEmbeddingProvider
from cognitive_engine.publishing.gates import check_draft_hard_gates
from cognitive_engine.research.commons import resolve_visuals
from cognitive_engine.research.types import ResearchMaterials
from cognitive_engine.retrieval.dedup import apply_dedup_decisions
from cognitive_engine.retrieval.service import RetrievalService
from cognitive_engine.retrieval.store import EmbeddingIndex
from cognitive_engine.schemas.article import (
    Article,
    ArticleCredits,
    ArticleSummary,
    Topic,
)
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import (
    DAILY_STAGE_NAMES,
    PublishedDedupCategory,
    RunStatus,
    StageStatus,
)
from cognitive_engine.schemas.difficulty import TeachingDimensions, TeachingSpec, ZPDReport
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.knowledge import NewConceptProposal, make_concept_id
from cognitive_engine.schemas.visuals import PublishedVisual
from cognitive_engine.schemas.workflow import (
    DraftArticle,
    ExplorationHints,
    LearningPlan,
    ResearchDossier,
    ReviewChecks,
    ReviewIssue,
    ReviewReport,
)
from cognitive_engine.selection.coverage import compute_coverage
from cognitive_engine.selection.policy import (
    attach_scores,
    next_ranked_candidate,
    rank_eligible_candidates,
)
from cognitive_engine.selection.scoring import score_candidate
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.ids import clean_slug, make_article_id, make_run_id, sha256_text
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.logging import run_log_context
from cognitive_engine.utils.text import normalize_keyword
from cognitive_engine.utils.time import local_date_str, utc_now_iso

logger = logging.getLogger(__name__)


class _PipelineAbort(Exception):
    def __init__(self, reason: str, *, awaiting_approval: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.awaiting_approval = awaiting_approval


def _parse_received_at(value: Any) -> datetime | None:
    """Parse a feedback ``received_at`` ISO timestamp into an aware datetime (UTC)."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


class PipelineOutcome(StrictModel):
    run_id: str
    status: RunStatus
    dry_run: bool
    published: bool = False
    skipped_reason: str | None = None
    selected_article_id: str | None = None
    selected_candidate_id: str | None = None
    replan_count: int = 0
    revision_count: int = 0
    failed_stage: str | None = None
    error_summary: str | None = None
    llm_calls: int = 0
    total_tokens: int = 0
    publish_stage_status: StageStatus | None = None


def _redact(text: str, secrets: Sequence[str]) -> str:
    out = text
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "***REDACTED***")
    return out[:600]


_PLAN_CONFLICT_PATTERN = re.compile(
    r"(?:"
    r"teaching[_\s-]?spec|intuition[_\s-]?anchors?|learning[_\s-]?(?:objectives?|plan)|"
    r"core[_\s-]?thesis|plan[_\s-]?amendment|recalibrat\w*|"
    r"derivation_depth|formalism_level|case_complexity|preempt\w*|prerequisites_to_bridge|"
    r"教学规格|教学提示|教学目标|学习目标|学习计划|核心论点|核心命题|教学锚点|直觉锚点|"
    r"认知锚点|锚点|重校准|先修桥"
    r")",
    re.IGNORECASE,
)


def review_requires_plan_recalibration(report: ReviewReport) -> bool:
    """Return whether a content review warrants a fresh compact plan/spec amendment.

    Any critical/major content issue can expose a thesis, learning objective or teaching
    constraint that the current plan still encodes; real reviews described a misleading
    "hourglass" anchor without naming ``teaching_spec``. A fresh compact PlanAmendment is
    cheaper than another full-draft loop over the stale constraints. Minor issues only trigger
    when they explicitly name a plan/spec field or teaching constraint. Pure code hard-gate
    reports are excluded: they describe fixable draft defects, not an evidence interpretation.
    """
    if report.verdict != "revise" or report.code_override_reason == "code_hard_gate_failed":
        return False
    for issue in report.issues:
        if issue.category == "code_hard_gate":
            continue
        if issue.severity in {"critical", "major"}:
            return True
        text = f"{issue.category}\n{issue.description}\n{issue.suggestion}"
        if _PLAN_CONFLICT_PATTERN.search(text):
            return True
    return False


class _RunContext:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class DailyPipeline:
    """Finite DAG runner for Phase 4."""

    def __init__(
        self,
        settings: Settings,
        *,
        public_repo_root: str | Path | None = None,
        private_state_dir: str | Path | None = None,
        client_factory: ClientFactory | None = None,
        embedder: EmbeddingProvider | None = None,
        search_providers: Sequence[Any] | None = None,
        research_http_client: Any = None,
        prompts_dir: str | Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        disciplines_file: Any = None,
        commons_enabled: bool = True,
        checkpoint_sync: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.public_repo_root = Path(public_repo_root or _default_repo_root()).resolve()
        self.public_data_dir = self.public_repo_root / "data"
        raw_private = private_state_dir or settings.private_state.dir
        if not raw_private:
            raise ValueError(
                "private_state_dir must be set (or CE_PRIVATE_STATE_DIR) to run pipeline"
            )
        self.private_state_dir = assert_private_state_outside_public(
            raw_private, self.public_repo_root
        )
        self.run_store = RunStore(self.private_state_dir)
        self.commons_enabled = commons_enabled
        self.checkpoint_sync = checkpoint_sync
        self.client_factory = client_factory
        self._injected_embedder = embedder
        self.search_providers = search_providers
        self.research_http_client = research_http_client
        self.prompts_dir = prompts_dir
        self.sleep = sleep
        # disciplines.yaml is static code-repo config, not a published data artifact.
        self.disciplines_file = disciplines_file or load_disciplines()
        self.taxonomy: Taxonomy = Taxonomy(self.disciplines_file)
        self.budget: BudgetGuard = self._new_budget()

    # ------------------------------------------------------------------ helpers
    def _new_budget(self, ledger=None) -> BudgetGuard:
        return BudgetGuard(
            BudgetLimits.from_settings(self.settings),
            self.settings.llm.pricing,
            ledger=ledger,
        )

    def _secrets_for_redaction(self) -> list[str]:
        vals: list[str] = []
        for s in (self.settings.llm.api_key, self.settings.embedding.api_key):
            if s is not None:
                vals.append(s.get_secret_value())
        for key, v in self.settings._environ.items():
            if ("KEY" in key or "TOKEN" in key or "SECRET" in key) and v and len(v) >= 4:
                vals.append(v)
        return vals

    def _patch_fields(self, run_id: str, **fields: Any) -> Any:
        state = self.run_store.load_run(run_id)
        for k, v in fields.items():
            setattr(state, k, v)
        state.budget = self.budget.ledger.model_copy(deep=True)
        atomic_write_json(self.run_store.run_dir(run_id) / "state.json", state, private=True)
        return state

    def _save_json_artifact(self, run_id: str, name: str, payload: Any, paths: list[str]) -> None:
        rel, _ = self.run_store.save_artifact(run_id, name, payload)
        if rel not in paths:
            paths.append(rel)

    def _artifact_exists(self, run_id: str, name: str) -> bool:
        return (self.run_store.run_dir(run_id) / "artifacts" / name).is_file()

    def _reset_stage_to_pending(self, run_id: str, stage_name: str) -> None:
        st = self.run_store.load_run(run_id).stages[stage_name].status
        if st == StageStatus.PENDING:
            return
        if st in {StageStatus.RUNNING, StageStatus.AWAITING_APPROVAL}:
            self.run_store.transition_stage(run_id, stage_name, StageStatus.FAILED, error="reset")
        self.run_store.transition_stage(run_id, stage_name, StageStatus.PENDING)

    def _start_stage(self, run_id: str, stage_name: str) -> None:
        st = self.run_store.load_run(run_id).stages[stage_name].status
        if st in {
            StageStatus.PENDING,
            StageStatus.FAILED,
            StageStatus.AWAITING_APPROVAL,
        }:
            self.run_store.transition_stage(run_id, stage_name, StageStatus.RUNNING)
        elif st == StageStatus.RUNNING:
            return
        else:
            self._reset_stage_to_pending(run_id, stage_name)
            self.run_store.transition_stage(run_id, stage_name, StageStatus.RUNNING)

    def _outcome_from_state(
        self,
        run_id: str,
        *,
        published: bool = False,
        failed_stage: str | None = None,
        skipped_reason: str | None = None,
    ) -> PipelineOutcome:
        st = self.run_store.load_run(run_id)
        actually_published = st.status == RunStatus.COMPLETED and (
            st.stages["publish"].status == StageStatus.COMPLETED
        )
        return PipelineOutcome(
            run_id=run_id,
            status=st.status,
            dry_run=st.dry_run,
            published=published or actually_published,
            skipped_reason=skipped_reason,
            selected_article_id=st.selected_article_id,
            selected_candidate_id=st.selected_candidate_id,
            replan_count=st.replan_count,
            revision_count=st.revision_count,
            failed_stage=failed_stage,
            error_summary=st.error_summary,
            llm_calls=self.budget.ledger.total_llm_calls,
            total_tokens=self.budget.ledger.total_tokens,
            publish_stage_status=st.stages["publish"].status,
        )

    # --------------------------------------------------------------------- run
    def _feedback_idle_pause_reason(self, target_date: str) -> str | None:
        """Return a skip reason when no feedback has arrived within the idle window.

        为节约成本：连续 N 天（``feedback.pause_after_idle_days``，按站点时区）没有收到
        任何反馈（在线问卷或 CLI 完整反馈记录）时，跳过当天的新文章 run；站点主提交任意
        反馈后，下一次 run 自动恢复。从未有过反馈时不暂停（保证冷启动能写出第一批文章）。
        Dry-run 与 resume 不受影响，便于离线调试和断点续跑。
        """
        idle_days = self.settings.feedback.pause_after_idle_days
        if not idle_days:
            return None
        try:
            tz = ZoneInfo(self.settings.runtime.timezone)
        except ZoneInfoNotFoundError:
            tz = UTC
        store = FeedbackStore(self.private_state_dir, self.public_repo_root)
        latest: datetime | None = None
        for directory in (store.feedback_dir / "surveys", store.records_dir):
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                try:
                    received = read_json(path).get("received_at")
                except Exception:  # noqa: BLE001
                    continue
                moment = _parse_received_at(received)
                if moment is None:
                    continue
                local = moment.astimezone(tz)
                if latest is None or local > latest:
                    latest = local
        if latest is None:
            return None
        try:
            target = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            return None
        if (target - latest.date()).days >= idle_days:
            return f"feedback_idle_pause:last={latest.strftime('%Y-%m-%d')}"
        return None

    def run(
        self,
        *,
        target_date: str | None = None,
        dry_run: bool = True,
        resume_run_id: str | None = None,
        from_stage: str | None = None,
    ) -> PipelineOutcome:
        target_date = target_date or local_date_str(None, self.settings.runtime.timezone)
        article_store = ArticleStore(self.public_data_dir)

        if resume_run_id is None and not dry_run:
            pause_reason = self._feedback_idle_pause_reason(target_date)
            if pause_reason:
                self.budget = self._new_budget()
                run_id = make_run_id()
                self.run_store.create_run(
                    run_id=run_id,
                    target_date=target_date,
                    dry_run=dry_run,
                    live_llm=self.client_factory is None,
                )
                self.run_store.transition_run(run_id, RunStatus.SKIPPED, current_stage="publish")
                self._patch_fields(run_id)
                logger.warning("pipeline run skipped run_id=%s reason=%s", run_id, pause_reason)
                return self._outcome_from_state(run_id, skipped_reason=pause_reason)

        if resume_run_id is None and not dry_run and target_date in article_store.published_dates():
            self.budget = self._new_budget()
            run_id = make_run_id()
            self.run_store.create_run(
                run_id=run_id,
                target_date=target_date,
                dry_run=dry_run,
                live_llm=self.client_factory is None,
            )
            self.run_store.transition_run(run_id, RunStatus.SKIPPED, current_stage="publish")
            self._patch_fields(run_id)
            return self._outcome_from_state(run_id, skipped_reason="already_published_for_date")

        if resume_run_id is None:
            self.budget = self._new_budget()
            run_id = make_run_id()
            self.run_store.create_run(
                run_id=run_id,
                target_date=target_date,
                dry_run=dry_run,
                live_llm=self.client_factory is None,
            )
            start_idx = 0
            stages_to_reset = list(DAILY_STAGE_NAMES)
        else:
            run_id = resume_run_id
            existing = self.run_store.load_run(run_id)
            target_date = existing.target_date
            self.budget = self._new_budget(existing.budget.model_copy(deep=True))
            if existing.status in {RunStatus.COMPLETED, RunStatus.SKIPPED}:
                raise StateTransitionError(
                    f"Cannot resume a run in terminal status {existing.status.value}; "
                    "start a new run instead"
                )
            if from_stage is not None:
                if from_stage not in DAILY_STAGE_NAMES:
                    raise ValueError(f"Unknown from_stage: {from_stage!r}")
                start_idx = DAILY_STAGE_NAMES.index(from_stage)
                stages_to_reset = list(DAILY_STAGE_NAMES[start_idx:])
            else:
                first_open = 0
                for idx, name in enumerate(DAILY_STAGE_NAMES):
                    st = existing.stages[name].status
                    if name == "publish" and st == StageStatus.SKIPPED:
                        continue
                    if st != StageStatus.COMPLETED:
                        first_open = idx
                        break
                else:
                    first_open = DAILY_STAGE_NAMES.index("publish")
                start_idx = first_open
                stages_to_reset = list(DAILY_STAGE_NAMES[start_idx:])

            if from_stage is not None:
                # An explicit restart must not restore superseded replies on a later resume.
                directory = self.run_store.run_dir(run_id) / "agent_checkpoints"
                for path in directory.glob("*.json"):
                    if read_json(path).get("pipeline_stage") in stages_to_reset:
                        path.unlink()
                self._patch_fields(run_id, current_agent=None)

            for name in stages_to_reset:
                self._reset_stage_to_pending(run_id, name)

        cur_status = self.run_store.load_run(run_id).status
        if cur_status in {
            RunStatus.PENDING,
            RunStatus.FAILED,
            RunStatus.AWAITING_APPROVAL,
        }:
            self.run_store.transition_run(run_id, RunStatus.RUNNING)
        self._patch_fields(run_id)

        current_stage_name = DAILY_STAGE_NAMES[start_idx]
        with self._open_context(run_id) as ctx:
            logger.info(
                "pipeline run start run_id=%s target_date=%s dry_run=%s resume=%s from_stage=%s",
                run_id,
                target_date,
                dry_run,
                resume_run_id is not None,
                from_stage,
            )
            handlers = self._stage_handlers(ctx)
            try:
                for idx in range(start_idx, len(DAILY_STAGE_NAMES)):
                    name = DAILY_STAGE_NAMES[idx]
                    current_stage_name = name
                    persisted = self.run_store.load_run(run_id).stages[name].status
                    if persisted in {StageStatus.COMPLETED, StageStatus.SKIPPED}:
                        continue
                    self._start_stage(run_id, name)
                    paths: list[str] = []
                    logger.info("pipeline stage start run_id=%s stage=%s", run_id, name)
                    try:
                        handlers[name](ctx, paths)
                    finally:
                        # Successful calls in this stage survive a later failure or resume.
                        self._remember_article_credits(ctx)
                    st_after = self.run_store.load_run(run_id).stages[name].status
                    if st_after == StageStatus.RUNNING:
                        self.run_store.transition_stage(
                            run_id,
                            name,
                            StageStatus.COMPLETED,
                            artifact_paths=paths,
                        )
                    self._patch_fields(run_id)
                    logger.info(
                        "pipeline stage end run_id=%s stage=%s status=%s artifacts=%d",
                        run_id,
                        name,
                        self.run_store.load_run(run_id).stages[name].status.value,
                        len(paths),
                    )
                logger.info("pipeline stage loop complete run_id=%s", run_id)
            except _PipelineAbort as abort:
                logger.warning(
                    "pipeline stage abort run_id=%s stage=%s awaiting_approval=%s reason=%s",
                    run_id,
                    current_stage_name,
                    abort.awaiting_approval,
                    abort.reason[:300],
                )
                self._patch_fields(run_id)
                st_now = self.run_store.load_run(run_id).stages[current_stage_name].status
                if abort.awaiting_approval:
                    if st_now == StageStatus.RUNNING:
                        self.run_store.transition_stage(
                            run_id, current_stage_name, StageStatus.AWAITING_APPROVAL
                        )
                    self.run_store.transition_run(
                        run_id,
                        RunStatus.AWAITING_APPROVAL,
                        current_stage=current_stage_name,
                    )
                    self._patch_fields(run_id)
                    logger.info(
                        "pipeline run end run_id=%s status=%s",
                        run_id,
                        self.run_store.load_run(run_id).status.value,
                    )
                    return self._outcome_from_state(run_id)
                if st_now == StageStatus.RUNNING:
                    self.run_store.transition_stage(
                        run_id,
                        current_stage_name,
                        StageStatus.FAILED,
                        error=abort.reason[:300],
                    )
                self.run_store.transition_run(
                    run_id,
                    RunStatus.FAILED,
                    current_stage=current_stage_name,
                    error_summary=abort.reason[:600],
                )
                self._patch_fields(run_id)
                logger.info(
                    "pipeline run end run_id=%s status=%s",
                    run_id,
                    self.run_store.load_run(run_id).status.value,
                )
                return self._outcome_from_state(run_id, failed_stage=current_stage_name)
            except Exception as exc:  # noqa: BLE001
                redacted = _redact(f"{type(exc).__name__}: {exc}", self._secrets_for_redaction())
                logger.error(
                    "pipeline stage failed run_id=%s stage=%s error=%s",
                    run_id,
                    current_stage_name,
                    redacted,
                )
                self._patch_fields(run_id)
                st_now = self.run_store.load_run(run_id).stages[current_stage_name].status
                if st_now == StageStatus.RUNNING:
                    self.run_store.transition_stage(
                        run_id, current_stage_name, StageStatus.FAILED, error=redacted[:300]
                    )
                run_status = self.run_store.load_run(run_id).status
                if run_status == RunStatus.RUNNING:
                    self.run_store.transition_run(
                        run_id,
                        RunStatus.FAILED,
                        current_stage=current_stage_name,
                        error_summary=redacted,
                    )
                self._patch_fields(run_id)
                logger.info(
                    "pipeline run end run_id=%s status=%s",
                    run_id,
                    self.run_store.load_run(run_id).status.value,
                )
                return self._outcome_from_state(run_id, failed_stage=current_stage_name)

            if self.run_store.load_run(run_id).status == RunStatus.RUNNING:
                self.run_store.transition_run(run_id, RunStatus.COMPLETED, current_stage=None)
            self._patch_fields(run_id)
            logger.info(
                "pipeline run end run_id=%s status=%s",
                run_id,
                self.run_store.load_run(run_id).status.value,
            )
            return self._outcome_from_state(run_id)

    def resume(
        self,
        run_id: str,
        *,
        from_stage: str | None = None,
        dry_run: bool | None = None,
    ) -> PipelineOutcome:
        state = self.run_store.load_run(run_id)
        _ = dry_run
        return self.run(resume_run_id=run_id, from_stage=from_stage, dry_run=state.dry_run)

    # ---------------------------------------------------------- run context CM
    @contextmanager
    def _open_context(self, run_id: str):
        s = self.settings
        kb_store = KnowledgeStore(self.public_data_dir)
        art_store = ArticleStore(self.public_data_dir)
        tmpdir = Path(tempfile.mkdtemp(prefix="ce_p4_staging_"))
        index: EmbeddingIndex | None = None
        owned_embedder: Any = None
        agents: list[Any] = []
        log_stack = ExitStack()
        try:
            concepts = kb_store.load_concepts()
            theories = kb_store.load_theories()
            keywords = kb_store.load_keywords()
            recent_articles = [
                art_store.load_article(aid) for aid in art_store.list_article_ids_on_disk()
            ]
            profile_store = FeedbackStore(
                self.private_state_dir, self.public_repo_root
            ).load_profiles(s.feedback)
            learner_context = load_learner_context(self.private_state_dir)

            embedder = self._injected_embedder
            if embedder is None:
                embedder = OpenAICompatibleEmbeddingProvider(s.embedding, sleep=self.sleep)
                owned_embedder = embedder

            idx_dir = tmpdir / "embeddings"
            self._seed_staging_index(self.public_data_dir, idx_dir, embedder)
            index = EmbeddingIndex(
                idx_dir,
                model=embedder.model_name,
                dim=embedder.dim,
                provider=s.embedding.provider,
            )
            retrieval = RetrievalService(index, embedder, settings=s.candidates)
            retrieval.sync_articles(recent_articles)
            retrieval.sync_concepts(concepts.concepts.values())

            coverage = compute_coverage(
                recent_articles, self.taxonomy, recent_window=s.runtime.recent_window
            )
            recent_summaries = [ArticleSummary.from_article(a) for a in recent_articles]

            common = {
                "client_factory": self.client_factory,
                "prompts_dir": self.prompts_dir,
                "sleep": self.sleep,
            }
            explorer = ExplorerAgent(s, self.budget, taxonomy=self.taxonomy, **common)
            planner = PlannerAgent(s, self.budget, **common)
            zpd = ZPDAssessorAgent(s, self.budget, **common)
            researcher = ResearcherAgent(
                s,
                self.budget,
                search_providers=self.search_providers,
                http_client=self.research_http_client,
                **common,
            )
            writer = WriterAgent(s, self.budget, **common)
            reviewer = ReviewerAgent(s, self.budget, **common)
            updater = KnowledgeUpdaterAgent(s, self.budget, **common)
            agents = [explorer, planner, zpd, researcher, writer, reviewer, updater]

            ctx = _RunContext(
                run_id=run_id,
                target_date=self.run_store.load_run(run_id).target_date,
                taxonomy=self.taxonomy,
                concepts=concepts,
                theories=theories,
                keywords=keywords,
                recent_articles=recent_articles,
                recent_summaries=recent_summaries,
                coverage=coverage,
                profile_store=profile_store,
                learner_context=learner_context,
                retrieval=retrieval,
                art_store=art_store,
                embedder=embedder,
                explorer=explorer,
                planner=planner,
                zpd=zpd,
                researcher=researcher,
                writer=writer,
                reviewer=reviewer,
                updater=updater,
            )
            ctx.context_counter = 0
            ctx.run_dir = self.run_store.run_dir(run_id)
            guard = PrivacyGuard(self._secrets_for_redaction())
            guard.register_private_path(self.private_state_dir)
            log_stack.enter_context(run_log_context(ctx.run_dir / "engine.log", guard=guard))
            raw_output_dir = ctx.run_dir / "llm_raw"
            raw_output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            for ag in agents:
                ag.raw_output_dir = raw_output_dir

            def _sink(stage_key: str, payload: Mapping[str, Any]) -> None:
                ctx.context_counter += 1
                if not s.runtime.save_full_contexts:
                    return
                raw = context_to_json(payload)
                if stage_key != "zpd" and '"profile_summary"' in raw:
                    raise SchemaValidationError(
                        f"Profile payload leaked into non-ZPD context {stage_key}"
                    )
                fname = f"contexts/{stage_key}_{ctx.context_counter:02d}.json"
                path = ctx.run_dir / fname
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(path, dict(payload), private=True)

            # Only replay previous attempts. Equal requests in the same attempt
            # (e.g. successive review rounds) must still reach the model.
            previous = {p.stem for p in (ctx.run_dir / "agent_checkpoints").glob("*.json")}

            def _restore(key: str) -> dict[str, Any] | None:
                if key not in previous:
                    return None
                previous.remove(key)
                cached = self.run_store.load_agent_checkpoint(run_id, key)
                stage = self.run_store.load_run(run_id).current_stage
                if cached and cached.get("pipeline_stage") == stage:
                    return cached
                return None

            def _save(key: str, value: dict[str, Any]) -> None:
                value["pipeline_stage"] = self.run_store.load_run(run_id).current_stage
                self.run_store.save_agent_checkpoint(run_id, key, value, budget=self.budget.ledger)
                if self.checkpoint_sync is not None:
                    self.checkpoint_sync(run_id)

            for ag in agents:
                ag.context_sink = _sink
                ag.checkpoint_load = _restore
                ag.checkpoint_save = _save
            yield ctx
        finally:
            log_stack.close()
            for ag in agents:
                ag.close()
            if index is not None:
                index.close()
            if owned_embedder is not None:
                close_fn = getattr(owned_embedder, "close", None)
                if close_fn is not None:
                    close_fn()
            shutil.rmtree(tmpdir, ignore_errors=True)

    @staticmethod
    def _seed_staging_index(
        public_data_dir: Path, idx_dir: Path, embedder: EmbeddingProvider
    ) -> None:
        src_dir = public_data_dir / "embeddings"
        manifest = src_dir / "manifest.json"
        if not manifest.is_file():
            return
        try:
            data = read_json(manifest)
            model = data.get("model") if isinstance(data, dict) else None
            dim = data.get("dim") if isinstance(data, dict) else None
            if model != embedder.model_name or int(dim or 0) != int(embedder.dim):
                return
            idx_dir.mkdir(parents=True, exist_ok=True)
            for f in src_dir.iterdir():
                if f.is_file() and (
                    f.name.endswith(".sqlite")
                    or f.name.endswith(".faiss")
                    or f.name == "manifest.json"
                ):
                    shutil.copy2(f, idx_dir / f.name)
        except Exception:  # noqa: BLE001
            if idx_dir.exists():
                shutil.rmtree(idx_dir, ignore_errors=True)

    # ------------------------------------------------------ context utilities
    def _anchor_concepts(self, ctx: _RunContext) -> list[Any]:
        items = sorted(ctx.concepts.concepts.values(), key=lambda c: c.canonical_name)
        return items[:15]

    def _zpd_bundle(self, run_id: str) -> dict[str, Any]:
        if not self._artifact_exists(run_id, "zpd_bundle.json"):
            return {}
        return self.run_store.load_artifact(run_id, "zpd_bundle.json")

    def _spec_for_candidate(
        self, ctx: _RunContext, cand: TopicCandidate
    ) -> tuple[TeachingSpec, ZPDReport | None]:
        bundle = self._zpd_bundle(ctx.run_id)
        entry = bundle.get(cand.candidate_id)
        if entry is not None:
            return (
                TeachingSpec.model_validate(entry["teaching_spec"]),
                ZPDReport.model_validate(entry["zpd_report"]),
            )
        # Deterministic fallback (no extra LLM call -> respects zpd stage ceiling).
        sig = signal_ratios_from_store(
            ctx.profile_store,
            cand.primary_discipline_id,
            recent_window=self.settings.feedback.recent_signal_window,
        )
        report = ZPDReport(
            in_zpd=True,
            rationale="Code fallback scaffold for non-prefetched eligible candidate.",
            new_concept_budget=5,
            teaching_dimensions=TeachingDimensions(
                concept_intro_rate=2,
                prereq_explanation_depth=2,
                derivation_depth=3,
                formalism_level=2,
                case_complexity=3,
                interdisciplinary_extension_depth=2,
            ),
        )
        hints = difficulty_hints_for(ctx.learner_context, cand.discipline_ids)
        return (
            build_teaching_spec(
                report, signals=sig, settings=self.settings.feedback, learner_hints=hints
            ),
            report,
        )

    def _load_plan_doc(self, run_id: str) -> dict[str, Any]:
        return self.run_store.load_artifact(run_id, "selection_plan.json")

    # ------------------------------------------------------------- stage table
    def _stage_handlers(self, ctx: _RunContext) -> dict[str, Callable]:
        return {
            "explore": self._h_explore,
            "candidates": self._h_candidates,
            "score": self._h_score,
            "dedup": self._h_dedup,
            "zpd": self._h_zpd,
            "select_plan": self._h_select_plan,
            "research": self._h_research,
            "write_review": self._h_write_review,
            "knowledge_update": self._h_knowledge_update,
            "publish": self._h_publish,
        }

    # 1 ---------------------------------------------------------------- explore
    def _h_explore(self, ctx: _RunContext, paths: list[str]) -> None:
        hints = ctx.explorer.propose_exploration_hints(
            coverage=ctx.coverage,
            recent_articles=ctx.recent_summaries,
            anchor_concepts=self._anchor_concepts(ctx),
        )
        self._save_json_artifact(ctx.run_id, "explore_hints.json", hints, paths)

    # 2 ------------------------------------------------------------- candidates
    def _h_candidates(self, ctx: _RunContext, paths: list[str]) -> None:
        hints = ExplorationHints.model_validate(
            self.run_store.load_artifact(ctx.run_id, "explore_hints.json")
        )
        cands = ctx.explorer.generate_candidates(
            run_id=ctx.run_id,
            coverage=ctx.coverage,
            recent_articles=ctx.recent_summaries,
            anchor_concepts=self._anchor_concepts(ctx),
            hints=hints,
        )
        self._save_json_artifact(
            ctx.run_id,
            "candidates.json",
            {"candidates": [c.model_dump(mode="json") for c in cands]},
            paths,
        )

    def _score_candidates(
        self, ctx: _RunContext, cands: Sequence[TopicCandidate]
    ) -> list[TopicCandidate]:
        breakdowns = {}
        for c in cands:
            sem = ctx.retrieval.max_topic_semantic_similarity(f"{c.title}\n{c.topic_description}")
            breakdowns[c.candidate_id] = score_candidate(
                c,
                ctx.coverage,
                ctx.taxonomy.target_shares(),
                semantic_max_similarity=sem,
                settings=self.settings.selection,
            )
        return attach_scores(cands, breakdowns)

    # 3 ------------------------------------------------------------------ score
    def _h_score(self, ctx: _RunContext, paths: list[str]) -> None:
        raw = self.run_store.load_artifact(ctx.run_id, "candidates.json")["candidates"]
        cands = [TopicCandidate.model_validate(d) for d in raw]
        # Reserve 1 value_assess call for potential replan; batch size <=15 so 1 call suffices.
        n_assess = min(15, max(1, self.settings.candidates.dedup_max_judge))
        assessed = ctx.planner.assess_candidates(cands[:n_assess])
        scored = self._score_candidates(ctx, assessed)
        self._save_json_artifact(
            ctx.run_id,
            "scored_candidates.json",
            {"candidates": [c.model_dump(mode="json") for c in scored]},
            paths,
        )

    def _judge_top(
        self, ctx: _RunContext, cands: Sequence[TopicCandidate]
    ) -> tuple[list[TopicCandidate], list[TopicCandidate]]:
        top_n = min(15, self.settings.candidates.dedup_max_judge, len(cands))
        top = list(cands[:top_n])
        packets = [
            ctx.retrieval.recall_for_candidate(
                candidate_id=c.candidate_id,
                title=c.title,
                description=c.topic_description,
            )
            for c in top
        ]
        articles_by_id = {a.article_id: a for a in ctx.recent_summaries}
        decisions = ctx.planner.judge_duplicates(
            list(zip(top, packets, strict=True)),
            articles_by_id=articles_by_id,
            concepts_by_id=ctx.concepts.concepts,
        )
        processed = apply_dedup_decisions(
            top,
            decisions,
            {p.candidate_id: p.recalled_article_ids for p in packets},
            allow_new_case_only=self.settings.selection.allow_new_case_only,
        )
        return processed, rank_eligible_candidates(processed)

    # 4 ------------------------------------------------------------------ dedup
    def _h_dedup(self, ctx: _RunContext, paths: list[str]) -> None:
        raw = self.run_store.load_artifact(ctx.run_id, "scored_candidates.json")["candidates"]
        scored = [TopicCandidate.model_validate(d) for d in raw]
        processed, eligible = self._judge_top(ctx, scored)

        st = self.run_store.load_run(ctx.run_id)
        if not eligible and st.replan_count < self.settings.planner.max_replan:
            self._patch_fields(ctx.run_id, replan_count=st.replan_count + 1)
            hints = ExplorationHints.model_validate(
                self.run_store.load_artifact(ctx.run_id, "explore_hints.json")
            )
            fresh = ctx.explorer.generate_candidates(
                run_id=ctx.run_id,
                coverage=ctx.coverage,
                recent_articles=ctx.recent_summaries,
                anchor_concepts=self._anchor_concepts(ctx),
                hints=hints,
                avoid_titles=[c.title for c in scored],
                allow_supplement=False,
            )
            n_assess = min(15, max(1, self.settings.candidates.dedup_max_judge))
            assessed = ctx.planner.assess_candidates(fresh[:n_assess])
            scored_fresh = self._score_candidates(ctx, assessed)
            proc_fresh, elig_fresh = self._judge_top(ctx, scored_fresh)
            self._save_json_artifact(
                ctx.run_id,
                "dedup_replan.json",
                {"candidates": [c.model_dump(mode="json") for c in scored_fresh]},
                paths,
            )
            by_id = {c.candidate_id: c for c in processed}
            by_id.update({c.candidate_id: c for c in proc_fresh})
            processed = list(by_id.values())
            eligible = elig_fresh

        self._save_json_artifact(
            ctx.run_id,
            "dedup_candidates.json",
            {"candidates": [c.model_dump(mode="json") for c in processed]},
            paths,
        )
        self._save_json_artifact(
            ctx.run_id,
            "dedup_eligible.json",
            {"candidates": [c.model_dump(mode="json") for c in eligible]},
            paths,
        )
        if not eligible:
            raise _PipelineAbort("no_eligible_candidates_after_dedup_and_replan")

    # 5 -------------------------------------------------------------------- zpd
    def _h_zpd(self, ctx: _RunContext, paths: list[str]) -> None:
        eligible_raw = self.run_store.load_artifact(ctx.run_id, "dedup_eligible.json")["candidates"]
        eligible = [TopicCandidate.model_validate(d) for d in eligible_raw]
        max_k = min(
            self.settings.candidates.zpd_top_k, self.budget.stage_limit("zpd"), len(eligible)
        )
        bundle: dict[str, Any] = {}
        diagnostics: dict[str, Any] = {
            "eligible_count": len(eligible),
            "requested_top_k": max_k,
            "attempted": [],
            "skipped": [],
        }
        for cand in eligible[:max_k]:
            if self.budget.stage_calls("zpd") >= self.budget.stage_limit("zpd"):
                diagnostics["skipped"].append(
                    {"candidate_id": cand.candidate_id, "reason": "stage_call_ceiling_reached"}
                )
                continue
            signals = [
                signal_ratios_from_store(
                    ctx.profile_store,
                    d,
                    recent_window=self.settings.feedback.recent_signal_window,
                )
                for d in cand.discipline_ids
            ]
            qtext = f"{cand.title} {cand.topic_description}"
            concept_hits, _ = ctx.retrieval.recall_zpd_anchors(qtext)
            seed_ids = [h.entity_id for h in concept_hits if h.entity_id in ctx.concepts.concepts]
            anchors = [ctx.concepts.concepts[cid] for cid in seed_ids[:12]]
            subgraph = (
                related_subgraph(ctx.concepts, seed_ids[:5], max_nodes=30)
                if seed_ids
                else {c.concept_id: c for c in self._anchor_concepts(ctx)}
            )
            # ZPD enrichment is deliberately optional: every candidate already has a
            # deterministic TeachingSpec fallback. A format repair that consumes the small
            # 3-call stage clock, or an invalid reply after its bounded correction attempt,
            # must not discard an otherwise valid topic. Hard token/cost/total-call ceilings
            # do not carry ``stage`` and still propagate immediately.
            try:
                report, spec = ctx.zpd.assess(
                    cand,
                    signals=signals,
                    anchor_concepts=anchors,
                    subgraph_nodes=subgraph,
                    already_exposed_names=[c.canonical_name for c in anchors],
                    learner_context=ctx.learner_context,
                )
            except BudgetExceededError as exc:
                if exc.stage != "zpd":
                    raise
                diagnostics["skipped"].append(
                    {"candidate_id": cand.candidate_id, "reason": "stage_call_ceiling_reached"}
                )
                continue
            except SchemaValidationError as exc:
                diagnostics["skipped"].append(
                    {
                        "candidate_id": cand.candidate_id,
                        "reason": "zpd_schema_invalid_after_bounded_correction",
                        "detail": str(exc)[:240],
                    }
                )
                continue
            except RetryableError as exc:
                # Provider timeouts/rate limits after bounded retries must not discard
                # an otherwise valid run for an optional enrichment stage.
                diagnostics["skipped"].append(
                    {
                        "candidate_id": cand.candidate_id,
                        "reason": "zpd_provider_unavailable_after_retries",
                        "detail": str(exc)[:240],
                    }
                )
                continue
            bundle[cand.candidate_id] = {
                "zpd_report": report.model_dump(mode="json"),
                "teaching_spec": spec.model_dump(mode="json"),
            }
            diagnostics["attempted"].append(cand.candidate_id)
        self._save_json_artifact(ctx.run_id, "zpd_bundle.json", bundle, paths)
        self._save_json_artifact(ctx.run_id, "zpd_diagnostics.json", diagnostics, paths)

    # 6 ------------------------------------------------------------- select_plan
    def _write_selection_plan(
        self,
        ctx: _RunContext,
        cand: TopicCandidate,
        attempted_ids: Sequence[str],
        paths: list[str],
    ) -> dict[str, Any]:
        ts, zpd_report = self._spec_for_candidate(ctx, cand)
        lp = ctx.planner.build_learning_plan(
            cand,
            exploration_score=cand.exploration_score or 0.0,
            teaching_spec=ts,
            zpd_report=zpd_report,
            survey=survey_summary(ctx.learner_context, cand.discipline_ids),
        )
        public_ids = ctx.art_store.list_article_ids_on_disk()
        article_id = make_article_id(
            ctx.target_date, cand.slug_hint, cand.title, existing_ids=public_ids
        )
        att = list(dict.fromkeys(list(attempted_ids) + [cand.candidate_id]))
        doc = {
            "candidate": cand.model_dump(mode="json"),
            "learning_plan": lp.model_dump(mode="json"),
            "teaching_spec": ts.model_dump(mode="json"),
            "zpd_report": zpd_report.model_dump(mode="json") if zpd_report else None,
            "article_id": article_id,
            "attempted_candidate_ids": att,
        }
        self._save_json_artifact(ctx.run_id, "selection_plan.json", doc, paths)
        self._patch_fields(ctx.run_id, selected_candidate_id=cand.candidate_id)
        return doc

    def _h_select_plan(self, ctx: _RunContext, paths: list[str]) -> None:
        eligible_raw = self.run_store.load_artifact(ctx.run_id, "dedup_eligible.json")["candidates"]
        eligible = [TopicCandidate.model_validate(d) for d in eligible_raw]
        cand = next_ranked_candidate(eligible)
        if cand is None:
            raise _PipelineAbort("no_candidate_available_for_selection")
        self._write_selection_plan(ctx, cand, [], paths)

    # 7 --------------------------------------------------------------- research
    def _h_research(self, ctx: _RunContext, paths: list[str]) -> None:
        eligible_raw = self.run_store.load_artifact(ctx.run_id, "dedup_eligible.json")["candidates"]
        eligible = [TopicCandidate.model_validate(d) for d in eligible_raw]

        for _attempt in range(self.settings.planner.max_replan + 2):
            doc = self._load_plan_doc(ctx.run_id)
            cand = TopicCandidate.model_validate(doc["candidate"])
            lp = LearningPlan.model_validate(doc["learning_plan"])
            focus = survey_summary(ctx.learner_context, cand.discipline_ids).get(
                "teaching_focus", []
            )
            rp = ctx.researcher.plan_research(cand, lp, focus=focus)
            materials = ctx.researcher.collect_materials(rp)
            self._save_json_artifact(ctx.run_id, "research_plan.json", rp, paths)
            self._save_json_artifact(ctx.run_id, "research_materials.json", materials, paths)

            if materials.sufficient:
                dossier = ctx.researcher.synthesize(cand, lp, rp, materials)
                self._save_json_artifact(ctx.run_id, "research_dossier.json", dossier, paths)
                return

            # Insufficient verified sources: NEVER call synthesize LLM; bounded replan.
            st = self.run_store.load_run(ctx.run_id)
            attempted = list(doc.get("attempted_candidate_ids", []))
            if cand.candidate_id not in attempted:
                attempted.append(cand.candidate_id)
            if st.replan_count >= self.settings.planner.max_replan:
                raise _PipelineAbort(
                    f"research_sources_insufficient ({materials.shortfall_reason})"
                )
            next_cand = next_ranked_candidate(eligible, excluded_ids=attempted)
            if next_cand is None:
                raise _PipelineAbort(
                    f"research_sources_insufficient_no_next_candidate "
                    f"({materials.shortfall_reason})"
                )
            self._patch_fields(ctx.run_id, replan_count=st.replan_count + 1)
            self._write_selection_plan(ctx, next_cand, attempted, paths)

        raise _PipelineAbort("research_stage_loop_guard_exceeded")

    # 8 ------------------------------------------------------------ write_review
    def _hard_gate_report(self, issues: list[str]) -> ReviewReport:
        return ReviewReport(
            verdict="revise",
            checks=ReviewChecks(**{k: True for k in ReviewChecks.model_fields}),
            literature_review_tendency="none",
            issues=[
                ReviewIssue(
                    severity="major",
                    category="code_hard_gate",
                    description=i[:300],
                    suggestion="严格按系统硬门禁规则修正对应字段。",
                )
                for i in issues[:10]
            ],
            summary="纯代码硬门禁未通过，不消耗 Reviewer LLM 调用直接退回修订。",
            code_override_reason="code_hard_gate_failed",
        )

    def _apply_revised_plan(
        self,
        ctx: _RunContext,
        doc: dict[str, Any],
        draft: DraftArticle,
        paths: list[str],
    ) -> tuple[LearningPlan, TeachingSpec]:
        """Persist Writer-authored plan/spec amendments before the next review.

        The initial plan is created before research evidence exists. If the dossier/review shows
        that its thesis or teaching constraints assert more than the sources support, the Writer
        can replace the plan and spec together with the draft; Reviewer and downstream article
        construction must see the amended plan, not the stale pre-research one.
        """
        changed = False
        if draft.revised_learning_plan is not None:
            doc["learning_plan"] = draft.revised_learning_plan.model_dump(mode="json")
            changed = True
        if draft.revised_teaching_spec is not None:
            doc["teaching_spec"] = draft.revised_teaching_spec.model_dump(mode="json")
            changed = True
        if changed:
            doc["plan_evidence_calibrated"] = True
            self._save_json_artifact(ctx.run_id, "selection_plan.json", doc, paths)
        return (
            LearningPlan.model_validate(doc["learning_plan"]),
            TeachingSpec.model_validate(doc["teaching_spec"]),
        )

    def _maybe_recalibrate_plan(
        self,
        ctx: _RunContext,
        doc: dict[str, Any],
        *,
        candidate: TopicCandidate,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        current_draft: DraftArticle,
        review_report: ReviewReport,
        paths: list[str],
        force: bool = False,
    ) -> tuple[LearningPlan, TeachingSpec]:
        """Replace the plan/spec when evidence or a fresh review conflicts with it.

        The initial plan must be written before research. Optional plan fields on the huge
        DraftArticle are not reliable enough (a real writer returned both as null while
        retaining the stale thesis). Use a small PlanAmendment before the first revision.
        Even after calibration, a later review can uncover a new conflict in the teaching
        spec; ``force`` then asks for another compact amendment instead of looping Writer and
        Reviewer over the stale constraints. Persist every amendment so all later stages use
        the current plan/spec.
        """
        if doc.get("plan_evidence_calibrated") and not force:
            return learning_plan, teaching_spec
        amendment = ctx.writer.recalibrate_plan(
            candidate,
            article_id=doc["article_id"],
            learning_plan=learning_plan,
            teaching_spec=teaching_spec,
            dossier=dossier,
            allowed_sources=allowed_sources,
            current_draft=current_draft,
            review_report=review_report,
            learner_context=ctx.learner_context,
        )
        doc["learning_plan"] = amendment.learning_plan.model_dump(mode="json")
        doc["teaching_spec"] = amendment.teaching_spec.model_dump(mode="json")
        doc["plan_evidence_calibrated"] = True
        self._save_json_artifact(ctx.run_id, "selection_plan.json", doc, paths)
        return amendment.learning_plan, amendment.teaching_spec

    def _h_write_review(self, ctx: _RunContext, paths: list[str]) -> None:
        doc = self._load_plan_doc(ctx.run_id)
        cand = TopicCandidate.model_validate(doc["candidate"])
        lp = LearningPlan.model_validate(doc["learning_plan"])
        ts = TeachingSpec.model_validate(doc["teaching_spec"])
        article_id = doc["article_id"]
        dossier = ResearchDossier.model_validate(
            self.run_store.load_artifact(ctx.run_id, "research_dossier.json")
        )
        materials = self.run_store.load_artifact(ctx.run_id, "research_materials.json")
        rm = ResearchMaterials.model_validate(materials)
        allowed_sources = rm.review_sources_payload()
        allowed_ids = [s.source_id for s in rm.sources]
        forbidden = [
            str(self.private_state_dir),
            self.settings._environ.get("WIKIMEDIA_KEY", ""),
            self.settings._environ.get("WIKIMEDIA_SECRET", ""),
        ]

        st = self.run_store.load_run(ctx.run_id)
        draft: DraftArticle | None = None
        pending_report: ReviewReport | None = None
        if st.revision_count > 0:
            try:
                draft = DraftArticle.model_validate(
                    self.run_store.load_artifact(ctx.run_id, "draft_current.json")
                )
                pending_report = ReviewReport.model_validate(
                    self.run_store.load_artifact(ctx.run_id, "review_report.json")
                )
            except FileNotFoundError:
                draft = None
                pending_report = None
        if draft is None:
            draft = ctx.writer.write(
                cand,
                article_id=article_id,
                learning_plan=lp,
                teaching_spec=ts,
                dossier=dossier,
                allowed_sources=allowed_sources,
                learner_context=ctx.learner_context,
            )
            lp, ts = self._apply_revised_plan(ctx, doc, draft, paths)
        elif pending_report is not None and pending_report.verdict == "pass":
            self._save_json_artifact(ctx.run_id, "draft_final.json", draft, paths)
            return
        elif pending_report is not None:
            # Resume the failed revision loop from the saved draft + actionable review instead
            # of discarding both and spending calls on another first draft.
            if st.revision_count >= self.settings.review.max_revision_rounds:
                # A pre-cap run may have already completed its last revision. Accept it
                # directly instead of asking a reviewer for one more round.
                self._save_json_artifact(ctx.run_id, "draft_current.json", draft, paths)
                self._save_json_artifact(ctx.run_id, "draft_final.json", draft, paths)
                return
            lp, ts = self._maybe_recalibrate_plan(
                ctx,
                doc,
                candidate=cand,
                learning_plan=lp,
                teaching_spec=ts,
                dossier=dossier,
                allowed_sources=allowed_sources,
                current_draft=draft,
                review_report=pending_report,
                paths=paths,
                force=review_requires_plan_recalibration(pending_report),
            )
            self._patch_fields(ctx.run_id, revision_count=st.revision_count + 1)
            draft = ctx.writer.revise(
                cand,
                article_id=article_id,
                learning_plan=lp,
                teaching_spec=ts,
                dossier=dossier,
                allowed_sources=allowed_sources,
                current_draft=draft,
                review_report=pending_report,
                learner_context=ctx.learner_context,
            )
            lp, ts = self._apply_revised_plan(ctx, doc, draft, paths)

        while True:
            self._save_json_artifact(ctx.run_id, "draft_current.json", draft, paths)
            hard_issues = check_draft_hard_gates(
                draft,
                allowed_source_ids=allowed_ids,
                review_settings=self.settings.review,
                forbidden_substrings=forbidden,
            )
            if hard_issues:
                report = self._hard_gate_report(hard_issues)
            else:
                report = ctx.reviewer.review(
                    draft,
                    learning_plan=lp,
                    teaching_spec=ts,
                    dossier=dossier,
                    allowed_sources=allowed_sources,
                    focus=survey_summary(ctx.learner_context, cand.discipline_ids).get(
                        "teaching_focus", []
                    ),
                    review_round=self.run_store.load_run(ctx.run_id).revision_count + 1,
                    max_review_rounds=self.settings.review.max_revision_rounds,
                )
            self._save_json_artifact(ctx.run_id, "review_report.json", report, paths)
            if report.verdict == "pass":
                self._save_json_artifact(ctx.run_id, "draft_final.json", draft, paths)
                return

            st = self.run_store.load_run(ctx.run_id)
            if st.revision_count < self.settings.review.max_revision_rounds:
                lp, ts = self._maybe_recalibrate_plan(
                    ctx,
                    doc,
                    candidate=cand,
                    learning_plan=lp,
                    teaching_spec=ts,
                    dossier=dossier,
                    allowed_sources=allowed_sources,
                    current_draft=draft,
                    review_report=report,
                    paths=paths,
                    force=review_requires_plan_recalibration(report),
                )
                self._patch_fields(ctx.run_id, revision_count=st.revision_count + 1)
                draft = ctx.writer.revise(
                    cand,
                    article_id=article_id,
                    learning_plan=lp,
                    teaching_spec=ts,
                    dossier=dossier,
                    allowed_sources=allowed_sources,
                    current_draft=draft,
                    review_report=report,
                    learner_context=ctx.learner_context,
                )
                lp, ts = self._apply_revised_plan(ctx, doc, draft, paths)
                if st.revision_count + 1 >= self.settings.review.max_revision_rounds:
                    # The last permitted revision is accepted without another review call.
                    self._save_json_artifact(ctx.run_id, "draft_current.json", draft, paths)
                    self._save_json_artifact(ctx.run_id, "draft_final.json", draft, paths)
                    return
                continue

            raise _PipelineAbort(
                "review_revision_rounds_exhausted",
                awaiting_approval=(self.settings.review.on_exhausted == "awaiting_approval"),
            )

    # 9 --------------------------------------------------------- knowledge_update
    def _remember_article_credits(self, ctx: _RunContext) -> ArticleCredits:
        """Merge successful model calls into a private, resume-safe credit ledger."""
        path = self.run_store.run_dir(ctx.run_id) / "artifacts" / "model_credits.json"
        raw = read_json(path) if path.is_file() else {}
        author = str(raw.get("author", "")) if isinstance(raw, dict) else ""
        editors = list(raw.get("editors", [])) if isinstance(raw, dict) else []
        planners = list(raw.get("planners", [])) if isinstance(raw, dict) else []

        def models(agent: Any) -> list[str]:
            return [
                str(entry.get("model_used") or entry.get("model"))
                for entry in agent.call_log
                if entry.get("model_used") or entry.get("model")
            ]

        writer_models = models(ctx.writer)
        if not author and writer_models:
            author = writer_models[0]
        for name in models(ctx.reviewer):
            if name not in editors:
                editors.append(name)
        for name in models(ctx.explorer) + models(ctx.planner):
            if name not in planners:
                planners.append(name)
        credits = ArticleCredits(author=author, editors=editors, planners=planners)
        atomic_write_json(path, credits.model_dump(mode="json"), private=True)
        return credits

    def _build_article(
        self,
        ctx: _RunContext,
        *,
        cand: TopicCandidate,
        draft: DraftArticle,
        lp: LearningPlan,
        ts: TeachingSpec,
        article_id: str,
        concept_ids: list[str],
        theory_ids: list[str],
        sources: list[Any],
        f_ids: list[str],
        e_ids: list[str],
        body: str,
        visuals: list[PublishedVisual],
    ) -> Article:
        dedup_cat = PublishedDedupCategory.BRAND_NEW
        dedup_angle = ""
        if cand.dedup_verdict is not None:
            dedup_angle = cand.dedup_verdict.angle
            try:
                dedup_cat = PublishedDedupCategory(cand.dedup_verdict.category.value)
            except ValueError:
                dedup_cat = PublishedDedupCategory.BRAND_NEW
        slug = (
            clean_slug(cand.slug_hint) or clean_slug(draft.title) or sha256_text(article_id)[:10]
        )[:64]
        topic = Topic(
            topic_id=cand.candidate_id,
            title=cand.title,
            topic_description=cand.topic_description,
            exploration_mode=cand.exploration_mode,
            primary_discipline_id=cand.discipline_ids[0],
            origin_candidate_id=cand.candidate_id,
            selected_run_id=ctx.run_id,
            selection_score=cand.exploration_score or 0.0,
            dedup_category=dedup_cat,
            dedup_angle=dedup_angle,
        )
        base_path = self.settings.site.base_path.rstrip("/")
        now_iso = utc_now_iso()
        art = Article(
            article_id=article_id,
            title=draft.title,
            slug=slug,
            summary=draft.summary,
            published_at=now_iso,
            publish_date=ctx.target_date,
            body_markdown=body,
            visuals=visuals,
            topic=topic,
            discipline_ids=list(cand.discipline_ids),
            subdiscipline_ids=list(cand.subdiscipline_ids),
            discipline_weights=ctx.taxonomy.normalize_discipline_weights(cand.discipline_ids),
            keywords=list(cand.keywords),
            concept_ids=concept_ids,
            theory_ids=theory_ids,
            exploration_mode=cand.exploration_mode,
            sources=sources,
            foundational_source_ids=f_ids,
            evidence_source_ids=e_ids,
            teaching_spec=ts,
            learning_objectives=list(lp.learning_objectives),
            credits=self._remember_article_credits(ctx),
            html_path=f"articles/{article_id}/index.html",
            url_path=(
                f"{base_path}/articles/{article_id}/" if base_path else f"/articles/{article_id}/"
            ),
            run_id=ctx.run_id,
        )
        ctx.taxonomy.validate_article_tags(art)
        return art

    def _h_knowledge_update(self, ctx: _RunContext, paths: list[str]) -> None:
        doc = self._load_plan_doc(ctx.run_id)
        cand = TopicCandidate.model_validate(doc["candidate"])
        lp = LearningPlan.model_validate(doc["learning_plan"])
        ts = TeachingSpec.model_validate(doc["teaching_spec"])
        from cognitive_engine.research.types import ResearchMaterials

        draft = DraftArticle.model_validate(
            self.run_store.load_artifact(ctx.run_id, "draft_final.json")
        )
        rm = ResearchMaterials.model_validate(
            self.run_store.load_artifact(ctx.run_id, "research_materials.json")
        )
        article_id = doc["article_id"]
        prov_cids = list(
            dict.fromkeys(
                make_concept_id(normalize_keyword(n)) for n in draft.core_concept_names[:20]
            )
        ) or [make_concept_id(normalize_keyword(draft.title))]
        body, visuals = resolve_visuals(
            draft.body_markdown,
            draft.visuals,
            self.settings._environ if self.commons_enabled else {},
        )
        provisional = self._build_article(
            ctx,
            cand=cand,
            draft=draft,
            lp=lp,
            ts=ts,
            article_id=article_id,
            concept_ids=prov_cids,
            theory_ids=[],
            sources=rm.sources,
            f_ids=rm.foundational_source_ids,
            e_ids=rm.evidence_source_ids,
            body=body,
            visuals=visuals,
        )

        delta = ctx.updater.summarize(
            provisional,
            taxonomy=ctx.taxonomy,
            existing_concepts=list(ctx.concepts.concepts.values()),
            existing_keywords=list(ctx.keywords.keywords.keys()),
            existing_theories=list(ctx.theories.theories.values()),
        )
        # Keep the scored candidate intact. Archive only additions accepted for publication.
        reviewed = ctx.taxonomy.extend_article_tags(provisional, delta.additional_subdiscipline_ids)
        additions = reviewed.subdiscipline_ids[len(provisional.subdiscipline_ids) :]
        delta = delta.model_copy(update={"additional_subdiscipline_ids": additions})
        if not delta.new_concepts and not delta.concept_mappings and not delta.deepened_concepts:
            # Guarantee non-empty Article.concept_ids in staged graph without extra LLM calls.
            fallback_nc = NewConceptProposal(
                name=draft.core_concept_names[0][:120],
                description=(draft.summary[:280] + "。本文核心机制概念，用于知识图谱挂载。")[:500],
                discipline_ids=list(reviewed.discipline_ids),
            )
            delta = delta.model_copy(
                update={"new_concepts": [fallback_nc, *delta.new_concepts][:10]}
            )

        next_concepts, next_theories, next_keywords, archive = apply_clean_delta(
            delta=delta,
            concepts=ctx.concepts,
            theories=ctx.theories,
            keywords=ctx.keywords,
            article=reviewed,
            taxonomy=self.taxonomy,
            now_iso=utc_now_iso(),
        )
        final_cids = [cid for cid in archive.applied_concept_ids if cid in next_concepts.concepts][
            :20
        ]
        if not final_cids:
            final_cids = sorted(next_concepts.concepts)[:3]
        if not final_cids:
            raise _PipelineAbort("staged_concept_ids_empty_after_knowledge_apply")

        final_article = Article.model_validate(
            {
                **reviewed.model_dump(),
                "concept_ids": final_cids,
                "theory_ids": archive.applied_theory_ids[:8],
                "published_at": utc_now_iso(),
            }
        )
        # Persist ONLY into private run artifacts (never KnowledgeStore/ArticleStore public write).
        self._save_json_artifact(ctx.run_id, "staged_article.json", final_article, paths)
        self._save_json_artifact(ctx.run_id, "staged_concepts.json", next_concepts, paths)
        self._save_json_artifact(ctx.run_id, "staged_theories.json", next_theories, paths)
        self._save_json_artifact(ctx.run_id, "staged_keywords.json", next_keywords, paths)
        self._save_json_artifact(ctx.run_id, "delta_archive.json", archive, paths)
        self._patch_fields(ctx.run_id, selected_article_id=final_article.article_id)

    # 10 ---------------------------------------------------------------- publish
    def _h_publish(self, ctx: _RunContext, paths: list[str]) -> None:
        from cognitive_engine.publishing.publication import (
            PublicationGateError,
            build_dry_run_preview,
            publish_run,
        )

        st = self.run_store.load_run(ctx.run_id)
        extra_secrets = self._secrets_for_redaction()
        extra_private_paths = [str(self.private_state_dir)]
        if st.dry_run:
            # Dry Run: never writes public directories; render isolated preview under the
            # private run dir and keep the publish stage SKIPPED (publication deferred).
            try:
                preview = build_dry_run_preview(
                    settings=self.settings,
                    taxonomy=self.taxonomy,
                    public_repo_root=self.public_repo_root,
                    run_dir=ctx.run_dir,
                    run_id=ctx.run_id,
                    extra_secrets=extra_secrets,
                    extra_private_paths=extra_private_paths,
                )
            except (PublicationGateError, ValueError) as exc:
                raise _PipelineAbort(f"dry_run_preview_failed: {exc}") from exc
            self._save_json_artifact(
                ctx.run_id,
                "publish_deferred.json",
                {
                    "stage": "publish",
                    "dry_run": True,
                    "publication_executed": False,
                    "html_rendered": True,
                    "preview": preview,
                    "article_id": st.selected_article_id,
                    "target_date": ctx.target_date,
                },
                paths,
            )
            self.run_store.transition_stage(
                ctx.run_id,
                "publish",
                StageStatus.SKIPPED,
                artifact_paths=paths,
            )
            return

        try:
            receipt = publish_run(
                settings=self.settings,
                taxonomy=self.taxonomy,
                public_repo_root=self.public_repo_root,
                run_dir=ctx.run_dir,
                run_id=ctx.run_id,
                embedder=getattr(ctx, "embedder", None),
                extra_secrets=extra_secrets,
                extra_private_paths=extra_private_paths,
            )
        except PublicationGateError as exc:
            raise _PipelineAbort(f"publication_gates_failed: {exc}") from exc
        receipt["article_id"] = st.selected_article_id
        receipt["target_date"] = ctx.target_date
        self._save_json_artifact(ctx.run_id, "publish_receipt.json", receipt, paths)
        self.run_store.transition_stage(
            ctx.run_id,
            "publish",
            StageStatus.COMPLETED,
            artifact_paths=paths,
        )
