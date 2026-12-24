"""ZPD Assessor Agent: adjusts TeachingSpec difficulty ONLY (never filters/selects topics)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.feedback.learner_profile import difficulty_hints_for
from cognitive_engine.knowledge.zpd import ProfileSignals, build_teaching_spec
from cognitive_engine.schemas.difficulty import TeachingSpec, ZPDReport
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.knowledge import Concept
from cognitive_engine.schemas.learner import LearnerContext

INSTRUCTION_ZPD = (
    "请评估该主题相对于给定聚合能力信号的最近发展区与教学支架需求。"
    "in_zpd 仅作描述性标记（系统绝不因 in_zpd=false 淘汰选题）；new_concept_budget 给 3~10；"
    "teaching_dimensions 六个整数均为 1~5（prereq_explanation_depth=1 表示最详细讲解前置）； "
    "prerequisites_to_bridge 的 bridge_hint 要具体可操作；intuition_anchors 给直觉类比锚点。"
)


class ZPDAssessorAgent(AgentStage):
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

    def assess(
        self,
        candidate: TopicCandidate,
        *,
        signals: Sequence[ProfileSignals],
        anchor_concepts: Sequence[Concept] = (),
        subgraph_nodes: Mapping[str, Concept] | None = None,
        already_exposed_names: Sequence[str] = (),
        learner_context: LearnerContext | None = None,
    ) -> tuple[ZPDReport, TeachingSpec]:
        primary_signal = (
            signals[0]
            if signals
            else ProfileSignals(
                discipline_id=candidate.primary_discipline_id,
                mean_overall=0.5,
                confidence_overall=0.0,
                guessing_ratio=0.0,
                unreadable_ratio=0.0,
                signal_sample_size=0,
                top_misconceptions=[],
            )
        )
        payload = self.context.zpd_context(
            candidate,
            signals,
            anchor_concepts,
            subgraph_nodes or {},
            already_exposed_names,
            learner_context=learner_context,
        )
        report = self.run_structured(
            "zpd",
            "zpd_assessor",
            INSTRUCTION_ZPD,
            ZPDReport,
            payload,
        )
        spec = build_teaching_spec(
            report,
            signals=primary_signal,
            settings=self.settings.feedback,
            learner_hints=difficulty_hints_for(learner_context, candidate.discipline_ids),
        )
        return report, spec
