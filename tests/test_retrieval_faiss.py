from __future__ import annotations

from pathlib import Path

import pytest
from tests.factories import make_article

from cognitive_engine.core.errors import EmbeddingIndexMismatchError
from cognitive_engine.providers.mock import HashingMockEmbedding
from cognitive_engine.retrieval.dedup import apply_dedup_decisions
from cognitive_engine.retrieval.service import RetrievalService
from cognitive_engine.retrieval.similarity import clamp_cosine_feature, cosine_similarity
from cognitive_engine.retrieval.store import EmbeddingIndex
from cognitive_engine.schemas.common import (
    CandidateStatus,
    DedupCategory,
    EmbeddingNamespace,
)
from cognitive_engine.schemas.exploration import DedupDecision, TopicCandidate
from cognitive_engine.selection.policy import (
    next_ranked_candidate,
    rank_eligible_candidates,
)
from cognitive_engine.utils.jsonio import read_json


def _two_articles():
    a1 = make_article(
        article_id="20261224-entropy-stat",
        title="信息熵与统计物理微观状态",
        slug="entropy-stat",
        summary_suffix="专门讨论玻尔兹曼分布与微观状态计数的对数关系。",
    )
    topic1 = a1.topic.model_copy(
        update={"topic_description": "统计力学中信息熵与微观状态数对数的定量关系与推导"}
    )
    a1 = a1.model_copy(update={"topic": topic1})

    a2 = make_article(
        article_id="20261224-renaissance-art",
        title="文艺复兴透视法的几何原理",
        slug="renaissance-art",
        summary_suffix="专注线性透视灭点与画布投影比例的几何构造方法。",
    )
    topic2 = a2.topic.model_copy(
        update={"topic_description": "线性透视、射影几何灭点与文艺复兴绘画空间构造方法"}
    )
    topic2_art = topic2.model_copy(update={"primary_discipline_id": "philosophy_religion_thought"})
    a2 = a2.model_copy(
        update={
            "topic": topic2_art,
            "title": "文艺复兴透视法的几何原理",
            "discipline_ids": ["philosophy_religion_thought"],
            "discipline_weights": {"philosophy_religion_thought": 1.0},
        }
    )
    return a1, a2


def _candidate(cid_hex: str) -> TopicCandidate:
    return TopicCandidate(
        candidate_id=f"cand_{cid_hex.zfill(12)[:12]}",
        run_id="20261224T053000Z-abc123",
        created_at="2026-12-24T05:30:00Z",
        title="测试候选主题",
        topic_description="这是一个用于向量检索与判重逻辑测试的候选主题描述文本，讨论熵的统计定义与概率分布，长度满足约束要求。",
        discipline_ids=["math_natural_sciences"],
        primary_discipline_id="math_natural_sciences",
        keywords=["熵", "概率", "统计"],
        slug_hint="test-candidate",
        exploration_mode="deepening",
    )


def test_faiss_sqlite_upsert_search_remove_and_persistence(tmp_path: Path) -> None:
    dim = 64
    emb = HashingMockEmbedding(dim=dim)
    emb_dir = tmp_path / "embeddings"
    idx = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim, provider="mock")

    # Files exist after initialization.
    assert (emb_dir / "embeddings.sqlite").is_file()
    assert (emb_dir / "manifest.json").is_file()
    assert (emb_dir / "article_title.faiss").is_file()

    a1, a2 = _two_articles()
    svc = RetrievalService(idx, emb)
    embedded_first = svc.sync_articles([a1, a2])
    assert embedded_first == 6  # 3 namespaces per article

    # Incremental cache: re-syncing unchanged texts makes ZERO provider calls.
    before_calls, before_texts = emb.embed_calls, emb.texts_embedded
    embedded_again = svc.sync_articles([a1, a2])
    assert embedded_again == 0
    assert emb.embed_calls == before_calls and emb.texts_embedded == before_texts

    # Modify only one field -> only ONE vector recomputed.
    changed_summary = a1.summary + "补充一条全新的实验验证细节。"
    a1_changed = a1.model_copy(update={"summary": changed_summary})
    embedded_diff = svc.sync_articles([a1_changed])
    assert embedded_diff == 1
    assert emb.texts_embedded == before_texts + 1

    # Search on article_title finds matching article.
    hits = svc.query_text(EmbeddingNamespace.ARTICLE_TITLE, a1.title, top_k=5)
    assert hits[0].entity_id == a1.article_id
    assert hits[0].entity_type == "article"
    assert 0.0 < hits[0].score <= 1.0

    # Empty namespace search returns [] without error.
    empty_hits = idx.search(EmbeddingNamespace.CONCEPT_DESCRIPTION, [0.0] * dim, 5)
    assert empty_hits == []

    # Reopen index from disk -> persisted across instances.
    idx2 = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim, provider="mock")
    assert idx2.count(EmbeddingNamespace.ARTICLE_TITLE) == 2
    assert idx2.count(EmbeddingNamespace.TOPIC_DESCRIPTION) == 2

    # Remove and prune_except keep FAISS and SQLite synchronized.
    idx2.remove(EmbeddingNamespace.ARTICLE_TITLE, [a2.article_id])
    assert idx2.count(EmbeddingNamespace.ARTICLE_TITLE) == 1
    for hit in idx2.search(EmbeddingNamespace.ARTICLE_TITLE, emb.embed([a2.title])[0], 10):
        assert hit.entity_id != a2.article_id

    idx2.prune_except(EmbeddingNamespace.ARTICLE_SUMMARY, keep_entity_ids=[])
    assert idx2.count(EmbeddingNamespace.ARTICLE_SUMMARY) == 0
    assert idx2.manifest().namespaces["article_summary"].count == 0


