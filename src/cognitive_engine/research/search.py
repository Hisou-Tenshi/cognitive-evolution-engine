"""Scholarly search providers: OpenAlex primary (free, no key), Crossref supplementary.

HTTP clients are injectable so unit tests run offline with ``httpx.MockTransport`` or a
``StaticSearchProvider``. Non-200 responses are converted to ``RetryableError`` (without
response bodies) and handled by ``ResearchCollector`` (failover to alternate provider).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Protocol

import httpx

from cognitive_engine.core.errors import RetryableError
from cognitive_engine.research.types import SearchResultCandidate
from cognitive_engine.research.verify import html_to_plain_text as _html_text
from cognitive_engine.research.verify import is_safe_public_url, normalize_doi
from cognitive_engine.schemas.common import (
    AccessLevel,
    SourceCategory,
    SourceKind,
)

_OPENALEX_URL = "https://api.openalex.org/works"
_CROSSREF_URL = "https://api.crossref.org/works"
_USER_AGENT = (
    "CognitiveEvolutionEngine/0.4 (https://github.com/Hisou-Tenshi/cognitive-evolution-engine)"
)


def reconstruct_openalex_abstract(inverted: object) -> str:
    if not isinstance(inverted, dict) or not inverted:
        return ""
    positions: list[tuple[int, str]] = []
    max_pos = -1
    for word, idxs in inverted.items():
        if not isinstance(word, str) or not isinstance(idxs, list):
            continue
        for idx in idxs:
            if isinstance(idx, int) and 0 <= idx <= 10000:
                positions.append((idx, word))
                max_pos = max(max_pos, idx)
    if max_pos < 0:
        return ""
    slots: list[str] = [""] * (max_pos + 1)
    for idx, word in sorted(positions, key=lambda x: x[0]):
        if not slots[idx]:
            slots[idx] = word
    return " ".join(w for w in slots if w).strip()


def _openalex_kind(work_type: str | None) -> SourceKind:
    mapping = {
        "book": SourceKind.TEXTBOOK_COURSE,
        "book-chapter": SourceKind.TEXTBOOK_COURSE,
        "preprint": SourceKind.PREPRINT,
        "posted-content": SourceKind.PREPRINT,
        "dataset": SourceKind.DATASET_REPORT,
        "report": SourceKind.DATASET_REPORT,
        "article": SourceKind.JOURNAL_PAPER,
        "review": SourceKind.JOURNAL_PAPER,
        "journal-article": SourceKind.JOURNAL_PAPER,
    }
    return mapping.get((work_type or "").lower(), SourceKind.JOURNAL_PAPER)


def _crossref_kind(cr_type: str | None) -> SourceKind:
    mapping = {
        "journal-article": SourceKind.JOURNAL_PAPER,
        "journal-issue": SourceKind.JOURNAL_PAPER,
        "book": SourceKind.TEXTBOOK_COURSE,
        "monograph": SourceKind.TEXTBOOK_COURSE,
        "book-chapter": SourceKind.TEXTBOOK_COURSE,
        "proceedings-article": SourceKind.JOURNAL_PAPER,
        "posted-content": SourceKind.PREPRINT,
        "dataset": SourceKind.DATASET_REPORT,
        "report": SourceKind.DATASET_REPORT,
    }
    return mapping.get((cr_type or "").lower(), SourceKind.WEB_ARTICLE)


def parse_openalex_work(work: dict, category: SourceCategory) -> SearchResultCandidate | None:
    title = str(work.get("title") or work.get("display_name") or "").strip()
    if len(title) < 4:
        return None
    doi = normalize_doi(work.get("doi") if isinstance(work.get("doi"), str) else None)
    primary = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    best_oa = work.get("best_oa_location") if isinstance(work.get("best_oa_location"), dict) else {}
    url = (
        primary.get("landing_page_url")
        or best_oa.get("landing_page_url")
        or (f"https://doi.org/{doi}" if doi else "")
    )
    if not isinstance(url, str) or not is_safe_public_url(url):
        url = f"https://doi.org/{doi}" if doi else ""
    if not url or not is_safe_public_url(url):
        return None

    authors: list[str] = []
    for au in work.get("authorships") or []:
        if isinstance(au, dict):
            author_obj = au.get("author") if isinstance(au.get("author"), dict) else {}
            name = str(author_obj.get("display_name") or "").strip()
            if name and name not in authors:
                authors.append(name)
        if len(authors) >= 10:
            break

    source_obj = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    container = source_obj.get("display_name") or None
    year = work.get("publication_year")
    pub_year = int(year) if isinstance(year, int) and 1500 <= year <= 2100 else None
    abstract = reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
    oa = work.get("open_access") if isinstance(work.get("open_access"), dict) else {}
    pdf_url = best_oa.get("pdf_url") or primary.get("pdf_url")
    is_oa = bool(oa.get("is_oa"))
    if is_oa and url and not url.lower().endswith(".pdf"):
        access = AccessLevel.FULLTEXT
    elif abstract:
        access = AccessLevel.ABSTRACT_AND_METADATA
    else:
        access = AccessLevel.LANDING_PAGE
    if pdf_url and not abstract and access == AccessLevel.LANDING_PAGE:
        access = AccessLevel.ABSTRACT_AND_METADATA

    return SearchResultCandidate(
        title=title[:500],
        url=url,
        doi=doi,
        authors=authors,
        published_year=pub_year,
        container_title=str(container) if container else None,
        source_kind=_openalex_kind(work.get("type")),
        access_level=access,
        source_category=category,
        abstract=abstract[:20000],
        search_provider="openalex",
    )


def parse_crossref_item(item: dict, category: SourceCategory) -> SearchResultCandidate | None:
    raw_titles = item.get("title") or []
    title = str(raw_titles[0]).strip() if isinstance(raw_titles, list) and raw_titles else ""
    if len(title) < 4:
        return None
    doi = normalize_doi(item.get("DOI") if isinstance(item.get("DOI"), str) else None)
    raw_url = item.get("URL") or (f"https://doi.org/{doi}" if doi else "")
    url = str(raw_url)
    if not is_safe_public_url(url):
        url = f"https://doi.org/{doi}" if doi else ""
    if not url or not is_safe_public_url(url):
        return None

    authors: list[str] = []
    for au in item.get("author") or []:
        if isinstance(au, dict):
            name = f"{au.get('given', '')} {au.get('family', '')}".strip() or str(
                au.get("name", "")
            )
            if name and name not in authors:
                authors.append(name)
        if len(authors) >= 10:
            break

    year = None
    for date_key in ("published", "issued", "created"):
        dv = item.get(date_key)
        if isinstance(dv, dict):
            parts = dv.get("date-parts")
            if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                val = parts[0][0]
                if isinstance(val, int) and 1500 <= val <= 2100:
                    year = val
                    break
    container_list = item.get("container-title") or []
    container = (
        str(container_list[0]) if isinstance(container_list, list) and container_list else None
    )
    raw_abs = item.get("abstract")
    abstract = re.sub(r"\s+", " ", _html_text(str(raw_abs))).strip() if raw_abs else ""
    access = AccessLevel.ABSTRACT_AND_METADATA if abstract else AccessLevel.LANDING_PAGE

    return SearchResultCandidate(
        title=title[:500],
        url=url,
        doi=doi,
        authors=authors,
        published_year=year,
        container_title=container,
        source_kind=_crossref_kind(item.get("type")),
        access_level=access,
        source_category=category,
        abstract=abstract[:20000],
        search_provider="crossref",
    )


class SearchProvider(Protocol):
    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]: ...


class OpenAlexSearchProvider:
    def __init__(self, client: httpx.Client, *, timeout: float = 15.0, mailto: str = "") -> None:
        self._client = client
        self.timeout = timeout
        self.mailto = mailto

    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]:
        params: dict[str, object] = {"search": query, "per-page": max(1, min(int(limit), 25))}
        if self.mailto:
            params["mailto"] = self.mailto
        try:
            resp = self._client.get(
                _OPENALEX_URL,
                params=params,
                headers={"User-Agent": _USER_AGENT},
                timeout=self.timeout,
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise RetryableError("OpenAlex search transport error") from exc
        if resp.status_code != 200:
            raise RetryableError(f"OpenAlex search HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RetryableError("OpenAlex search non-JSON response") from exc
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        out: list[SearchResultCandidate] = []
        for item in results:
            if isinstance(item, dict):
                parsed = parse_openalex_work(item, category)
                if parsed is not None:
                    out.append(parsed)
        return out


class CrossrefSearchProvider:
    def __init__(self, client: httpx.Client, *, timeout: float = 15.0, mailto: str = "") -> None:
        self._client = client
        self.timeout = timeout
        self.mailto = mailto

    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]:
        params: dict[str, object] = {
            "query": query,
            "rows": max(1, min(int(limit), 25)),
        }
        if self.mailto:
            params["mailto"] = self.mailto
        try:
            resp = self._client.get(
                _CROSSREF_URL,
                params=params,
                headers={"User-Agent": _USER_AGENT},
                timeout=self.timeout,
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            raise RetryableError("Crossref search transport error") from exc
        if resp.status_code != 200:
            raise RetryableError(f"Crossref search HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RetryableError("Crossref search non-JSON response") from exc
        items = data.get("message", {}).get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        out: list[SearchResultCandidate] = []
        for item in items:
            if isinstance(item, dict):
                parsed = parse_crossref_item(item, category)
                if parsed is not None:
                    out.append(parsed)
        return out


SearchCallable = Callable[[str, int, SourceCategory], Sequence[SearchResultCandidate]]


class StaticSearchProvider:
    """Deterministic in-memory search provider for offline unit/E2E tests."""

    def __init__(
        self,
        mapping_or_fn: dict[str, list[SearchResultCandidate]] | SearchCallable,
        *,
        name: str = "static",
    ) -> None:
        self._mapping = mapping_or_fn if isinstance(mapping_or_fn, dict) else None
        self._fn = mapping_or_fn if callable(mapping_or_fn) else None
        self.name = name
        self.queries_seen: list[tuple[str, SourceCategory]] = []

    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]:
        self.queries_seen.append((query, category))
        if self._fn is not None:
            items = list(self._fn(query, limit, category))
        else:
            items = []
            for key, values in (self._mapping or {}).items():
                if key in query or query in key:
                    items.extend(values)
        out = [
            it.model_copy(update={"search_provider": self.name})
            for it in items[: max(0, int(limit))]
        ]
        return out
