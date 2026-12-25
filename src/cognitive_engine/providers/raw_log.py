"""Private, append-only capture of model responses (including every streamed delta).

One JSONL file is created per HTTP attempt.  Files live under the run's private
``llm_raw`` directory and are never written to the public repository.  The log records
response data only (not prompts or authorization headers); the normal run log records
operational metadata without token content.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


class RawExchangeLog:
    """Thread-safe append-only JSONL recorder for a single model HTTP attempt."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def record(self, event: str, **fields: Any) -> None:
        """Append one event immediately (no user-space buffering)."""
        payload = {"ts": _timestamp(), "event": event, **fields}
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            if self._fd is not None:
                try:
                    os.write(self._fd, line.encode("utf-8"))
                except OSError as exc:
                    # Loss of the diagnostic capture must not fail the model request.
                    logger.warning(
                        "llm raw capture write failed event=%s error=%s",
                        event,
                        type(exc).__name__,
                    )
                    with suppress(OSError):
                        os.close(self._fd)
                    self._fd = None

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                with suppress(OSError):
                    os.close(self._fd)
                self._fd = None


def open_raw_exchange_log(
    raw_dir: Path,
    *,
    sequence: int,
    stage: str,
    model: str,
    transport: str,
) -> RawExchangeLog | None:
    """Create a private JSONL file for one attempt; never fail the model call on I/O errors."""
    if not str(raw_dir).strip():
        return None
    raw_dir = Path(raw_dir)
    stage_part = _SAFE_NAME.sub("_", stage)[:60] or "unknown"
    model_part = _SAFE_NAME.sub("_", model)[:80] or "model"
    name = f"{_timestamp()}_{sequence:04d}_{stage_part}_{model_part}_{transport}.jsonl"
    path = raw_dir / name
    try:
        raw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return RawExchangeLog(path)
    except OSError as exc:
        logger.warning("llm raw capture unavailable stage=%s error=%s", stage, type(exc).__name__)
        return None
