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
    "硬约束：严禁任何防御性措辞——summary、issues（description/suggestion）与 comment 直接说清"
    "问题、证据依据与具体改法，不叠免责声明、不反复让步限定（不用“这并不意味着”“尚不能证明”"
    "“仍需更多研究验证”或连续堆叠“可能/或许/一定程度上”），也不写模棱两可的自我保留；"
    "更严禁提出任何要求正文增加防御性表达的建议（如加限定词、弱化语气、补适用条件/局限性清单、"
    "加“不能排除其他因素”或免责声明）。限定语多不等于严谨；只有陈述与给定来源直接冲突时才提 issue，"
    "且 suggestion 最小改动改准原句，不加防御性垫话，也不为假想批评提前设防。"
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
            if review_round >= max_review_rounds:
                instruction += (
                    f"本次是第{review_round}/{max_review_rounds}次审稿：这里的 {max_review_rounds} "
                    "是最多允许的返修次数上限，不是必须改满的次数。这是上限内的最后一次返修前审稿——"
                    "本次若判 revise，修订稿将直接定稿、不再复检。"
                    "只报非改不可的关键错误，没有就直接判 pass；"
                    "严禁翻旧账或借机追加润色、限定语要求。"
                )
            elif review_round == 1:
                instruction += (
                    f"本次是第1/{max_review_rounds}次审稿（初稿审查）："
                    f"最多允许 {max_review_rounds} 次返修，"
                    "但返修只是备用上限，不是必经流程，一次都不用、直接定稿也完全可以。"
                    "不要抱着“后面还能再改”或“再打磨一轮”的想法挑刺；没有实质问题就直接判 pass。"
                )
            else:
                used = review_round - 1
                remaining_after = max_review_rounds - review_round
                instruction += (
                    f"本次是第{review_round}/{max_review_rounds}次审稿"
                    f"（初稿后已完成第{used}次返修）："
                    f"{max_review_rounds} 是最多返修次数上限，不是必须改满的目标；"
                    "本次若通过，剩余机会全部作废。"
                    f"若本次仍需返修，之后最多只剩 {remaining_after} 次后续返修机会。"
                    "目标是解决问题后放行：已改好的内容不要反复重提或翻旧账，也不要每轮换着说法追加新的润色要求；"
                    "没有仍然存在的实质问题就直接判 pass。"
                )
        report = self.run_structured("reviewer", "reviewer", instruction, ReviewReport, payload)
        return enforce_review_overrides(report, [q.question_id for q in question_plan])
