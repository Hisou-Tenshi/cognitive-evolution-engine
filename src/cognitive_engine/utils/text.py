"""Text normalization and deterministic token estimation for context/budget guards."""

from __future__ import annotations

import re
import unicodedata

_WS_RE = re.compile(r"\s+")


def normalize_keyword(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    collapsed = _WS_RE.sub(" ", normalized).strip()
    return collapsed.lower()


def _is_cjk_or_fullwidth(char: str) -> bool:
    code = ord(char)
    return (
        0x3000 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
        or 0x20000 <= code <= 0x2FA1F
    )


def estimate_tokens(text: str) -> int:
    """Conservative deterministic token estimate (CJK ~1 token/char, ASCII ~3.5 chars/token)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if _is_cjk_or_fullwidth(ch))
    other = len(text) - cjk
    return max(1, cjk + (other + 3) // 3 - other // 5)


def truncate_to_token_budget(text: str, max_tokens: int) -> str:
    """Return the longest prefix of ``text`` within ``max_tokens`` using binary search."""
    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]
