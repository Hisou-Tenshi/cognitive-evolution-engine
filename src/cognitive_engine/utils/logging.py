"""Whitelist structured logging with privacy redaction; never accepts arbitrary free text."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from cognitive_engine.core.privacy import PrivacyGuard, RedactingFormatter
from cognitive_engine.utils.time import utc_now_iso

_TOKEN_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_PUBLIC_ID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"),  # article_id
    re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$"),  # run_id
    re.compile(r"^[a-z][a-z0-9_]{1,79}$"),  # discipline / subdiscipline ID
    re.compile(r"^cpt_[0-9a-f]{12}$"),
    re.compile(r"^thy_[0-9a-f]{12}$"),
    re.compile(r"^kw_[0-9a-f]{10}$"),
    re.compile(r"^src_[0-9a-f]{12}$"),
    re.compile(r"^cand_[0-9a-f]{12}$"),
    re.compile(r"^q[1-8]$"),
    re.compile(r"^o[1-5]$"),
)

_SAFE_ENUM_STRINGS: frozenset[str] = frozenset(
    {
        "pass",
        "revise",
        "fail",
        "ok",
        "minor",
        "major",
        "critical",
        "abort",
        "awaiting_approval",
        "skipped",
        "none",
        "tavily",
        "brave",
        "openai_compatible",
        "single_choice",
        "multiple_choice",
        "concept",
        "mechanism",
        "transfer",
        "deepening",
        "adjacent",
        "interdisciplinary",
        "frontier",
        "low",
        "medium",
        "high",
    }
)

STATUS_VALUES: frozenset[str] = frozenset(
    {
        "pending",
        "running",
        "completed",
        "failed",
        "awaiting_approval",
        "skipped",
        "success",
        "retrying",
    }
)

_SUPPRESSED = "[SUPPRESSED]"


@contextmanager
def run_log_context(
    log_path: str | Path,
    *,
    guard: PrivacyGuard | None = None,
    logger_name: str = "cognitive_engine",
    level: int = logging.INFO,
) -> Iterator[Path]:
    """Attach private append-only engine.log and stderr handlers for one pipeline run.

    Only metadata and sanitized errors belong here. Model response bodies go to
    ``llm_raw/`` instead. The redacting formatter guards both destinations.
    """
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    privacy = guard or PrivacyGuard()
    formatter = RedactingFormatter(
        privacy,
        fmt="%(asctime)sZ %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    os.chmod(path, 0o600)
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    target = logging.getLogger(logger_name)
    previous_level = target.level
    target.setLevel(level)
    target.addHandler(file_handler)
    target.addHandler(stream_handler)
    try:
        yield path
    finally:
        target.removeHandler(file_handler)
        target.removeHandler(stream_handler)
        target.setLevel(previous_level)
        file_handler.flush()
        file_handler.close()
        stream_handler.flush()
        stream_handler.close()


def _sanitize_metric_value(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, str) and value in _SAFE_ENUM_STRINGS:
        return value
    return _SUPPRESSED


class RunLogger:
    """Emits sanitized JSON events to console (via redacting logging) and private JSONL files."""

    def __init__(
        self,
        *,
        guard: PrivacyGuard | None = None,
        jsonl_path: str | Path | None = None,
        stream: TextIO | None = None,
        min_level: int = logging.INFO,
    ) -> None:
        self.guard = guard or PrivacyGuard()
        self.jsonl_path = Path(jsonl_path) if jsonl_path is not None else None
        self._write_lock = threading.Lock()
        self.suppressed_fields_total = 0

        logger_name = f"cognitive_engine.run.{id(self)}"
        self._logger = logging.getLogger(logger_name)
        self._logger.setLevel(min_level)
        self._logger.propagate = False
        for handler in list(self._logger.handlers):
            self._logger.removeHandler(handler)
        handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
        handler.setFormatter(RedactingFormatter(self.guard, fmt="%(message)s"))
        self._logger.addHandler(handler)
        self._handler = handler

    def close(self) -> None:
        self._logger.removeHandler(self._handler)
        self._handler.close()

    def _is_public_id(self, value: str) -> bool:
        return any(pattern.match(value) for pattern in _PUBLIC_ID_PATTERNS)

    def build_event(
        self,
        event_type: str,
        *,
        stage: str | None = None,
        status: str | None = None,
        public_ids: list[str] | tuple[str, ...] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        suppressed = 0

        safe_event = event_type if _TOKEN_KEY_RE.match(event_type) else "invalid_event_name"
        if safe_event != event_type:
            suppressed += 1

        safe_stage: str | None = None
        if stage is not None:
            if isinstance(stage, str) and _TOKEN_KEY_RE.match(stage):
                safe_stage = stage
            else:
                suppressed += 1

        safe_status: str | None = None
        if status is not None:
            if isinstance(status, str) and status in STATUS_VALUES:
                safe_status = status
            else:
                suppressed += 1

        safe_ids: list[str] = []
        if public_ids is not None:
            for item in public_ids:
                if isinstance(item, str) and self._is_public_id(item):
                    safe_ids.append(item)
                else:
                    suppressed += 1

        safe_metrics: dict[str, Any] = {}
        if metrics:
            for key, value in metrics.items():
                if isinstance(key, str) and _TOKEN_KEY_RE.match(key):
                    clean_value = _sanitize_metric_value(value)
                    if clean_value == _SUPPRESSED and value != _SUPPRESSED:
                        suppressed += 1
                    safe_metrics[key] = clean_value
                else:
                    suppressed += 1

        self.suppressed_fields_total += suppressed
        payload: dict[str, Any] = {
            "ts": utc_now_iso(),
            "event": safe_event,
            "stage": safe_stage,
            "status": safe_status,
            "public_ids": safe_ids,
            "metrics": safe_metrics,
            "suppressed_fields": suppressed,
        }
        return payload

    def event(
        self,
        event_type: str,
        *,
        stage: str | None = None,
        status: str | None = None,
        public_ids: list[str] | tuple[str, ...] | None = None,
        metrics: dict[str, Any] | None = None,
        level: int = logging.INFO,
    ) -> dict[str, Any]:
        payload = self.build_event(
            event_type,
            stage=stage,
            status=status,
            public_ids=public_ids,
            metrics=metrics,
        )
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._logger.log(level, "%s", line)

        if self.jsonl_path is not None:
            with self._write_lock:
                self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(
                    self.jsonl_path,
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                    0o600,
                )
                try:
                    os.write(fd, (line + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
        return payload
