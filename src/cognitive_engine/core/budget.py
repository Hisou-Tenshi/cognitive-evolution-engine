"""BudgetGuard: pre-flight and post-usage accounting of LLM, token, cost, and research limits."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from cognitive_engine.core.config import PricingSettings
from cognitive_engine.core.errors import BudgetExceededError
from cognitive_engine.schemas.runtime import BudgetLedger, StrictModel


class BudgetLimits(StrictModel):
    max_total_llm_calls: int = Field(default=72, gt=0)
    max_total_tokens: int = Field(default=900000, gt=0)
    max_cost_usd: float = Field(default=2.0, gt=0)
    per_stage_max_calls: dict[str, int] = Field(default_factory=dict)
    max_search_queries: int | None = Field(default=None, ge=0)
    max_pages_fetched: int | None = Field(default=None, ge=0)

    @classmethod
    def from_settings(cls, settings: Any) -> BudgetLimits:
        return cls(
            max_total_llm_calls=settings.budgets.max_total_llm_calls,
            max_total_tokens=settings.budgets.max_total_tokens,
            max_cost_usd=settings.budgets.max_cost_usd,
            per_stage_max_calls=default_per_stage_limits(),
            max_search_queries=settings.research.max_run_search_queries,
            max_pages_fetched=settings.research.max_run_pages_fetched,
        )


def default_per_stage_limits() -> dict[str, int]:
    """Default LLM call ceilings per fine-grained call stage (docs/architecture.md §6).

    Call keys match the ``stage`` argument passed to ``complete_structured`` so BudgetGuard
    pre-checks and usage records are never double-counted by the Agent wrapper. The ceilings
    reserve room beyond a single clean pass for bounded HTTP backoff, structured-output format
    repair, outer contract repair and one final fallback to the base model, while the global
    call/token/cost caps remain the final hard limit. Typical passing run uses ~13 LLM calls.
    """
    return {
        "explorer_hints": 4,  # one logical call + format repair / fallback headroom
        "explorer_candidates": 8,  # initial + supplements + replan, each with retry headroom
        "value_assess": 6,  # initial (+ replan batch), format/contract repair + fallback
        "dedup_judge": 6,  # initial (+ replan batch), format/contract repair + fallback
        "zpd": 3,  # at most zpd_top_k (3) candidates assessed once each
        "learning_plan": 6,  # initial + <=1 on replan, with repair/fallback headroom
        "research_plan": 4,  # initial + <=1 on replan, with repair/fallback headroom
        # Evidence synthesis is the largest structured contract; real runs may need
        # provider-internal format repair, an outer contract repair, and a replan.
        "research_synthesize": 8,
        "writer": 8,  # initial draft + <=2 revisions, each with repair/fallback headroom
        # <=3 reviews for <=3 drafts + repairs. The reviewer is the
        # final quality gate: a malformed third report must not discard a completed article
        # after two expensive revision rounds. The global call/token/cost caps still apply.
        "reviewer": 10,
        "knowledge_updater": 4,
    }


class BudgetGuard:
    """Stateful budget guard. Persist ``ledger`` on checkpoints and reuse on resume."""

    def __init__(
        self,
        limits: BudgetLimits,
        pricing: PricingSettings | None = None,
        ledger: BudgetLedger | None = None,
    ) -> None:
        self.limits = limits
        self.pricing = pricing or PricingSettings()
        self.ledger = ledger if ledger is not None else BudgetLedger()
        self.ledger.limits = limits.model_dump(mode="json")

    def stage_calls(self, stage: str) -> int:
        return self.ledger.llm_calls_by_stage.get(stage, 0)

    def stage_limit(self, stage: str) -> int:
        return self.limits.per_stage_max_calls.get(stage, self.limits.max_total_llm_calls)

    def remaining_total_llm_calls(self) -> int:
        return max(0, self.limits.max_total_llm_calls - self.ledger.total_llm_calls)

    def pre_check_llm(
        self, stage: str, estimated_prompt_tokens: int, max_output_tokens: int
    ) -> None:
        stage_max = self.stage_limit(stage)
        if self.stage_calls(stage) + 1 > stage_max:
            raise BudgetExceededError(
                f"Stage '{stage}' LLM call ceiling ({stage_max}) reached", stage=stage
            )

        if self.ledger.total_llm_calls + 1 > self.limits.max_total_llm_calls:
            raise BudgetExceededError(
                f"Total LLM call ceiling ({self.limits.max_total_llm_calls}) reached"
            )

        prompt_tokens = max(0, int(estimated_prompt_tokens))
        output_tokens = max(0, int(max_output_tokens))
        projected_tokens = self.ledger.total_tokens + prompt_tokens + output_tokens
        if projected_tokens > self.limits.max_total_tokens:
            raise BudgetExceededError(
                f"Token budget exceeded: projected {projected_tokens} "
                f"> limit {self.limits.max_total_tokens}"
            )

        in_price = self.pricing.input_per_million
        out_price = self.pricing.output_per_million
        if in_price is not None and out_price is not None:
            projected_cost = (
                self.ledger.estimated_cost_usd
                + prompt_tokens * in_price / 1_000_000
                + output_tokens * out_price / 1_000_000
            )
            if projected_cost > self.limits.max_cost_usd:
                raise BudgetExceededError(
                    f"Cost budget exceeded: projected ${projected_cost:.4f} "
                    f"> ${self.limits.max_cost_usd:.4f}"
                )

    def record_llm_usage(
        self,
        stage: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int | None = None,
    ) -> None:
        prompt = max(0, int(prompt_tokens))
        completion = max(0, int(completion_tokens))
        billed_total = max(prompt + completion, int(total_tokens or 0))

        self.ledger.llm_calls_by_stage[stage] = self.stage_calls(stage) + 1
        self.ledger.total_llm_calls += 1
        self.ledger.total_input_tokens += prompt
        self.ledger.total_output_tokens += completion
        self.ledger.total_tokens += billed_total

        in_price = self.pricing.input_per_million
        out_price = self.pricing.output_per_million
        if in_price is not None and out_price is not None:
            self.ledger.estimated_cost_usd += (
                prompt * in_price / 1_000_000 + completion * out_price / 1_000_000
            )

    def record_search_queries(self, count: int) -> None:
        n = max(0, int(count))
        limit = self.limits.max_search_queries
        if limit is not None and self.ledger.search_queries_used + n > limit:
            raise BudgetExceededError(f"Search query budget exceeded (limit {limit})")
        self.ledger.search_queries_used += n

    def record_pages_fetched(self, count: int) -> None:
        n = max(0, int(count))
        limit = self.limits.max_pages_fetched
        if limit is not None and self.ledger.pages_fetched + n > limit:
            raise BudgetExceededError(f"Pages fetched budget exceeded (limit {limit})")
        self.ledger.pages_fetched += n