def test_faiss_self_heal_from_sqlite_and_model_mismatch(tmp_path: Path) -> None:
    dim = 32
    emb = HashingMockEmbedding(dim=dim)
    emb_dir = tmp_path / "embeddings"
    idx = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim)
    svc = RetrievalService(idx, emb)
    a1, a2 = _two_articles()
    svc.sync_articles([a1, a2])

    # Corrupt a FAISS file bytes on disk -> open self-heals from SQLite.
    (emb_dir / "article_title.faiss").write_bytes(b"corrupted-faiss-bytes")
    idx_reopened = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim)
    assert idx_reopened.count(EmbeddingNamespace.ARTICLE_TITLE) == 2
    hits = idx_reopened.search(EmbeddingNamespace.ARTICLE_TITLE, emb.embed([a1.title])[0], 2)
    assert len(hits) == 2

    # Simulate crash between SQLite commit and manifest write (revision drift) -> self-heals.
    manifest_raw = read_json(emb_dir / "manifest.json")
    manifest_raw["revision"] = int(manifest_raw["revision"]) + 99
    from cognitive_engine.utils.jsonio import atomic_write_json

    atomic_write_json(emb_dir / "manifest.json", manifest_raw)
    (emb_dir / "article_summary.faiss").unlink()
    idx_healed = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim)
    assert idx_healed.manifest().namespaces["article_summary"].count == 2
    assert int(idx_healed.manifest().revision) != int(manifest_raw["revision"])
    assert idx_healed.search(EmbeddingNamespace.ARTICLE_SUMMARY, emb.embed([a2.summary])[0], 1)

    # Model / dim mismatch rejected explicitly (never silently mixed).
    with pytest.raises(EmbeddingIndexMismatchError, match="mismatch"):
        EmbeddingIndex(emb_dir, model="different-embedding-model", dim=dim)
    with pytest.raises(EmbeddingIndexMismatchError, match="mismatch"):
        EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim + 4)
    # RetrievalService rejects embedder mismatch against existing index.
    with pytest.raises(EmbeddingIndexMismatchError):
        RetrievalService(idx_healed, HashingMockEmbedding(dim=dim + 8))

    # Non-finite or wrong-dim vectors rejected.
    from cognitive_engine.retrieval.store import VectorEntryInput

    with pytest.raises(ValueError, match="dim mismatch"):
        idx_healed.upsert(
            [
                VectorEntryInput(
                    namespace=EmbeddingNamespace.ARTICLE_TITLE,
                    entity_id="x",
                    text_hash="0" * 64,
                )
            ],
            [[0.1, 0.2]],
        )


