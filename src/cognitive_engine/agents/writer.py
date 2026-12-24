"""Writer Agent: writes DraftArticle and bounded revisions against TeachingSpec."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.schemas.article import QuestionPlanItem
from cognitive_engine.schemas.difficulty import TeachingSpec
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.learner import LearnerContext
from cognitive_engine.schemas.workflow import (
    DraftArticle,
    LearningPlan,
    ResearchDossier,
    ReviewReport,
)

INSTRUCTION_WRITE = (
    "请撰写一篇深入解释原理机制的中文长文及配套客观题，输出 DraftArticle。"
    "硬性要求：正文 body_markdown 字数（字符数）必须落在 length_bounds_chars 范围内；"
    "正文中用 [^src_xxxxxxxxxxxx] 格式引用 allowed_sources 中真实存在的 source_id（严禁编造）；"
    "每道题目 question_id、question_type、dimension 必须与 question_plan 完全一致；"
    "single_choice 恰好 4 个选项且 1 个正确，multiple_choice 4~5 个选项且正确数在 2~选项数-1；"
    "正确项 misconception 必须为 null，每个干扰项必须写非空 misconception；每个选项 note 4~300 字；"
    "explanation 20~500 字且写清机制原理；objective_index 必须在 0..len(learning_objectives)-1 内。"
    "选题与难度严格按 TeachingSpec 六维、intuition_anchors、misconceptions_to_preempt、"
    "prerequisites_to_bridge 和 plain_language_emphasis 执行。严禁写成文献综述。"
)
INSTRUCTION_REVISE = (
    "请保留原稿优点，针对 revision.review_report 的全部问题与未通过检查项完整重写修订，"
    "输出修订后的完整 DraftArticle（不是 diff）。仍然必须满足全部字数、引用白名单、"
    "question_plan 一致性、选项与 misconception 规则以及 TeachingSpec 要求。"
)


class WriterAgent(AgentStage):
    def __init__(
        self,
        settings: Settings,
        budget: BudgetGuard,
        *,
        client_factory: ClientFactory | None = None,
        prompts_dir: str | Path | None = None,
        sleep=None,
    ) -> None:
        super().__init__(
            settings,
            budget,
            client_factory=client_factory,
            prompts_dir=prompts_dir,
            **({"sleep": sleep} if sleep is not None else {}),
        )
        self.context = ContextAssembler(settings)

    def write(
        self,
        candidate: TopicCandidate,
        *,
        article_id: str,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        question_plan: Sequence[QuestionPlanItem],
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        learner_context: LearnerContext | None = None,
    ) -> DraftArticle:
        payload = self.context.writer_context(
            candidate,
            article_id=article_id,
            learning_plan=learning_plan,
            teaching_spec=teaching_spec,
            question_plan=question_plan,
            dossier=dossier,
            allowed_sources=allowed_sources,
            learner_context=learner_context,
        )
        return self.run_structured("writer", "writer", INSTRUCTION_WRITE, DraftArticle, payload)

    def revise(
        self,
        candidate: TopicCandidate,
        *,
        article_id: str,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        question_plan: Sequence[QuestionPlanItem],
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        current_draft: DraftArticle,
        review_report: ReviewReport,
        learner_context: LearnerContext | None = None,
    ) -> DraftArticle:
        payload = self.context.writer_context(
            candidate,
            article_id=article_id,
            learning_plan=learning_plan,
            teaching_spec=teaching_spec,
            question_plan=question_plan,
            dossier=dossier,
            allowed_sources=allowed_sources,
            current_draft=current_draft,
            review_report=review_report,
            learner_context=learner_context,
        )
        return self.run_structured("writer", "writer", INSTRUCTION_REVISE, DraftArticle, payload)
