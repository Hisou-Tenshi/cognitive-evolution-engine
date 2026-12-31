"""Knowledge Updater Agent + pure-code delta cleaning and in-memory apply."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from cognitive_engine.agents.base import AgentStage, ClientFactory
from cognitive_engine.core.budget import BudgetGuard
from cognitive_engine.core.config import Settings
from cognitive_engine.core.context import ContextAssembler
from cognitive_engine.knowledge.apply import apply_knowledge_delta, resolve_concept_id
from cognitive_engine.knowledge.graph import relation_from_proposal
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import RelationType
from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    KeywordRegistry,
    KnowledgeDelta,
    KnowledgeDeltaArchive,
    TheoryRegistry,
    make_concept_id,
)
from cognitive_engine.selection.keywords import suggest_keyword_merges
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.text import normalize_keyword

INSTRUCTION_UPDATER = (
    "请总结本文带来的知识增量（KnowledgeDelta）。规则："
    "concept_mappings 与 deepened_concepts 只能使用 existing_concepts 中出现的真实 concept_id；"
    "按正文核心机制复核学科，additional_subdiscipline_ids 只填遗漏的固定二级标签，无遗漏填 []；"
    "new_concepts 的 description 必须 30~500 字，discipline_ids 可使用补充后的受控门类；"
    "new_relations 中 A prerequisite_of B 表示 B 依赖 A（A 是 B 的前置），"
    "关系名使用概念名称（mentioned/existing 名称或 new_concepts 名称）且避免自环与环依赖；"
    "keyword_merges 仅从 keyword_merge_candidates 中确认语义等价的合并；"
    "future_exploration_leads 给 2~4 条新方向；covered_topic_statement 30~200 字。"
)


def _reachable(adj: dict[str, set[str]], start: str, goal: str) -> bool:
    if start == goal:
        return True
    stack = [start]
    visited: set[str] = set()
    while stack:
        node = stack.pop()
        if node in visited:
            continue
        visited.add(node)
        for nxt in adj.get(node, ()):
            if nxt == goal:
                return True
            if nxt not in visited:
                stack.append(nxt)
    return False


def sanitize_knowledge_delta(
    delta: KnowledgeDelta,
    *,
    concepts: ConceptRegistry,
    taxonomy: Taxonomy | None = None,
) -> KnowledgeDelta:
    """Deterministic pre-clean of KnowledgeDelta before apply_knowledge_delta.

    - Drops concept_mappings / deepened_concepts pointing to unknown concept_ids.
    - Drops new_concepts / covered_theories with unknown discipline_ids (when taxonomy given).
    - Filters keyword_merges to non-empty, non-self pairs.
    - Drops prerequisite relation proposals that would create a cycle (greedy edge simulation in
      the order apply_knowledge_delta adds edges: suggested prereqs then explicit relations).
    """
    working_concepts = set(concepts.concepts)
    clean_mappings = []
    seen_mentioned: set[str] = set()
    for m in delta.concept_mappings:
        key = normalize_keyword(m.mentioned_name)
        if m.existing_concept_id not in working_concepts or key in seen_mentioned:
            continue
        seen_mentioned.add(key)
        clean_mappings.append(m)

    clean_deepened = []
    seen_dep: set[str] = set()
    for d in delta.deepened_concepts:
        if d.concept_id in working_concepts and d.concept_id not in seen_dep:
            seen_dep.add(d.concept_id)
            clean_deepened.append(d)

    clean_new_concepts = []
    for nc in delta.new_concepts:
        if taxonomy is not None:
            try:
                taxonomy.validate_tags(nc.discipline_ids)
            except ValueError:
                continue
        clean_new_concepts.append(nc)

    clean_theories = []
    for tp in delta.covered_theories:
        if taxonomy is not None:
            try:
                taxonomy.validate_tags(tp.discipline_ids)
            except ValueError:
                continue
        clean_theories.append(tp)

    clean_merges = []
    seen_merge: set[tuple[str, str]] = set()
    for km in delta.keyword_merges:
        a, c = normalize_keyword(km.alias_keyword), normalize_keyword(km.canonical_keyword)
        if a and c and a != c and (a, c) not in seen_merge:
            seen_merge.add((a, c))
            clean_merges.append(km.model_copy(update={"alias_keyword": a, "canonical_keyword": c}))

    # Build name -> node-key resolution mirroring apply_knowledge_delta.
    term_index: dict[str, str] = {}
    for cid, c in concepts.concepts.items():
        term_index.setdefault(c.canonical_name, cid)
        for al in c.aliases:
            term_index.setdefault(al, cid)
    explicit_map: dict[str, str] = {
        normalize_keyword(m.mentioned_name): m.existing_concept_id for m in clean_mappings
    }
    for nc in clean_new_concepts:
        canon = normalize_keyword(nc.name)
        if canon not in term_index and canon not in explicit_map:
            term_index[canon] = make_concept_id(canon)

    # Seed adjacency with existing prerequisite edges.
    adj: dict[str, set[str]] = {}
    for cid, c in concepts.concepts.items():
        for rel in c.relations:
            if rel.relation_type == RelationType.REQUIRES_PREREQUISITE:
                adj.setdefault(cid, set()).add(rel.target_concept_id)

    # Simulate suggested prerequisites on new concepts first (apply step 5).
    for nc in clean_new_concepts:
        holder_id = term_index[normalize_keyword(nc.name)]
        for prereq_name in nc.suggested_prerequisite_names:
            target_id = resolve_concept_id(term_index, explicit_map, prereq_name)
            if (
                target_id is not None
                and target_id != holder_id
                and not _reachable(adj, target_id, holder_id)
            ):
                adj.setdefault(holder_id, set()).add(target_id)

    # Filter explicit relation proposals (apply step 6) with cycle check.
    clean_relations = []
    for rp in delta.new_relations:
        holder_name, target_name, rtype = relation_from_proposal(rp)
        holder_id = resolve_concept_id(term_index, explicit_map, holder_name)
        target_id = resolve_concept_id(term_index, explicit_map, target_name)
        if holder_id is None or target_id is None or holder_id == target_id:
            # Self/unknown non-prereq relations are no-ops in apply; unknown names safely skipped.
            if (
                rtype == RelationType.REQUIRES_PREREQUISITE
                and holder_id == target_id
                and holder_id is not None
            ):
                continue
            if holder_id is None or target_id is None:
                continue
        if rtype == RelationType.REQUIRES_PREREQUISITE:
            if _reachable(adj, target_id, holder_id):
                continue
            adj.setdefault(holder_id, set()).add(target_id)
        clean_relations.append(rp)

    return delta.model_copy(
        update={
            "new_concepts": clean_new_concepts[:10],
            "concept_mappings": clean_mappings,
            "deepened_concepts": clean_deepened,
            "covered_theories": clean_theories[:6],
            "new_relations": clean_relations[:20],
            "keyword_merges": clean_merges[:30],
        }
    )


def apply_clean_delta(
    *,
    delta: KnowledgeDelta,
    concepts: ConceptRegistry,
    theories: TheoryRegistry,
    keywords: KeywordRegistry,
    article: Article,
    taxonomy: Taxonomy | None = None,
    now_iso: str | None = None,
) -> tuple[ConceptRegistry, TheoryRegistry, KeywordRegistry, KnowledgeDeltaArchive]:
    cleaned = sanitize_knowledge_delta(delta, concepts=concepts, taxonomy=taxonomy)
    return apply_knowledge_delta(
        concepts=concepts,
        theories=theories,
        keywords=keywords,
        article=article,
        delta=cleaned,
        now_iso=now_iso,
    )


class KnowledgeUpdaterAgent(AgentStage):
    def __init__(
        self,
        settings: Settings,
        budget: BudgetGuard,
        *,
        client_factory: ClientFactory | None = None,
        prompts_dir: str | Path | None = None,
        sleep=None,
    ) -> None:
        super().__init__(
            settings,
            budget,
            client_factory=client_factory,
            prompts_dir=prompts_dir,
            **({"sleep": sleep} if sleep is not None else {}),
        )
        self.context = ContextAssembler(settings)

    def summarize(
        self,
        article: Article,
        *,
        taxonomy: Taxonomy,
        existing_concepts: Iterable[Any] = (),
        existing_keywords: Sequence[str] = (),
        existing_theories: Iterable[Any] = (),
    ) -> KnowledgeDelta:
        # Candidate concepts for mapping (bounded inside ContextAssembler to 40).
        concepts_list = list(existing_concepts)
        kw_pairs = suggest_keyword_merges(
            article.keywords,
            existing_keywords or [c.canonical_name for c in concepts_list],
        )
        payload = self.context.knowledge_updater_context(
            article, concepts_list, kw_pairs, existing_theories, taxonomy
        )
        return self.run_structured(
            "knowledge_updater",
            "knowledge_updater",
            INSTRUCTION_UPDATER,
            KnowledgeDelta,
            payload,
        )