def test_recall_packet_and_dedup_code_rules(tmp_path: Path) -> None:
    dim = 64
    emb = HashingMockEmbedding(dim=dim)
    idx = EmbeddingIndex(tmp_path / "emb", model=emb.model_name, dim=dim)
    svc = RetrievalService(idx, emb)
    a1, a2 = _two_articles()
    svc.sync_articles([a1, a2])
    from tests.factories import make_concept

    svc.sync_concepts([make_concept("信息熵")])

    cand = _candidate("001")
    packet = svc.recall_for_candidate(
        candidate_id=cand.candidate_id,
        title=cand.title,
        description=cand.topic_description
        if hasattr(cand, "topic_description")
        else "统计熵微观状态",
        top_k_override={
            "article_title": 5,
            "article_summary": 5,
            "concept_description": 5,
            "topic_description": 5,
        },
    )
    assert set(packet.hits_by_namespace) == {
        "article_title",
        "article_summary",
        "concept_description",
        "topic_description",
    }
    # Retrieval alone never changes candidate status (no auto-deletion by similarity).
    assert cand.status == CandidateStatus.PROPOSED
    assert cand.dedup_verdict is None

    # LLM judge returns verdicts; code verifies overlapping_article_ids against recall set.
    decisions = [
        DedupDecision(
            candidate_id=cand.candidate_id,
            category=DedupCategory.FULLY_COVERED,
            overlapping_article_ids=[a1.article_id, "20990101-hallucinated-article"],
            reason="与已发布文章核心主题完全一致",
            angle="",
        )
    ]
    recalled_map = {cand.candidate_id: packet.recalled_article_ids or [a1.article_id]}
    # Force recall map to include a1 so overlap verified cleanly.
    recalled_map[cand.candidate_id] = list({a1.article_id, *(packet.recalled_article_ids or [])})
    updated = apply_dedup_decisions([cand], decisions, recalled_map)
    assert updated[0].status == CandidateStatus.EXCLUDED
    assert updated[0].dedup_verdict is not None
    assert "20990101-hallucinated-article" not in (updated[0].dedup_verdict.overlapping_article_ids)
    assert updated[0].dedup_verdict.overlapping_article_ids == [a1.article_id]

    # allow_new_case_only=True: deepen excluded, new_case eligible; default False allows both.
    other_cand = _candidate("002")
    d_new = [
        DedupDecision(candidate_id=cand.candidate_id, category=DedupCategory.DEEPEN),
        DedupDecision(candidate_id=other_cand.candidate_id, category=DedupCategory.NEW_CASE),
    ]
    strict_new = apply_dedup_decisions([cand, other_cand], d_new, {}, allow_new_case_only=True)
    statuses = {c.candidate_id: c.status for c in strict_new}
    assert statuses[cand.candidate_id] == CandidateStatus.EXCLUDED
    assert statuses[other_cand.candidate_id] == CandidateStatus.ELIGIBLE

    # Deterministic ranking + tie-break by candidate_id + replan exclusion.
    r1 = cand.model_copy(update={"status": CandidateStatus.ELIGIBLE, "exploration_score": 0.5})
    r2 = other_cand.model_copy(
        update={"status": CandidateStatus.ELIGIBLE, "exploration_score": 0.5}
    )
    ranked = rank_eligible_candidates([r2, r1])
    expected_order = sorted([r1.candidate_id, r2.candidate_id])
    assert [c.candidate_id for c in ranked] == expected_order
    nxt = next_ranked_candidate([r1, r2], excluded_ids=[expected_order[0]])
    assert nxt is not None and nxt.candidate_id == expected_order[1]

    # ZPD anchor recall returns retrieval hits without touching profile.
    concepts, summaries = svc.recall_zpd_anchors("信息熵微观状态")
    assert len(concepts) <= 12 and len(summaries) <= 6

    # Pure similarity helpers.
    assert cosine_similarity([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine_similarity([1, 0], [0, 1]) == pytest.approx(0.0)
    assert clamp_cosine_feature(-0.5) == 0.0


def test_index_rebuild_close_and_helpers(tmp_path: Path) -> None:
    from cognitive_engine.core.errors import EngineError
    from cognitive_engine.retrieval.store import VectorEntryInput

    dim = 16
    emb = HashingMockEmbedding(dim=dim)
    emb_dir = tmp_path / "emb"
    idx = EmbeddingIndex(emb_dir, model=emb.model_name, dim=dim)
    ns = EmbeddingNamespace.ARTICLE_TITLE
    vec = emb.embed(["信息熵标题"])[0]
    idx.upsert(
        [VectorEntryInput(namespace=ns, entity_id="art_1", text_hash="a" * 64, article_id="art_1")],
        [vec],
    )
    assert idx.total_count() == 1
    assert idx.get_existing_text_hashes(ns) == {"art_1": "a" * 64}
    assert len(idx.load_faiss_ids(ns)) == 1

    # Wrong count mismatch in .faiss triggers rebuild during search.
    faiss_path = emb_dir / "article_title.faiss"
    empty_index_bytes = emb_dir / "empty.faiss"
    import faiss as faiss_mod

    faiss_mod.write_index(faiss_mod.IndexFlatIP(dim), str(empty_index_bytes))
    import shutil

    shutil.copyfile(empty_index_bytes, faiss_path)
    hits = idx.search(ns, vec, top_k=1)
    assert len(hits) == 1 and hits[0].entity_id == "art_1"

    idx.rebuild_faiss_from_sqlite()
    assert idx.search(ns, vec, top_k=5)[0].score > 0.99

    # Non-finite vector rejected.
    bad_vec = list(vec)
    bad_vec[0] = float("nan")
    with pytest.raises(ValueError, match="NaN"):
        idx.upsert([VectorEntryInput(namespace=ns, entity_id="x", text_hash="b" * 64)], [bad_vec])

    idx.close()
    with pytest.raises(EngineError, match="closed"):
        idx.count(ns)
