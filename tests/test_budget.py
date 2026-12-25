from __future__ import annotations

import pytest

from cognitive_engine.core.budget import BudgetGuard, BudgetLimits, default_per_stage_limits
from cognitive_engine.core.config import PricingSettings
from cognitive_engine.core.errors import BudgetExceededError
from cognitive_engine.schemas.runtime import BudgetLedger


def make_guard(**kwargs) -> BudgetGuard:
    limits = BudgetLimits(
        max_total_llm_calls=kwargs.get("max_total_llm_calls", 5),
        max_total_tokens=kwargs.get("max_total_tokens", 10000),
        max_cost_usd=kwargs.get("max_cost_usd", 2.0),
        per_stage_max_calls=kwargs.get("per_stage_max_calls", {"writer": 2}),
        max_search_queries=kwargs.get("max_search_queries", 3),
        max_pages_fetched=kwargs.get("max_pages_fetched", 4),
    )
    return BudgetGuard(limits=limits, pricing=kwargs.get("pricing"))


def test_default_stage_ceilings_leave_reviewer_repair_slot_within_total() -> None:
    limits = default_per_stage_limits()
    assert limits["writer"] == 32
    # Review rounds/revisions plus provider format repair and base-model fallback headroom.
    assert limits["reviewer"] == 36
    assert limits["research_synthesize"] == 8
    assert limits["explorer_hints"] == 4
    # Room for provider repair, outer contract repair and base-model fallback before the
    # stage ceiling interrupts a logical call.
    assert limits["value_assess"] == 6
    assert limits["dedup_judge"] == 6
    assert limits["learning_plan"] == 24
    assert limits["writer"] == 32
    # Per-stage ceilings stay bounded by the global default call budget.
    assert sum(limits.values()) == 135
    defaults = BudgetLimits()
    assert defaults.max_total_llm_calls == 140
    assert defaults.max_total_tokens == 4000000
    assert sum(limits.values()) <= defaults.max_total_llm_calls


def test_stage_and_total_call_ceilings() -> None:
    guard = make_guard()
    guard.pre_check_llm("writer", 100, 200)
    guard.record_llm_usage("writer", prompt_tokens=100, completion_tokens=150)
    guard.pre_check_llm("writer", 100, 200)
    guard.record_llm_usage("writer", prompt_tokens=100, completion_tokens=150)

    with pytest.raises(BudgetExceededError, match="Stage 'writer'"):
        guard.pre_check_llm("writer", 100, 200)

    # Different stage is fine under its default fallback limit until total hits.
    guard.pre_check_llm("reviewer", 100, 200)
    assert guard.ledger.total_llm_calls == 2

    total_guard = make_guard(max_total_llm_calls=2)
    total_guard.record_llm_usage("a", prompt_tokens=10, completion_tokens=10)
    total_guard.record_llm_usage("b", prompt_tokens=10, completion_tokens=10)
    with pytest.raises(BudgetExceededError, match="Total LLM call ceiling"):
        total_guard.pre_check_llm("c", 10, 10)


def test_token_precheck_counts_worst_case_output() -> None:
    guard = make_guard(max_total_tokens=1000, per_stage_max_calls={})
    guard.record_llm_usage("x", prompt_tokens=400, completion_tokens=300)  # total 700
    # 200 prompt + 400 max output = 600 -> 700 + 600 = 1300 > 1000 even though prompt alone fits.
    with pytest.raises(BudgetExceededError, match="Token budget exceeded"):
        guard.pre_check_llm("x", estimated_prompt_tokens=200, max_output_tokens=400)
    # Fits exactly at the boundary when output budget is smaller (700 + 200 + 100 = 1000).
    guard.pre_check_llm("x", estimated_prompt_tokens=200, max_output_tokens=100)
    with pytest.raises(BudgetExceededError, match="Token budget exceeded"):
        guard.pre_check_llm("x", estimated_prompt_tokens=200, max_output_tokens=101)


def test_cost_precheck_and_accounting() -> None:
    pricing = PricingSettings(input_per_million=10.0, output_per_million=30.0)
    guard = make_guard(max_cost_usd=0.01, pricing=pricing, per_stage_max_calls={})
    # cost = 1000*10/1e6 + 200*30/1e6 = 0.01 + 0.006 = 0.016 > 0.01 -> blocked.
    with pytest.raises(BudgetExceededError, match="Cost budget exceeded"):
        guard.pre_check_llm("x", 1000, 200)

    guard.pre_check_llm("x", 100, 100)  # ~0.001 + 0.003 = 0.004
    guard.record_llm_usage("x", prompt_tokens=100, completion_tokens=100)
    assert guard.ledger.estimated_cost_usd == pytest.approx(0.004)


def test_ledger_survives_resume_no_reset() -> None:
    guard = make_guard(max_total_tokens=1000)
    guard.record_llm_usage("writer", prompt_tokens=300, completion_tokens=200)
    saved = guard.ledger.model_dump(mode="json")
    restored_ledger = BudgetLedger.model_validate(saved)
    resumed = BudgetGuard(guard.limits, ledger=restored_ledger)
    assert resumed.ledger.total_tokens == 500
    with pytest.raises(BudgetExceededError, match="Token budget"):
        resumed.pre_check_llm("writer", 400, 200)  # 500+600=1100 > 1000


def test_research_quotas_enforced() -> None:
    guard = make_guard()
    guard.record_search_queries(2)
    with pytest.raises(BudgetExceededError, match="Search query"):
        guard.record_search_queries(2)
    guard.record_pages_fetched(4)
    with pytest.raises(BudgetExceededError, match="Pages fetched"):
        guard.record_pages_fetched(1)
