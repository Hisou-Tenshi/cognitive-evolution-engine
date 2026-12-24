"""Mandatory capture-and-redact wrapper for all external subprocess invocations (e.g., git)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from cognitive_engine.core.errors import CommandExecutionError, FatalError, RetryableError
from cognitive_engine.core.privacy import PrivacyGuard

_SECRET_ENV_HINTS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")
_SAFE_NONSECRET_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "TZ",
        "PWD",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "GIT_TERMINAL_PROMPT",
    }
)


@dataclass(frozen=True)
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _is_sensitive_env_name(key: str) -> bool:
    upper = key.upper()
    return any(hint in upper for hint in _SECRET_ENV_HINTS)


def _collect_env_secrets(env: Mapping[str, str]) -> list[str]:
    values: list[str] = []
    for key, value in env.items():
        if value and _is_sensitive_env_name(key):
            values.append(value)
    return values


def _collect_explicit_env_secrets(env: Mapping[str, str] | None) -> list[str]:
    """Treat caller-supplied extra env values as potentially sensitive (fail-safe).

    Only well-known non-secret system variables (PATH, HOME, locale, etc.) are exempt.
    """
    if not env:
        return []
    values: list[str] = []
    for raw_key, raw_value in env.items():
        key = str(raw_key).upper()
        value = str(raw_value)
        if (
            value
            and key not in _SAFE_NONSECRET_ENV_NAMES
            and not key.startswith("LC_")
            and not _is_sensitive_env_name(key)
        ):
            values.append(value)
    return values


def run_command(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float = 60.0,
    env: Mapping[str, str] | None = None,
    extra_secrets: Sequence[str] = (),
    check: bool = False,
    max_output_chars: int = 4000,
) -> CommandResult:
    """Run a command with capture_output=True, GIT_TERMINAL_PROMPT=0, and output redaction.

    Raw child stdout/stderr NEVER flow directly to the parent terminal or CI log.
    """
    argv = [str(part) for part in args]
    if not argv:
        raise ValueError("Command argument list cannot be empty")

    merged_env = dict(os.environ)
    if env:
        merged_env.update({str(k): str(v) for k, v in env.items()})
    if Path(argv[0]).name == "git":
        merged_env["GIT_TERMINAL_PROMPT"] = "0"

    secrets = [
        *_collect_env_secrets(merged_env),
        *_collect_explicit_env_secrets(env),
        *extra_secrets,
    ]
    guard = PrivacyGuard(secrets)

    try:
        completed = subprocess.run(  # noqa: S603 - no shell, explicit arg list
            argv,
            cwd=os.fspath(cwd) if cwd is not None else None,
            env=merged_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RetryableError(f"Command '{Path(argv[0]).name}' timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise FatalError(f"Command executable not found: {Path(argv[0]).name}") from exc

    out = guard.redact(completed.stdout or "")[:max_output_chars]
    err = guard.redact(completed.stderr or "")[:max_output_chars]
    result = CommandResult(args=argv, returncode=completed.returncode, stdout=out, stderr=err)

    if check and not result.ok:
        raise CommandExecutionError(
            f"Command '{Path(argv[0]).name}' failed with exit code {result.returncode}",
            returncode=result.returncode,
            redacted_stderr=err,
        )
    return result
