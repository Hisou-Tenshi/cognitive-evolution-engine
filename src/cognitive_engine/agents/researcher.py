"""Researcher Agent: fixed 3-step pipeline (plan -> deterministic collect -> synthesize)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.research.pipeline import ResearchCollector
from cognitive_engine.research.types import ResearchMaterials
from cognitive_engine.research.verify import is_safe_public_url
from cognitive_engine.schemas.common import SourceCategory
from cognitive_engine.schemas.exploration import TopicCandidate
from cognitive_engine.schemas.workflow import (
    LearningPlan,
    ResearchDossier,
    ResearchPlan,
    SourcedPoint,
)

INSTRUCTION_RESEARCH_PLAN = (
    "请制定检索计划。queries 数组顺序严格约定：前一半放教材/课程/百科等基础来源检索词，"
    "后一半放原始论文/实验等证据来源检索词；2~10 个简短高效的检索短语。"
    "foundational_focus 与 evidence_focus 各 1~5 个重点。priority_domains 只写纯域名，"
    "seed_urls 最多 5 个且仅在有把握时给公开权威 URL。"
)
INSTRUCTION_SYNTHESIZE = (
    "请只依据 verified_sources 中提供的材料撰写研究档案（ResearchDossier），"
    "严禁编造列表之外的 source_id。mechanisms、causal_chains 等各条 SourcedPoint 的 "
    "source_ids 必须非空且来自 verified_sources。重点提炼因果机制、边界条件、"
    "常见误解与关键数据，避免写成文献流水账。"
)
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251})?\.[a-z]{2,63}$")


class ResearcherAgent(AgentStage):
    def __init__(
        self,
        settings: Settings,
        budget: BudgetGuard,
        *,
        client_factory: ClientFactory | None = None,
        prompts_dir: str | Path | None = None,
        search_providers: Sequence[Any] | None = None,
        http_client: Any = None,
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
        self._search_providers = search_providers
        self._http_client = http_client

    def plan_research(
        self, candidate: TopicCandidate, learning_plan: LearningPlan, *, focus: Sequence[str] = ()
    ) -> ResearchPlan:
        payload = self.context.research_plan_context(candidate, learning_plan)

        if any(x in focus for x in ("事实存疑", "证据不足", "推论过度")):
            payload["verification_focus"] = "优先交叉核验核心事实、数值、因果证据及推论边界。"

        def _clean(plan: BaseModel) -> ResearchPlan:
            assert isinstance(plan, ResearchPlan)
            max_q = max(2, min(10, self.settings.research.max_search_queries))
            seen_q: set[str] = set()
            queries: list[str] = []
            for raw in plan.queries:
                q = " ".join(raw.split()).strip()
                if len(q) >= 3 and q.lower() not in seen_q:
                    seen_q.add(q.lower())
                    queries.append(q)
            # Deterministic fallback fillers keep foundational/evidence ordering.
            kw = candidate.keywords[0] if candidate.keywords else candidate.title
            fallback_qs = [
                f"{kw} 原理 教材 课程",
                f"{candidate.title} 基础概念 百科",
                f"{kw} mechanism experiment",
                f"{kw} empirical evidence",
            ]
            for fq in fallback_qs:
                if len(queries) >= max_q:
                    break
                if fq.lower() not in seen_q:
                    seen_q.add(fq.lower())
                    queries.append(fq)
            queries = queries[:max_q]

            domains: list[str] = []
            for d in plan.priority_domains:
                clean_d = (
                    d.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
                )
                if _DOMAIN_RE.match(clean_d) and clean_d not in domains:
                    domains.append(clean_d)

            seed_urls: list[str] = []
            for u in plan.seed_urls:
                u_clean = u.strip()
                if is_safe_public_url(u_clean) and u_clean not in seed_urls:
                    seed_urls.append(u_clean)

            f_focus = [" ".join(x.split()).strip() for x in plan.foundational_focus if x.strip()][
                :5
            ]
            e_focus = [" ".join(x.split()).strip() for x in plan.evidence_focus if x.strip()][:5]
            return ResearchPlan(
                queries=queries if len(queries) >= 2 else [fallback_qs[0], fallback_qs[2]],
                foundational_focus=f_focus or [f"{candidate.title} 基础概念与原理框架"],
                evidence_focus=e_focus or [f"{candidate.title} 核心机制的实验证据"],
                priority_domains=domains[:10],
                seed_urls=seed_urls[:5],
            )

        return self.run_structured(
            "research_plan",
            "researcher",
            INSTRUCTION_RESEARCH_PLAN,
            ResearchPlan,
            payload,
            post_validator=_clean,
        )

    def collect_materials(self, plan: ResearchPlan) -> ResearchMaterials:
        """Fixed step 2: pure code search + verification, zero LLM calls."""
        collector = ResearchCollector(
            self.settings.research,
            self.budget,
            search_providers=self._search_providers,
            http_client=self._http_client,
            environ=self.settings._environ,
        )
        try:
            return collector.collect(plan)
        finally:
            collector.close()

    def synthesize(
        self,
        candidate: TopicCandidate,
        learning_plan: LearningPlan,
        research_plan: ResearchPlan,
        materials: ResearchMaterials,
    ) -> ResearchDossier:
        if not materials.sufficient:
            raise ValueError(
                f"Research materials insufficient ({materials.shortfall_reason}); "
                "code pipeline must replan or abort before LLM synthesis"
            )
        sources_payload = materials.llm_sources_payload()
        payload = self.context.research_synthesis_context(
            candidate, learning_plan, research_plan, sources_payload
        )
        exposed_ids = {s["source_id"] for s in payload["verified_sources"]}
        exposed_f_ids = {
            s["source_id"]
            for s in payload["verified_sources"]
            if s["source_category"] == SourceCategory.FOUNDATIONAL.value
        }
        exposed_e_ids = exposed_ids - exposed_f_ids

        def _clean_points(points: list[SourcedPoint]) -> list[SourcedPoint]:
            out: list[SourcedPoint] = []
            for p in points:
                sids = list(dict.fromkeys(s for s in p.source_ids if s in exposed_ids))
                if sids:
                    out.append(p.model_copy(update={"source_ids": sids}))
            return out

        def _clean(dossier: BaseModel) -> ResearchDossier:
            assert isinstance(dossier, ResearchDossier)
            mechanisms = _clean_points(dossier.mechanisms)
            causal_chains = _clean_points(dossier.causal_chains)
            if not mechanisms or not causal_chains:
                raise ValueError(
                    "mechanisms and causal_chains need >=1 SourcedPoint with verified source_ids"
                )
            f_ids = [s for s in dossier.foundational_source_ids if s in exposed_f_ids]
            if not f_ids:
                f_ids = [s for s in materials.foundational_source_ids if s in exposed_f_ids][:4]
            f_set = set(f_ids)
            e_ids = [
                s for s in dossier.evidence_source_ids if s in exposed_e_ids and s not in f_set
            ]
            for s in materials.evidence_source_ids:
                if len(e_ids) >= 4:
                    break
                if s in exposed_e_ids and s not in f_set and s not in e_ids:
                    e_ids.append(s)
            return dossier.model_copy(
                update={
                    "mechanisms": mechanisms[:8],
                    "causal_chains": causal_chains[:8],
                    "key_facts": _clean_points(dossier.key_facts)[:10],
                    "data_points": _clean_points(dossier.data_points)[:12],
                    "foundational_source_ids": f_ids[:12],
                    "evidence_source_ids": e_ids[:12],
                }
            )

        return self.run_structured(
            "research_synthesize",
            "researcher",
            INSTRUCTION_SYNTHESIZE,
            ResearchDossier,
            payload,
            post_validator=_clean,
        )
