"""High-level four-namespace Embedding indexing and retrieval service (profile-free).

Namespaces (independent indices; never one vector per whole article):
- article_title       : article.title            -> entity_type=article, entity_id=article_id
- article_summary     : article.summary          -> entity_type=article, entity_id=article_id
- concept_description : concept.description      -> entity_type=concept, entity_id=concept_id
- topic_description   : topic.topic_description  -> entity_type=topic (with article_id link)

Retrieval tasks:
1. History dedup recall (RecallPacket) -> handed to LLM judge; code never drops by score.
2. ZPD anchor recall (concept_description + article_summary) -> similarity ranks recall
   ONLY, never a difficulty score. Structured registries remain the source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from cognitive_engine.core.config import SelectionSettings
from cognitive_engine.core.errors import EmbeddingIndexMismatchError
from cognitive_engine.providers.base import EmbeddingProvider
from cognitive_engine.retrieval.similarity import clamp_cosine_feature
from cognitive_engine.retrieval.store import EmbeddingIndex, VectorEntryInput
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import EmbeddingNamespace
from cognitive_engine.schemas.exploration import RecallPacket, SearchHit
from cognitive_engine.schemas.knowledge import Concept
from cognitive_engine.utils.ids import sha256_text
from cognitive_engine.utils.text import normalize_keyword


def _text_hash(text: str) -> str:
    return sha256_text(normalize_keyword(text))


class RetrievalService:
    """Coordinates an ``EmbeddingIndex`` with an ``EmbeddingProvider`` and text_hash cache."""

    def __init__(
        self,
        index: EmbeddingIndex,
        embedder: EmbeddingProvider,
        *,
        settings: SelectionSettings | None = None,
        recall_top_k: Mapping[str, int] | None = None,
    ) -> None:
        if index.model != embedder.model_name or index.dim != embedder.dim:
            raise EmbeddingIndexMismatchError(
                f"Index fingerprint ({index.model}, dim={index.dim}) does not match "
                f"EmbeddingProvider ({embedder.model_name}, dim={embedder.dim})"
            )
        self.index = index
        self.embedder = embedder
        default_recall = dict(settings.candidates.recall_top_k) if settings is not None else None
        self.recall_top_k = {
            "article_title": 5,
            "article_summary": 5,
            "concept_description": 8,
            "topic_description": 5,
            **(default_recall or {}),
            **(dict(recall_top_k) if recall_top_k else {}),
        }

    def _sync_namespace(
        self,
        namespace: EmbeddingNamespace,
        items: list[tuple[str, str, str | None, str]],
    ) -> int:
        """items: list of (entity_id, text, article_id, text_hash). Embed only cache misses."""
        if not items:
            return 0
        existing_hashes = self.index.get_existing_text_hashes(namespace)
        to_embed: list[tuple[str, str, str | None, str]] = []
        seen_ids: set[str] = set()
        for entity_id, text, article_id, th in items:
            if entity_id in seen_ids:
                continue
            seen_ids.add(entity_id)
            if existing_hashes.get(entity_id) == th:
                continue  # unchanged text: reuse vector without calling provider
            to_embed.append((entity_id, text, article_id, th))
        if not to_embed:
            return 0
        vectors = self.embedder.embed([t[1] for t in to_embed])
        entries = [
            VectorEntryInput(
                namespace=namespace,
                entity_id=entity_id,
                text_hash=th,
                article_id=article_id,
            )
            for entity_id, _, article_id, th in to_embed
        ]
        self.index.upsert(entries, vectors)
        return len(to_embed)

    def sync_articles(self, articles: Iterable[Article]) -> int:
        arts = list(articles)
        embedded = 0
        title_items = [(a.article_id, a.title, a.article_id, _text_hash(a.title)) for a in arts]
        summary_items = [
            (a.article_id, a.summary, a.article_id, _text_hash(a.summary)) for a in arts
        ]
        topic_items = [
            (
                a.topic.topic_id,
                a.topic.topic_description,
                a.article_id,
                _text_hash(a.topic.topic_description),
            )
            for a in arts
        ]
        embedded += self._sync_namespace(EmbeddingNamespace.ARTICLE_TITLE, title_items)
        embedded += self._sync_namespace(EmbeddingNamespace.ARTICLE_SUMMARY, summary_items)
        embedded += self._sync_namespace(EmbeddingNamespace.TOPIC_DESCRIPTION, topic_items)
        return embedded

    def sync_concepts(self, concepts: Iterable[Concept]) -> int:
        items = [(c.concept_id, c.description, None, _text_hash(c.description)) for c in concepts]
        return self._sync_namespace(EmbeddingNamespace.CONCEPT_DESCRIPTION, items)

    def remove_article(self, article: Article) -> int:
        removed = 0
        removed += self.index.remove(EmbeddingNamespace.ARTICLE_TITLE, [article.article_id])
        removed += self.index.remove(EmbeddingNamespace.ARTICLE_SUMMARY, [article.article_id])
        removed += self.index.remove(EmbeddingNamespace.TOPIC_DESCRIPTION, [article.topic.topic_id])
        return removed

    def query_text(self, namespace: EmbeddingNamespace, text: str, top_k: int) -> list[SearchHit]:
        if not text.strip():
            raise ValueError("Query text cannot be empty")
        vec = self.embedder.embed([text])[0]
        return self.index.search(namespace, vec, top_k)

    def recall_for_candidate(
        self,
        *,
        candidate_id: str,
        title: str,
        description: str,
        top_k_override: Mapping[str, int] | None = None,
    ) -> RecallPacket:
        """Recall Top-K across all 4 namespaces into a RecallPacket for the LLM judge."""
        if not candidate_id.strip():
            raise ValueError("candidate_id is required for RecallPacket")
        kmap = dict(self.recall_top_k)
        if top_k_override:
            kmap.update(top_k_override)
        queries: dict[EmbeddingNamespace, str] = {
            EmbeddingNamespace.ARTICLE_TITLE: title,
            EmbeddingNamespace.ARTICLE_SUMMARY: description,
            EmbeddingNamespace.CONCEPT_DESCRIPTION: description,
            EmbeddingNamespace.TOPIC_DESCRIPTION: description,
        }
        hits_by_ns: dict[str, list[SearchHit]] = {}
        all_article_ids: set[str] = set()
        all_entity_ids: set[str] = set()
        for ns, qtext in queries.items():
            k = int(kmap.get(ns.value, 5))
            hits = self.query_text(ns, qtext, k)
            hits_by_ns[ns.value] = hits
            for h in hits:
                all_entity_ids.add(h.entity_id)
                if h.article_id:
                    all_article_ids.add(h.article_id)

        return RecallPacket(
            candidate_id=candidate_id,
            query_text_hash=_text_hash(f"{title}\n{description}"),
            hits_by_namespace=hits_by_ns,
            recalled_article_ids=sorted(all_article_ids),
            recalled_entity_ids=sorted(all_entity_ids),
        )

    def max_topic_semantic_similarity(self, text: str, top_k: int = 5) -> float:
        """Highest cosine similarity against topic_description/article_title (for N_det)."""
        best = 0.0
        for ns in (EmbeddingNamespace.TOPIC_DESCRIPTION, EmbeddingNamespace.ARTICLE_TITLE):
            for hit in self.query_text(ns, text, top_k):
                best = max(best, clamp_cosine_feature(hit.score))
        return best

    def recall_zpd_anchors(
        self,
        candidate_text: str,
        *,
        concept_top_k: int = 12,
        summary_top_k: int = 6,
    ) -> tuple[list[SearchHit], list[SearchHit]]:
        """Recall concept and article-summary anchors for ZPD context.

        Returns retrieval hits only. Callers MUST NOT use these cosine scores as
        difficulty estimates (structured registries and ZPD Assessor decide difficulty).
        """
        concepts = self.query_text(
            EmbeddingNamespace.CONCEPT_DESCRIPTION, candidate_text, concept_top_k
        )
        summaries = self.query_text(
            EmbeddingNamespace.ARTICLE_SUMMARY, candidate_text, summary_top_k
        )
        return concepts, summaries
