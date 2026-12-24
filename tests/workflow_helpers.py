"""Shared Phase 4 test helpers: valid workflow payloads and offline HTTP mocks."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from tests.factories import make_draft_question

from cognitive_engine.schemas.article import DraftQuestion, QuestionPlanItem
from cognitive_engine.schemas.common import (
    DedupCategory,
    ExplorationMode,
    ProposalRelationType,
    SourceCategory,
)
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
    import hashlib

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
    ("Statistical mechanics of information ratchets", ["physics"], ExplorationMode.DEEPENING),
    (
        "Enzyme allostery energy landscapes",
        ["life_sciences", "chemistry"],
        ExplorationMode.INTERDISCIPLINARY,
    ),
    ("Catalytic reaction diffusion instabilities", ["chemistry"], ExplorationMode.ADJACENT),
    ("Godel incompleteness formal systems", ["mathematics"], ExplorationMode.DEEPENING),
    (
        "Network epidemic phase transitions",
        ["physics", "social_sciences"],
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


def make_hints(disc: str = "physics") -> ExplorationHints:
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
        # Prefix option texts with question_id to keep cross-question uniqueness irrelevant and
        # in-question option texts distinct and non-duplicate after normalization.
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


def make_knowledge_delta(
    *,
    bad_ids: bool = False,
    cyclic: bool = False,
) -> KnowledgeDelta:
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
                discipline_ids=["physics"],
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


# --------------------------------------------------------------------------
# Offline search & HTTP mocks for ResearchCollector / Researcher tests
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
