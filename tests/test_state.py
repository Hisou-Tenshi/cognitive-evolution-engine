from __future__ import annotations

from pathlib import Path

import pytest

from cognitive_engine.core.errors import LockAcquisitionError, StateTransitionError
from cognitive_engine.core.state import RunStore, validate_transition
from cognitive_engine.schemas.common import RunStatus, StageStatus
from cognitive_engine.utils.locking import FileLock

RUN_ID = "20261224T053000Z-abc123"


def test_run_lifecycle_and_persistence(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    state = store.create_run(run_id=RUN_ID, target_date="2026-12-24", dry_run=True)
    assert state.status == RunStatus.PENDING

    pointer = store.load_pointer()
    assert pointer is not None and pointer.run_id == RUN_ID
    assert pointer.status == RunStatus.PENDING

    updated = store.transition_stage(RUN_ID, "explore", StageStatus.RUNNING)
    assert updated.status == RunStatus.RUNNING
    assert updated.stages["explore"].attempts == 1
    assert updated.stages["explore"].started_at is not None

    updated = store.transition_stage(RUN_ID, "explore", StageStatus.COMPLETED, input_hash="h1")
    assert updated.stages["explore"].status == StageStatus.COMPLETED
    assert updated.stages["explore"].input_hash == "h1"

    done = store.transition_run(RUN_ID, RunStatus.COMPLETED, selected_article_id="20261224-test")
    assert done.status == RunStatus.COMPLETED
    assert done.finished_at is not None
    assert store.load_pointer().selected_article_id == "20261224-test"

    # Terminal run cannot be reopened; on-disk state stays completed.
    with pytest.raises(StateTransitionError):
        store.transition_run(RUN_ID, RunStatus.RUNNING)
    assert store.load_run(RUN_ID).status == RunStatus.COMPLETED

    # Private files should be mode 0600.
    state_file = store.run_dir(RUN_ID) / "state.json"
    assert state_file.stat().st_mode & 0o777 == 0o600


def test_save_run_checks_ondisk_transition(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24")
    forged = store.load_run(RUN_ID)
    forged.status = RunStatus.COMPLETED  # caller tries to jump PENDING -> COMPLETED directly
    with pytest.raises(StateTransitionError):
        store.save_run(forged)
    assert store.load_run(RUN_ID).status == RunStatus.PENDING


def test_duplicate_run_and_traversal_protection(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24")
    with pytest.raises(StateTransitionError, match="already exists"):
        store.create_run(run_id=RUN_ID, target_date="2026-12-24")
    with pytest.raises(StateTransitionError):
        store.run_dir("../../escape")
    with pytest.raises(StateTransitionError):
        store.save_artifact(RUN_ID, "../../escape.json", {"a": 1})
    assert not (private_state_dir / "escape.json").exists()


def test_agent_checkpoint_is_private_durable_and_moves_cursor(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24")
    key = "a" * 64
    response = {"key": key, "stage": "planner", "response": {"plan": "saved"}}
    budget = store.load_run(RUN_ID).budget
    budget.total_llm_calls = 3
    store.save_agent_checkpoint(RUN_ID, key, response, budget=budget)
    assert store.load_run(RUN_ID).budget.total_llm_calls == 3
    assert store.load_agent_checkpoint(RUN_ID, key) == response
    assert store.load_run(RUN_ID).current_agent == key
    assert store.load_pointer().current_agent == key
    path = store.run_dir(RUN_ID) / "agent_checkpoints" / f"{key}.json"
    assert path.stat().st_mode & 0o777 == 0o600


def test_artifact_hash_verification_and_stage_resume(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24", stage_names=("a", "b", "c"))

    store.transition_stage(RUN_ID, "a", StageStatus.RUNNING)
    rel1, h1 = store.save_artifact(RUN_ID, "a_out.json", {"value": 1})
    store.transition_stage(
        RUN_ID, "a", StageStatus.COMPLETED, input_hash="in1", artifact_paths=[rel1]
    )

    store.transition_stage(RUN_ID, "b", StageStatus.RUNNING)
    rel2, _ = store.save_artifact(RUN_ID, "b_out.json", {"value": 2})
    store.transition_stage(
        RUN_ID, "b", StageStatus.COMPLETED, input_hash="in2", artifact_paths=[rel2]
    )

    assert store.verify_artifact_hash(RUN_ID, "a_out.json", h1) is True
    assert store.verify_artifact_hash(RUN_ID, "a_out.json", "0" * 64) is False
    assert store.load_artifact(RUN_ID, "b_out.json") == {"value": 2}

    # Invalidate from stage "b": "a" stays completed, "b" and "c" reset to pending.
    invalidated = store.invalidate_from_stage(RUN_ID, "b")
    assert invalidated.stages["a"].status == StageStatus.COMPLETED
    assert invalidated.stages["b"].status == StageStatus.PENDING
    assert invalidated.stages["b"].input_hash is None
    assert invalidated.stages["c"].status == StageStatus.PENDING


def test_invalidate_completed_run_rejected(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24", stage_names=("a",))
    store.transition_run(RUN_ID, RunStatus.RUNNING)
    store.transition_run(RUN_ID, RunStatus.COMPLETED)
    with pytest.raises(StateTransitionError):
        store.invalidate_from_stage(RUN_ID, "a")


def test_stage_failure_and_retry_transition(private_state_dir: Path) -> None:
    store = RunStore(private_state_dir)
    store.create_run(run_id=RUN_ID, target_date="2026-12-24", stage_names=("a",))
    store.transition_stage(RUN_ID, "a", StageStatus.RUNNING)
    failed = store.transition_stage(RUN_ID, "a", StageStatus.FAILED, error="transient")
    assert failed.stages["a"].status == StageStatus.FAILED
    assert failed.stages["a"].error == "transient"

    retried = store.transition_stage(RUN_ID, "a", StageStatus.RUNNING)
    assert retried.stages["a"].attempts == 2
    assert retried.stages["a"].error is None


def test_validate_transition_direct() -> None:
    validate_transition("run", RunStatus.PENDING, RunStatus.RUNNING)
    with pytest.raises(StateTransitionError):
        validate_transition("run", RunStatus.SKIPPED, RunStatus.RUNNING)


def test_file_lock_mutual_exclusion(private_state_dir: Path) -> None:
    lock_path = private_state_dir / ".test.lock"
    with (
        FileLock(lock_path),
        pytest.raises(LockAcquisitionError),
        FileLock(lock_path, timeout_seconds=0.05),
    ):
        pass  # pragma: no cover - unreachable
    # Released after context exit -> reacquirable immediately.
    with FileLock(lock_path, timeout_seconds=0.1):
        pass
