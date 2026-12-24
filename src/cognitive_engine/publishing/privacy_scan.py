"""Pre-publication privacy scan over the public staging tree (no secrets/private paths)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

_TOKEN_PATTERNS = [
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,})\b"),
    re.compile(r"\b(ghp_[A-Za-z0-9]{16,})\b"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{16,})\b"),
    re.compile(r"\b(tvly-[A-Za-z0-9_-]{16,})\b"),
]
_SCAN_SUFFIXES = {".html", ".css", ".js", ".json", ".txt", ".md", ".xml", ".svg"}
_MAX_SCAN_BYTES = 5_000_000


def scan_public_tree(
    root_dir: str | Path,
    *,
    secrets: Iterable[str] = (),
    private_paths: Iterable[str] = (),
) -> list[str]:
    """Return privacy violations found in text files under ``root_dir``."""
    root = Path(root_dir)
    secret_values = [s.strip() for s in secrets if s and len(s.strip()) >= 6]
    path_values = [p.strip().rstrip("/") for p in private_paths if p and len(p.strip()) >= 4]
    violations: list[str] = []
    if not root.is_dir():
        return [f"scan root missing: {root}"]
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _SCAN_SUFFIXES:
            continue
        if path.stat().st_size > _MAX_SCAN_BYTES:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for secret in secret_values:
            if secret in text:
                violations.append(f"{rel}: contains a registered secret value")
                break
        for ppath in path_values:
            if ppath and ppath in text:
                violations.append(f"{rel}: contains a private state path")
                break
        for pattern in _TOKEN_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel}: matches token-like secret pattern")
                break
    return violations


def assert_public_tree_clean(
    root_dir: str | Path,
    *,
    secrets: Iterable[str] = (),
    private_paths: Iterable[str] = (),
) -> None:
    violations = scan_public_tree(root_dir, secrets=secrets, private_paths=private_paths)
    if violations:
        preview = "; ".join(violations[:5])
        raise ValueError(f"Privacy scan failed ({len(violations)}): {preview}")
