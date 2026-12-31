"""Planner Agent: value assessment, LLM dedup judgement, learning plan.

Never reads DomainProfile or alters topic tags/exploration_score by profile.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from pydantic import BaseModel

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import MAX_CANDIDATES_PER_BATCH, ContextAssembler
from cognitive_engine.schemas.article import ArticleSummary
from cognitive_engine.schemas.difficulty import TeachingSpec, ZPDReport
from cognitive_engine.schemas.exploration import (
    CandidateValueAssessment,
    CandidateValueBatch,
    DedupDecision,
    DedupDecisionBatch,
    RecallPacket,
    TopicCandidate,
)
from cognitive_engine.schemas.knowledge import Concept
from cognitive_engine.schemas.workflow import LearningPlan

INSTRUCTION_VALUE = (
    "请逐条评估给定候选的知识价值 knowledge_value、跨学科价值 interdisciplinary_value 与"
    "新颖性价值 novelty_value（均 0~1），reasons 简述理由。必须对每个输入 candidate_id "
    "各返回且仅返回一条 assessment，不得新增或遗漏 candidate_id。"
    '返回结构必须是 {"assessments":[{"candidate_id":"...","scores":'
    '{"knowledge_value":0.0,"interdisciplinary_value":0.0,"novelty_value":0.0,'
    '"reasons":"..."}}]}；四个评分及理由字段全部放在 scores 内，不要平铺在 assessment 顶层。'
)
INSTRUCTION_DEDUP = (
    "请对照每个候选的召回文章/概念与主题描述做概念级查重判定："
    "fully_covered=核心命题与论证已被覆盖；deepen=可在同一命题上机制深化；"
    "new_case=核心机制不同但可用新案例/新证据切入；related_new=相关但明显新命题；"
    "brand_new=全新领域方向。overlapping_article_ids 只能填写"
    "allowed_overlapping_article_ids 内的 ID。"
    "必须覆盖所有输入 candidate_id，不增不漏。"
)
INSTRUCTION_LEARNING_PLAN = (
    "请为已选定的候选制定博物科普讲解计划。这是一份讲解骨架，不是研究提纲；具体开场对象由下列现有字段共同引出，不新增字段。"
    "core_thesis 用一句话写读者想解开的谜和它的答案，主角是事物本身，"
    "写成对事物的因果断言（如“X 之所以会 Y，是因为……”，20~300字），不写“本文综述了……”；"
    "core_questions 2~5 个，互不重复，每条 5~150 字。"
    "第一个问题应落在一个看得见、遇得到的具体对象或反常现象上，"
    "其余是读者顺着它自然冒出的疑问，按理解顺序排列，并包含一个边界追问；"
    "causal_chain_sketch 即讲述顺序，从这个具体对象或现象出发，"
    "按 A→B→C 推到底层原因，再说明在哪里失效；"
    "learning_objectives 3~5 个，互不重复，动词开头，可考察，每条 5~120 字。"
    "目标指向解释为什么、迁移到新情境、识破误解和判断适用边界，"
    "不写记忆研究发现或数据；research_focus 3~8 个，互不重复，每条 4~120 字，"
    "写为把这件事讲准必须查实的内容：机制环节、尺度事实、边界与反例、误解的真相，以及尚无定论之处。"
    "严格遵守 TeachingSpec 的六维深度、prerequisites_to_bridge、misconceptions_to_preempt 与 "
    "plain_language_emphasis，绝不修改候选的学科标签、关键词或探索模式。"
)


class PlannerAgent(AgentStage):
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

    def assess_candidates(self, candidates: Sequence[TopicCandidate]) -> list[TopicCandidate]:
        result: list[TopicCandidate] = []
        items = list(candidates)
        for start in range(0, len(items), MAX_CANDIDATES_PER_BATCH):
            chunk = items[start : start + MAX_CANDIDATES_PER_BATCH]
            by_id = {c.candidate_id: c for c in chunk}
            payload = self.context.candidate_batch_payload(chunk)

            def _check(
                batch: BaseModel, by_id: dict[str, TopicCandidate] = by_id
            ) -> list[CandidateValueAssessment]:
                assert isinstance(batch, CandidateValueBatch)
                returned_ids = [a.candidate_id for a in batch.assessments]
                if len(returned_ids) != len(set(returned_ids)) or set(returned_ids) != set(by_id):
                    raise ValueError("value assessment candidate_ids must match input exactly")
                amap = {a.candidate_id: a for a in batch.assessments}
                return [amap[cid] for cid in by_id]

            assessments = self.run_structured(
                "value_assess",
                "planner",
                INSTRUCTION_VALUE,
                CandidateValueBatch,
                payload,
                post_validator=_check,
            )
            for a in assessments:
                result.append(by_id[a.candidate_id].model_copy(update={"llm_scores": a.scores}))
        return result

    def judge_duplicates(
        self,
        pairs: Sequence[tuple[TopicCandidate, RecallPacket]],
        *,
        articles_by_id: Mapping[str, ArticleSummary],
        concepts_by_id: Mapping[str, Concept],
    ) -> list[DedupDecision]:
        decisions: list[DedupDecision] = []
        items = list(pairs)
        for start in range(0, len(items), MAX_CANDIDATES_PER_BATCH):
            chunk = items[start : start + MAX_CANDIDATES_PER_BATCH]
            recalled_map = {c.candidate_id: set(p.recalled_article_ids) for c, p in chunk}
            expected_ids = {c.candidate_id for c, _ in chunk}
            payload = self.context.dedup_judge_context(chunk, articles_by_id, concepts_by_id)

            def _check(
                batch: BaseModel,
                expected_ids: set[str] = expected_ids,
                recalled_map: dict[str, set[str]] = recalled_map,
            ) -> list[DedupDecision]:
                assert isinstance(batch, DedupDecisionBatch)
                ids = [d.candidate_id for d in batch.decisions]
                if len(ids) != len(set(ids)) or set(ids) != expected_ids:
                    raise ValueError(
                        "dedup decisions must cover each input candidate_id exactly once"
                    )
                dmap = {d.candidate_id: d for d in batch.decisions}
                out: list[DedupDecision] = []
                for cid in sorted(expected_ids):
                    d = dmap[cid]
                    clean_overlap = sorted(
                        {aid for aid in d.overlapping_article_ids if aid in recalled_map[cid]}
                    )
                    out.append(d.model_copy(update={"overlapping_article_ids": clean_overlap}))
                return out

            chunk_decisions = self.run_structured(
                "dedup_judge",
                "planner",
                INSTRUCTION_DEDUP,
                DedupDecisionBatch,
                payload,
                post_validator=_check,
            )
            decisions.extend(chunk_decisions)
        return decisions

    def build_learning_plan(
        self,
        candidate: TopicCandidate,
        *,
        exploration_score: float,
        teaching_spec: TeachingSpec,
        zpd_report: ZPDReport | None,
        survey: dict | None = None,
    ) -> LearningPlan:
        payload = self.context.learning_plan_context(
            candidate,
            exploration_score=exploration_score,
            teaching_spec=teaching_spec,
            zpd_report=zpd_report,
        )
        if survey:
            payload["reading_survey"] = survey
        return self.run_structured(
            "learning_plan",
            "planner",
            INSTRUCTION_LEARNING_PLAN,
            LearningPlan,
            payload,
        )
