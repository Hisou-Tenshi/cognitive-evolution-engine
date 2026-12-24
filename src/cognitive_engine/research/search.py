"""Scholarly search providers: OpenAlex primary (free, no key), Crossref supplementary.

HTTP clients are injectable so unit tests run offline with ``httpx.MockTransport`` or a
``StaticSearchProvider``. Non-200 responses are converted to ``RetryableError`` (without
response bodies) and handled by ``ResearchCollector`` (failover to alternate provider).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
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
_TAVILY_URL = "https://api.tavily.com/search"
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

def _web_candidate(
    item: dict, category: SourceCategory, provider_name: str
) -> SearchResultCandidate | None:
    """Parse a general web-search hit into SearchResultCandidate with SSRF URL validation."""
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    if len(title) < 4 or not url or not is_safe_public_url(url):
        return None
    raw_content = item.get("content") or item.get("snippet") or item.get("text") or ""
    abstract = re.sub(r"\s+", " ", _html_text(str(raw_content))).strip()[:20000]
    return SearchResultCandidate(
        title=title[:500],
        url=url,
        doi=None,
        authors=[],
        published_year=None,
        container_title=None,
        source_kind=SourceKind.WEB_ARTICLE,
        access_level=(
            AccessLevel.ABSTRACT_AND_METADATA if abstract else AccessLevel.LANDING_PAGE
        ),
        source_category=category,
        abstract=abstract,
        search_provider=provider_name,
    )


class TavilySearchProvider:
    """General web search via Tavily (reserved interface).

    Only instantiated by ``build_search_providers`` when ``research.web_search_provider ==
    "tavily"`` AND the ``TAVILY_API_KEY`` environment variable is non-empty, so the pipeline
    keeps working with scholarly providers when Tavily is not yet configured. Covers domains
    that OpenAlex/Crossref do not index (web articles, engineering/industry explainers, etc.).
    """

    def __init__(
        self,
        client: httpx.Client,
        api_key: str,
        *,
        timeout: float = 15.0,
        search_depth: str = "basic",
    ) -> None:
        if not api_key.strip():
            raise ValueError("Tavily api_key must be non-empty")
        self._client = client
        self._api_key = api_key
        self.timeout = timeout
        self.search_depth = search_depth

    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]:
        payload: dict[str, object] = {
            "query": query,
            "max_results": max(1, min(int(limit), 20)),
            "search_depth": self.search_depth,
            "include_answer": False,
            "include_raw_content": False,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = self._client.post(
                _TAVILY_URL, json=payload, headers=headers, timeout=self.timeout
            )
        except httpx.HTTPError as exc:
            raise RetryableError("Tavily search transport error") from exc
        if resp.status_code != 200:
            raise RetryableError(f"Tavily search HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RetryableError("Tavily search non-JSON response") from exc
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        out: list[SearchResultCandidate] = []
        for item in results:
            if isinstance(item, dict):
                parsed = _web_candidate(item, category, "tavily")
                if parsed is not None:
                    out.append(parsed)
        return out


class DeepSeekSearchProvider:
    """Reserved FINAL general-search fallback: DeepSeek built-in paid search.

    Disabled by default (``research.deepseek_search_enabled=false``). When configured with an
    endpoint URL (plus model/API key env), it is appended LAST in the provider chain so it is
    only consulted when scholarly providers (OpenAlex/Crossref) and optional Tavily failed or
    returned too few hits.

    HTTP contract (configurable endpoint): POST ``endpoint_url`` with ``Authorization: Bearer
    <key>`` and JSON body ``{"query": str, "max_results": int, "model": str}``; response JSON
    contains a ``results`` list (or ``data`` list) of objects with ``title``, ``url`` and
    optional ``content``/``snippet``/``score``. Adjust only configuration if the paid search
    endpoint contract differs when enabled.
    """

    def __init__(
        self,
        client: httpx.Client,
        api_key: str,
        endpoint_url: str,
        *,
        model: str = "",
        timeout: float = 15.0,
    ) -> None:
        if not api_key.strip():
            raise ValueError("DeepSeek search api_key must be non-empty")
        if not endpoint_url.startswith(("http://", "https://")):
            raise ValueError("DeepSeek search endpoint_url must be an http(s) URL")
        self._client = client
        self._api_key = api_key
        self.endpoint_url = endpoint_url
        self.model = model
        self.timeout = timeout

    def search(
        self, query: str, limit: int, *, category: SourceCategory
    ) -> list[SearchResultCandidate]:
        payload: dict[str, object] = {
            "query": query,
            "max_results": max(1, min(int(limit), 20)),
        }
        if self.model:
            payload["model"] = self.model
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        }
        try:
            resp = self._client.post(
                self.endpoint_url, json=payload, headers=headers, timeout=self.timeout
            )
        except httpx.HTTPError as exc:
            raise RetryableError("DeepSeek search transport error") from exc
        if resp.status_code != 200:
            raise RetryableError(f"DeepSeek search HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RetryableError("DeepSeek search non-JSON response") from exc
        if not isinstance(data, dict):
            return []
        results = data.get("results")
        if results is None:
            results = data.get("data")
        if not isinstance(results, list):
            return []
        out: list[SearchResultCandidate] = []
        for item in results:
            if isinstance(item, dict):
                parsed = _web_candidate(item, category, "deepseek_search")
                if parsed is not None:
                    out.append(parsed)
        return out


def build_search_providers(
    settings: object,
    client: httpx.Client,
    environ: Mapping[str, str] | None = None,
) -> list[SearchProvider]:
    """Build the ordered search chain: scholarly -> Tavily (optional) -> DeepSeek search.

    ``settings`` is a ``ResearchSettings`` instance (typed loosely to avoid a circular import).
    Missing optional keys simply omit the optional providers so a run never fails just because
    a supplementary provider is not configured yet.
    """
    env = os.environ if environ is None else environ
    providers: list[SearchProvider] = [
        OpenAlexSearchProvider(
            client,
            timeout=getattr(settings, "fetch_timeout_seconds", 15.0),
            mailto=getattr(settings, "crossref_mailto", ""),
        ),
        CrossrefSearchProvider(
            client,
            timeout=getattr(settings, "fetch_timeout_seconds", 15.0),
            mailto=getattr(settings, "crossref_mailto", ""),
        ),
    ]
    if getattr(settings, "web_search_provider", "none") == "tavily":
        tavily_key = (env.get("TAVILY_API_KEY") or "").strip()
        if tavily_key:
            providers.append(
                TavilySearchProvider(
                    client,
                    tavily_key,
                    timeout=getattr(settings, "fetch_timeout_seconds", 15.0),
                    search_depth=getattr(settings, "tavily_search_depth", "basic"),
                )
            )
    if getattr(settings, "deepseek_search_enabled", False):
        endpoint = (getattr(settings, "deepseek_search_endpoint_url", "") or "").strip()
        key_env = getattr(settings, "deepseek_search_api_key_env", "LLM_API_KEY")
        ds_key = (env.get(key_env) or "").strip()
        if endpoint and ds_key:
            providers.append(
                DeepSeekSearchProvider(
                    client,
                    ds_key,
                    endpoint,
                    model=getattr(settings, "deepseek_search_model", ""),
                    timeout=getattr(settings, "fetch_timeout_seconds", 15.0),
                )
            )
    return providers
