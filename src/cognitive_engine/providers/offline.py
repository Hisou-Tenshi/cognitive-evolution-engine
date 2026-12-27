"""Offline deterministic mock router and search/HTTP fixtures for ``--dry-run`` without APIs.

Used by the CLI's default offline dry-run (no real LLM/Embedding/search network calls) and by
unit/E2E tests (via ``tests.workflow_helpers`` re-exports). Everything is deterministic and
in-memory; only temporary MockTransport HTTP responses are produced.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from cognitive_engine.providers.mock import ScriptedMockLLM
from cognitive_engine.schemas.article import DraftOption, DraftQuestion, QuestionPlanItem
from cognitive_engine.schemas.common import (
    AbilityDimension,
    ConfidenceBand,
    DedupCategory,
    ExplorationMode,
    ProposalRelationType,
    QuestionType,
    SourceCategory,
)
from cognitive_engine.schemas.difficulty import TeachingDimensions, TeachingSpec, ZPDReport
from cognitive_engine.schemas.exploration import (
    CandidateValueAssessment,
    CandidateValueBatch,
    DedupDecision,
    DedupDecisionBatch,
    LLMCandidateScores,
)
from cognitive_engine.schemas.knowledge import (
    ConceptMapping,
    DeepenedConcept,
    KnowledgeDelta,
    NewConceptProposal,
    RelationProposal,
)
from cognitive_engine.schemas.workflow import (
    CandidateBatch,
    DraftArticle,
    ExplorationDirection,
    ExplorationHints,
    LearningPlan,
    QuestionAlignment,
    RawCandidateItem,
    ResearchDossier,
    ResearchPlan,
    ReviewChecks,
    ReviewIssue,
    ReviewReport,
    SourcedPoint,
)


def user_json(messages: list[dict[str, str]]) -> dict[str, Any]:
    """Extract the original user context JSON (first user message; retries append hints after)."""
    for m in messages:
        if m["role"] == "user":
            return json.loads(m["content"])
    raise AssertionError("No user message in mock LLM call")


def raw_item(
    title: str,
    discipline_ids: list[str],
    mode: ExplorationMode = ExplorationMode.DEEPENING,
    *,
    subdiscipline_ids: list[str] | None = None,
    slug: str = "mock-slug",
    keywords: list[str] | None = None,
    desc_chars: int = 150,
) -> RawCandidateItem:
    kws = keywords or [f"kw-{hashlib.sha256(title.encode()).hexdigest()[:8]}", "alpha", "beta"]
    desc = (
        f"Mechanism study of {title}: how causal feedback loops, boundary conditions and "
        f"emergent dynamics interact under controlled perturbations. "
    )
    while len(desc) < desc_chars:
        desc += "Additional mechanism detail and causal analysis. "
    return RawCandidateItem(
        title=title,
        topic_description=desc[:600],
        discipline_ids=discipline_ids,
        subdiscipline_ids=subdiscipline_ids or [],
        keywords=kws[:8],
        slug_hint=slug,
        exploration_mode=mode,
    )


DEFAULT_CAND_SPECS = [
    (
        "Statistical mechanics of information ratchets",
        ["math_natural_sciences"],
        ExplorationMode.DEEPENING,
    ),
    (
        "Enzyme allostery energy landscapes",
        ["medicine_health", "math_natural_sciences"],
        ExplorationMode.INTERDISCIPLINARY,
    ),
    (
        "Catalytic reaction diffusion instabilities",
        ["math_natural_sciences"],
        ExplorationMode.ADJACENT,
    ),
    (
        "Godel incompleteness formal systems",
        ["philosophy_religion_thought"],
        ExplorationMode.DEEPENING,
    ),
    (
        "Network epidemic phase transitions",
        ["math_natural_sciences", "society_culture_anthropology"],
        ExplorationMode.FRONTIER,
    ),
]


def default_candidate_batch() -> CandidateBatch:
    return CandidateBatch(
        candidates=[
            raw_item(t, d, m, slug=f"topic-{i + 1}", keywords=[f"key{i}a", f"key{i}b", f"key{i}c"])
            for i, (t, d, m) in enumerate(DEFAULT_CAND_SPECS)
        ]
    )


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


def make_hints(disc: str = "math_natural_sciences") -> ExplorationHints:
    return ExplorationHints(
        direction_suggestions=[
            ExplorationDirection(discipline_id=disc, angle="Mechanism bridges across scales"),
            ExplorationDirection(discipline_id="nonexistent_discipline", angle="Bad id angle"),
        ],
        mode_hints={"deepening": "Focus on causal derivations", "bad_mode": "ignore"},
        avoid_directions=["generic history of science surveys"],
    )


def make_value_batch(candidates: Sequence[dict[str, Any]]) -> CandidateValueBatch:
    return CandidateValueBatch(
        assessments=[
            CandidateValueAssessment(
                candidate_id=c["candidate_id"],
                scores=LLMCandidateScores(
                    knowledge_value=0.8,
                    interdisciplinary_value=0.7,
                    novelty_value=0.75,
                    reasons="High mechanistic clarity and cross-domain explanatory value.",
                ),
            )
            for c in candidates
        ]
    )


def make_dedup_batch(
    candidates: Sequence[dict[str, Any]],
    category: DedupCategory = DedupCategory.BRAND_NEW,
    extra_overlap: bool = False,
) -> DedupDecisionBatch:
    return DedupDecisionBatch(
        decisions=[
            DedupDecision(
                candidate_id=c["candidate_id"],
                category=category,
                overlapping_article_ids=(
                    ["20261224-nonexistent-overlap"]
                    + (c.get("allowed_overlapping_article_ids", [])[:1] if extra_overlap else [])
                ),
                reason="Mock concept-level judgement based on recalled summaries.",
                angle="Fresh mechanistic angle",
            )
            for c in candidates
        ]
    )


def make_learning_plan() -> LearningPlan:
    return LearningPlan(
        core_thesis="Local fluctuations drive macroscopic organization through feedback loops.",
        core_questions=[
            "How does microscopic interaction produce collective order?",
            "Why do boundary conditions change the stability of attractors?",
            "When does linear intuition fail to predict nonlinear response?",
        ],
        learning_objectives=[
            "Explain the core feedback mechanism from first principles",
            "Distinguish equilibrium from driven non-equilibrium regimes",
            "Apply the mechanism to predict outcomes in a new case",
        ],
        research_focus=[
            "Foundational derivation and textbook definitions",
            "Experimental evidence and measured scaling laws",
            "Failure modes and boundary conditions",
        ],
        causal_chain_sketch="Microscopic coupling -> fluctuation -> collective shift.",
    )


def make_research_plan(prefix: str = "ratchet") -> ResearchPlan:
    return ResearchPlan(
        queries=[
            f"{prefix} textbook principles course",
            f"{prefix} thermodynamics encyclopedia",
            f"{prefix} experiment stochastic trajectory",
            f"{prefix} empirical measurement journal",
        ],
        foundational_focus=["Core definitions and energy bookkeeping"],
        evidence_focus=["Experimental fluctuation measurements"],
        priority_domains=["plato.stanford.edu", "https://ocw.mit.edu/courses/ignored"],
        seed_urls=[],
    )


def make_dossier(source_ids: list[str]) -> ResearchDossier:
    sids = source_ids[:3] if source_ids else ["src_000000000001"]
    return ResearchDossier(
        topic_summary=(
            "Fluctuation-driven transport converts random thermal motion into directed work "
            "through time-asymmetric potentials and non-equilibrium reservoirs."
        ),
        core_mechanism_summary=(
            "The mechanism relies on broken detailed balance: an oscillating potential barrier "
            "rectifies thermal Brownian motion when combined with spatial asymmetry. Without "
            "continuous free energy input the system relaxes back to equilibrium and net flux "
            "vanishes, which explains why perpetual motion is never produced."
        ),
        mechanisms=[
            SourcedPoint(
                statement="Asymmetric barrier tilting modulates transition rates.",
                source_ids=[sids[0]],
            ),
            SourcedPoint(
                statement="Energy input maintains detailed balance violation.",
                source_ids=[sids[-1]],
            ),
        ],
        causal_chains=[
            SourcedPoint(
                statement="Energy input -> barrier modulation -> asymmetric hopping -> drift.",
                source_ids=[sids[0], sids[-1]],
            )
        ],
        key_facts=[
            SourcedPoint(
                statement="Flux reverses sign in the adiabatic limit.",
                source_ids=[sids[0]],
            )
        ],
        data_points=[],
        intuitive_analogies=["Ratchet wrench allowing forward slip only"],
        controversies=["Inertia contribution remains model-dependent."],
        boundary_conditions=["Net current vanishes at equilibrium with one heat bath."],
        common_misconceptions=["A ratchet extracts work from a single thermal bath indefinitely."],
        foundational_source_ids=sids[:1],
        evidence_source_ids=sids[1:2],
    )


def make_draft_question(
    qid: str, qtype: QuestionType, dim: AbilityDimension, objective_index: int = 0
) -> DraftQuestion:
    if qtype == QuestionType.SINGLE_CHOICE:
        cids = ["c1"]
        opts = [
            DraftOption(
                option_id="c1",
                text=f"{qid} 正确机制选项甲",
                note="这是正确选项，因为它直接抓住了因果机制的核心环节",
                misconception=None,
            ),
            DraftOption(
                option_id="c2",
                text=f"{qid} 干扰项乙",
                note="错在把相关关系当成了因果关系",
                misconception="把相关关系当作因果关系",
            ),
            DraftOption(
                option_id="c3",
                text=f"{qid} 干扰项丙",
                note="错在忽略了边界条件",
                misconception="忽略边界条件的绝对化推断",
            ),
            DraftOption(
                option_id="c4",
                text=f"{qid} 干扰项丁",
                note="错在偷换了概念尺度",
                misconception="偷换宏观与微观尺度概念",
            ),
        ]
    else:
        cids = ["c1", "c2"]
        opts = [
            DraftOption(
                option_id="c1",
                text=f"{qid} 正确机制选项甲",
                note="正确项一，符合基本机制推导",
                misconception=None,
            ),
            DraftOption(
                option_id="c2",
                text=f"{qid} 正确机制选项乙",
                note="正确项二，与甲共同构成完整机制",
                misconception=None,
            ),
            DraftOption(
                option_id="c3",
                text=f"{qid} 干扰项丙",
                note="干扰项，只在特定条件下成立",
                misconception="把特例条件外推到一般情形",
            ),
            DraftOption(
                option_id="c4",
                text=f"{qid} 干扰项丁",
                note="干扰项，方向因果相反",
                misconception="颠倒原因与结果的方向",
            ),
        ]
    return DraftQuestion(
        question_id=qid,
        question_type=qtype,
        dimension=dim,
        question=f"{qid}：根据文章讲解的原理，下列哪些表述准确描述了其内在机制？",
        options=opts,
        correct_option_ids=cids,
        explanation="该题综合考察文章第三部分的因果机制链条与适用边界条件，需要区分表象与本质。",
        objective_index=objective_index,
    )


def make_draft(
    question_plan: Sequence[QuestionPlanItem],
    source_ids: Sequence[str],
    *,
    target_chars: int = 2600,
    marker: str = "base",
    citations: bool = True,
) -> DraftArticle:
    sids = list(source_ids) or ["src_000000000001"]
    cite = f"[^{sids[0]}]" if citations else ""
    body = (
        f"## Core mechanism ({marker})\n\n"
        "A fluctuation ratchet operates by periodically modulating an asymmetric potential energy "
        f"landscape so that forward transitions outnumber backward transitions{cite}. At thermal "
        "equilibrium with a single reservoir, detailed balance forces the net current to zero, a "
        "fundamental constraint from the second law of thermodynamics.\n\n"
        "### Causal chain and boundary conditions\n"
        "External work first tilts the periodic potential; particles slide downhill during the "
        "tilted phase and are localized by the sawtooth wells when the barrier is restored. "
        f"Experimental trajectories confirm drift velocity dependence on frequency{cite}.\n\n"
    )
    filler = (
        "The transition rate between adjacent wells follows an Arrhenius-like exponential "
        "dependence on barrier height, which means small changes in asymmetry amplify into large "
        "changes in net probability flux. Feedback between local occupancy and barrier shape "
        "further modifies the effective diffusion coefficient away from its free value.\n\n"
    )
    while len(body) < target_chars:
        body += filler
    body = body[: min(target_chars, 11000)]

    qs: list[DraftQuestion] = []
    for i, item in enumerate(question_plan):
        dq = make_draft_question(
            item.question_id, item.question_type, item.dimension, objective_index=i % 3
        )
        dq.options = [
            opt.model_copy(update={"text": f"{item.question_id}-{idx} {opt.text}"})
            for idx, opt in enumerate(dq.options, start=1)
        ]
        qs.append(dq)
    summary = (
        "本文系统解释非平衡涨落棘轮如何把随机热运动转化为定向输运，推导速率不对称与驱动力频率的关系，"
        "说明细致平衡破缺的能量来源，并澄清永动机误解与适用边界条件。"
    )
    while len(summary) < 90:
        summary += "补充机制推导与边界说明，确保摘要信息完整且长度达标。"
    return DraftArticle(
        title=f"涨落棘轮如何把随机热运动转化为定向输运 {marker}"[:110],
        summary=summary[:380],
        body_markdown=body,
        core_concept_names=["布朗运动", "细致平衡", "势能棘轮"],
        questions=qs,
    )


def make_review_report(
    verdict: str = "pass",
    question_ids: Sequence[str] = ("q1", "q2", "q3", "q4", "q5", "q6"),
    *,
    failed_check: str | None = None,
    critical: bool = False,
    lit_tendency: str = "none",
    misaligned_qids: Sequence[str] = (),
    omit_question: bool = False,
) -> ReviewReport:
    checks = {k: True for k in ReviewChecks.model_fields}
    if failed_check:
        checks[failed_check] = False
    issues: list[ReviewIssue] = []
    if critical:
        issues.append(
            ReviewIssue(
                severity="critical",
                category="mechanism",
                description="核心推导因果倒置",
                suggestion="重写第三节推导",
            )
        )
    bad_q = set(misaligned_qids)
    align = [
        QuestionAlignment(
            question_id=qid,
            aligned=qid not in bad_q,
            comment="ok" if qid not in bad_q else "题型与目标不符",
        )
        for qid in question_ids
        if not (omit_question and qid == question_ids[0])
    ]
    return ReviewReport(
        verdict=verdict,  # type: ignore[arg-type]
        checks=ReviewChecks(**checks),
        literature_review_tendency=lit_tendency,  # type: ignore[arg-type]
        issues=issues,
        questions_alignment=align,
        summary="Mock review report summary with sufficient detail.",
    )


def make_knowledge_delta(*, bad_ids: bool = False, cyclic: bool = False) -> KnowledgeDelta:
    mappings = []
    deepened = []
    if bad_ids:
        mappings.append(
            ConceptMapping(mentioned_name="布朗运动", existing_concept_id="cpt_0000000000ff")
        )
        deepened.append(DeepenedConcept(concept_id="cpt_0000000000ee", note="不存在的概念深化说明"))
    relations: list[RelationProposal] = []
    if cyclic:
        relations = [
            RelationProposal(
                subject_concept_name="A循环甲",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="B循环乙",
                rationale="A prerequisite of B",
            ),
            RelationProposal(
                subject_concept_name="B循环乙",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="A循环甲",
                rationale="B prerequisite of A",
            ),
        ]
    return KnowledgeDelta(
        covered_topic_statement="本文讲解了涨落棘轮在非平衡驱动下实现定向输运的统计力学机制与热力学边界。",
        new_concepts=[
            NewConceptProposal(
                name="势能棘轮" if cyclic else "布朗棘轮势场",
                description="一类利用空间非对称周期势场与时间调制打破细致平衡，从而实现定向粒子输运的物理机制模型。",
                discipline_ids=["math_natural_sciences"],
                aliases=["ratchet potential"],
                suggested_prerequisite_names=[],
            )
        ],
        concept_mappings=mappings,
        deepened_concepts=deepened,
        covered_theories=[],
        new_relations=relations,
        keyword_merges=[],
        future_exploration_leads=["量子相干效应如何改变棘轮输运效率", "活性粒子群体中的非互惠耦合"],
    )


def make_zpd_report() -> ZPDReport:
    return ZPDReport(
        in_zpd=True,
        rationale="基于最近发展区的测试评估：现有直觉锚点足以桥接该主题核心机制",
        prerequisites_mastered=["基础逻辑"],
        prerequisites_to_bridge=[],
        intuition_anchors=["用地图比例尺理解尺度缩放"],
        scaffold_suggestions=["先给生活案例再给形式定义"],
        new_concept_budget=5,
        teaching_dimensions=TeachingDimensions(
            concept_intro_rate=5,
            prereq_explanation_depth=3,
            derivation_depth=4,
            formalism_level=5,
            case_complexity=3,
            interdisciplinary_extension_depth=3,
        ),
    )


def make_teaching_spec() -> TeachingSpec:
    return TeachingSpec(
        concept_intro_rate=2,
        prereq_explanation_depth=3,
        derivation_depth=2,
        formalism_level=2,
        case_complexity=2,
        interdisciplinary_extension_depth=2,
        prerequisites_to_bridge=[],
        intuition_anchors=["日常测量直觉"],
        misconceptions_to_preempt=["把相关关系当作因果"],
        max_new_concepts=5,
        profile_confidence_band=ConfidenceBand.LOW,
        plain_language_emphasis=False,
    )


# --------------------------------------------------------------------------
# Offline search & HTTP mocks
# --------------------------------------------------------------------------
class FakeSearchProvider:
    def __init__(self, fn: Callable[[str, int, SourceCategory], list]) -> None:
        self.fn = fn
        self.calls: list[tuple[str, SourceCategory]] = []
        self.name = "fake"

    def search(self, query: str, limit: int, *, category: SourceCategory):
        self.calls.append((query, category))
        out = self.fn(query, limit, category)
        return out[: max(0, limit)]


def make_search_candidate(
    idx: int,
    category: SourceCategory,
    *,
    prefix: str = "https://www.britannica.com/topic",
    doi: str | None = None,
    title: str | None = None,
):
    from cognitive_engine.research.types import SearchResultCandidate
    from cognitive_engine.schemas.common import AccessLevel, SourceKind

    return SearchResultCandidate(
        title=title or f"Thermodynamic mechanism principle study {category.value} {idx}",
        url=f"{prefix}-{category.value}-{idx}",
        doi=doi,
        authors=["A. Author"],
        published_year=2021,
        source_kind=(
            SourceKind.TEXTBOOK_COURSE
            if category == SourceCategory.FOUNDATIONAL
            else SourceKind.JOURNAL_PAPER
        ),
        access_level=AccessLevel.ABSTRACT_AND_METADATA,
        source_category=category,
        abstract=(
            "Brownian ratchets convert nonequilibrium fluctuations into directed motion. "
            "This abstract describes the experimental setup and measured current."
        ),
    )


def normal_search_fn(query: str, limit: int, category: SourceCategory):
    from cognitive_engine.schemas.common import SourceCategory as SC

    if query.upper().startswith("SHORTFALL"):
        if "textbook" in query.lower():
            return [
                make_search_candidate(i, SC.FOUNDATIONAL, prefix="https://bad.test/unreachable")
                for i in range(2)
            ]
        return []
    return [
        make_search_candidate(10 * i + j, category)
        for i, _ in enumerate([query[:3]])
        for j in range(2)
    ]


def offline_http_handler(
    request: httpx.Request,
    *,
    doi_titles: dict[str, str] | None = None,
) -> httpx.Response:
    url = str(request.url)
    host = request.url.host or ""
    path = request.url.path

    if host == "api.openalex.org" and request.url.params.get("filter", "").startswith("doi:"):
        doi = request.url.params["filter"][4:]
        title = (doi_titles or {}).get(doi, "Unrelated completely different publication title")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": title,
                        "display_name": title,
                        "publication_year": 2022,
                        "authorships": [{"author": {"display_name": "Verified Author"}}],
                    }
                ]
            },
        )
    if host == "api.crossref.org" and path.startswith("/works/") and path != "/works":
        doi = path[len("/works/") :]
        title = (doi_titles or {}).get(doi, "Unrelated completely different crossref title")
        return httpx.Response(200, json={"message": {"title": [title], "type": "journal-article"}})

    if "bad.test" in host or "unreachable" in url:
        return httpx.Response(503, text="Service Unavailable")

    html_body = (
        f"<html><head><title>Verified Page {path[-12:]}</title></head><body>"
        "This page explains Brownian ratchet thermodynamics, detailed balance and non-equilibrium "
        "steady states in extensive mechanistic detail suitable for research verification. "
        "Additional body text ensures plain text exceeds two hundred characters "
        "and provides concrete source material for citation grounding and synthesis."
        "</body></html>"
    )
    return httpx.Response(200, headers={"content-type": "text/html"}, text=html_body)


def make_offline_http_client() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(offline_http_handler))


class OfflineMockRouter:
    """Deterministic stage-aware mock LLM router for offline dry runs (zero network calls)."""

    def __init__(self) -> None:
        self.stage_calls: dict[str, int] = {}
        self.history: list[str] = []
        self.dedup_category: DedupCategory = DedupCategory.BRAND_NEW
        self.dedup_first_fully_covered: bool = False
        self.zpd_in_zpd: bool = True
        self.review_mode: str = "pass"  # pass | always_revise | two_revise
        self.writer_bad_first: int = 0
        self.research_shortfall_first: bool = False
        self.research_fail_with_fatal: bool = False

    def factory(self, cfg, stage_key: str):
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
            return make_zpd_report().model_copy(update={"in_zpd": self.zpd_in_zpd})
        if stage == "learning_plan":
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
            qp = [QuestionPlanItem.model_validate(d) for d in p["question_plan"]]
            sids = [s["source_id"] for s in p["allowed_sources"]]
            chars = 800 if n <= self.writer_bad_first else 2700
            return make_draft(qp, sids, target_chars=chars, marker=f"v{n}")
        if stage == "reviewer":
            qids = [q["question_id"] for q in p["question_plan"]]
            if self.review_mode == "always_revise":
                return make_review_report("pass", qids, failed_check="no_factual_errors")
            if self.review_mode == "two_revise":
                if n <= 2:
                    return make_review_report("revise", qids, misaligned_qids=["q1"])
                return make_review_report("pass", qids)
            return make_review_report("pass", qids)
        if stage == "knowledge_updater":
            return make_knowledge_delta()
        raise AssertionError(f"Unexpected LLM stage {stage}")


def build_offline_pipeline_kwargs() -> dict[str, Any]:
    """Return DailyPipeline constructor kwargs for a fully offline deterministic dry run."""
    from cognitive_engine.providers.mock import HashingMockEmbedding
    from cognitive_engine.research.search import StaticSearchProvider

    router = OfflineMockRouter()
    router.build_shared_mock()
    return {
        "commons_enabled": False,
        "client_factory": router.factory,
        "embedder": HashingMockEmbedding(dim=512),
        "search_providers": [StaticSearchProvider(normal_search_fn)],
        "research_http_client": make_offline_http_client(),
        "_offline_router": router,
    }
