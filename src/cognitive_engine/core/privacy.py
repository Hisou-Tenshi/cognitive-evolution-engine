"""PrivacyGuard: secret redaction, private-path masking, and safe console wrappers.

Four layers of defense are implemented across the codebase:
1. Whitelist structured logging API (see ``utils/logging.py``) that never accepts free text.
2. Sensitive-string dynamic registry + token/URL/Bearer regex redaction (this module).
3. Mandatory captured subprocess output filtering (see ``utils/subprocess_utils.py``).
4. Canary/honeypot tests asserting zero leaks (see ``tests/test_privacy.py``).
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

_URL_USERINFO_RE = re.compile(r"https?://[^/\s@]+@")
_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([A-Za-z0-9._~+/=-]+)")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"
)
_MIN_SECRET_LEN = 6


class PrivacyGuard:
    """Holds runtime secrets and private paths in memory and redacts them from any text."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        self._secrets: set[str] = set()
        self._private_paths: set[str] = set()
        for secret in extra_secrets:
            self.register_secret(secret)

    @property
    def secret_count(self) -> int:
        return len(self._secrets)

    def register_secret(self, value: str | None) -> None:
        if not value:
            return
        stripped = value.strip()
        if len(stripped) < _MIN_SECRET_LEN:
            return
        self._secrets.add(stripped)
        encoded = quote(stripped, safe="")
        if encoded != stripped and len(encoded) >= _MIN_SECRET_LEN:
            self._secrets.add(encoded)

    def register_private_path(self, path: str | Path | None) -> None:
        if not path:
            return
        raw = str(path).strip()
        if raw:
            self._private_paths.add(raw.rstrip("/"))
            self._private_paths.add(str(Path(raw).resolve()))

    def redact(self, text: str) -> str:
        if not text:
            return text
        result = text
        # Longest secrets first so overlapping values cannot partially survive.
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret in result:
                result = result.replace(secret, "[REDACTED]")
        for private_path in sorted(self._private_paths, key=len, reverse=True):
            if private_path and private_path in result:
                result = result.replace(private_path, "<PRIVATE_STATE_DIR>")
        result = _URL_USERINFO_RE.sub("https://[REDACTED]@", result)
        result = _BEARER_RE.sub(r"\1[REDACTED]", result)
        result = _TOKEN_PREFIX_RE.sub("[REDACTED]", result)
        return result


class RedactingFormatter(logging.Formatter):
    """Logging formatter that redacts fully formatted messages, including tracebacks."""

    def __init__(
        self, guard: PrivacyGuard, fmt: str | None = None, datefmt: str | None = None
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.guard = guard

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return self.guard.redact(rendered)


class RedactingStream:
    """File-like proxy that redacts stdout/stderr line-by-line with carry-over for chunks."""

    def __init__(self, stream: TextIO, guard: PrivacyGuard) -> None:
        self._stream = stream
        self._guard = guard
        self._buf = ""
        max_secret = max((len(s) for s in guard._secrets), default=128)  # noqa: SLF001
        self._carry_limit = max(256, min(max_secret * 2, 65536))

    def write(self, s: str) -> int:
        self._buf += s
        out: list[str] = []
        while True:
            idx = self._buf.find("\n")
            if idx == -1:
                break
            chunk = self._buf[: idx + 1]
            self._buf = self._buf[idx + 1 :]
            out.append(self._guard.redact(chunk))
        if len(self._buf) > self._carry_limit:
            head = self._buf[: -self._carry_limit]
            self._buf = self._buf[-self._carry_limit :]
            out.append(self._guard.redact(head))
        if out:
            self._stream.write("".join(out))
        return len(s)

    def flush(self) -> None:
        if self._buf:
            self._stream.write(self._guard.redact(self._buf))
            self._buf = ""
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@contextmanager
def redacted_console(guard: PrivacyGuard) -> Iterator[None]:
    """Temporarily wrap sys.stdout and sys.stderr with redacting proxies; always restores."""
    original_out, original_err = sys.stdout, sys.stderr
    wrapped_out = RedactingStream(original_out, guard)
    wrapped_err = RedactingStream(original_err, guard)
    sys.stdout = wrapped_out  # type: ignore[assignment]
    sys.stderr = wrapped_err  # type: ignore[assignment]
    try:
        yield
    finally:
        try:
            wrapped_out.flush()
            wrapped_err.flush()
        finally:
            sys.stdout = original_out
            sys.stderr = original_err
