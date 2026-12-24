"""Runtime state and budget ledger schemas (persisted ONLY in the private state directory)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from cognitive_engine.schemas.common import RunStatus, StageStatus


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class GitSyncStatus(StrictModel):
    committed: bool = False
    commit_hash: str | None = None
    pushed: bool = False
    error: str | None = None


class BudgetLedger(StrictModel):
    """Serializable accounting of resource usage for one run."""

    llm_calls_by_stage: dict[str, int] = Field(default_factory=dict)
    total_llm_calls: int = Field(default=0, ge=0)
    total_input_tokens: int = Field(default=0, ge=0)
    total_output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0)
    embedding_calls: int = Field(default=0, ge=0)
    embedding_texts: int = Field(default=0, ge=0)
    search_queries_used: int = Field(default=0, ge=0)
    pages_fetched: int = Field(default=0, ge=0)
    limits: dict[str, Any] = Field(default_factory=dict)


class StageState(StrictModel):
    status: StageStatus = StageStatus.PENDING
    attempts: int = Field(default=0, ge=0)
    started_at: str | None = None
    finished_at: str | None = None
    input_hash: str | None = None
    artifact_paths: list[str] = Field(default_factory=list)
    error: str | None = None


class RunState(StrictModel):
    schema_version: int = 1
    run_id: str = Field(pattern=r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")
    status: RunStatus = RunStatus.PENDING
    dry_run: bool = False
    live_llm: bool = False
    target_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    current_stage: str | None = None
    replan_count: int = Field(default=0, ge=0)
    revision_count: int = Field(default=0, ge=0)
    selected_candidate_id: str | None = None
    selected_article_id: str | None = None
    stages: dict[str, StageState] = Field(default_factory=dict)
    budget: BudgetLedger = Field(default_factory=BudgetLedger)
    git_status: GitSyncStatus = Field(default_factory=GitSyncStatus)
    private_git_status: GitSyncStatus = Field(default_factory=GitSyncStatus)
    reconciled: bool = False
    error_summary: str | None = None


class RunStatePointer(StrictModel):
    schema_version: int = 1
    run_id: str
    status: RunStatus
    dry_run: bool = False
    current_stage: str | None = None
    updated_at: str
    selected_article_id: str | None = None
