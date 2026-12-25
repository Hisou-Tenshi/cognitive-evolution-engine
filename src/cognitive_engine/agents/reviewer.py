"""Reviewer Agent + deterministic code override on review verdicts."""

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
from cognitive_engine.schemas.workflow import (
    DraftArticle,
    LearningPlan,
    ResearchDossier,
    ReviewReport,
)

INSTRUCTION_REVIEW = (
    "请对草稿做严格审稿并输出 ReviewReport。checks 12 项全部通过才为 true；"
    "literature_review_tendency 评估是否退化为文献综述（strong=罗列观点缺乏机制推导，一票否决）；"
    "questions_alignment 必须覆盖全部 question_id，aligned 表示该题"
    "题型与维度符合计划且考察了对应学习目标、干扰项有区分度、预生成解析准确；"
    "任何 critical issue 或任一 check=false 都会导致代码强制 verdict=revise。"
    "请优先给出可操作、具体的修改建议（suggestion）。"
)


def enforce_review_overrides(
    report: ReviewReport, expected_question_ids: Sequence[str]
) -> ReviewReport:
    """Pure-code hard override of LLM verdict.

    Forces ``verdict='revise'`` whenever:
    - any of the 12 ReviewChecks booleans is False, OR
    - any ReviewIssue has severity='critical', OR
    - literature_review_tendency == 'strong', OR
    - any expected question_id is missing from questions_alignment or has aligned=False.
    """
    reasons: list[str] = []
    failed_checks = [k for k, v in report.checks.model_dump(mode="json").items() if not v]
    if failed_checks:
        reasons.append("checks_failed=" + ",".join(failed_checks[:5]))
    crit_count = sum(1 for i in report.issues if i.severity == "critical")
    if crit_count:
        reasons.append(f"critical_issues={crit_count}")
    if report.literature_review_tendency == "strong":
        reasons.append("literature_review_tendency=strong")
    align_map = {qa.question_id: qa.aligned for qa in report.questions_alignment}
    bad_qids = [qid for qid in expected_question_ids if not align_map.get(qid, False)]
    if bad_qids:
        reasons.append("questions_not_aligned=" + ",".join(bad_qids))

    if reasons and (report.verdict != "revise" or not report.code_override_reason):
        return report.model_copy(
            update={
                "verdict": "revise",
                "code_override_reason": ("code_override: " + "; ".join(reasons))[:300],
            }
        )
    return report


class ReviewerAgent(AgentStage):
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

    def review(
        self,
        draft: DraftArticle,
        *,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        question_plan: Sequence[QuestionPlanItem],
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        code_gate_issues: Sequence[str] = (),
        review_round: int | None = None,
        max_review_rounds: int | None = None,
    ) -> ReviewReport:
        payload = self.context.review_context(
            draft,
            learning_plan=learning_plan,
            teaching_spec=teaching_spec,
            question_plan=question_plan,
            dossier=dossier,
            allowed_sources=allowed_sources,
            code_gate_issues=code_gate_issues,
        )
        instruction = INSTRUCTION_REVIEW
        if review_round is not None and max_review_rounds is not None:
            instruction += (
                f"本次是第{review_round}/{max_review_rounds}次审稿。这是本稿最后一次返修机会："
                "请直接指出最值得修正的关键问题，勿在轻微润色上反复提出新要求；"
                "修订后的稿件到期将直接通过，不再进行下一轮审稿。"
                if review_round == max_review_rounds
                else f"本次是第{review_round}/{max_review_rounds}次审稿。"
            )
        report = self.run_structured("reviewer", "reviewer", instruction, ReviewReport, payload)
        return enforce_review_overrides(report, [q.question_id for q in question_plan])
