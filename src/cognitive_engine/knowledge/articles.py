"""Public Article JSON persistence, index building, verification and reconciliation queries."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.schemas.article import Article, ArticleIndex, ArticleSummary
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso

_ARTICLE_ID_RE = re.compile(r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$")


class ArticleStore:
    """Reads/writes public article records under ``<public_data_dir>/articles/``."""

    def __init__(self, public_data_dir: str | Path) -> None:
        self.articles_dir = Path(public_data_dir) / "articles"
        self.index_path = self.articles_dir / "index.json"

    def load_index(self) -> ArticleIndex:
        if not self.index_path.is_file():
            return ArticleIndex(updated_at=utc_now_iso(), articles=[])
        try:
            return ArticleIndex.model_validate(read_json(self.index_path))
        except Exception as exc:
            raise SchemaValidationError(f"Invalid article index JSON: {exc}") from exc

    def load_article(self, article_id: str) -> Article:
        if not _ARTICLE_ID_RE.match(article_id):
            raise ValueError(f"Invalid article_id format: {article_id}")
        path = self.articles_dir / f"{article_id}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Article not found: {article_id}")
        return Article.model_validate(read_json(path))

    def list_article_ids_on_disk(self) -> list[str]:
        if not self.articles_dir.is_dir():
            return []
        ids: list[str] = []
        for p in self.articles_dir.glob("*.json"):
            if p.name == "index.json":
                continue
            if _ARTICLE_ID_RE.match(p.stem):
                ids.append(p.stem)
        return sorted(ids)

    def build_index(
        self, articles: Iterable[Article], *, updated_at: str | None = None
    ) -> ArticleIndex:
        ordered = sorted(articles, key=lambda a: (a.publish_date, a.article_id))
        summaries = [ArticleSummary.from_article(a) for a in ordered]
        return ArticleIndex(updated_at=updated_at or utc_now_iso(), articles=summaries)

    def write_articles_and_index(
        self,
        new_articles: Iterable[Article],
        *,
        replace_all: bool = False,
        now_iso: str | None = None,
    ) -> ArticleIndex:
        """Atomically write article files and rebuild index under a file lock.

        ``replace_all=False`` merges with existing on-disk articles (same ID overwrites).
        Cross-directory atomic swap with HTML publishing belongs to Phase 5; this store
        guarantees per-file atomicity and index consistency.
        """
        new_list = list(new_articles)
        with FileLock(self.articles_dir / ".articles.lock"):
            merged: dict[str, Article] = {}
            if not replace_all:
                for aid in self.list_article_ids_on_disk():
                    merged[aid] = self.load_article(aid)
            for art in new_list:
                merged[art.article_id] = art
            ts = now_iso or utc_now_iso()
            index = self.build_index(merged.values(), updated_at=ts)
            for art in sorted(merged.values(), key=lambda a: (a.publish_date, a.article_id)):
                atomic_write_json(self.articles_dir / f"{art.article_id}.json", art, private=False)
            atomic_write_json(self.index_path, index, private=False)
            self.verify_index_consistency()
            return index

    def rebuild_index(self, *, now_iso: str | None = None) -> ArticleIndex:
        with FileLock(self.articles_dir / ".articles.lock"):
            articles = [self.load_article(aid) for aid in self.list_article_ids_on_disk()]
            index = self.build_index(articles, updated_at=now_iso or utc_now_iso())
            atomic_write_json(self.index_path, index, private=False)
            return index

    def verify_index_consistency(self) -> None:
        """Assert index entries and on-disk article files correspond 1:1 with equal fields."""
        index = self.load_index()
        disk_ids = set(self.list_article_ids_on_disk())
        index_ids = {a.article_id for a in index.articles}
        if disk_ids != index_ids:
            raise SchemaValidationError(
                f"ArticleIndex/disk mismatch: only_on_disk={sorted(disk_ids - index_ids)}, "
                f"only_in_index={sorted(index_ids - disk_ids)}"
            )
        for summary in index.articles:
            article = self.load_article(summary.article_id)
            expected = ArticleSummary.from_article(article)
            if summary != expected:
                raise SchemaValidationError(
                    f"ArticleIndex entry for {summary.article_id} differs from Article file"
                )

    def published_run_ids(self) -> set[str]:
        if not self.index_path.is_file():
            return set()
        return {a.run_id for a in self.load_index().articles}

    def published_dates(self) -> set[str]:
        if not self.index_path.is_file():
            return set()
        return {a.publish_date for a in self.load_index().articles}
