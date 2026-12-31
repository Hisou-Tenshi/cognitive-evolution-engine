"""Unit tests for Phase 4 Agents, Context Assembly, hard gates and ResearchCollector."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from tests.factories import make_article, make_concept, make_zpd_report
from tests.workflow_helpers import (
    FakeSearchProvider,
    default_candidate_batch,
    make_dedup_batch,
    make_dossier,
    make_draft,
    make_hints,
    make_learning_plan,
    make_offline_http_client,
    make_review_report,
    make_search_candidate,
    make_value_batch,
    normal_search_fn,
    raw_item,
    user_json,
)

from cognitive_engine.agents.explorer import ExplorerAgent
from cognitive_engine.agents.knowledge_updater import (
    apply_clean_delta,
    sanitize_knowledge_delta,
)
from cognitive_engine.agents.planner import PlannerAgent
from cognitive_engine.agents.researcher import ResearcherAgent
from cognitive_engine.agents.reviewer import enforce_review_overrides
from cognitive_engine.agents.zpd_assessor import ZPDAssessorAgent
from cognitive_engine.core.budget import BudgetGuard, BudgetLimits
from cognitive_engine.core.config import (
    Settings,
    load_disciplines,
    load_settings,
)
from cognitive_engine.core.context import ContextAssembler, context_token_size
from cognitive_engine.core.errors import (
    BudgetExceededError,
    ConfigError,
    FatalError,
    RetryableError,
    SchemaValidationError,
)
from cognitive_engine.knowledge.question_plan import generate_question_plan
from cognitive_engine.knowledge.zpd import ProfileSignals
from cognitive_engine.providers.mock import ScriptedMockLLM
from cognitive_engine.providers.openai_compatible import OpenAICompatibleLLMProvider
from cognitive_engine.publishing.gates import build_final_questions, check_draft_hard_gates
from cognitive_engine.research.pipeline import ResearchCollector
from cognitive_engine.research.search import (
    CrossrefSearchProvider,
    OpenAlexSearchProvider,
    StaticSearchProvider,
    reconstruct_openalex_abstract,
)
from cognitive_engine.research.types import ResearchMaterials
from cognitive_engine.research.verify import is_safe_public_url, normalize_doi
from cognitive_engine.retrieval.dedup import apply_dedup_decisions
from cognitive_engine.schemas.common import (
    CandidateStatus,
    DedupCategory,
    EmbeddingNamespace,
    ExplorationMode,
    ProposalRelationType,
    RelationType,
    SourceCategory,
    SourceKind,
)
from cognitive_engine.schemas.exploration import RecallPacket, TopicCandidate
from cognitive_engine.schemas.knowledge import (
    ConceptMapping,
    ConceptRegistry,
    ConceptRelation,
    DeepenedConcept,
    KeywordRegistry,
    KnowledgeDelta,
    NewConceptProposal,
    RelationProposal,
    TheoryRegistry,
)
from cognitive_engine.schemas.workflow import (
    CandidateBatch,
    ResearchPlan,
)
from cognitive_engine.selection.coverage import compute_coverage
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.time import utc_now_iso


@pytest.fixture
def taxonomy() -> Taxonomy:
    return Taxonomy(load_disciplines())


@pytest.fixture
def budget(settings: Settings) -> BudgetGuard:
    return BudgetGuard(BudgetLimits.from_settings(settings), settings.llm.pricing)


# --------------------------------------------------------------- Context tests
def test_context_budgets_and_selection_profile_isolation(settings: Settings, taxonomy: Taxonomy):
    ctx_asm = ContextAssembler(settings)
    from cognitive_engine.schemas.article import ArticleSummary

    arts = [
        make_article(
            article_id=f"202612{i + 1:02d}-test-topic-{i}",
            title=f"Article title number {i} about thermodynamics",
        )
        for i in range(25)
    ]
    summaries = [ArticleSummary.from_article(a) for a in arts]
    coverage = compute_coverage(arts, taxonomy)
    ec = ctx_asm.explorer_context(
        coverage=coverage,
        taxonomy=taxonomy,
        recent_articles=summaries,
        anchor_concepts=[make_concept(f"Entropy Concept {i}", i) for i in range(40)],
    )
    assert context_token_size(ec) <= 8000
    assert len(ec["recent_articles"]) <= 20
    assert len(ec["knowledge_anchors"]) <= 15
    assert '"profile_summary"' not in json.dumps(ec, ensure_ascii=False)
    # Most under-covered discipline appears first (all zero shares -> stable id order).
    assert len(ec["discipline_coverage"]) == len(taxonomy.discipline_ids())

    # Dedup judge context never leaks raw cosine scores.
    tcs = [
        TopicCandidate(
            candidate_id="cand_0123456789ab",
            run_id="20261224T000000Z-abc123",
            created_at=utc_now_iso(),
            title="Information entropy and statistical ensembles",
            topic_description=(
                "How probability distributions over microstates define entropy and heat capacity."
            ),
            discipline_ids=["math_natural_sciences"],
            primary_discipline_id="math_natural_sciences",
            keywords=["entropy", "ensemble", "statistics"],
            slug_hint="entropy",
            exploration_mode=ExplorationMode.DEEPENING,
        )
    ]
    from cognitive_engine.schemas.exploration import SearchHit

    pk = RecallPacket(
        candidate_id=tcs[0].candidate_id,
        query_text_hash="a" * 64,
        hits_by_namespace={
            "article_summary": [
                SearchHit(
                    namespace=EmbeddingNamespace.ARTICLE_SUMMARY,
                    entity_type="article",
                    entity_id="20261201-test-topic-0",
                    article_id="20261201-test-topic-0",
                    score=0.93,
                    text_hash="b" * 64,
                )
            ]
        },
        recalled_article_ids=["20261201-test-topic-0"],
        recalled_entity_ids=[c.concept_id for c in [make_concept("Entropy")]],
    )
    amap = {s.article_id: s for s in summaries}
    cmap = {"Entropy": make_concept("Entropy")}
    cmap = {c.concept_id: c for c in cmap.values()}
    dc = ctx_asm.dedup_judge_context([(tcs[0], pk)], amap, cmap)
    dumped = json.dumps(dc, ensure_ascii=False)
    assert '"score"' not in dumped
    assert dc["candidates"][0]["allowed_overlapping_article_ids"] == ["20261201-test-topic-0"]

    big_sources = [
        {
            "source_id": f"src_{i:012x}",
            "title": f"Source {i}",
            "text": "x" * 12000,
            "source_category": "foundational",
        }
        for i in range(20)
    ]
    lp = make_learning_plan()
    from cognitive_engine.schemas.workflow import ResearchPlan

    rp = ResearchPlan(
        queries=["q one", "q two"],
        foundational_focus=["f1"],
        evidence_focus=["e1"],
    )
    sc = ctx_asm.research_synthesis_context(tcs[0], lp, rp, big_sources)
    total_chars = sum(len(s["text"]) for s in sc["verified_sources"])
    assert total_chars <= settings.research.max_total_material_chars
    assert all(
        len(s["text"]) <= settings.research.max_chars_per_source for s in sc["verified_sources"]
    )


# ------------------------------------------------------- Agent base retry rules
def test_agent_retry_boundaries_and_no_double_budget_accounting(
    settings: Settings, taxonomy: Taxonomy, budget: BudgetGuard
):
    mock = ScriptedMockLLM(
        [
            make_hints(),
            BudgetExceededError("stop now"),
            FatalError("bad model"),
        ],
        budget=budget,
    )
    agent = ExplorerAgent(
        settings,
        budget,
        taxonomy=taxonomy,
        client_factory=lambda c, s: mock,
        sleep=lambda s: None,
    )
    coverage = compute_coverage([], taxonomy)
    hints = agent.propose_exploration_hints(coverage=coverage, recent_articles=[])
    assert hints.direction_suggestions  # bad discipline removed but good one kept
    assert all(d.discipline_id == "math_natural_sciences" for d in hints.direction_suggestions)
    assert "bad_mode" not in hints.mode_hints
    assert budget.ledger.total_llm_calls == 1
    assert len(mock.calls_for_stage("explorer_hints")) == 1

    with pytest.raises(BudgetExceededError):
        agent.propose_exploration_hints(coverage=coverage, recent_articles=[])
    assert len(mock.calls_for_stage("explorer_hints")) == 2  # no retry on budget exceeded

    with pytest.raises(FatalError):
        agent.propose_exploration_hints(coverage=coverage, recent_articles=[])
    assert len(mock.calls_for_stage("explorer_hints")) == 3  # no retry on fatal error


def test_agent_does_not_add_retry_after_provider_exhaustion(
    settings: Settings, taxonomy: Taxonomy, budget: BudgetGuard
):
    mock = ScriptedMockLLM([RetryableError("provider exhausted"), make_hints()], budget=budget)
    agent = ExplorerAgent(
        settings,
        budget,
        taxonomy=taxonomy,
        client_factory=lambda c, s: mock,
        sleep=lambda s: None,
    )
    with pytest.raises(RetryableError):
        agent.propose_exploration_hints(coverage=compute_coverage([], taxonomy), recent_articles=[])
    # The real HTTP provider already spent llm.max_retries; the Agent must not retry it again.
    assert len(mock.calls_for_stage("explorer_hints")) == 1


def _retry_fallback_settings(config_dir: Path, *, max_retries: int) -> Settings:
    return load_settings(
        config_dir=config_dir,
        environ={
            "LLM_API_KEY": "sk-default-1234567890abcdef",
            "ALT_PROVIDER_KEY": "sk-alt-secret-abcdef123456",
        },
        overrides={
            "llm": {
                "model": "deepseek-default",
                "base_url": "https://deepseek.example/v1",
                "max_retries": max_retries,
                "fallback_to_default": True,
                "stage_overrides": {
                    "explorer": {
                        "model": "explorer-alt",
                        "base_url": "https://alt.example/v1",
                        "api_key_env": "ALT_PROVIDER_KEY",
                    }
                },
            }
        },
    )


def _hints_response() -> httpx.Response:
    payload = make_hints().model_dump(mode="json")
    return httpx.Response(
        200,
        json={
            "model": "fallback-model",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                }
            ],
            "usage": {"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
        },
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ["primary", "base", "secondary", "planner", "official"]),
        ({"LLM_SECONDARY_API_KEY": "base"}, ["primary", "base", "planner", "official"]),
        ({"PLANNER_API_KEY": "official"}, ["primary", "base", "secondary", "official"]),
        ({"EXPLORER_API_KEY": "official"}, ["base", "secondary", "planner", "official"]),
        ({"LLM_API_KEY": "official"}, ["primary", "secondary", "planner", "official"]),
        (
            {"LLM_SECONDARY_API_KEY": " ", "LLM_SECONDARY_MODEL": "unused"},
            ["primary", "base", "planner", "official"],
        ),
        (
            {"EXPLORER_BASE_URL": "https://missing.example", "EXPLORER_API_KEY": ""},
            ["base", "secondary", "planner", "official"],
        ),
        (
            {"DEEPSEEK_OFFICIAL_API_KEY": "", "LLM_EMERGENCY_FALLBACK_ROLE": ""},
            ["primary", "base", "secondary"],
        ),
    ],
)
def test_llm_fallback_order_by_credential(config_dir: Path, overrides, expected, caplog):
    # All non-official candidates deliberately share the same URL and model.
    env = {
        "LLM_BASE_URL": "https://relay.example/v1",
        "LLM_MODEL": "relay-model",
        "LLM_API_KEY": "base",
        "EXPLORER_API_KEY": "primary",
        "LLM_SECONDARY_API_KEY": "secondary",
        "LLM_EMERGENCY_FALLBACK_ROLE": "planner",
        "PLANNER_API_KEY": "planner",
        "DEEPSEEK_OFFICIAL_API_KEY": "official",
        "LLM_STREAM": "false",
        **overrides,
    }
    for name, value in env.items():
        if name.endswith("_API_KEY") and value.strip():
            env[name] = f"test-secret-{value}"
    settings = load_settings(config_dir=config_dir, environ=env)
    budget = BudgetGuard(BudgetLimits.from_settings(settings))
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["Authorization"].removeprefix("Bearer test-secret-")
        seen.append(key)
        body = json.loads(request.content)
        if key == "official":
            assert str(request.url) == "https://api.deepseek.com/chat/completions"
            assert body["model"] == "deepseek-v4-pro"
            assert body["response_format"] == {"type": "json_object"}
        else:
            assert str(request.url) == "https://relay.example/v1/chat/completions"
            assert body["model"] == "relay-model"
        return _hints_response() if key == expected[-1] else httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        agent = ExplorerAgent(
            settings,
            budget,
            taxonomy=Taxonomy(load_disciplines()),
            client_factory=lambda cfg, stage: OpenAICompatibleLLMProvider(
                cfg, budget=budget, http_client=client
            ),
        )
        hints = agent.propose_exploration_hints(
            coverage=compute_coverage([], agent.taxonomy), recent_articles=[]
        )
    assert hints.direction_suggestions
    assert seen == expected
    assert budget.ledger.total_llm_calls == 1
    assert "test-secret-" not in settings.model_dump_json() + caplog.text + repr(agent.fallback_log)


@pytest.mark.parametrize("stop_on_budget", [False, True])
def test_secondary_stops_chain_on_success_or_budget(config_dir: Path, stop_on_budget: bool):
    settings = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_MODEL": "base",
            "LLM_SECONDARY_BASE_URL": "https://backup.example/v1",
            "LLM_SECONDARY_MODEL": "backup",
            "LLM_SECONDARY_API_KEY": "backup-key",
            "LLM_EMERGENCY_FALLBACK_ROLE": "planner",
            "PLANNER_MODEL": "emergency",
            "DEEPSEEK_OFFICIAL_API_KEY": "official-key",
        },
    )
    seen = []

    def factory(cfg, stage):
        seen.append(cfg.model)
        if cfg.model == "base":
            return ScriptedMockLLM(lambda *args: RetryableError("timeout"))
        assert cfg.base_url == "https://backup.example/v1"
        assert cfg.api_key.get_secret_value() == "backup-key"
        if stop_on_budget:
            return ScriptedMockLLM(lambda *args: BudgetExceededError("cap reached"))
        return ScriptedMockLLM(lambda *args: make_hints().model_dump(mode="json"))

    agent = ExplorerAgent(
        settings,
        BudgetGuard(BudgetLimits.from_settings(settings)),
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=factory,
    )
    coverage = compute_coverage([], agent.taxonomy)
    if stop_on_budget:
        with pytest.raises(BudgetExceededError):
            agent.propose_exploration_hints(coverage=coverage, recent_articles=[])
    else:
        hints = agent.propose_exploration_hints(coverage=coverage, recent_articles=[])
        assert hints.direction_suggestions
    assert seen == ["base", "backup"]


def test_explorer_secondary_slot_precedes_base_llm(config_dir: Path):
    settings = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_BASE_URL": "https://base.example/v1",
            "LLM_MODEL": "base-model",
            "LLM_API_KEY": "base-key",
            "EXPLORER_BASE_URL": "https://exp1.example/v1",
            "EXPLORER_MODEL": "exp1-model",
            "EXPLORER_API_KEY": "exp1-key",
            "EXPLORER_SECONDARY_BASE_URL": "https://exp2.example/v1",
            "EXPLORER_SECONDARY_MODEL": "exp2-model",
            "EXPLORER_SECONDARY_API_KEY": "exp2-key",
            "LLM_SECONDARY_BASE_URL": "https://glob2.example/v1",
            "LLM_SECONDARY_MODEL": "glob2-model",
            "LLM_SECONDARY_API_KEY": "glob2-key",
            "DEEPSEEK_OFFICIAL_API_KEY": "official-key",
            "LLM_STREAM": "false",
        },
    )
    budget = BudgetGuard(BudgetLimits.from_settings(settings))
    expected_chain = ["exp1-model", "exp2-model", "base-model", "glob2-model", "deepseek-v4-pro"]

    def run_until(success_model: str) -> list[str]:
        seen: list[str] = []

        def factory(cfg, stage_key):
            seen.append(cfg.model)
            if cfg.model == success_model:
                return ScriptedMockLLM(lambda *args: make_hints().model_dump(mode="json"))
            return ScriptedMockLLM(lambda *args: RetryableError("unavailable"))

        agent = ExplorerAgent(
            settings,
            budget,
            taxonomy=Taxonomy(load_disciplines()),
            client_factory=factory,
        )
        agent.propose_exploration_hints(
            coverage=compute_coverage([], agent.taxonomy), recent_articles=[]
        )
        return seen

    assert run_until("exp1-model") == ["exp1-model"]
    assert run_until("exp2-model") == ["exp1-model", "exp2-model"]
    assert run_until("deepseek-v4-pro") == expected_chain

    # Other roles never inherit EXPLORER_SECONDARY_*.
    ag = ExplorerAgent(
        settings,
        budget,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=lambda c, s: ScriptedMockLLM([]),
    )
    planner_cfg = settings.resolve_stage_llm("value_assess")
    assert "exp2-model" not in [
        c.model for c in ag._ordered_candidates(planner_cfg, "value_assess")
    ]


def test_provider_retry_budget_is_single_layer_then_falls_back(config_dir: Path):
    settings = _retry_fallback_settings(config_dir, max_retries=2)
    budget_guard = BudgetGuard(BudgetLimits.from_settings(settings), settings.llm.pricing)
    calls: list[str] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["model"])
        if body["model"] == "explorer-alt":
            return httpx.Response(503, text="gateway account unstable")
        return _hints_response()

    client = httpx.Client(transport=httpx.MockTransport(handler))
    agent = ExplorerAgent(
        settings,
        budget_guard,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=lambda cfg, stage_key: OpenAICompatibleLLMProvider(
            cfg, budget=budget_guard, http_client=client, sleep=delays.append
        ),
        sleep=delays.append,
    )
    hints = agent.propose_exploration_hints(
        coverage=compute_coverage([], agent.taxonomy), recent_articles=[]
    )
    assert hints.direction_suggestions
    # Exactly 1 + max_retries primary attempts, then exactly one base fallback. No Agent layer
    # retry multiplies the provider's exhausted budget into 6 requests.
    assert calls == ["explorer-alt", "explorer-alt", "explorer-alt", "deepseek-default"]
    assert len(delays) == 2
    assert agent.fallback_log[0]["reason"].startswith("RetryableError")
    assert agent.call_log[-1]["fallback"] is True
    assert budget_guard.ledger.total_llm_calls == 1  # only the fallback HTTP 200


def test_provider_refusal_skips_retries_and_falls_back_immediately(config_dir: Path):
    settings = _retry_fallback_settings(config_dir, max_retries=2)
    budget_guard = BudgetGuard(BudgetLimits.from_settings(settings), settings.llm.pricing)
    calls: list[str] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["model"])
        if body["model"] == "explorer-alt":
            return httpx.Response(
                200,
                json={
                    "model": "explorer-alt",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "抱歉，我无法协助完成这个请求。",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
                },
            )
        return _hints_response()

    client = httpx.Client(transport=httpx.MockTransport(handler))
    agent = ExplorerAgent(
        settings,
        budget_guard,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=lambda cfg, stage_key: OpenAICompatibleLLMProvider(
            cfg, budget=budget_guard, http_client=client, sleep=delays.append
        ),
        sleep=delays.append,
    )
    hints = agent.propose_exploration_hints(
        coverage=compute_coverage([], agent.taxonomy), recent_articles=[]
    )
    assert hints.direction_suggestions
    # One primary reply, zero retry sleeps, zero schema-repair calls, one base fallback.
    assert calls == ["explorer-alt", "deepseek-default"]
    assert delays == []
    assert agent.fallback_log[0]["reason"].startswith("ModelRefusalError")
    assert agent.call_log[-1]["fallback"] is True
    assert budget_guard.ledger.total_llm_calls == 2  # both HTTP 200s consumed tokens


def test_post_validator_contract_retry_exact_bound(
    settings: Settings, budget: BudgetGuard, taxonomy: Taxonomy
):
    cb_json = {"candidates": default_candidate_batch().model_dump(mode="json")["candidates"][:4]}
    cands = ExplorerAgent(
        settings,
        budget,
        taxonomy=taxonomy,
        client_factory=lambda c, s: ScriptedMockLLM([cb_json], budget=budget),
    )
    cands_list = cands.generate_candidates(
        run_id="20261224T000000Z-abc123",
        coverage=compute_coverage([], taxonomy),
        recent_articles=[],
        target_count=4,
        min_valid_count=3,
        allow_supplement=False,
    )

    # Always return incomplete assessments (miss last id) -> post_validator rejects.
    def _incomplete(n, stage, messages, model):
        payload = user_json(messages)
        batch = make_value_batch(payload["candidates"][:-1])
        return batch.model_dump(mode="json")

    bad_mock = ScriptedMockLLM(_incomplete, budget=budget)
    planner = PlannerAgent(
        settings, budget, client_factory=lambda c, s: bad_mock, sleep=lambda s: None
    )
    with pytest.raises(SchemaValidationError):
        planner.assess_candidates(cands_list)
    assert len(bad_mock.calls_for_stage("value_assess")) == 2  # 1 initial + 1 correction


def test_value_assessment_accepts_flat_fields_and_normalizes_to_nested_scores() -> None:
    from cognitive_engine.schemas.exploration import CandidateValueBatch

    batch = CandidateValueBatch.model_validate(
        {
            "assessments": [
                {
                    "candidate_id": "cand_8b11e39f0996",
                    "knowledge_value": 0.82,
                    "interdisciplinary_value": 0.70,
                    "novelty_value": 0.78,
                    "reasons": "机制清楚，可迁移，能讲清边界。",
                }
            ]
        }
    )
    assessment = batch.assessments[0]
    assert assessment.candidate_id == "cand_8b11e39f0996"
    assert assessment.scores.knowledge_value == pytest.approx(0.82)
    assert assessment.scores.interdisciplinary_value == pytest.approx(0.70)
    assert assessment.scores.novelty_value == pytest.approx(0.78)
    assert assessment.scores.reasons == "机制清楚，可迁移，能讲清边界。"
    # Canonical persisted shape remains nested.
    assert set(assessment.model_dump(mode="json")) == {"candidate_id", "scores"}


# --------------------------------------------------------------- Routing tests
def test_three_tier_stage_routing_and_factory_binding(config_dir: Path, budget: BudgetGuard):
    s = load_settings(
        config_dir=config_dir,
        environ={"ALT_PROVIDER_KEY": "sk-alt-secret-abcdef123456"},
        overrides={
            "llm": {
                "model": "base-model",
                "base_url": "https://base.example/v1",
                "max_output_tokens": 8192,
                "stage_overrides": {
                    "planner": {"model": "planner-role-model", "max_output_tokens": 4096},
                    "writer": {"model": "writer-role-model", "temperature": 0.1},
                    "reviewer": {
                        "model": "reviewer-exact-model",
                        "base_url": "https://alt.example/v1",
                        "api_key_env": "ALT_PROVIDER_KEY",
                        "temperature": None,
                    },
                    "bad_cross_host": {"model": "x"},
                },
            }
        },
    )
    lp_cfg = s.resolve_stage_llm("learning_plan")
    assert lp_cfg.model == "planner-role-model"
    assert lp_cfg.max_output_tokens == 4096
    assert lp_cfg.stage_overrides == {}

    w_cfg = s.resolve_stage_llm("writer")
    assert w_cfg.model == "writer-role-model" and w_cfg.temperature == 0.1

    r_cfg = s.resolve_stage_llm("reviewer")
    assert r_cfg.model == "reviewer-exact-model"
    assert r_cfg.base_url == "https://alt.example/v1"
    assert r_cfg.api_key is not None
    assert r_cfg.api_key.get_secret_value() == "sk-alt-secret-abcdef123456"
    assert r_cfg.temperature is None

    z_cfg = s.resolve_stage_llm("zpd")
    assert z_cfg.model == "base-model"

    # Factory receives resolved settings AND binds provider budget to run budget.
    seen: list[tuple[str, str, str]] = []
    created: list[ScriptedMockLLM] = []

    def _factory(cfg, stage_key: str):
        seen.append((stage_key, cfg.model, cfg.base_url))
        m = ScriptedMockLLM(lambda n, st, msgs, model: make_hints().model_dump(mode="json"))
        created.append(m)
        return m

    b2 = BudgetGuard(BudgetLimits.from_settings(s), s.llm.pricing)
    ag = ExplorerAgent(s, b2, taxonomy=Taxonomy(load_disciplines()), client_factory=_factory)
    ag.propose_exploration_hints(coverage=compute_coverage([], ag.taxonomy), recent_articles=[])
    assert seen and seen[0][0] == "explorer_hints" and seen[0][1] == "base-model"
    # Wrapper bound mock.budget -> ledger was charged once (not twice).
    assert b2.ledger.total_llm_calls == 1
    assert created[0].budget is b2

    # Cross-host override without api_key_env must fail safely.
    s_bad = s.model_copy(deep=True)
    s_bad.llm.stage_overrides["explorer_hints"] = s.llm.stage_overrides["reviewer"].model_copy(
        update={"api_key_env": None}
    )
    with pytest.raises(ConfigError):
        s_bad.resolve_stage_llm("explorer_hints")


def test_base_llm_is_universal_final_fallback(config_dir: Path):
    """Stage override missing/broken/failing must fall back to base llm (DeepSeek); budget never."""

    def _settings(stage_overrides: dict, *, fallback: bool = True):
        return load_settings(
            config_dir=config_dir,
            environ={
                "LLM_API_KEY": "sk-default-1234567890abcdef",
                "ALT_PROVIDER_KEY": "sk-alt-secret-abcdef123456",
            },
            overrides={
                "llm": {
                    "model": "deepseek-default",
                    "base_url": "https://deepseek.example/v1",
                    "fallback_to_default": fallback,
                    "stage_overrides": stage_overrides,
                }
            },
        )

    override_ok = {
        "explorer": {
            "model": "explorer-alt",
            "base_url": "https://alt.example/v1",
            "api_key_env": "ALT_PROVIDER_KEY",
        }
    }

    def _run(s, primary_mock, fallback_mock):
        seen: list[tuple[str, str]] = []

        def _factory(cfg, stage_key: str):
            seen.append((cfg.model, stage_key))
            return primary_mock if cfg.model == "explorer-alt" else fallback_mock

        b = BudgetGuard(BudgetLimits.from_settings(s), s.llm.pricing)
        ag = ExplorerAgent(
            s,
            b,
            taxonomy=Taxonomy(load_disciplines()),
            client_factory=_factory,
            sleep=lambda _s: None,
        )
        hints = ag.propose_exploration_hints(
            coverage=compute_coverage([], ag.taxonomy), recent_articles=[]
        )
        return ag, b, seen, hints

    # 1) Stage override endpoint raises FatalError (e.g. model 404) -> base llm fallback.
    s1 = _settings(override_ok)
    primary = ScriptedMockLLM(lambda n, st, m, model: FatalError("model not found"))
    fallback = ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
    ag1, b1, seen1, hints1 = _run(s1, primary, fallback)
    assert hints1.direction_suggestions
    assert seen1 == [("explorer-alt", "explorer_hints"), ("deepseek-default", "explorer_hints")]
    assert len(ag1.fallback_log) == 1
    fb1 = ag1.fallback_log[0]
    assert fb1["from_model"] == "explorer-alt" and fb1["to_model"] == "deepseek-default"
    assert fb1["reason"].startswith("FatalError")
    assert len(primary.calls_for_stage("explorer_hints")) == 1  # FatalError not retried
    assert len(fallback.calls_for_stage("explorer_hints")) == 1
    assert b1.ledger.total_llm_calls == 1  # only fallback success recorded
    assert ag1.call_log[-1]["fallback"] is True

    # 2) Stage override schema/contract exhausted (2 outer attempts) -> base llm fallback.
    primary_bad = ScriptedMockLLM(lambda n, st, m, model: {"not_hints": True})
    fallback2 = ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
    ag2, b2, _, _ = _run(s1, primary_bad, fallback2)
    assert len(primary_bad.calls_for_stage("explorer_hints")) == 2
    assert len(fallback2.calls_for_stage("explorer_hints")) == 1
    assert ag2.fallback_log[0]["reason"].startswith("SchemaValidationError")
    assert b2.ledger.total_llm_calls == 1

    # 3) Stage override misconfigured (missing api_key_env) -> resolve ConfigError -> fallback.
    s3 = _settings(
        {
            "explorer": {
                "model": "explorer-alt",
                "base_url": "https://alt.example/v1",
                "api_key_env": "MISSING_STAGE_KEY",
            }
        }
    )
    unused = ScriptedMockLLM(lambda n, st, m, model: FatalError("must not be called"))
    fallback3 = ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
    ag3, b3, seen3, hints3 = _run(s3, unused, fallback3)
    assert hints3.direction_suggestions
    assert seen3 == [("deepseek-default", "explorer_hints")]
    assert ag3.fallback_log[0]["reason"].startswith("ConfigError")
    assert ag3.fallback_log[0]["from_model"] is None
    assert len(unused.calls) == 0
    assert b3.ledger.total_llm_calls == 1

    # 4) BudgetExceededError on stage override NEVER falls back (hard cap wins).
    s4 = _settings(override_ok)
    primary_budget = ScriptedMockLLM(lambda n, st, m, model: BudgetExceededError("cap reached"))
    fallback4 = ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
    with pytest.raises(BudgetExceededError):
        _run(s4, primary_budget, fallback4)
    assert len(fallback4.calls) == 0

    # 5) fallback_to_default=False disables runtime fallback.
    s5 = _settings(override_ok, fallback=False)
    primary5 = ScriptedMockLLM(lambda n, st, m, model: FatalError("model not found"))
    fallback5 = ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
    with pytest.raises(FatalError):
        _run(s5, primary5, fallback5)
    assert len(fallback5.calls) == 0


def test_primary_endpoint_retryable_exhaustion_triggers_short_cooldown(config_dir: Path):
    """Repeated calls on one run skip a timeout-exhausted primary endpoint during cooldown."""
    s = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_API_KEY": "sk-default-1234567890abcdef",
            "ALT_PROVIDER_KEY": "sk-alt-secret-abcdef123456",
        },
        overrides={
            "llm": {
                "model": "deepseek-default",
                "base_url": "https://deepseek.example/v1",
                "fallback_to_default": True,
                "stage_overrides": {
                    "explorer": {
                        "model": "explorer-alt",
                        "base_url": "https://alt.example/v1",
                        "api_key_env": "ALT_PROVIDER_KEY",
                    }
                },
            }
        },
    )
    primary = ScriptedMockLLM(
        lambda n, st, m, model: RetryableError("LLM stream first-token timeout after 30s")
    )
    fallback = ScriptedMockLLM(
        lambda n, st, m, model: make_hints().model_dump(mode="json")
    )
    seen: list[tuple[str, str]] = []

    def _factory(cfg, stage_key: str):
        seen.append((cfg.model, stage_key))
        return primary if cfg.model == "explorer-alt" else fallback

    b = BudgetGuard(BudgetLimits.from_settings(s), s.llm.pricing)
    ag = ExplorerAgent(
        s,
        b,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=_factory,
        sleep=lambda _s: None,
    )
    for _ in range(2):
        hints = ag.propose_exploration_hints(
            coverage=compute_coverage([], ag.taxonomy), recent_articles=[]
        )
        assert hints.direction_suggestions
    # First call probed primary then fell back; second call skipped primary entirely.
    assert seen == [
        ("explorer-alt", "explorer_hints"),
        ("deepseek-default", "explorer_hints"),
        ("deepseek-default", "explorer_hints"),
    ]
    assert len(primary.calls_for_stage("explorer_hints")) == 1
    assert any("cooling down" in entry["reason"] for entry in ag.fallback_log)


def test_emergency_fallback_role_used_when_primary_and_default_llm_fail(config_dir: Path):
    """Chain: primary -> default llm -> emergency role; budget cap never falls back."""
    s = load_settings(
        config_dir=config_dir,
        environ={
            "LLM_API_KEY": "sk-default-1234567890abcdef",
            "ALT_PROVIDER_KEY": "sk-alt-secret-abcdef123456",
            "EMERG_PROVIDER_KEY": "sk-emerg-secret-abcdef123456",
        },
        overrides={
            "llm": {
                "model": "deepseek-default",
                "base_url": "https://deepseek.example/v1",
                "fallback_to_default": True,
                "emergency_fallback_role": "planner",
                "stage_overrides": {
                    "explorer": {
                        "model": "explorer-alt",
                        "base_url": "https://alt.example/v1",
                        "api_key_env": "ALT_PROVIDER_KEY",
                    },
                    "planner": {
                        "model": "planner-emergency",
                        "base_url": "https://emerg.example/v1",
                        "api_key_env": "EMERG_PROVIDER_KEY",
                    },
                },
            }
        },
    )
    seen: list[str] = []

    def _factory(cfg, stage_key: str):
        seen.append(cfg.model)
        if cfg.model == "explorer-alt":
            return ScriptedMockLLM(
                lambda n, st, m, model: RetryableError("primary connect error")
            )
        if cfg.model == "deepseek-default":
            return ScriptedMockLLM(
                lambda n, st, m, model: RetryableError("default llm connect error")
            )
        return ScriptedMockLLM(
            lambda n, st, m, model: make_hints().model_dump(mode="json")
        )

    b = BudgetGuard(BudgetLimits.from_settings(s), s.llm.pricing)
    ag = ExplorerAgent(
        s,
        b,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=_factory,
        sleep=lambda _: None,
    )
    hints = ag.propose_exploration_hints(
        coverage=compute_coverage([], ag.taxonomy), recent_articles=[]
    )
    assert hints.direction_suggestions
    assert seen == ["explorer-alt", "deepseek-default", "planner-emergency"]
    assert ag.call_log[-1]["model"] == "planner-emergency"
    assert ag.call_log[-1]["fallback"] is True

    # BudgetExceededError on default llm must NEVER fall back to emergency endpoint.
    seen_budget: list[str] = []

    def _budget_factory(cfg, stage_key: str):
        seen_budget.append(cfg.model)
        if cfg.model == "planner-emergency":
            return ScriptedMockLLM(lambda n, st, m, model: make_hints().model_dump(mode="json"))
        return ScriptedMockLLM(lambda n, st, m, model: BudgetExceededError("cap reached"))

    b2 = BudgetGuard(BudgetLimits.from_settings(s), s.llm.pricing)
    ag2 = ExplorerAgent(
        s,
        b2,
        taxonomy=Taxonomy(load_disciplines()),
        client_factory=_budget_factory,
        sleep=lambda _: None,
    )
    with pytest.raises(BudgetExceededError):
        ag2.propose_exploration_hints(
            coverage=compute_coverage([], ag2.taxonomy), recent_articles=[]
        )
    assert "planner-emergency" not in seen_budget


# ------------------------------------------------------------- Explorer rules
def test_explorer_tag_cleanup_frontier_demotion_and_supplements(
    settings: Settings, taxonomy: Taxonomy, budget: BudgetGuard
):
    # Build coverage where physics share = 1.0 (>= cold threshold 0.03 -> not cold).
    arts = [
        make_article(article_id=f"20261201-p-{i}", discipline_ids=["math_natural_sciences"])
        for i in range(4)
    ]
    cov = compute_coverage(arts, taxonomy)
    assert (
        cov.long_term_shares["math_natural_sciences"]
        >= settings.selection.cold_discipline_threshold
    )

    batch1 = CandidateBatch(
        candidates=[
            raw_item("Alien topic", ["alien_studies"], slug="alien"),
            raw_item(
                "Single discipline inter",
                ["math_natural_sciences"],
                ExplorationMode.INTERDISCIPLINARY,
                slug="inter-one",
            ),
            raw_item(
                "Physics frontier ratchet",
                ["math_natural_sciences"],
                ExplorationMode.FRONTIER,
                slug="phys-frontier",
                keywords=["ratchet", "entropy", "flux"],
            ),
            raw_item(
                "Avoided duplicate title",
                ["engineering_technology_information"],
                slug="avoided",
                keywords=["set", "group", "ring"],
            ),
        ]
    )
    batch2 = CandidateBatch(
        candidates=[
            raw_item(
                "Math category theory limits",
                ["engineering_technology_information"],
                slug="cat",
                keywords=["limit", "colimit", "functor"],
            ),
            raw_item(
                "Biology membrane potential dynamics",
                ["medicine_health"],
                slug="mem",
                keywords=["ion", "pump", "voltage"],
            ),
        ]
    )
    queue = [batch1, batch2]
    mock = ScriptedMockLLM(
        lambda n, st, msgs, model: queue.pop(0).model_dump(mode="json"),
        budget=budget,
    )
    ex = ExplorerAgent(settings, budget, taxonomy=taxonomy, client_factory=lambda c, s: mock)
    out = ex.generate_candidates(
        run_id="20261224T000000Z-abc123",
        coverage=cov,
        recent_articles=[],
        avoid_titles=["Avoided duplicate title"],
        target_count=3,
        min_valid_count=3,
    )
    assert len(out) == 3
    assert len(mock.calls_for_stage("explorer_candidates")) == 2  # initial + 1 supplement
    frontier_demoted = [c for c in out if c.title == "Physics frontier ratchet"][0]
    assert frontier_demoted.exploration_mode == ExplorationMode.ADJACENT
    assert all(c.slug_hint and c.status == CandidateStatus.PROPOSED for c in out)

    # allow_supplement=False -> exactly one LLM call and fails if below min_valid_count.
    m2 = ScriptedMockLLM([batch1], budget=BudgetGuard(BudgetLimits.from_settings(settings)))
    b3 = BudgetGuard(BudgetLimits.from_settings(settings))
    ex2 = ExplorerAgent(
        settings, b3, taxonomy=taxonomy, client_factory=lambda c, s: m2, sleep=lambda s: None
    )
    m2.budget = b3
    with pytest.raises(SchemaValidationError):
        ex2.generate_candidates(
            run_id="20261224T000000Z-abc123",
            coverage=cov,
            recent_articles=[],
            target_count=5,
            min_valid_count=5,
            allow_supplement=False,
        )
    assert len(m2.calls_for_stage("explorer_candidates")) == 1


# ------------------------------------------------- Planner & dedup policy rules
def test_planner_dedup_whitelist_and_allow_new_case_semantics(
    settings: Settings, budget: BudgetGuard, taxonomy: Taxonomy
):
    mock = ScriptedMockLLM(
        lambda n, st, msgs, model: make_dedup_batch(
            user_json(msgs)["candidates"], DedupCategory.RELATED_NEW, extra_overlap=True
        ).model_dump(mode="json"),
        budget=budget,
    )
    planner = PlannerAgent(settings, budget, client_factory=lambda c, s: mock)
    c = TopicCandidate(
        candidate_id="cand_0123456789ab",
        run_id="20261224T000000Z-abc123",
        created_at=utc_now_iso(),
        title="Thermodynamic entropy production",
        topic_description=("Entropy production in driven stochastic systems far from equilibrium.")[
            :120
        ],
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["entropy", "fluctuation", "thermodynamics"],
        slug_hint="entropy-production",
        exploration_mode=ExplorationMode.DEEPENING,
    )
    pk = RecallPacket(
        candidate_id=c.candidate_id,
        query_text_hash="a" * 64,
        recalled_article_ids=["20261201-allowed-article"],
        recalled_entity_ids=[],
    )
    from cognitive_engine.schemas.article import ArticleSummary

    existing_summary = ArticleSummary.from_article(
        make_article(article_id="20261201-allowed-article")
    )
    decisions = planner.judge_duplicates(
        [(c, pk)], articles_by_id={existing_summary.article_id: existing_summary}, concepts_by_id={}
    )
    assert decisions[0].overlapping_article_ids == ["20261201-allowed-article"]  # bogus id stripped

    # Policy: allow_new_case_only=True keeps ONLY new_case; default excludes only fully_covered.
    for allow_flag, expected_statuses in (
        (False, ["eligible", "eligible", "excluded"]),
        (True, ["excluded", "eligible", "excluded"]),
    ):
        cats = [
            DedupCategory.RELATED_NEW,
            DedupCategory.NEW_CASE,
            DedupCategory.FULLY_COVERED,
        ]
        decs = [
            make_dedup_batch([{"candidate_id": f"cand_{i:012d}"}], cat).decisions[0]
            for i, cat in enumerate(cats, start=1)
        ]
        cs = [c.model_copy(update={"candidate_id": f"cand_{i:012d}"}) for i in range(1, 4)]
        applied = apply_dedup_decisions(cs, decs, {}, allow_new_case_only=allow_flag)
        assert [x.dedup_verdict.status.value for x in applied] == expected_statuses


# ------------------------------------------------------------------- ZPD tests
def test_zpd_assessor_difficulty_caps_and_plain_language(
    settings: Settings, budget: BudgetGuard, taxonomy: Taxonomy
):
    rep = make_zpd_report().model_copy(update={"in_zpd": False})
    mock = ScriptedMockLLM([rep], budget=budget)
    zpd = ZPDAssessorAgent(settings, budget, client_factory=lambda c, s: mock)
    cand = TopicCandidate(
        candidate_id="cand_0123456789ab",
        run_id="20261224T000000Z-abc123",
        created_at=utc_now_iso(),
        title="Gauge symmetry and fiber bundles",
        topic_description=("Local gauge invariance and its role in fundamental interactions."),
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["gauge", "symmetry", "bundle"],
        slug_hint="gauge",
        exploration_mode=ExplorationMode.DEEPENING,
    )
    sig = ProfileSignals(
        discipline_id="math_natural_sciences",
        mean_overall=0.62,
        confidence_overall=0.1,
        guessing_ratio=0.0,
        unreadable_ratio=0.45,
        signal_sample_size=10,
        top_misconceptions=["把规范不变性当成守恒定律本身"],
    )
    report, spec = zpd.assess(cand, signals=[sig])
    assert report.in_zpd is False  # descriptive only, never rejects candidate
    assert spec.profile_confidence_band.value == "low"
    assert spec.concept_intro_rate <= 3 and spec.formalism_level <= 3
    assert spec.plain_language_emphasis is True
    assert spec.misconceptions_to_preempt == sig.top_misconceptions


# ------------------------------------------------------------- Researcher tests
def test_researcher_plan_cleanup_synthesis_whitelist_and_insufficient_guard(
    settings: Settings, budget: BudgetGuard, taxonomy: Taxonomy
):
    from cognitive_engine.schemas.workflow import ResearchPlan

    dirty_plan = ResearchPlan(
        queries=["  entropy   textbook  ", "ENTROPY TEXTBOOK", "entropy lecture notes"],
        foundational_focus=["basic definitions"],
        evidence_focus=["experiments"],
        priority_domains=["https://plato.stanford.edu/entries/x/", "bad domain!"],
        seed_urls=["http://127.0.0.1/admin", "https://plato.stanford.edu/entries/entropy/"],
    )
    mock = ScriptedMockLLM(
        lambda n, st, msgs, model: dirty_plan.model_dump(mode="json"),
        budget=budget,
    )
    r = ResearcherAgent(
        settings,
        budget,
        client_factory=lambda c, s: mock,
        search_providers=[StaticSearchProvider({})],
        http_client=make_offline_http_client(),
    )
    cand = TopicCandidate(
        candidate_id="cand_0123456789ab",
        run_id="20261224T000000Z-abc123",
        created_at=utc_now_iso(),
        title="Entropy fluctuations",
        topic_description=("Entropy production fluctuations in small stochastic systems."),
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["entropy", "fluctuation", "stochastic"],
        slug_hint="entropy-fluct",
        exploration_mode=ExplorationMode.DEEPENING,
    )
    plan = r.plan_research(cand, make_learning_plan())
    assert len(plan.queries) == len({q.lower() for q in plan.queries}) >= 2
    assert plan.seed_urls == ["https://plato.stanford.edu/entries/entropy/"]
    assert "plato.stanford.edu" in plan.priority_domains
    assert all(not d.startswith("http") for d in plan.priority_domains)

    # Insufficient materials -> synthesize raises ValueError with zero LLM calls.
    insufficient = ResearchMaterials(sufficient=False, shortfall_reason="too few sources")
    before_calls = len(mock.calls)
    with pytest.raises(ValueError, match="insufficient"):
        r.synthesize(cand, make_learning_plan(), plan, insufficient)
    assert len(mock.calls) == before_calls

    # Collect materials is pure code (zero LLM calls) and respects static provider offline.
    sp_fn = normal_search_fn
    r2 = ResearcherAgent(
        settings,
        budget,
        client_factory=lambda c, s: mock,
        search_providers=[StaticSearchProvider(sp_fn)],
        http_client=make_offline_http_client(),
    )
    m_before = budget.ledger.total_llm_calls
    mats = r2.collect_materials(plan)
    assert mats.sufficient and len(mats.sources) >= 4
    assert budget.ledger.total_llm_calls == m_before

    # Synthesis strips hallucinated source_ids; retries once when mechanisms become empty.
    good_sid = mats.sources[0].source_id
    bad_dossier = make_dossier([good_sid]).model_dump(mode="json")
    bad_dossier["mechanisms"] = [
        {
            "statement": "Unsupported mechanism statement without verified source.",
            "source_ids": ["src_ffffffffffff"],
        },
        {
            "statement": "Supported mechanism citing real source and nonexistent.",
            "source_ids": [good_sid, "src_ffffffffffff"],
        },
    ]
    bad_dossier["foundational_source_ids"] = ["src_ffffffffffff"]
    synth_mock = ScriptedMockLLM([bad_dossier], budget=budget)
    r3 = ResearcherAgent(settings, budget, client_factory=lambda c, s: synth_mock)
    dossier = r3.synthesize(cand, make_learning_plan(), plan, mats)
    assert len(dossier.mechanisms) == 1
    assert dossier.mechanisms[0].source_ids == [good_sid]
    assert "src_ffffffffffff" not in dossier.foundational_source_ids
    assert dossier.foundational_source_ids  # backfilled from verified materials

    # Empty after whitelist filter on both attempts -> 2 outer attempts then error.
    empty_dossier = make_dossier([good_sid]).model_dump(mode="json")
    for field in ("mechanisms", "causal_chains"):
        empty_dossier[field] = [
            {
                "statement": "Hallucinated source only statement here.",
                "source_ids": ["src_ffffffffffff"],
            }
        ]
    b_fresh = BudgetGuard(BudgetLimits.from_settings(settings))
    m_bad = ScriptedMockLLM([empty_dossier, empty_dossier], budget=b_fresh)
    r4 = ResearcherAgent(settings, b_fresh, client_factory=lambda c, s: m_bad)
    with pytest.raises(SchemaValidationError):
        r4.synthesize(cand, make_learning_plan(), plan, mats)
    assert len(m_bad.calls_for_stage("research_synthesize")) == 2
    assert b_fresh.ledger.llm_calls_by_stage["research_synthesize"] == 2

    # Budget supremacy: if remaining stage ceiling is 1, the retry is blocked by BudgetGuard
    # with BudgetExceededError and usage NEVER exceeds the stage ceiling of 1.
    b_tight = BudgetGuard(BudgetLimits.from_settings(settings))
    m_tight = ScriptedMockLLM([empty_dossier], budget=b_tight)
    r_tight = ResearcherAgent(settings, b_tight, client_factory=lambda c, s: m_tight)
    # Pre-consume 1 research_synthesize slot in ledger so stage_calls == 1 of limit 2? Use 1:
    b_tight.limits.per_stage_max_calls["research_synthesize"] = 1
    with pytest.raises(BudgetExceededError):
        r_tight.synthesize(cand, make_learning_plan(), plan, mats)
    assert b_tight.ledger.llm_calls_by_stage["research_synthesize"] == 1


# ------------------------------------------------------ ResearchCollector tests
def test_openalex_crossref_failover_429_and_abstract_reconstruction():
    inv = {"entropy": [0, 4], "is": [1], "a": [2], "measure": [3], "concept": [5]}
    assert reconstruct_openalex_abstract(inv) == "entropy is a measure entropy concept"
    assert normalize_doi("https://doi.org/10.1234/ABC.Def") == "10.1234/abc.def"

    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        qinfo = (
            request.url.params.get("search")
            or request.url.params.get("query")
            or request.url.params.get("filter")
            or ""
        )
        calls.append(f"{host}{request.url.path}?{qinfo}")
        if host == "api.crossref.org" and request.url.path == "/works":
            return httpx.Response(429, text="rate limited")
        if host == "api.openalex.org" and "filter" not in request.url.params:
            # Search request -> return 4 openalex works (first bucket enough to skip backup).
            results = []
            for i in range(4):
                t = f"Brownian ratchet transport mechanism paper {i}"
                results.append(
                    {
                        "title": t,
                        "doi": f"https://doi.org/10.1000/oa.{i}",
                        "publication_year": 2021,
                        "type": "article",
                        "authorships": [{"author": {"display_name": "Author X"}}],
                        "primary_location": {
                            "landing_page_url": f"https://doi.org/10.1000/oa.{i}",
                            "source": {"display_name": "Phys Rev"},
                        },
                        "abstract_inverted_index": {"Brownian": [0], "motion": [1], "flux": [2]},
                        "open_access": {"is_oa": True},
                    }
                )
            return httpx.Response(200, json={"results": results})
        if host == "api.openalex.org" and request.url.params.get("filter", "").startswith("doi:"):
            doi = request.url.params["filter"][4:]
            idx = doi.split(".")[-1]
            t = f"Brownian ratchet transport mechanism paper {idx}"
            return httpx.Response(200, json={"results": [{"title": t, "publication_year": 2021}]})
        # DOI landing page fetch
        html = "<html><body>" + "mechanism details " * 40 + "</body></html>"
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    b = BudgetGuard(BudgetLimits(max_search_queries=10, max_pages_fetched=20))
    providers = [
        CrossrefSearchProvider(client),
        OpenAlexSearchProvider(client),
    ]
    rc = ResearchCollector(
        settings=load_settings(config_dir=Path(__file__).resolve().parents[1] / "config").research,
        budget=b,
        search_providers=providers,
        http_client=client,
    )
    try:
        plan = ResearchPlan(
            queries=["ratchet textbook", "ratchet paper"],
            foundational_focus=["f"],
            evidence_focus=["e"],
        )
        mats = rc.collect(plan)
        assert mats.sources, "OpenAlex failover after Crossref 429 should yield verified sources"
        assert any(c.startswith("api.crossref.org/works?ratchet") for c in calls)
        assert any(c.startswith("api.openalex.org/works?ratchet") for c in calls)
        assert b.ledger.search_queries_used == 2
        assert b.ledger.pages_fetched <= 20
    finally:
        rc.close()
        client.close()


def test_doi_mismatch_rejected_and_ssrf_blocked_and_query_budget():
    assert not is_safe_public_url("http://127.0.0.1/secret")
    assert not is_safe_public_url("http://localhost:8080")
    assert not is_safe_public_url("http://169.254.169.254/latest/meta-data")
    assert not is_safe_public_url("file:///etc/passwd")
    assert not is_safe_public_url("http://user:pass@example.com/x")
    assert is_safe_public_url("https://plato.stanford.edu/entries/entropy/")

    s = load_settings(config_dir=Path(__file__).resolve().parents[1] / "config")

    # Mismatched DOI and unreachable URL -> dropped entirely.
    def _mismatch_http(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.openalex.org":
            return httpx.Response(
                200,
                json={"results": [{"title": "Completely unrelated paper about medieval poetry"}]},
            )
        if req.url.host == "api.crossref.org":
            return httpx.Response(
                200, json={"message": {"title": ["Another unrelated topic in astronomy"]}}
            )
        return httpx.Response(503, text="unreachable")

    bad_client = httpx.Client(transport=httpx.MockTransport(_mismatch_http))
    bad_hit = make_search_candidate(
        1,
        category=SourceCategory.EVIDENCE,
        prefix="https://bad.test/doi",
        doi="10.9999/mismatch.doi",
        title="Brownian ratchet specific candidate title",
    )
    sp = StaticSearchProvider(lambda q, lim, cat: [bad_hit])
    b = BudgetGuard(BudgetLimits(max_search_queries=4, max_pages_fetched=10))
    rc = ResearchCollector(s.research, b, search_providers=[sp], http_client=bad_client)
    try:
        plan_a = ResearchPlan(
            queries=["a q", "b q"], foundational_focus=["f"], evidence_focus=["e"]
        )
        mats = rc.collect(plan_a)
        assert len(mats.sources) == 0 and not mats.sufficient
        rc2 = ResearchCollector(s.research, b, search_providers=[sp], http_client=bad_client)
        plan_b = ResearchPlan(
            queries=["q1", "q2", "q3"], foundational_focus=["f"], evidence_focus=["e"]
        )
        mats2 = rc2.collect(plan_b)
        assert isinstance(mats2.sufficient, bool)
        assert 2 <= b.ledger.search_queries_used <= 4
        rc2.close()
    finally:
        rc.close()
        bad_client.close()


def test_research_fetch_treats_redirect_idna_failure_as_unverifiable():
    """A malformed redirect is a bad candidate, not a fatal collector error."""

    def invalid_redirect(req: httpx.Request) -> httpx.Response:
        raise UnicodeEncodeError("idna", "a" * 122, 91, 122, "label too long")

    client = httpx.Client(transport=httpx.MockTransport(invalid_redirect))
    settings = load_settings(config_dir=Path(__file__).resolve().parents[1] / "config")
    rc = ResearchCollector(
        settings.research,
        BudgetGuard(BudgetLimits(max_search_queries=2, max_pages_fetched=2)),
        search_providers=[],
        http_client=client,
    )
    try:
        assert rc._fetch_page("https://doi.org/10.1098/rsos.252071/v2/review1") == (
            None,
            False,
            "",
            "",
        )
    finally:
        rc.close()
        client.close()


def test_research_collector_fair_evidence_quota_and_min_evidence(
    settings: Settings, budget: BudgetGuard
):
    def heavy_search(query: str, limit: int, category: SourceCategory):
        q_idx = sum(ord(ch) for ch in query) % 1000
        return [
            make_search_candidate(i, category, prefix=f"https://www.britannica.com/q{q_idx}")
            for i in range(limit)
        ]

    rc = ResearchCollector(
        settings.research,
        budget,
        search_providers=[FakeSearchProvider(heavy_search)],
        http_client=make_offline_http_client(),
    )
    plan = ResearchPlan(
        queries=[
            "q1 textbook course",
            "q2 encyclopedia overview",
            "q3 experiment paper",
            "q4 empirical evidence",
        ],
        foundational_focus=["f"],
        evidence_focus=["e"],
    )
    try:
        mats = rc.collect(plan)
    finally:
        rc.close()
    assert mats.sufficient is True
    assert len(mats.foundational_source_ids) >= 1
    assert len(mats.evidence_source_ids) >= 1
    assert len(mats.sources) == len(mats.foundational_source_ids) + len(mats.evidence_source_ids)

    # Evidence bucket empty -> not sufficient even with plenty of foundational sources.
    def foundational_only(query: str, limit: int, category: SourceCategory):
        if category == SourceCategory.EVIDENCE:
            return []
        q_idx = sum(ord(ch) for ch in query) % 1000
        return [
            make_search_candidate(i, category, prefix=f"https://www.britannica.com/f{q_idx}")
            for i in range(limit)
        ]

    b2 = BudgetGuard(BudgetLimits.from_settings(settings), settings.llm.pricing)
    rc2 = ResearchCollector(
        settings.research,
        b2,
        search_providers=[FakeSearchProvider(foundational_only)],
        http_client=make_offline_http_client(),
    )
    try:
        mats2 = rc2.collect(plan)
    finally:
        rc2.close()
    assert mats2.sufficient is False
    assert mats2.evidence_source_ids == []
    assert "evidence=0" in mats2.shortfall_reason


def test_research_dossier_coerces_object_items_in_string_lists():
    from cognitive_engine.schemas.workflow import ResearchDossier

    d = ResearchDossier.model_validate(
        {
            "topic_summary": "主题摘要" * 12,
            "core_mechanism_summary": "核心机制摘要" * 12,
            "mechanisms": [{"statement": "机制说明内容", "source_ids": ["src_000000000001"]}],
            "causal_chains": [{"statement": "因果链条内容", "source_ids": ["src_000000000001"]}],
            "intuitive_analogies": [{"analogy": "沙堆类比", "boundary": "仅限临界附近"}],
            "controversies": [{"claim": "争议观点", "note": "尚未定论"}],
            "boundary_conditions": [{"condition": "平衡态附近"}],
            "common_misconceptions": [{"misconception": "常见误解", "correction": "纠正说明"}],
        }
    )
    assert d.intuitive_analogies == ["沙堆类比；仅限临界附近"]
    assert d.controversies == ["争议观点；尚未定论"]
    assert d.boundary_conditions == ["平衡态附近"]
    assert d.common_misconceptions == ["常见误解；纠正说明"]


def test_research_dossier_accepts_common_statement_synonym_and_trims_excess_lists():
    from cognitive_engine.schemas.workflow import ResearchDossier

    item = {"text": "机制说明内容", "source_ids": ["src_000000000001"]}
    payload = {
        "topic_summary": "主题摘要" * 12,
        "core_mechanism_summary": "核心机制摘要" * 12,
        "mechanisms": [item],
        "causal_chains": [item],
        "intuitive_analogies": [f"类比{i}" for i in range(9)],
        "common_misconceptions": [f"误解{i}" for i in range(9)],
        "boundary_conditions": ["适用边界"],
    }
    d = ResearchDossier.model_validate(payload)
    assert d.mechanisms[0].statement == "机制说明内容"
    assert d.mechanisms[0].source_ids == ["src_000000000001"]
    assert len(d.intuitive_analogies) == 5
    assert len(d.common_misconceptions) == 6

    # The synonym does not bypass the required length/type constraints.
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        ResearchDossier.model_validate({**payload, "causal_chains": [{"text": "短"}]})


def test_tavily_and_deepseek_search_providers_and_chain(config_dir: Path):
    from cognitive_engine.research.search import (
        DeepSeekSearchProvider,
        TavilySearchProvider,
        build_search_providers,
    )

    calls: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append((str(req.url), req.headers.get("authorization", ""), body))
        if req.url.host == "api.tavily.com":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Tavily explainer on ratchets",
                            "url": "https://example.org/ratchet",
                            "content": "mechanism details " * 20,
                            "score": 0.9,
                        },
                        {
                            "title": "Bad internal url",
                            "url": "http://127.0.0.1/secret",
                            "content": "x" * 30,
                        },
                    ]
                },
            )
        if req.url.host == "search.deepseek.test":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "title": "DeepSeek search hit",
                            "url": "https://example.org/ds",
                            "snippet": "snippet " * 10,
                            "score": 0.8,
                        }
                    ]
                },
            )
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        tv = TavilySearchProvider(client, "tvly-secret-key", timeout=5)
        hits = tv.search("Brownian ratchet mechanism", 5, category=SourceCategory.EVIDENCE)
        assert len(hits) == 1  # SSRF URL dropped
        assert hits[0].search_provider == "tavily"
        assert hits[0].source_kind == SourceKind.WEB_ARTICLE
        assert calls[-1][0] == "https://api.tavily.com/search"
        assert calls[-1][1] == "Bearer tvly-secret-key"
        assert calls[-1][2]["max_results"] == 5 and calls[-1][2]["include_answer"] is False

        ds = DeepSeekSearchProvider(
            client,
            "ds-secret-key",
            "https://search.deepseek.test/v1/search",
            model="deepseek-search",
            timeout=5,
        )
        dhits = ds.search("ratchet", 3, category=SourceCategory.FOUNDATIONAL)
        assert len(dhits) == 1 and dhits[0].search_provider == "deepseek_search"
        assert calls[-1][1] == "Bearer ds-secret-key"
        assert calls[-1][2]["model"] == "deepseek-search"

        # Non-200 -> RetryableError so ResearchCollector can fail over to the next provider.
        bad_client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(429, json={}))
        )
        try:
            with pytest.raises(RetryableError):
                TavilySearchProvider(bad_client, "k", timeout=5).search(
                    "q", 2, category=SourceCategory.EVIDENCE
                )
        finally:
            bad_client.close()

        # Chain builder: default none -> 2 scholarly; tavily w/o key -> skipped; with key -> 3;
        # deepseek enabled + endpoint + key -> appended LAST (4 providers).
        s = load_settings(
            config_dir=config_dir,
            environ={"TAVILY_API_KEY": "tvly-key", "LLM_API_KEY": "sk-ds-key"},
        )
        chain0 = build_search_providers(s.research, client, environ={})
        assert [type(x).__name__ for x in chain0] == [
            "OpenAlexSearchProvider",
            "CrossrefSearchProvider",
        ]
        s_tv = s.model_copy(
            update={
                "research": s.research.model_copy(
                    update={"web_search_provider": "tavily", "tavily_search_depth": "advanced"}
                )
            }
        )
        chain_nokey = build_search_providers(s_tv.research, client, environ={})
        assert len(chain_nokey) == 2  # missing key -> gracefully skipped
        chain_tv = build_search_providers(
            s_tv.research, client, environ={"TAVILY_API_KEY": "tvly-key"}
        )
        assert [type(x).__name__ for x in chain_tv] == [
            "OpenAlexSearchProvider",
            "CrossrefSearchProvider",
            "TavilySearchProvider",
        ]
        assert chain_tv[2].search_depth == "advanced"
        s_ds = s.model_copy(
            update={
                "research": s_tv.research.model_copy(
                    update={
                        "deepseek_search_enabled": True,
                        "deepseek_search_endpoint_url": "https://search.deepseek.test/v1/search",
                        "deepseek_search_model": "deepseek-search",
                    }
                )
            }
        )
        chain_all = build_search_providers(
            s_ds.research,
            client,
            environ={"TAVILY_API_KEY": "tvly-key", "LLM_API_KEY": "sk-ds-key"},
        )
        assert [type(x).__name__ for x in chain_all] == [
            "OpenAlexSearchProvider",
            "CrossrefSearchProvider",
            "TavilySearchProvider",
            "DeepSeekSearchProvider",
        ]
        # Enabled without endpoint is rejected by config validation.
        with pytest.raises(ValueError, match="deepseek_search_endpoint_url"):
            type(s.research)(
                **{
                    **s.research.model_dump(),
                    "deepseek_search_enabled": True,
                    "deepseek_search_endpoint_url": "",
                }
            )
    finally:
        client.close()


# ------------------------------------------- Hard gates / review / updater rules
def test_hard_gates_and_option_finalization(settings: Settings):
    qp = generate_question_plan("20261224T000000Z-abc123", settings.assessment)
    sources = ["src_0123456789ab", "src_0123456789ac"]
    good = make_draft(qp, sources, target_chars=2600)
    assert (
        check_draft_hard_gates(
            good,
            qp,
            article_id="20261224-topic",
            learning_objectives=make_learning_plan().learning_objectives,
            allowed_source_ids=sources,
            review_settings=settings.review,
            assessment_settings=settings.assessment,
        )
        == []
    )

    short = make_draft(qp, sources, target_chars=800)
    issues = check_draft_hard_gates(
        short,
        qp,
        article_id="20261224-topic",
        learning_objectives=make_learning_plan().learning_objectives,
        allowed_source_ids=sources,
        review_settings=settings.review,
        assessment_settings=settings.assessment,
    )
    assert any("article_length_gate" in i for i in issues)

    bad_cite = make_draft(qp, sources, citations=False)
    no_cite_issues = check_draft_hard_gates(
        bad_cite,
        qp,
        article_id="20261224-topic",
        learning_objectives=make_learning_plan().learning_objectives,
        allowed_source_ids=sources,
        review_settings=settings.review,
        assessment_settings=settings.assessment,
    )
    assert any("citation_gate" in i for i in no_cite_issues)
    bad_cite = bad_cite.model_copy(
        update={"body_markdown": bad_cite.body_markdown + "\n[^src_ffffffffffff]\n"}
    )
    issues2 = check_draft_hard_gates(
        bad_cite,
        qp,
        article_id="20261224-topic",
        learning_objectives=make_learning_plan().learning_objectives,
        allowed_source_ids=sources,
        review_settings=settings.review,
        assessment_settings=settings.assessment,
        forbidden_substrings=["/private/secret/path"],
    )
    assert any("source_whitelist_gate" in i for i in issues2)

    # Finalized questions must pass all invariants and cover 3 dimensions.
    fqs = build_final_questions(
        good,
        qp,
        article_id="20261224-topic",
        learning_objectives=make_learning_plan().learning_objectives,
    )
    assert [q.question_id for q in fqs] == [q.question_id for q in qp]
    assert all(len({o.option_id for o in q.options}) == len(q.options) for q in fqs)


def test_review_overrides_all_hard_conditions():
    qids = [f"q{i}" for i in range(1, 7)]
    clean = make_review_report("pass", qids)
    assert enforce_review_overrides(clean, qids).verdict == "pass"

    cases = [
        make_review_report("pass", qids, failed_check="no_factual_errors"),
        make_review_report("pass", qids, critical=True),
        make_review_report("pass", qids, lit_tendency="strong"),
        make_review_report("pass", qids, misaligned_qids=["q3"]),
        make_review_report("pass", qids, omit_question=True),
    ]
    for c in cases:
        out = enforce_review_overrides(c, qids)
        assert out.verdict == "revise"
        assert out.code_override_reason


def test_knowledge_delta_sanitize_cycles_unknown_ids_and_apply(
    settings: Settings, taxonomy: Taxonomy
):
    c0 = make_concept("Entropy", 0)
    c1 = make_concept("Information", 1)
    # Give c0 an existing prerequisite on c1 (Entropy requires Information).

    c0 = c0.model_copy(
        update={
            "relations": [
                ConceptRelation(
                    target_concept_id=c1.concept_id,
                    relation_type=RelationType.REQUIRES_PREREQUISITE,
                    note="Entropy uses information",
                    created_at=utc_now_iso(),
                )
            ]
        }
    )
    concepts = ConceptRegistry(
        updated_at=utc_now_iso(),
        concepts={c0.concept_id: c0, c1.concept_id: c1},
    )
    theories = TheoryRegistry(updated_at=utc_now_iso(), theories={})
    keywords = KeywordRegistry(updated_at=utc_now_iso(), keywords={})

    delta = KnowledgeDelta(
        covered_topic_statement="本文讲解熵、信息与循环前置关系清理在知识图谱中的一致性保证机制。",
        new_concepts=[
            NewConceptProposal(
                name="Alpha",
                description="用于测试前置关系图环检测的第一个机制概念，包含完整的定义描述文本。",
                discipline_ids=["math_natural_sciences"],
            ),
            NewConceptProposal(
                name="Beta",
                description="用于测试前置关系图环检测的第二个机制概念，与第一个概念互为候选前置。",
                discipline_ids=["math_natural_sciences"],
            ),
        ],
        concept_mappings=[
            ConceptMapping(mentioned_name="布朗运动", existing_concept_id="cpt_0000000000ff")
        ],
        deepened_concepts=[
            DeepenedConcept(concept_id="cpt_0000000000ee", note="不存在的概念深化说明")
        ],
        new_relations=[
            # Alpha is prerequisite of Beta (Beta requires Alpha) -> valid new edge.
            RelationProposal(
                subject_concept_name="Alpha",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="Beta",
                rationale="Alpha before Beta",
            ),
            # Reverse would close cycle Beta->Alpha->Beta -> must be dropped.
            RelationProposal(
                subject_concept_name="Beta",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="Alpha",
                rationale="Beta before Alpha cycle",
            ),
            # Would close cycle with existing Entropy -> Information: Information requires Entropy.
            RelationProposal(
                subject_concept_name="Entropy",
                relation_type=ProposalRelationType.PREREQUISITE_OF,
                object_concept_name="Information",
                rationale="Closes Entropy->Information->Entropy cycle",
            ),
        ],
        future_exploration_leads=["量子相干效应如何改变棘轮输运效率", "活性粒子群体中的非互惠耦合"],
    )
    cleaned = sanitize_knowledge_delta(delta, concepts=concepts, taxonomy=taxonomy)
    assert cleaned.concept_mappings == []
    assert cleaned.deepened_concepts == []
    assert len(cleaned.new_relations) == 1  # only Alpha->Beta survives

    art = make_article(
        article_id="20261224-ratchet",
        keywords=["势能棘轮", "布朗运动", "统计力学"],
    )
    nc, nt, nk, arch = apply_clean_delta(
        delta=delta,
        concepts=concepts,
        theories=theories,
        keywords=keywords,
        article=art,
        taxonomy=taxonomy,
    )
    assert nc.concepts.keys() >= concepts.concepts.keys()
    assert arch.article_id == art.article_id
    assert len(concepts.concepts[c0.concept_id].deepening_notes) == 0


@pytest.mark.parametrize("mode", list(ExplorationMode))
def test_explorer_keeps_multiple_disciplines_in_every_mode(settings, budget, taxonomy, mode):
    agent = ExplorerAgent(settings, budget, taxonomy=taxonomy)
    ids = ["agriculture_food_veterinary", "math_natural_sciences"]
    item = raw_item("牛与甲烷", ids, mode, subdiscipline_ids=["animal_husbandry", "biology"])
    candidate = agent._to_candidate(
        item,
        run_id="20261230T200133Z-10ea99",
        coverage=compute_coverage([], taxonomy),
        now_iso="2026-12-30T20:01:33Z",
    )
    assert candidate is not None
    assert candidate.exploration_mode == mode
    assert candidate.discipline_ids == ids
    assert candidate.primary_discipline_id == ids[0]
