"""Fractional-credit discipline statistics over long-term and recent windows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from cognitive_engine.schemas.common import ExplorationMode
from cognitive_engine.schemas.knowledge import ExplorationState
from cognitive_engine.selection.taxonomy import Taxonomy


@dataclass(frozen=True)
class CoverageSnapshot:
    """Immutable deterministic coverage snapshot.

    Conservation: when total_articles > 0, sum(long_term_counts.values()) == total_articles
    and sum(long_term_shares.values()) == 1.0 (same for recent window with recent_count).
    """

    total_articles: int
    recent_count: int
    recent_window: int
    long_term_counts: dict[str, float]
    long_term_shares: dict[str, float]
    recent_counts: dict[str, float]
    recent_shares: dict[str, float]
    subdiscipline_counts: dict[str, float] = field(default_factory=dict)
    mode_counts: dict[str, float] = field(default_factory=dict)
    mode_shares: dict[str, float] = field(default_factory=dict)
    article_keyword_sets: tuple[frozenset[str], ...] = ()
    recent_keyword_union: frozenset[str] = frozenset()

    def to_exploration_state(self, updated_at: str) -> ExplorationState:
        return ExplorationState(
            updated_at=updated_at,
            total_articles=self.total_articles,
            recent_window=self.recent_window,
            long_term_discipline_shares=dict(self.long_term_shares),
            recent_discipline_shares=dict(self.recent_shares),
            long_term_discipline_counts=dict(self.long_term_counts),
            mode_shares=dict(self.mode_shares),
        )


def _field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item[name]
    return getattr(item, name)


def compute_coverage(
    articles: Iterable[Any],
    taxonomy: Taxonomy,
    *,
    recent_window: int = 30,
) -> CoverageSnapshot:
    """Compute fractional multi-label coverage from article records or summary dicts.

    Each article's discipline_weights sum to 1, so total credit is conserved. Input order
    never affects results: records are deduplicated by article_id and sorted by
    (publish_date, article_id) before selecting the recent window.
    """
    if recent_window < 1:
        raise ValueError("recent_window must be >= 1")

    # Deterministic deduplication by article_id (keep first in canonical sort order).
    raw_list = list(articles)
    for item in raw_list:
        taxonomy.validate_article_tags(item)

    deduped: dict[str, tuple[str, Any]] = {}
    for item in raw_list:
        aid = str(_field(item, "article_id"))
        pdate = str(_field(item, "publish_date"))
        if aid not in deduped or (pdate, aid) < (deduped[aid][0], aid):
            deduped[aid] = (pdate, item)

    ordered = [deduped[aid][1] for aid in sorted(deduped, key=lambda k: (deduped[k][0], k))]
    recent = ordered[-recent_window:]

    d_ids = taxonomy.discipline_ids()
    n_total = len(ordered)
    n_recent = len(recent)

    lt_counts = {d: 0.0 for d in d_ids}
    rc_counts = {d: 0.0 for d in d_ids}
    sub_counts: dict[str, float] = {}
    mode_counts = {m.value: 0.0 for m in ExplorationMode}
    all_kw_sets: list[frozenset[str]] = []
    recent_kw_union: set[str] = set()

    for idx, item in enumerate(ordered):
        weights: Mapping[str, float] = _field(item, "discipline_weights")
        for d in _field(item, "discipline_ids"):
            lt_counts[d] = lt_counts.get(d, 0.0) + float(weights[d])

        subs = list(_field(item, "subdiscipline_ids") or ())
        if subs:
            share = 1.0 / len(subs)
            for s in subs:
                sub_counts[s] = sub_counts.get(s, 0.0) + share

        mode_val = str(_field(item, "exploration_mode"))
        mode_counts[mode_val] = mode_counts.get(mode_val, 0.0) + 1.0
        kws = frozenset(str(k) for k in _field(item, "keywords"))
        all_kw_sets.append(kws)

        if idx >= n_total - n_recent:
            for d in _field(item, "discipline_ids"):
                rc_counts[d] = rc_counts.get(d, 0.0) + float(weights[d])
            recent_kw_union.update(kws)

    lt_shares = {d: (lt_counts[d] / n_total if n_total else 0.0) for d in d_ids}
    rc_shares = {d: (rc_counts[d] / n_recent if n_recent else 0.0) for d in d_ids}
    mode_shares = {m: (mode_counts[m] / n_total if n_total else 0.0) for m in mode_counts}
    # Fill zero shares for all taxonomy disciplines so callers can index any discipline.
    for d in d_ids:
        lt_shares.setdefault(d, 0.0)
        rc_shares.setdefault(d, 0.0)

    return CoverageSnapshot(
        total_articles=n_total,
        recent_count=n_recent,
        recent_window=recent_window,
        long_term_counts={k: round(v, 12) for k, v in lt_counts.items()},
        long_term_shares={k: round(v, 12) for k, v in lt_shares.items()},
        recent_counts={k: round(v, 12) for k, v in rc_counts.items()},
        recent_shares={k: round(v, 12) for k, v in rc_shares.items()},
        subdiscipline_counts={k: round(v, 12) for k, v in sorted(sub_counts.items())},
        mode_counts=mode_counts,
        mode_shares=mode_shares,
        article_keyword_sets=tuple(all_kw_sets),
        recent_keyword_union=frozenset(recent_kw_union),
    )
