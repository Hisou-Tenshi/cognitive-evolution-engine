"""Keyword normalization, Jaccard features, and near-synonym pair proposals (pure code)."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.knowledge import make_keyword_id
from cognitive_engine.utils.text import normalize_keyword


class KeywordPairSuggestion(StrictModel):
    candidate: str
    existing: str
    similarity: float = Field(ge=0.0, le=1.0)


def canonicalize_keywords(raw_keywords: Iterable[str]) -> list[str]:
    """Normalize via NFKC/whitespace/lower and dedupe preserving first-seen order."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_keywords:
        norm = normalize_keyword(raw)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def keyword_id_for(canonical: str) -> str:
    return make_keyword_id(canonical)


def keyword_jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    sa = {normalize_keyword(x) for x in a if normalize_keyword(x)}
    sb = {normalize_keyword(x) for x in b if normalize_keyword(x)}
    if not sa and not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def char_ngram_jaccard(text_a: str, text_b: str, n: int = 2) -> float:
    """Character n-gram Jaccard over normalized text (for candidate alias proposals)."""
    a = normalize_keyword(text_a).replace(" ", "")
    b = normalize_keyword(text_b).replace(" ", "")
    if not a or not b:
        return 0.0

    def grams(s: str) -> set[str]:
        if len(s) < n:
            return {s}
        return {s[i : i + n] for i in range(len(s) - n + 1)}

    ga, gb = grams(a), grams(b)
    return len(ga & gb) / len(ga | gb)


def suggest_keyword_merges(
    new_keywords: Iterable[str],
    existing_canonicals: Iterable[str],
    *,
    limit: int = 30,
    min_similarity: float = 0.35,
) -> list[KeywordPairSuggestion]:
    """Propose (alias_candidate, existing_canonical) pairs for LLM confirmation.

    Code never auto-merges on similarity alone; LLM proposes keyword_merges and code applies
    conflict-checked merges in knowledge/store.py.
    """
    existing = [c for c in canonicalize_keywords(existing_canonicals)]
    suggestions: list[KeywordPairSuggestion] = []
    seen_pairs: set[tuple[str, str]] = set()
    for raw in canonicalize_keywords(new_keywords):
        for ex in existing:
            if raw == ex:
                continue
            pair = (raw, ex)
            if pair in seen_pairs:
                continue
            containment = (raw in ex or ex in raw) and min(len(raw), len(ex)) >= 2
            sim = char_ngram_jaccard(raw, ex, n=2)
            score = max(sim, 0.6 if containment else 0.0)
            if score >= min_similarity:
                suggestions.append(
                    KeywordPairSuggestion(candidate=raw, existing=ex, similarity=round(score, 4))
                )
                seen_pairs.add(pair)
    suggestions.sort(key=lambda s: (-s.similarity, s.candidate, s.existing))
    return suggestions[:limit]
