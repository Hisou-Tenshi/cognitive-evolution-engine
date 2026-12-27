"""Run and stage state machines plus crash-safe RunStore rooted in the private state directory."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from cognitive_engine.core.errors import StateTransitionError
from cognitive_engine.schemas.common import (
    DAILY_STAGE_NAMES,
    TERMINAL_RUN_STATUSES,
    TERMINAL_STAGE_STATUSES,
    RunStatus,
    StageStatus,
)
from cognitive_engine.schemas.runtime import BudgetLedger, RunState, RunStatePointer, StageState
from cognitive_engine.utils.jsonio import atomic_write_json, hash_object, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso

_RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}\.json$")

RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.FAILED, RunStatus.SKIPPED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.AWAITING_APPROVAL, RunStatus.SKIPPED}
    ),
    RunStatus.FAILED: frozenset({RunStatus.RUNNING}),
    RunStatus.AWAITING_APPROVAL: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.SKIPPED: frozenset(),
}

STAGE_TRANSITIONS: dict[StageStatus, frozenset[StageStatus]] = {
    StageStatus.PENDING: frozenset({StageStatus.RUNNING, StageStatus.FAILED, StageStatus.SKIPPED}),
    StageStatus.RUNNING: frozenset(
        {
            StageStatus.COMPLETED,
            StageStatus.FAILED,
            StageStatus.AWAITING_APPROVAL,
            StageStatus.SKIPPED,
        }
    ),
    StageStatus.FAILED: frozenset({StageStatus.RUNNING, StageStatus.PENDING}),
    StageStatus.AWAITING_APPROVAL: frozenset({StageStatus.RUNNING, StageStatus.FAILED}),
    # COMPLETED -> PENDING is allowed only for explicit downstream invalidation (--from-stage).
    StageStatus.COMPLETED: frozenset({StageStatus.PENDING}),
    StageStatus.SKIPPED: frozenset({StageStatus.PENDING}),
}


def validate_transition(kind: str, current: Any, target: Any) -> None:
    table = RUN_TRANSITIONS if kind == "run" else STAGE_TRANSITIONS
    if target not in table.get(current, frozenset()):
        raise StateTransitionError(
            f"Illegal {kind} status transition: {current.value} -> {target.value}"
        )


class RunStore:
    """Persists RunState, stage artifacts, and pointers inside private_state_dir/runtime."""

    def __init__(self, private_state_dir: str | Path) -> None:
        self.private_root = Path(private_state_dir).expanduser().resolve()
        self.runtime_dir = self.private_root / "runtime"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

    def _validate_run_id(self, run_id: str) -> None:
        if not _RUN_ID_RE.match(run_id):
            raise StateTransitionError(f"Invalid run_id format: {run_id!r}")

    def run_dir(self, run_id: str) -> Path:
        self._validate_run_id(run_id)
        return self.runtime_dir / "runs" / run_id

    def create_run(
        self,
        *,
        run_id: str,
        target_date: str,
        dry_run: bool = False,
        live_llm: bool = False,
        stage_names: tuple[str, ...] = DAILY_STAGE_NAMES,
    ) -> RunState:
        directory = self.run_dir(run_id)
        state_path = directory / "state.json"
        with FileLock(self.runtime_dir / ".state.lock"):
            if state_path.exists():
                raise StateTransitionError(f"Run already exists: {run_id}")
            now = utc_now_iso()
            state = RunState(
                run_id=run_id,
                target_date=target_date,
                dry_run=dry_run,
                live_llm=live_llm,
                created_at=now,
                stages={name: StageState() for name in stage_names},
            )
            atomic_write_json(state_path, state, private=True)
            self._write_pointer(state)
        return state

    def _write_pointer(self, state: RunState) -> None:
        pointer = RunStatePointer(
            run_id=state.run_id,
            status=state.status,
            dry_run=state.dry_run,
            current_stage=state.current_stage,
            current_agent=state.current_agent,
            updated_at=utc_now_iso(),
            selected_article_id=state.selected_article_id,
        )
        atomic_write_json(self.runtime_dir / "run_state.json", pointer, private=True)

    def load_run(self, run_id: str) -> RunState:
        path = self.run_dir(run_id) / "state.json"
        if not path.is_file():
            raise StateTransitionError(f"Run state not found for {run_id}")
        return RunState.model_validate(read_json(path))

    def load_pointer(self) -> RunStatePointer | None:
        path = self.runtime_dir / "run_state.json"
        if not path.is_file():
            return None
        return RunStatePointer.model_validate(read_json(path))

    def save_agent_checkpoint(
        self, run_id: str, checkpoint_key: str, payload: dict[str, Any], *, budget: BudgetLedger
    ) -> None:
        """Atomically persist one validated private Agent response and move the cursor."""
        if not re.fullmatch(r"[0-9a-f]{64}", checkpoint_key):
            raise StateTransitionError("Invalid agent checkpoint key")
        with FileLock(self.runtime_dir / ".state.lock"):
            run_dir = self.run_dir(run_id)
            path = run_dir / "agent_checkpoints" / f"{checkpoint_key}.json"
            atomic_write_json(path, payload, private=True)
            state = self.load_run(run_id)
            state.budget = budget.model_copy(deep=True)
            state.current_agent = checkpoint_key
            atomic_write_json(run_dir / "state.json", state, private=True)
            self._write_pointer(state)

    def load_agent_checkpoint(self, run_id: str, checkpoint_key: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"[0-9a-f]{64}", checkpoint_key):
            raise StateTransitionError("Invalid agent checkpoint key")
        path = self.run_dir(run_id) / "agent_checkpoints" / f"{checkpoint_key}.json"
        if not path.is_file():
            return None
        try:
            value = read_json(path)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def save_run(self, state: RunState) -> RunState:
        with FileLock(self.runtime_dir / ".state.lock"):
            path = self.run_dir(state.run_id) / "state.json"
            if path.exists():
                current = RunState.model_validate(read_json(path))
                validate_transition("run", current.status, state.status)
            atomic_write_json(path, state, private=True)
            self._write_pointer(state)
        return state

    def transition_run(
        self,
        run_id: str,
        new_status: RunStatus,
        *,
        current_stage: str | None = None,
        error_summary: str | None = None,
        selected_article_id: str | None = None,
    ) -> RunState:
        with FileLock(self.runtime_dir / ".state.lock"):
            state = self.load_run(run_id)
            validate_transition("run", state.status, new_status)
            now = utc_now_iso()
            if new_status == RunStatus.RUNNING and state.started_at is None:
                state.started_at = now
            if new_status in TERMINAL_RUN_STATUSES or new_status == RunStatus.AWAITING_APPROVAL:
                state.finished_at = now
            else:
                state.finished_at = None
            state.status = new_status
            if current_stage is not None:
                state.current_stage = current_stage
            if error_summary is not None:
                state.error_summary = error_summary
            elif new_status != RunStatus.FAILED:
                state.error_summary = None
            if selected_article_id is not None:
                state.selected_article_id = selected_article_id
            atomic_write_json(self.run_dir(run_id) / "state.json", state, private=True)
            self._write_pointer(state)
            return state

    def transition_stage(
        self,
        run_id: str,
        stage_name: str,
        new_status: StageStatus,
        *,
        input_hash: str | None = None,
        artifact_paths: list[str] | None = None,
        error: str | None = None,
    ) -> RunState:
        with FileLock(self.runtime_dir / ".state.lock"):
            state = self.load_run(run_id)
            if stage_name not in state.stages:
                raise StateTransitionError(f"Unknown stage '{stage_name}' in run {run_id}")
            stage = state.stages[stage_name]
            validate_transition("stage", stage.status, new_status)
            now = utc_now_iso()
            if new_status == StageStatus.RUNNING and stage.status != StageStatus.RUNNING:
                stage.attempts += 1
                if stage.started_at is None:
                    stage.started_at = now
            if new_status in TERMINAL_STAGE_STATUSES or new_status == StageStatus.AWAITING_APPROVAL:
                stage.finished_at = now
            elif new_status == StageStatus.PENDING:
                stage.started_at = None
                stage.finished_at = None
                stage.input_hash = None
                stage.artifact_paths = []
                stage.error = None
            if input_hash is not None:
                stage.input_hash = input_hash
            if artifact_paths is not None:
                stage.artifact_paths = list(artifact_paths)
            if error is not None:
                stage.error = error
            elif new_status != StageStatus.FAILED:
                stage.error = None
            stage.status = new_status
            state.current_stage = (
                stage_name if new_status == StageStatus.RUNNING else state.current_stage
            )

            if new_status == StageStatus.RUNNING and state.status == RunStatus.PENDING:
                state.status = RunStatus.RUNNING
                if state.started_at is None:
                    state.started_at = now
            atomic_write_json(self.run_dir(run_id) / "state.json", state, private=True)
            self._write_pointer(state)
            return state

    def invalidate_from_stage(self, run_id: str, from_stage: str) -> RunState:
        """Reset ``from_stage`` and all stages after it (DAG list order) to pending."""
        with FileLock(self.runtime_dir / ".state.lock"):
            state = self.load_run(run_id)
            if from_stage not in state.stages:
                raise StateTransitionError(f"Unknown stage '{from_stage}' in run {run_id}")
            stage_order = list(state.stages.keys())
            start_idx = stage_order.index(from_stage)
            for name in stage_order[start_idx:]:
                stage = state.stages[name]
                if stage.status != StageStatus.PENDING:
                    validate_transition("stage", stage.status, StageStatus.PENDING)
                    stage.status = StageStatus.PENDING
                    stage.attempts = 0
                    stage.started_at = None
                    stage.finished_at = None
                    stage.input_hash = None
                    stage.artifact_paths = []
                    stage.error = None
            if state.status in {RunStatus.COMPLETED, RunStatus.SKIPPED}:
                raise StateTransitionError(
                    f"Cannot invalidate stages of terminal run status {state.status}"
                )
            atomic_write_json(self.run_dir(run_id) / "state.json", state, private=True)
            return state

    def save_artifact(self, run_id: str, name: str, payload: Any) -> tuple[str, str]:
        if not _ARTIFACT_NAME_RE.match(name):
            raise StateTransitionError(f"Invalid artifact filename: {name!r}")
        rel_path = f"artifacts/{name}"
        abs_path = self.run_dir(run_id) / rel_path
        atomic_write_json(abs_path, payload, private=True)
        digest = hash_object(payload)
        return rel_path, digest

    def load_artifact(self, run_id: str, name: str) -> Any:
        if not _ARTIFACT_NAME_RE.match(name):
            raise StateTransitionError(f"Invalid artifact filename: {name!r}")
        return read_json(self.run_dir(run_id) / "artifacts" / name)

    def verify_artifact_hash(self, run_id: str, name: str, expected_hash: str) -> bool:
        try:
            data = self.load_artifact(run_id, name)
        except FileNotFoundError:
            return False
        return hash_object(data) == expected_hash
