"""Concept relation graph helpers: prerequisite direction, DAG traversal and 2-hop subgraph."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping

from cognitive_engine.schemas.common import ProposalRelationType, RelationType
from cognitive_engine.schemas.knowledge import Concept, ConceptRegistry, RelationProposal


def prerequisite_ids(concept: Concept) -> list[str]:
    """IDs of concepts that THIS concept requires as prerequisites (edges C -> prereq)."""
    return sorted(
        {
            rel.target_concept_id
            for rel in concept.relations
            if rel.relation_type == RelationType.REQUIRES_PREREQUISITE
        }
    )


def prerequisite_closure(
    registry: ConceptRegistry | Mapping[str, Concept],
    root_concept_id: str,
    *,
    max_depth: int | None = None,
) -> dict[str, int]:
    """BFS transitive prerequisites: {concept_id: shortest_depth} with depth >= 1.

    Never includes root_concept_id in its own closure. Deterministic order of traversal.
    """
    concepts = registry.concepts if isinstance(registry, ConceptRegistry) else registry
    if root_concept_id not in concepts:
        raise ValueError(f"Unknown root_concept_id: {root_concept_id}")
    distances: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque()
    for pid in prerequisite_ids(concepts[root_concept_id]):
        if pid != root_concept_id and pid in concepts:
            distances[pid] = 1
            queue.append((pid, 1))
    while queue:
        node, depth = queue.popleft()
        if max_depth is not None and depth >= max_depth:
            continue
        for nxt in prerequisite_ids(concepts[node]):
            if nxt == root_concept_id or nxt not in concepts or nxt in distances:
                continue
            distances[nxt] = depth + 1
            queue.append((nxt, depth + 1))
    return dict(sorted(distances.items(), key=lambda kv: (kv[1], kv[0])))


def related_subgraph(
    registry: ConceptRegistry,
    seed_ids: Iterable[str],
    *,
    max_nodes: int = 30,
    max_depth: int = 2,
) -> dict[str, Concept]:
    """Collect an undirected neighborhood subgraph around seed concepts (sorted BFS)."""
    chosen: dict[str, Concept] = {}
    queue: deque[tuple[str, int]] = deque()
    for sid in sorted(set(seed_ids)):
        if sid in registry.concepts and sid not in chosen and len(chosen) < max_nodes:
            chosen[sid] = registry.concepts[sid]
            queue.append((sid, 0))
    while queue:
        current, depth = queue.popleft()
        if depth >= max_depth or len(chosen) >= max_nodes:
            continue
        neighbors: set[str] = set()
        for rel in registry.concepts[current].relations:
            neighbors.add(rel.target_concept_id)
        for cid, c in registry.concepts.items():
            for rel in c.relations:
                if rel.target_concept_id == current:
                    neighbors.add(cid)
        for nb in sorted(neighbors):
            if nb in chosen or nb not in registry.concepts:
                continue
            chosen[nb] = registry.concepts[nb]
            queue.append((nb, depth + 1))
            if len(chosen) >= max_nodes:
                break
        if len(chosen) >= max_nodes:
            break
    return chosen


def relation_from_proposal(rel: RelationProposal) -> tuple[str, str, RelationType]:
    """Convert LLM relation proposal to (holder_concept_name, target_name, RelationType).

    Direction rule: "A prerequisite_of B" means B requires A as prerequisite, so it is
    stored as a ``requires_prerequisite`` relation ON B pointing to A.
    """
    subj, obj = rel.subject_concept_name, rel.object_concept_name
    rt = rel.relation_type
    if rt == ProposalRelationType.PREREQUISITE_OF:
        return obj, subj, RelationType.REQUIRES_PREREQUISITE
    mapping = {
        ProposalRelationType.PART_OF: RelationType.PART_OF,
        ProposalRelationType.RELATED_TO: RelationType.RELATED_TO,
        ProposalRelationType.CONTRASTS_WITH: RelationType.CONTRASTS_WITH,
        ProposalRelationType.APPLIES_TO: RelationType.APPLIES_TO,
    }
    return subj, obj, mapping[rt]
