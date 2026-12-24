"""FAISS + SQLite vector index store with exact cosine inner-product search.

Architecture:
- SQLite (``embeddings.sqlite``) is the durable source of truth: stores L2-normalized
  float32 vector BLOBs, external IDs, entity types, article links, text_hash and faiss_id.
- FAISS (one ``<namespace>.faiss`` per namespace) holds ``IndexIDMap2(IndexFlatIP(dim))``
  for exact cosine inner-product Top-K. ``faiss_id`` values are monotonically assigned per
  namespace and may have gaps (``IndexIDMap2`` supports arbitrary int64 IDs).
- ``manifest.json`` records model/provider/dim fingerprint and ``revision``. On open or on
  any FAISS/SQLite inconsistency (e.g. crash mid-write), FAISS files are rebuilt from SQLite.
- Model/provider/dim mismatch raises ``EmbeddingIndexMismatchError`` (explicit reindex).
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import faiss
import numpy as np

from cognitive_engine.core.errors import EmbeddingIndexMismatchError, EngineError
from cognitive_engine.schemas.common import (
    ALL_EMBEDDING_NAMESPACES,
    EmbeddingNamespace,
)
from cognitive_engine.schemas.embedding import EmbeddingManifest, NamespaceStat
from cognitive_engine.schemas.exploration import SearchHit
from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso

_NAMESPACE_TO_ENTITY_TYPE: dict[EmbeddingNamespace, str] = {
    EmbeddingNamespace.ARTICLE_TITLE: "article",
    EmbeddingNamespace.ARTICLE_SUMMARY: "article",
    EmbeddingNamespace.CONCEPT_DESCRIPTION: "concept",
    EmbeddingNamespace.TOPIC_DESCRIPTION: "topic",
}

_NAMESPACE_NAMES = tuple(ns.value for ns in ALL_EMBEDDING_NAMESPACES)


@dataclass(frozen=True)
class VectorEntryInput:
    namespace: EmbeddingNamespace
    entity_id: str
    text_hash: str
    article_id: str | None = None
    entity_type: str | None = None  # defaults to namespace's canonical entity type

    def resolved_entity_type(self) -> str:
        expected = _NAMESPACE_TO_ENTITY_TYPE[self.namespace]
        if self.entity_type is not None and self.entity_type != expected:
            raise ValueError(
                f"Namespace {self.namespace} expects entity_type '{expected}', "
                f"got '{self.entity_type}'"
            )
        return expected


class EmbeddingIndex:
    """Thread-safe-on-disk (via FileLock + SQLite transactions) FAISS+SQLite index."""

    def __init__(
        self,
        directory: str | Path,
        *,
        model: str,
        dim: int,
        provider: str = "openai_compatible",
    ) -> None:
        if dim < 1 or dim > 8192:
            raise ValueError("dim must be in [1, 8192]")
        if not model or not model.strip():
            raise ValueError("model fingerprint must be non-empty")
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.model = model.strip()
        self.dim = int(dim)
        self.provider = provider
        self.db_path = self.dir / "embeddings.sqlite"
        self.manifest_path = self.dir / "manifest.json"
        self.lock_path = self.dir / ".embeddings.lock"
        self._closed = False
        self._init_or_verify()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _faiss_path(self, ns: EmbeddingNamespace | str) -> Path:
        ns_val = ns.value if isinstance(ns, EmbeddingNamespace) else str(ns)
        return self.dir / f"{ns_val}.faiss"

    def _init_or_verify(self) -> None:
        with FileLock(self.lock_path):
            conn = self._connect()
            try:
                self._create_tables(conn)
                meta = self._read_meta(conn)
                if not meta:
                    self._assert_manifest_compatible_or_absent()
                    self._write_meta(
                        conn,
                        revision=0,
                    )
                    for ns in _NAMESPACE_NAMES:
                        self._write_faiss_atomic(ns, faiss.IndexIDMap2(faiss.IndexFlatIP(self.dim)))
                    self._write_manifest(conn, updated_at=utc_now_iso())
                    conn.commit()
                    return

                if meta["model"] != self.model or int(meta["dim"]) != self.dim:
                    raise EmbeddingIndexMismatchError(
                        f"Embedding index fingerprint mismatch: stored model={meta['model']} "
                        f"dim={meta['dim']}, requested model={self.model} dim={self.dim}. "
                        "Run an explicit full reindex into a clean embeddings directory."
                    )
                self._assert_manifest_compatible_or_absent()
                self._ensure_faiss_synced(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _assert_manifest_compatible_or_absent(self) -> None:
        if not self.manifest_path.is_file():
            return
        manifest = EmbeddingManifest.model_validate(read_json(self.manifest_path))
        if (
            manifest.model != self.model
            or manifest.dim != self.dim
            or manifest.provider != self.provider
            or manifest.backend != "faiss_sqlite"
        ):
            raise EmbeddingIndexMismatchError(
                f"manifest.json fingerprint mismatch: stored model={manifest.model} "
                f"dim={manifest.dim} provider={manifest.provider}; "
                f"requested model={self.model} dim={self.dim} provider={self.provider}."
            )

    @staticmethod
    def _create_tables(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vectors (
                namespace TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                article_id TEXT,
                text_hash TEXT NOT NULL,
                faiss_id INTEGER NOT NULL,
                dim INTEGER NOT NULL,
                vector_blob BLOB NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (namespace, entity_id),
                UNIQUE (namespace, faiss_id)
            );
            """
        )

    @staticmethod
    def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def _write_meta(self, conn: sqlite3.Connection, *, revision: int) -> None:
        values = {
            "provider": self.provider,
            "model": self.model,
            "dim": str(self.dim),
            "revision": str(revision),
            "distance": "cosine",
            "format_version": "2",
        }
        for k, v in values.items():
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, v),
            )

    @staticmethod
    def _build_index_from_rows(rows: list[sqlite3.Row], dim: int) -> faiss.IndexIDMap2:
        index = faiss.IndexIDMap2(faiss.IndexFlatIP(dim))
        if not rows:
            return index
        ordered = sorted(rows, key=lambda r: int(r["faiss_id"]))
        mat = np.stack([np.frombuffer(r["vector_blob"], dtype=np.float32) for r in ordered]).astype(
            np.float32
        )
        # Ensure L2-normalized float32 rows for exact inner-product cosine.
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        mat = (mat / norms).astype(np.float32)
        ids = np.array([int(r["faiss_id"]) for r in ordered], dtype=np.int64)
        index.add_with_ids(mat, ids)
        return index

    def _write_faiss_atomic(self, ns_name: str, index: faiss.IndexIDMap2) -> None:
        target = self.dir / f"{ns_name}.faiss"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{ns_name}.", suffix=".faiss.tmp", dir=self.dir)
        os.close(fd)
        try:
            faiss.write_index(index, tmp_name)
            # Restrict permissions consistently with local data files.
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def _rebuild_namespace_from_db(
        self, conn: sqlite3.Connection, ns_name: str
    ) -> faiss.IndexIDMap2:
        rows = conn.execute(
            "SELECT faiss_id, vector_blob FROM vectors WHERE namespace=?",
            (ns_name,),
        ).fetchall()
        index = self._build_index_from_rows(rows, self.dim)
        self._write_faiss_atomic(ns_name, index)
        return index

    def _ensure_faiss_synced(self, conn: sqlite3.Connection) -> None:
        """Repair FAISS files and manifest.json from SQLite (the durable source of truth)."""
        meta = self._read_meta(conn)
        db_rev = int(meta.get("revision", "0"))
        manifest_rev = -1
        if self.manifest_path.is_file():
            try:
                manifest_rev = int(
                    EmbeddingManifest.model_validate(read_json(self.manifest_path)).revision
                )
            except Exception:
                manifest_rev = -1
        needs_rebuild = db_rev != manifest_rev
        manifest_needs_rewrite = needs_rebuild or manifest_rev < 0
        for ns_name in _NAMESPACE_NAMES:
            faiss_file = self._faiss_path(ns_name)
            expected_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM vectors WHERE namespace=?", (ns_name,)
                ).fetchone()["c"]
            )
            actual_ntotal = -1
            if faiss_file.is_file():
                try:
                    loaded = faiss.read_index(os.fspath(faiss_file))
                    actual_ntotal = int(loaded.ntotal)
                except Exception:
                    actual_ntotal = -1
            if needs_rebuild or actual_ntotal != expected_count or actual_ntotal < 0:
                self._rebuild_namespace_from_db(conn, ns_name)
                manifest_needs_rewrite = True
        if manifest_needs_rewrite:
            self._write_manifest(conn, updated_at=utc_now_iso())

    def _write_manifest(self, conn: sqlite3.Connection, *, updated_at: str) -> None:
        meta = self._read_meta(conn)
        revision = int(meta["revision"])
        ns_stats: dict[str, NamespaceStat] = {}
        for ns_name in _NAMESPACE_NAMES:
            count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM vectors WHERE namespace=?", (ns_name,)
                ).fetchone()["c"]
            )
            entity_type = _NAMESPACE_TO_ENTITY_TYPE[EmbeddingNamespace(ns_name)]
            ns_stats[ns_name] = NamespaceStat(
                count=count,
                entity_type=entity_type,
                faiss_file=f"{ns_name}.faiss",
            )
        manifest = EmbeddingManifest(
            provider=self.provider,
            model=self.model,
            dim=self.dim,
            revision=revision,
            updated_at=updated_at,
            namespaces=ns_stats,
        )
        atomic_write_json(self.manifest_path, manifest, private=False)

    @staticmethod
    def _next_faiss_ids(conn: sqlite3.Connection, ns_name: str, count: int) -> list[int]:
        row = conn.execute(
            "SELECT COALESCE(MAX(faiss_id), 0) + 1 AS nxt FROM vectors WHERE namespace=?",
            (ns_name,),
        ).fetchone()
        start = int(row["nxt"])
        return list(range(start, start + count))

    @staticmethod
    def _vector_to_blob(vector: Iterable[float], dim: int) -> tuple[bytes, np.ndarray]:
        arr = np.asarray(list(vector), dtype=np.float64)
        if arr.shape != (dim,):
            raise ValueError(f"Vector dim mismatch: expected {dim}, got {arr.shape}")
        if not np.all(np.isfinite(arr)):
            raise ValueError("Vector contains NaN or infinite values")
        norm = float(np.linalg.norm(arr))
        if norm > 0.0:
            arr = arr / norm
        arr32 = arr.astype(np.float32)
        return arr32.tobytes(), arr32

    def get_existing_text_hashes(self, namespace: EmbeddingNamespace) -> dict[str, str]:
        """Return {entity_id: text_hash} for incremental caching."""
        self._ensure_open()
        ns_name = namespace.value
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT entity_id, text_hash FROM vectors WHERE namespace=?", (ns_name,)
            ).fetchall()
        finally:
            conn.close()
        return {str(r["entity_id"]): str(r["text_hash"]) for r in rows}

    def upsert(self, entries: list[VectorEntryInput], vectors: list[list[float]]) -> None:
        if len(entries) != len(vectors):
            raise ValueError(f"entries count ({len(entries)}) != vectors count ({len(vectors)})")
        if not entries:
            return
        self._ensure_open()
        with FileLock(self.lock_path):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                touched_ns: set[str] = set()
                ts = utc_now_iso()
                for entry, vec in zip(entries, vectors, strict=True):
                    ns_name = entry.namespace.value
                    entity_type = entry.resolved_entity_type()
                    if len(entry.text_hash) != 64:
                        raise ValueError("text_hash must be a 64-character SHA-256 hex string")
                    blob, arr32 = self._vector_to_blob(vec, self.dim)
                    existing = conn.execute(
                        "SELECT faiss_id FROM vectors WHERE namespace=? AND entity_id=?",
                        (ns_name, entry.entity_id),
                    ).fetchone()
                    if existing is not None:
                        fid = int(existing["faiss_id"])
                    else:
                        fid = self._next_faiss_ids(conn, ns_name, 1)[0]
                    conn.execute(
                        "INSERT INTO vectors(namespace, entity_id, entity_type, article_id, "
                        "text_hash, faiss_id, dim, vector_blob, updated_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(namespace, entity_id) DO UPDATE SET "
                        "entity_type=excluded.entity_type, article_id=excluded.article_id, "
                        "text_hash=excluded.text_hash, vector_blob=excluded.vector_blob, "
                        "updated_at=excluded.updated_at",
                        (
                            ns_name,
                            entry.entity_id,
                            entity_type,
                            entry.article_id,
                            entry.text_hash,
                            fid,
                            self.dim,
                            blob,
                            ts,
                        ),
                    )
                    touched_ns.add(ns_name)

                meta = self._read_meta(conn)
                rev = int(meta["revision"]) + 1
                self._write_meta(conn, revision=rev)
                for ns_name in sorted(touched_ns):
                    self._rebuild_namespace_from_db(conn, ns_name)
                self._write_manifest(conn, updated_at=ts)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def remove(self, namespace: EmbeddingNamespace, entity_ids: Iterable[str]) -> int:
        ids = sorted(set(entity_ids))
        if not ids:
            return 0
        self._ensure_open()
        ns_name = namespace.value
        removed = 0
        with FileLock(self.lock_path):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                placeholders = ",".join("?" for _ in ids)
                cur = conn.execute(
                    f"DELETE FROM vectors WHERE namespace=? AND entity_id IN ({placeholders})",
                    (ns_name, *ids),
                )
                removed = max(0, int(cur.rowcount))
                if removed:
                    meta = self._read_meta(conn)
                    self._write_meta(conn, revision=int(meta["revision"]) + 1)
                    self._rebuild_namespace_from_db(conn, ns_name)
                    self._write_manifest(conn, updated_at=utc_now_iso())
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return removed

    def prune_except(self, namespace: EmbeddingNamespace, keep_entity_ids: Iterable[str]) -> int:
        keep = set(keep_entity_ids)
        existing = set(self.get_existing_text_hashes(namespace))
        stale = sorted(existing - keep)
        return self.remove(namespace, stale)

    def count(self, namespace: EmbeddingNamespace) -> int:
        self._ensure_open()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM vectors WHERE namespace=?",
                (namespace.value,),
            ).fetchone()
        finally:
            conn.close()
        return int(row["c"])

    def total_count(self) -> int:
        return sum(self.count(ns) for ns in ALL_EMBEDDING_NAMESPACES)

    def load_faiss_ids(self, namespace: EmbeddingNamespace) -> set[int]:
        """Expose stored faiss_ids for consistency testing."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT faiss_id FROM vectors WHERE namespace=?", (namespace.value,)
            ).fetchall()
        finally:
            conn.close()
        return {int(r["faiss_id"]) for r in rows}

    def search(
        self, namespace: EmbeddingNamespace, query_vector: list[float], top_k: int
    ) -> list[SearchHit]:
        self._ensure_open()
        if top_k <= 0:
            return []
        q = np.asarray(query_vector, dtype=np.float64)
        if q.shape != (self.dim,):
            raise ValueError(f"Query vector dim mismatch: {q.shape} vs ({self.dim},)")
        norm = float(np.linalg.norm(q))
        if norm > 0.0:
            q = q / norm
        q32 = q.astype(np.float32)

        with FileLock(self.lock_path):
            conn = self._connect()
            try:
                # Verify FAISS matches SQLite row count before querying; self-heal if stale.
                faiss_file = self._faiss_path(namespace)
                index = None
                expected = self.count(namespace)
                if faiss_file.is_file():
                    try:
                        loaded = faiss.read_index(os.fspath(faiss_file))
                        if int(loaded.ntotal) == expected:
                            index = loaded
                    except Exception:
                        index = None
                if index is None:
                    index = self._rebuild_namespace_from_db(conn, namespace.value)
                    conn.commit()

                ntotal = int(index.ntotal)
                if ntotal == 0:
                    return []
                k = min(int(top_k), ntotal)
                scores, ids = index.search(np.asarray([q32], dtype=np.float32), k)
                hits: list[SearchHit] = []
                for score, fid in zip(scores[0].tolist(), ids[0].tolist(), strict=True):
                    if fid < 0:
                        continue
                    row = conn.execute(
                        "SELECT entity_id, entity_type, article_id, text_hash "
                        "FROM vectors WHERE namespace=? AND faiss_id=?",
                        (namespace.value, int(fid)),
                    ).fetchone()
                    if row is None:
                        continue
                    hits.append(
                        SearchHit(
                            namespace=namespace,
                            entity_type=str(row["entity_type"]),
                            entity_id=str(row["entity_id"]),
                            article_id=(
                                str(row["article_id"]) if row["article_id"] is not None else None
                            ),
                            score=round(float(score), 6),
                            text_hash=str(row["text_hash"]),
                        )
                    )
                hits.sort(key=lambda h: (-h.score, h.entity_id))
                return hits[:top_k]
            finally:
                conn.close()

    def manifest(self) -> EmbeddingManifest:
        return EmbeddingManifest.model_validate(read_json(self.manifest_path))

    def rebuild_faiss_from_sqlite(self) -> None:
        """Public maintenance hook (e.g. corrupted/deleted .faiss files)."""
        self._ensure_open()
        with FileLock(self.lock_path):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for ns_name in _NAMESPACE_NAMES:
                    self._rebuild_namespace_from_db(conn, ns_name)
                meta = self._read_meta(conn)
                self._write_meta(conn, revision=int(meta["revision"]) + 1)
                self._write_manifest(conn, updated_at=utc_now_iso())
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise EngineError("EmbeddingIndex has been closed")

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> EmbeddingIndex:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
