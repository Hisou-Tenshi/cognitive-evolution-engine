from __future__ import annotations

import io
import json
import logging
import sys
from contextlib import redirect_stderr, redirect_stdout

import pytest

from cognitive_engine.core.errors import CommandExecutionError, RetryableError
from cognitive_engine.core.privacy import PrivacyGuard, RedactingFormatter, redacted_console
from cognitive_engine.utils.logging import RunLogger
from cognitive_engine.utils.subprocess_utils import run_command

CANARY_SECRET = "sk-testCANARY-999888777666"
CANARY_PRIVATE_NOTE = "我的私有学习弱点机密笔记CANARY777"


def test_privacy_guard_redacts_secrets_urls_bearers_and_paths(private_state_dir) -> None:
    guard = PrivacyGuard([CANARY_SECRET, "private token with spaces"])
    guard.register_private_path(private_state_dir)
    text = (
        f"keys: {CANARY_SECRET} and https://x-access-token:{CANARY_SECRET}@github.com/a.git "
        f"Authorization: Bearer {CANARY_SECRET} path={private_state_dir}/runtime/state.json "
        "unregistered ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
        "prefix sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
    )
    cleaned = guard.redact(text)
    assert CANARY_SECRET not in cleaned
    assert "private token with spaces" not in cleaned
    assert str(private_state_dir) not in cleaned
    assert "<PRIVATE_STATE_DIR>" in cleaned
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" not in cleaned
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in cleaned


def test_whitelist_logger_suppresses_private_canaries(tmp_path) -> None:
    stream = io.StringIO()
    jsonl = tmp_path / "events.jsonl"
    guard = PrivacyGuard([CANARY_SECRET])
    logger = RunLogger(guard=guard, jsonl_path=jsonl, stream=stream)
    try:
        payload = logger.event(
            event_type="stage_completed",  # valid
            stage="zpd",
            status="completed",
            public_ids=["20261224-information-entropy", CANARY_PRIVATE_NOTE, CANARY_SECRET],
            metrics={
                "duration_ms": 123,
                "count": 3,
                "ratio": 0.25,
                "cached": True,
                "verdict": "pass",
                "notes": CANARY_PRIVATE_NOTE,
                f"bad key {CANARY_PRIVATE_NOTE}": 1,
                "nan_val": float("nan"),
            },
        )
        # Invalid event_type carrying free text is replaced entirely.
        payload2 = logger.event(event_type=f"stage failed {CANARY_PRIVATE_NOTE}")
        assert payload2["event"] == "invalid_event_name"
        assert payload["suppressed_fields"] >= 4
    finally:
        logger.close()

    out = stream.getvalue()
    disk = jsonl.read_text(encoding="utf-8")
    for forbidden in (CANARY_PRIVATE_NOTE, CANARY_SECRET):
        assert forbidden not in out
        assert forbidden not in disk

    lines = [json.loads(line) for line in disk.strip().splitlines()]
    assert len(lines) == 2
    first = lines[0]
    assert first["metrics"]["duration_ms"] == 123
    assert first["metrics"]["verdict"] == "pass"
    assert first["metrics"]["notes"] == "[SUPPRESSED]"
    assert first["public_ids"] == ["20261224-information-entropy"]
    assert jsonl.stat().st_mode & 0o777 == 0o600


def test_redacting_formatter_handles_args_and_tracebacks() -> None:
    guard = PrivacyGuard([CANARY_SECRET])
    logger = logging.getLogger("test_redacting_formatter_canary")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.StreamHandler(io.StringIO())
    handler.setFormatter(RedactingFormatter(guard, fmt="%(message)s"))
    logger.addHandler(handler)
    try:
        logger.info("key is %s", CANARY_SECRET)
        try:
            raise ValueError(f"request failed with {CANARY_SECRET}")
        except ValueError:
            logger.exception("boom")
        text = handler.stream.getvalue()  # type: ignore[attr-defined]
        assert CANARY_SECRET not in text
        assert "[REDACTED]" in text
        assert "ValueError" in text  # exception type still visible for debugging
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_redacted_console_wraps_split_writes() -> None:
    guard = PrivacyGuard(["SECRET_SPLIT_VALUE_123"])
    captured_out, captured_err = io.StringIO(), io.StringIO()
    original_out = sys.stdout
    with redirect_stdout(captured_out), redirect_stderr(captured_err), redacted_console(guard):
        assert sys.stdout is not captured_out  # wrapped by redacting proxy inside context
        print("normal line")
        sys.stdout.write("leak: SECRET_SPLIT_")
        sys.stdout.write("VALUE_123 end\n")
        print("err leak SECRET_SPLIT_VALUE_123", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
    assert sys.stdout is original_out
    assert "normal line" in captured_out.getvalue()
    assert "leak: [REDACTED] end" in captured_out.getvalue()
    assert "SECRET_SPLIT_VALUE_123" not in captured_out.getvalue()
    assert "SECRET_SPLIT_VALUE_123" not in captured_err.getvalue()


def test_redacted_console_flushes_and_restores_on_exception() -> None:
    guard = PrivacyGuard(["EXCEPTION_SECRET_999"])
    captured = io.StringIO()
    with redirect_stdout(captured):
        try:
            with redacted_console(guard):
                sys.stdout.write("partial EXCEPTION_SECRET_999")
                raise RuntimeError("force exit")
        except RuntimeError:
            pass
        assert sys.stdout is captured  # redacted_console restored the outer stream
    assert "EXCEPTION_SECRET_999" not in captured.getvalue()
    assert "[REDACTED]" in captured.getvalue()


def test_subprocess_captures_and_redacts_without_outer_leak(capsys) -> None:
    code = (
        "import os, sys\n"
        f"print('stdout secret: {CANARY_SECRET}')\n"
        "print('url: https://x-access-token:' + os.environ['CANARY_ENV'] + '@github.com/x.git')\n"
        "print('err secret: ' + os.environ['CANARY_ENV'], file=sys.stderr)\n"
    )
    result = run_command(
        [sys.executable, "-c", code],
        env={"CANARY_ENV": "ENV_SECRET_CANARY_123456"},
        check=True,
    )
    outer = capsys.readouterr()
    # Nothing from child reaches real outer stdout/stderr (capture_output=True works).
    assert outer.out == ""
    assert outer.err == ""
    assert CANARY_SECRET not in result.stdout
    assert "ENV_SECRET_CANARY_123456" not in result.stdout
    assert "ENV_SECRET_CANARY_123456" not in result.stderr
    assert "[REDACTED]" in result.stdout


def test_subprocess_failure_and_timeout_safety() -> None:
    code = (
        "import sys; "
        "print('bad token ghp_1234567890ABCDEFGHIJKLMNOPQRSTUV', file=sys.stderr); "
        "sys.exit(7)"
    )
    with pytest.raises(CommandExecutionError) as exc_info:
        run_command([sys.executable, "-c", code], check=True)
    assert exc_info.value.returncode == 7
    assert "ghp_1234567890ABCDEFGHIJKLMNOPQRSTUV" not in str(exc_info.value)
    assert "ghp_1234567890ABCDEFGHIJKLMNOPQRSTUV" not in exc_info.value.redacted_stderr

    with pytest.raises(RetryableError, match="timed out"):
        run_command([sys.executable, "-c", "import time; time.sleep(3)"], timeout=0.15)
