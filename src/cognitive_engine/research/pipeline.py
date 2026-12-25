"""Researcher step 2 deterministic pipeline: query -> search -> verify -> ResearchMaterials.

Zero LLM calls. Enforces BudgetGuard search-query and page-fetch budgets and all
ResearchSettings caps (results per query, pages to fetch, kept sources, material chars).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from urllib.parse import urlparse

import httpx

from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import ResearchSettings
from cognitive_engine.core.errors import RetryableError
from cognitive_engine.research.search import (
    SearchProvider,
    build_search_providers,
)
from cognitive_engine.research.types import (
    ResearchMaterials,
    SearchResultCandidate,
    VerifiedMaterial,
)
from cognitive_engine.research.verify import (
    domain_matches_priority,
    html_to_plain_text,
    is_safe_public_url,
    normalize_doi,
    title_similarity,
)
from cognitive_engine.schemas.article import Source
from cognitive_engine.schemas.common import (
    AccessLevel,
    CredibilityTier,
    SourceCategory,
    SourceKind,
)
from cognitive_engine.schemas.workflow import ResearchPlan
from cognitive_engine.utils.ids import make_source_id
from cognitive_engine.utils.time import utc_now_iso

_OPENALEX_WORKS = "https://api.openalex.org/works"
_CROSSREF_WORKS = "https://api.crossref.org/works"


class ResearchCollector:
    """Executes Researcher step 2 deterministically under strict budgets."""

    def __init__(
        self,
        settings: ResearchSettings,
        budget: BudgetGuard,
        *,
        search_providers: Sequence[SearchProvider] | None = None,
        http_client: httpx.Client | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.settings = settings
        self.budget = budget
        self._owns_client = http_client is None
        self.http = http_client or httpx.Client(
            timeout=settings.fetch_timeout_seconds,
            follow_redirects=True,
        )
        # Default chain: OpenAlex -> Crossref -> Tavily (optional) -> DeepSeek search (optional).
        self.search_providers: list[SearchProvider] = (
            list(search_providers)
            if search_providers is not None
            else build_search_providers(settings, self.http, environ)
        )

    def close(self) -> None:
        if self._owns_client:
            self.http.close()

    # ------------------------------------------------------------ verification
    def _lookup_doi_openalex(self, doi: str) -> dict | None:
        try:
            resp = self.http.get(
                _OPENALEX_WORKS,
                params={"filter": f"doi:{doi}", "per-page": 1},
                timeout=self.settings.fetch_timeout_seconds,
                follow_redirects=True,
            )
        except (httpx.HTTPError, UnicodeError):
            return None
        if resp.status_code != 200:
            return None
        try:
            results = resp.json().get("results")
        except ValueError:
            return None
        if isinstance(results, list) and results and isinstance(results[0], dict):
            return results[0]
        return None

    def _lookup_doi_crossref(self, doi: str) -> dict | None:
        try:
            resp = self.http.get(
                f"{_CROSSREF_WORKS}/{doi}",
                timeout=self.settings.fetch_timeout_seconds,
                follow_redirects=True,
            )
        except (httpx.HTTPError, UnicodeError):
            return None
        if resp.status_code != 200:
            return None
        try:
            msg = resp.json().get("message")
        except ValueError:
            return None
        return msg if isinstance(msg, dict) else None

    def _fetch_page(self, url: str) -> tuple[int | None, bool, str, str]:
        """Fetch non-PDF URL text; returns (status, reachable, text, page_title)."""
        if url.lower().split("?")[0].endswith(".pdf"):
            return None, False, "", ""
        try:
            resp = self.http.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"},
                timeout=self.settings.fetch_timeout_seconds,
                follow_redirects=True,
            )
        # Redirects are followed inside httpx. A publisher can return a Location that
        # cannot be IDNA-encoded; this is an unusable candidate URL, not a collector
        # failure. Keep the fetch result local so other verified sources can still be used.
        except (httpx.HTTPError, UnicodeError):
            return None, False, "", ""
        status = int(resp.status_code)
        reachable = 200 <= status < 300
        text = ""
        page_title = ""
        if reachable and len(resp.content) <= 5_000_000:
            ctype = (resp.headers.get("content-type") or "").lower()
            raw = resp.text
            m_title = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.IGNORECASE | re.DOTALL)
            if m_title:
                page_title = html_to_plain_text(m_title.group(1)).strip()[:500]
            if "html" in ctype or "<html" in raw[:500].lower():
                text = html_to_plain_text(raw)
            elif "text" in ctype or not ctype:
                text = raw.strip()
        return status, reachable, text[: self.settings.max_chars_per_source], page_title

    def _credibility_tier(
        self, kind: SourceKind, verified_doi: bool, url: str, priority_domains: list[str]
    ) -> CredibilityTier:
        high_kinds = {
            SourceKind.TEXTBOOK_COURSE,
            SourceKind.ENCYCLOPEDIA_REFERENCE,
            SourceKind.INSTITUTION_DOC,
        }
        if kind in high_kinds or domain_matches_priority(url, priority_domains):
            return CredibilityTier.HIGH
        if verified_doi and kind in {SourceKind.JOURNAL_PAPER, SourceKind.PREPRINT}:
            return (
                CredibilityTier.HIGH if kind == SourceKind.JOURNAL_PAPER else CredibilityTier.MEDIUM
            )
        if verified_doi:
            return CredibilityTier.MEDIUM
        return CredibilityTier.LOW

    def _verify_one(
        self,
        cand: SearchResultCandidate,
        priority_domains: list[str],
        now_iso: str,
    ) -> VerifiedMaterial | None:
        doi = normalize_doi(cand.doi)
        verified_doi = False
        title = cand.title
        authors = list(cand.authors[:10])
        year = cand.published_year
        container = cand.container_title
        abstract = cand.abstract
        kind = cand.source_kind
        access = cand.access_level
        priority_url = f"https://doi.org/{doi}" if doi else cand.url

        if doi:
            oa_work = self._lookup_doi_openalex(doi)
            if oa_work is not None:
                oa_title = str(oa_work.get("title") or oa_work.get("display_name") or "").strip()
                if oa_title and (title_similarity(oa_title, title) >= 0.35 or len(title) < 6):
                    verified_doi = True
                    title = oa_title
                # Enrich missing fields even if original candidate title came from landing page.
                if not authors and oa_work.get("authorships"):
                    for au in oa_work["authorships"]:
                        if isinstance(au, dict) and isinstance(au.get("author"), dict):
                            nm = str(au["author"].get("display_name") or "").strip()
                            if nm and nm not in authors:
                                authors.append(nm)
                oa_year = oa_work.get("publication_year")
                if isinstance(oa_year, int) and 1500 <= oa_year <= 2100:
                    year = oa_year
                oa_primary = oa_work.get("primary_location") or {}
                if not container and isinstance(oa_primary, dict):
                    oa_src = oa_primary.get("source") or {}
                    if isinstance(oa_src, dict) and oa_src.get("display_name"):
                        container = str(oa_src["display_name"])
            if not verified_doi:
                cr_item = self._lookup_doi_crossref(doi)
                if cr_item is not None:
                    cr_titles = cr_item.get("title") or []
                    cr_title = str(cr_titles[0]).strip() if cr_titles else ""
                    if cr_title and title_similarity(cr_title, title) >= 0.35:
                        verified_doi = True
                        title = cr_title

        http_status, url_reachable, page_text, page_title = self._fetch_page(priority_url)
        # Some publishers block direct GET (403/418) while DOI metadata is verified;
        # try canonical candidate landing URL once if DOI redirect failed and differs.
        if not url_reachable and priority_url != cand.url and is_safe_public_url(cand.url):
            status2, reach2, text2, title2 = self._fetch_page(cand.url)
            if reach2:
                http_status, url_reachable, page_text = status2, reach2, text2
                page_title = page_title or title2
                priority_url = cand.url
        if page_title and (not cand.title.strip() or cand.search_provider == "seed_url"):
            title = page_title

        if not (verified_doi or url_reachable):
            return None

        text = abstract.strip()
        text_origin = "abstract"
        if page_text and len(page_text) >= 200:
            # Combine open-access page body with authoritative abstract when available.
            text = f"{abstract}\n\n{page_text}".strip() if abstract else page_text
            text_origin = "page_text"
            if access == AccessLevel.LANDING_PAGE and len(page_text) >= 1000:
                access = AccessLevel.FULLTEXT
        elif not text:
            text = f"{title}. {container or ''}".strip()
            text_origin = "landing_text"

        if kind == SourceKind.PREPRINT and cand.source_kind == SourceKind.JOURNAL_PAPER:
            kind = SourceKind.PREPRINT

        source_id = make_source_id(
            cand.url if not verified_doi else priority_url, doi if verified_doi else None
        )
        src = Source(
            source_id=source_id,
            title=title[:500],
            url=priority_url if is_safe_public_url(priority_url) else cand.url,
            doi=doi if verified_doi else (doi if cand.doi and doi else None),
            authors=authors,
            published_year=year,
            container_title=container,
            source_category=cand.source_category,
            source_kind=kind,
            access_level=access,
            verified_doi=verified_doi,
            url_reachable=url_reachable,
            http_status=http_status
            if http_status is not None and 100 <= http_status <= 599
            else None,
            credibility_tier=self._credibility_tier(
                kind, verified_doi, priority_url, priority_domains
            ),
            used_for=(
                "提供本文基础概念框架与教材级原理背景"
                if cand.source_category == SourceCategory.FOUNDATIONAL
                else "支撑本文核心机制、实验事实与证据论述"
            ),
            retrieved_at=now_iso,
        )
        return VerifiedMaterial(
            source=src,
            text=text[: self.settings.max_chars_per_source],
            text_origin=text_origin,  # type: ignore[arg-type]
        )

    # ---------------------------------------------------------------- collect
    def collect(self, plan: ResearchPlan) -> ResearchMaterials:
        rs = self.settings
        # Deduplicate queries preserving order, cap to max_search_queries.
        seen_q: set[str] = set()
        queries: list[str] = []
        for q in plan.queries:
            clean = " ".join(q.split()).strip()
            key = clean.lower()
            if clean and key not in seen_q:
                seen_q.add(key)
                queries.append(clean)
        queries = queries[: rs.max_search_queries]
        if len(queries) < 2 and plan.foundational_focus:
            queries.append(plan.foundational_focus[0])

        # Respect remaining run-level search budget (replans share the same run budget).
        q_limit = self.budget.limits.max_search_queries
        if q_limit is not None:
            remaining_q = max(0, q_limit - self.budget.ledger.search_queries_used)
            queries = queries[:remaining_q]
        if not queries:
            return ResearchMaterials(
                sufficient=False,
                shortfall_reason="empty_or_budget_exhausted_research_queries",
            )

        # Budget pre-check BEFORE any search HTTP request.
        self.budget.record_search_queries(len(queries))

        n_total = len(queries)
        n_found_q = max(1, min(n_total - 1, (n_total + 1) // 2)) if n_total >= 2 else 1
        # Put foundational first half, evidence second half (prompt specifies this ordering).
        task_list: list[tuple[str, SourceCategory]] = [
            (q, SourceCategory.FOUNDATIONAL) for q in queries[:n_found_q]
        ] + [(q, SourceCategory.EVIDENCE) for q in queries[n_found_q:]]
        if n_total == 1:
            task_list = [(queries[0], SourceCategory.FOUNDATIONAL)]

        merged: dict[str, SearchResultCandidate] = {}
        # Safe seed URLs suggested by ResearchPlan step 1 (zero extra search queries used).
        for su in plan.seed_urls:
            if is_safe_public_url(su):
                sid = make_source_id(su, None)
                if sid not in merged:
                    merged[sid] = SearchResultCandidate(
                        title=f"权威来源网页（{urlparse(su).hostname or 'site'}）",
                        url=su,
                        source_kind=SourceKind.INSTITUTION_DOC,
                        access_level=AccessLevel.LANDING_PAGE,
                        source_category=SourceCategory.FOUNDATIONAL,
                        abstract="",
                        search_provider="seed_url",
                    )
        for query, category in task_list:
            collected_for_q: list[SearchResultCandidate] = []
            for sp in self.search_providers:
                try:
                    hits = sp.search(query, rs.max_results_per_query, category=category)
                except RetryableError:
                    continue  # failover to next provider (e.g. Crossref 429 -> OpenAlex primary)
                collected_for_q.extend(hits[: rs.max_results_per_query])
                if (
                    len(collected_for_q) >= max(3, rs.max_results_per_query // 2)
                    and sp is self.search_providers[0]
                ):
                    break  # primary provider gave enough; avoid hammering supplementary provider
            # Dedup within query result keeping provider priority, assign category by query bucket.
            q_seen: set[str] = set()
            added = 0
            for hit in collected_for_q:
                if not is_safe_public_url(hit.url):
                    continue
                sid = make_source_id(hit.url, normalize_doi(hit.doi))
                if sid in q_seen:
                    continue
                q_seen.add(sid)
                added += 1
                if added > rs.max_results_per_query:
                    break
                hit_cat = hit.model_copy(update={"source_category": category})
                if sid not in merged:
                    merged[sid] = hit_cat
                elif (
                    category == SourceCategory.FOUNDATIONAL
                    and merged[sid].source_category != SourceCategory.FOUNDATIONAL
                ):
                    # Upgrade an earlier evidence-bucket hit to foundational (disjoint later).
                    merged[sid] = hit_cat

        priority_domains = list(
            dict.fromkeys(rs.allowed_domains_priority + list(plan.priority_domains))
        )

        # Deterministic priority sort: foundational first to guarantee min_foundational_sources,
        # then priority-domain sources, then original insertion order (dict preserves order).
        indexed = list(enumerate(merged.values()))
        indexed.sort(
            key=lambda pair: (
                0 if pair[1].source_category == SourceCategory.FOUNDATIONAL else 1,
                0 if domain_matches_priority(pair[1].url, priority_domains) else 1,
                pair[0],
            )
        )
        page_limit = self.budget.limits.max_pages_fetched
        remaining_pages = rs.max_pages_to_fetch
        if page_limit is not None:
            remaining_pages = min(
                remaining_pages,
                max(0, page_limit - self.budget.ledger.pages_fetched),
            )
        # Fair page-fetch allocation: reserve slots for evidence sources so that a plentiful
        # foundational result set cannot starve the evidence bucket (real search returns up to
        # max_results_per_query hits per query).
        f_cands = [c for _, c in indexed if c.source_category == SourceCategory.FOUNDATIONAL]
        e_cands = [c for _, c in indexed if c.source_category == SourceCategory.EVIDENCE]
        if remaining_pages <= 0:
            to_verify = []
        elif not f_cands:
            to_verify = e_cands[:remaining_pages]
        elif not e_cands:
            to_verify = f_cands[:remaining_pages]
        else:
            min_f_needed = min(rs.min_foundational_sources, len(f_cands))
            e_quota = min(len(e_cands), max(1, remaining_pages // 3))
            if remaining_pages - e_quota < min_f_needed:
                e_quota = max(0, remaining_pages - min_f_needed)
            f_quota = remaining_pages - e_quota
            selected = f_cands[:f_quota] + e_cands[:e_quota]
            used = {id(c) for c in selected}
            leftover = remaining_pages - len(selected)
            for c in f_cands + e_cands:
                if leftover <= 0:
                    break
                if id(c) not in used:
                    selected.append(c)
                    used.add(id(c))
                    leftover -= 1
            order = {id(c): i for i, (_, c) in enumerate(indexed)}
            selected.sort(key=lambda c: order[id(c)])
            to_verify = selected
        if not to_verify:
            return ResearchMaterials(
                sufficient=False, shortfall_reason="run_page_fetch_budget_exhausted"
            )
        # Budget pre-check BEFORE page fetch + DOI verification HTTP traffic.
        self.budget.record_pages_fetched(len(to_verify))

        now_iso = utc_now_iso()
        verified: list[VerifiedMaterial] = []
        seen_final_ids: set[str] = set()
        for cand in to_verify:
            mat = self._verify_one(cand, priority_domains, now_iso)
            if mat is None:
                continue
            sid = mat.source.source_id
            if sid in seen_final_ids:
                continue
            # Enforce disjoint foundational/evidence categories by canonical source_id.
            # A verified DOI may normalize its URL to https://doi.org/<doi>; dedup below by DOI.
            seen_final_ids.add(sid)
            verified.append(mat)

        # Re-dedup by verified canonical DOI URL/source_id across foundation and evidence buckets.
        dedup_by_key: dict[str, VerifiedMaterial] = {}
        for m in verified:
            key = f"doi:{m.source.doi}" if m.source.doi else f"url:{m.source.url}"
            if key not in dedup_by_key or (
                m.source.source_category == SourceCategory.FOUNDATIONAL
                and dedup_by_key[key].source.source_category != SourceCategory.FOUNDATIONAL
            ):
                dedup_by_key[key] = m

        # Select up to max_kept_sources while keeping foundational sources prioritized.
        chosen: list[VerifiedMaterial] = []
        f_list = [
            m
            for m in dedup_by_key.values()
            if m.source.source_category == SourceCategory.FOUNDATIONAL
        ]
        e_list = [
            m for m in dedup_by_key.values() if m.source.source_category == SourceCategory.EVIDENCE
        ]
        # Guarantee min_foundational_sources foundation slots first, then reserve evidence slots.
        n_f_take = min(
            len(f_list),
            max(rs.min_foundational_sources, min(len(f_list), rs.max_kept_sources // 2 + 1)),
        )
        n_f_take = min(n_f_take, rs.max_kept_sources)
        chosen.extend(f_list[:n_f_take])
        for m in e_list:
            if len(chosen) >= rs.max_kept_sources:
                break
            chosen.append(m)
        # Backfill any remaining slots with unused foundation items.
        chosen_ids = {id(m) for m in chosen}
        for m in f_list:
            if len(chosen) >= rs.max_kept_sources:
                break
            if id(m) not in chosen_ids:
                chosen.append(m)
                chosen_ids.add(id(m))

        # Enforce disjoint foundational/evidence source_ids lists (one bucket per source_id).
        f_ids: list[str] = []
        e_ids: list[str] = []
        seen_ids_set: set[str] = set()
        final_materials: list[VerifiedMaterial] = []
        for m in chosen:
            sid = m.source.source_id
            if sid in seen_ids_set:
                continue
            seen_ids_set.add(sid)
            final_materials.append(m)
            if m.source.source_category == SourceCategory.FOUNDATIONAL:
                f_ids.append(sid)
            else:
                e_ids.append(sid)

        sufficient = (
            len(final_materials) >= rs.min_verified_sources
            and len(f_ids) >= rs.min_foundational_sources
            and len(e_ids) >= rs.min_evidence_sources
        )
        reason = ""
        if not sufficient:
            reason = (
                f"verified_sources={len(final_materials)} (min {rs.min_verified_sources}), "
                f"foundational={len(f_ids)} (min {rs.min_foundational_sources}), "
                f"evidence={len(e_ids)} (min {rs.min_evidence_sources})"
            )
        return ResearchMaterials(
            sources=[m.source for m in final_materials],
            materials=final_materials,
            foundational_source_ids=f_ids,
            evidence_source_ids=e_ids,
            sufficient=sufficient,
            shortfall_reason=reason,
        )
