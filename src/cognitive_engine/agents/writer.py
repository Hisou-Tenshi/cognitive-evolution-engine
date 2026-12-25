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
    PlanAmendment,
    ResearchDossier,
    ReviewReport,
)

INSTRUCTION_WRITE = (
    "请撰写一篇中文博物科普及配套客观题，输出 DraftArticle，"
    "让聪明、好奇但不是同行的读者弄懂一件事物或现象。"
    "开场对象从学习计划中选：围绕 core_thesis 指向的谜，"
    "从 core_questions 首个问题所落的具体对象或反常现象写起，"
    "也可另选一个同样贴题、看得见的切口；每篇按主题找切口，不套固定开场。"
    "随后按 causal_chain_sketch 的讲述顺序，顺着读者的疑问推进，讲清机制、因果与边界。"
    "主角是事物本身，不是研究者和实验；不用“背景—方法—结果—讨论”式分节，也不写“某团队某年发现”。"
    "数字只在能改变理解时才写，并换成可感的尺度。"
    "硬性要求：正文 body_markdown 字数（字符数）必须落在 length_bounds_chars 范围内；"
    "正文中用 [^src_xxxxxxxxxxxx] 格式引用 allowed_sources 中真实存在的 source_id（严禁编造）；"
    "每道题目 question_id、question_type、dimension 必须与 question_plan 完全一致；"
    "single_choice 恰好 4 个选项且 1 个正确，multiple_choice 4~5 个选项且正确数在 2~选项数-1；"
    "正确项 misconception 必须为 null，每个干扰项必须写非空 misconception；每个选项 note 4~300 字；"
    "explanation 20~500 字且写清机制原理；objective_index 必须在 0..len(learning_objectives)-1 内。"
    "题目考机制的理解与迁移，包括解释为什么、用到新情境、识破误解；不考实验数值、样本量、统计指标或谁在哪年发现。"
    "难度与表达严格按 TeachingSpec 六维、intuition_anchors、misconceptions_to_preempt、"
    "prerequisites_to_bridge 和 plain_language_emphasis 执行。严禁写成文献综述或低配论文。"
    "如果 dossier 或 allowed_sources 显示原 learning_plan 的 core_thesis / learning_objectives /"
    " core_questions 预设了证据未闭合的因果链，或教学规格本身与证据边界冲突，不要照抄："
    "请在 revised_learning_plan 输出完整的修正案，并在 revised_teaching_spec（如需要）输出"
    "完整的教学规格修正案，让标题、摘要、正文、核心概念、学习目标与全部题解一致；"
    "若 teaching_spec 的锚点、误区、先修提示把尚未证实的机制、内部过程或预测当成定论，"
    "或把相关性、排除单一替代因素、个别实验误当成因果或普遍证明，"
    "不要为了满足它而写入不实内容：以证据边界为准，修订时必须用 revised_teaching_spec"
    "删除该误导项或改成证据允许的表述，并同步正文与题目；锚点是教学建议，不是必须保留的事实。"
    "题号/题型/维度仍须遵守 question_plan，objective_index 可按修正后的学习目标调整。"
    "没有需要就省略。"
)
INSTRUCTION_REVISE = (
    "请做一次外科手术式的完整修订：只改 revision.review_report 的问题及其连带不一致处，"
    "保留下来的段落尽量维持原文，不要因为要修订就整体压缩、换一种更保守笼统的写法或删掉原本正确的讲解；"
    "但删除或改正被证据否定的细节、把定论降为明示的待检验假说、删掉误导性比喻，优先于保留原句。"
    "输出修订后的完整 DraftArticle（不是 diff）。"
    "逐条对照 critical / major / minor 的 suggestion 修改，"
    "尤其是：某个断言证据不足或被写成定论时，改成证据允许的具体表述而不是删成空话；"
    "把因果检验、机制环节、边界与例外讲准确时，要保留 teaching_spec 中仍成立且能安全讲解的例子、"
    "直觉锚点、关键区分与术语解释，不要为了避开一个出错的说法而丢掉整段知识；"
    "若某个例子、比喻、误区或先修桥接本身依赖来源未证实的机制、误把相关或排除单一替代因素当作因果证明、"
    "或超出已核验来源，证据边界优先于 teaching_spec："
    "不要照抄、强行保留或为了守住它而含糊其辞，也不要换成另一个同样没有依据的机制；"
    "必须在 revised_teaching_spec 给出完整修正案（删去误导项或改成证据允许的表述），"
    "并让正文与全部题解按修正后的规格保持一致。Anchor 是教学建议，不是必须逐条照搬的证明义务。"
    "所有修改必须联动标题、核心论点、摘要、学习目标、"
    "选择题选项与答案、逐项解析和总结，不得只在文末加免责声明而留下前后矛盾。"
    "不要新增没有 allowed_sources 摘录直接支撑的机制或预测。仍然必须满足全部字数、引用白名单、"
    "question_plan 一致性、选项与 misconception 规则以及 TeachingSpec 要求。"
    "提交前做两遍自检：第一遍把 review_report.issues 每条与改后文本逐项对应，确认全部真正解决；"
    "第二遍核对正文、题面、答案、选项注释与解析是否互相一致，且仍覆盖全部学习目标和先修桥接，"
    "没有因为修订而变短、变泛、丢掉已通过的要点或引入新的绝对化说法。"
    "特别地，如果 review_report 指出原 learning_plan 的 core_thesis、learning_objectives、"
    "core_questions 或教学规格本身把假说写成定论或超出证据，必须在本次修订输出完整的"
    " revised_learning_plan / revised_teaching_spec 修正案（不是另写一份不相关的计划），"
    "并同步调整标题、摘要、正文、核心概念、全部题目的选项/答案/解析与 objective_index；"
    "审查会以修订后的计划与规格检查整篇草稿。重新写一个证据所能承担的论点是被允许且必要的，"
    "不要为了保留旧标题或旧论点而只加限定词。即使报告没有直接点名规格，只要你为了让步"
    "而无法继续遵守某条锚点、误区或先修提示，也必须提交 revised_teaching_spec 删除或修正它。"
    "没有这类修改时两个字段留空。"
)
INSTRUCTION_RECALIBRATE_PLAN = (
    "你只负责按研究证据和审稿意见校准讲解计划与教学规格，不写正文、不出题。请输出完整的 "
    "PlanAmendment（只含 learning_plan 与 teaching_spec 两个对象），它们将替换研究前生成的旧版本。"
    "先读 dossier、allowed_sources、current_draft 和 revision.review_report：把旧 core_thesis、"
    "learning_objectives、core_questions 中超出证据的因果断言或预测改成证据能够承担的表述；"
    "分清已被证据支持的事实、合理而尚未证实的假说、以及当前材料不能判断的未知，不把未证实假说"
    "写成答案，也不把‘本材料未验证’扩大为普遍不存在。保留仍然成立的机制、边界与好问题，不洗成空话。"
    "同步校准 TeachingSpec 的 prerequisites_to_bridge、intuition_anchors、"
    "misconceptions_to_preempt 和六维深度，使其不再要求或暗示文章证明未成立的结论；"
    "不要用不恰当的类比补证据空缺。current_draft 不是证据，不得把其中的比喻、推测或未经核对的"
    "实验解释抄进 teaching_spec：intuition_anchors 只保留来源支持的现象/事实，或明确标注局限且"
    "不暗示未证实内部机制的辅助类比；若某比喻无法在不误导的前提下表述，直接删去该 anchor，"
    "不要为了凑数量保留。misconceptions_to_preempt 只写常见误解加证据允许的纠偏，"
    "删除依赖具体未知机制的细粒度断言；prerequisites 的 bridge_hint 也不得把假说写成事实。"
    "宁可少而准确，不要把待检验机制写成教学要求。"
    "新计划须与 current_draft 已经校准的证据边界相容，并能指导下一版修订消除审稿列出的全部问题。"
    "learning_plan 必须完整包含以下五个字段，一个都不能省：core_thesis、core_questions、"
    "learning_objectives、research_focus、causal_chain_sketch；其中 research_focus 必须有 3~8 条、"
    "每条 4~120 字且互不重复，即使研究已经完成、它只保留为计划记录，也绝不能省略、置空或写成 null。"
    "尤其注意 learning_objectives 必须是 3~5 条可以独立检验的短句，每条含标点不超过 120 字符"
    "（目标 60~110 字符）；只写一个学习结果，不要把审稿意见整段或多项解释挤进同一条。"
    "core_questions 每条 5~150 字符，causal_chain_sketch 不超过 500 字符；"
    "输出前逐条数长度，超长的改短，重复的合并或替换。"
    "遵守 LearningPlan、TeachingSpec 的全部长度、数量、唯一性与枚举约束；不要改变候选主题标签、"
    "question_plan 的题型/维度，也不要输出 Markdown 或解释文字。"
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

    def recalibrate_plan(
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
    ) -> PlanAmendment:
        """Ask for a compact, complete replacement plan after the evidence is known.

        Budget is charged to the existing ``learning_plan`` stage (role/writer model), not to
        ``writer``, so one calibration call is visible separately from article revisions.
        """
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
        return self.run_structured(
            "learning_plan", "writer", INSTRUCTION_RECALIBRATE_PLAN, PlanAmendment, payload
        )
