"""Deterministic identifier, slug, and hash helpers."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable
from datetime import UTC, datetime

from cognitive_engine.utils.time import compact_date


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_slug(text: str, max_length: int = 60) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip("-")
    return cleaned


def make_run_id(now: datetime | None = None) -> str:
    moment = now or datetime.now(UTC)
    stamp = moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(3)}"


def make_article_id(
    date_str: str,
    slug_hint: str,
    title: str = "",
    existing_ids: Iterable[str] = (),
) -> str:
    base_slug = clean_slug(slug_hint) or clean_slug(title) or sha256_text(title)[:8]
    base_id = f"{compact_date(date_str)}-{base_slug}"
    existing = set(existing_ids)
    candidate = base_id
    suffix = 2
    while candidate in existing:
        candidate = f"{base_id}-{suffix}"
        suffix += 1
    return candidate


def make_source_id(url: str, doi: str | None = None) -> str:
    if doi and doi.strip():
        normalized_doi = doi.strip().lower()
        for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
            if normalized_doi.startswith(prefix):
                normalized_doi = normalized_doi[len(prefix) :]
        key = f"doi:{normalized_doi}"
    else:
        key = f"url:{url.strip().rstrip('/')}"
    return f"src_{sha256_text(key)[:12]}"


__all__ = [
    "clean_slug",
    "make_article_id",
    "make_run_id",
    "make_source_id",
    "sha256_text",
]
