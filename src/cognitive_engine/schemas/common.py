"""Shared enumerations used across deterministic and language-intelligence layers."""

from enum import StrEnum


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    SKIPPED = "skipped"


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    SKIPPED = "skipped"


TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.SKIPPED}
)
TERMINAL_STAGE_STATUSES: frozenset[StageStatus] = frozenset(
    {StageStatus.COMPLETED, StageStatus.FAILED, StageStatus.SKIPPED}
)

# Canonical stage keys of the daily DAG (Phase 4 orchestrator registers implementations).
DAILY_STAGE_NAMES: tuple[str, ...] = (
    "explore",
    "candidates",
    "score",
    "dedup",
    "zpd",
    "select_plan",
    "research",
    "write_review",
    "knowledge_update",
    "publish",
)


class ExplorationMode(StrEnum):
    DEEPENING = "deepening"
    ADJACENT = "adjacent"
    INTERDISCIPLINARY = "interdisciplinary"
    FRONTIER = "frontier"


class AbilityDimension(StrEnum):
    CONCEPT = "concept"
    MECHANISM = "mechanism"
    TRANSFER = "transfer"


class QuestionType(StrEnum):
    SINGLE_CHOICE = "single_choice"
    MULTIPLE_CHOICE = "multiple_choice"


class ConfidenceState(StrEnum):
    SURE = "sure"
    GUESSING = "guessing"
    UNKNOWN_UNREADABLE = "unknown_unreadable"
    UNKNOWN_UNSOLVABLE = "unknown_unsolvable"
