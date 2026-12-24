"""Atomic file persistence for public knowledge registries and KnowledgeDelta archives."""

from __future__ import annotations

from pathlib import Path

from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    KeywordRegistry,
    KnowledgeDeltaArchive,
    TheoryRegistry,
)
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso


class KnowledgeStore:
    """Manages ``<public_data_dir>/knowledge/`` JSON registries and ``deltas/`` archives."""

    def __init__(self, public_data_dir: str | Path) -> None:
        self.knowledge_dir = Path(public_data_dir) / "knowledge"
        self.deltas_dir = self.knowledge_dir / "deltas"
        self.lock_path = self.knowledge_dir / ".knowledge.lock"

    def load_concepts(self) -> ConceptRegistry:
        path = self.knowledge_dir / "concepts.json"
        if not path.is_file():
            return ConceptRegistry(updated_at=utc_now_iso(), concepts={})
        return ConceptRegistry.model_validate(read_json(path))

    def load_theories(self) -> TheoryRegistry:
        path = self.knowledge_dir / "theories.json"
        if not path.is_file():
            return TheoryRegistry(updated_at=utc_now_iso(), theories={})
        return TheoryRegistry.model_validate(read_json(path))

    def load_keywords(self) -> KeywordRegistry:
        path = self.knowledge_dir / "keywords.json"
        if not path.is_file():
            return KeywordRegistry(updated_at=utc_now_iso(), keywords={})
        return KeywordRegistry.model_validate(read_json(path))

    def save_all(
        self,
        concepts: ConceptRegistry,
        theories: TheoryRegistry,
        keywords: KeywordRegistry,
        archive: KnowledgeDeltaArchive | None = None,
    ) -> None:
        """Atomically persist registries and the per-article delta archive under one lock."""
        # Re-validate all registries before writing anything to disk.
        ConceptRegistry.model_validate(concepts.model_dump(mode="json"))
        TheoryRegistry.model_validate(theories.model_dump(mode="json"))
        KeywordRegistry.model_validate(keywords.model_dump(mode="json"))

        with FileLock(self.lock_path):
            atomic_write_json(self.knowledge_dir / "concepts.json", concepts, private=False)
            atomic_write_json(self.knowledge_dir / "theories.json", theories, private=False)
            atomic_write_json(self.knowledge_dir / "keywords.json", keywords, private=False)
            if archive is not None:
                atomic_write_json(
                    self.deltas_dir / f"{archive.article_id}.json", archive, private=False
                )

    def load_delta_archive(self, article_id: str) -> KnowledgeDeltaArchive | None:
        path = self.deltas_dir / f"{article_id}.json"
        if not path.is_file():
            return None
        return KnowledgeDeltaArchive.model_validate(read_json(path))
