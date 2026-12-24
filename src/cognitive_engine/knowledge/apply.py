"""Atomic, pure-code application of LLM-proposed KnowledgeDelta to knowledge registries."""

from __future__ import annotations

from collections.abc import Iterable

from cognitive_engine.knowledge.graph import relation_from_proposal
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.common import RelationType
from cognitive_engine.schemas.knowledge import (
    Concept,
    ConceptRegistry,
    ConceptRelation,
    DeepeningNote,
    Keyword,
    KeywordRegistry,
    KnowledgeDelta,
    KnowledgeDeltaArchive,
    Theory,
    TheoryRegistry,
    make_concept_id,
    make_keyword_id,
    make_theory_id,
)
from cognitive_engine.utils.text import normalize_keyword
from cognitive_engine.utils.time import utc_now_iso


def _merge_unique(items: Iterable[str], extra: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in [*items, *extra]:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return sorted(out)


def _build_term_index(concepts: dict[str, Concept]) -> dict[str, str]:
    """Map normalized canonical/alias -> concept_id (first concept_id wins deterministically)."""
    index: dict[str, str] = {}
    for cid in sorted(concepts):
        c = concepts[cid]
        for term in [c.canonical_name, *c.aliases]:
            index.setdefault(term, cid)
    return index


def resolve_concept_id(
    term_index: dict[str, str],
    explicit_mappings: dict[str, str],
    raw_name: str,
) -> str | None:
    norm = normalize_keyword(raw_name)
    if norm in explicit_mappings:
        return explicit_mappings[norm]
    return term_index.get(norm)


def _upsert_keyword_entry(
    keywords: dict[str, Keyword],
    term_owner: dict[str, str],
    canonical: str,
    *,
    article_id: str | None,
) -> str:
    """Ensure a keyword exists; if canonical is already an alias, use its owner canonical."""
    norm = normalize_keyword(canonical)
    if norm in term_owner:
        owner = term_owner[norm]
        kw = keywords[owner]
        aids = _merge_unique(kw.article_ids, [article_id] if article_id else [])
        keywords[owner] = kw.model_copy(update={"article_ids": aids})
        return owner
    kw_id = make_keyword_id(norm)
    keywords[norm] = Keyword(
        keyword_id=kw_id,
        canonical=norm,
        aliases=[],
        created_from_article_id=article_id,
        article_ids=[article_id] if article_id else [],
    )
    term_owner[norm] = norm
    return norm


def merge_keyword_into(
    registry: KeywordRegistry,
    alias_keyword: str,
    canonical_keyword: str,
    *,
    now_iso: str,
) -> KeywordRegistry:
    """Conflict-checked merge of alias_keyword into canonical_keyword (pure, immutable)."""
    alias_norm = normalize_keyword(alias_keyword)
    target_norm = normalize_keyword(canonical_keyword)
    if not alias_norm or not target_norm or alias_norm == target_norm:
        return registry.model_copy(deep=True)

    keywords = {k: v.model_copy(deep=True) for k, v in registry.keywords.items()}
    term_owner: dict[str, str] = {}
    for key, kw in keywords.items():
        term_owner[kw.canonical] = key
        for al in kw.aliases:
            term_owner[al] = key

    # Resolve the canonical side to its owning canonical (never point at another entry's alias).
    if target_norm in term_owner:
        owner_canonical = term_owner[target_norm]
    else:
        owner_canonical = _upsert_keyword_entry(keywords, term_owner, target_norm, article_id=None)
    owner_kw = keywords[owner_canonical]

    alias_owner_key = term_owner.get(alias_norm)
    if alias_owner_key is not None and alias_owner_key == owner_canonical:
        # Already merged -> no-op.
        return KeywordRegistry(updated_at=now_iso, keywords=keywords)

    new_aliases = list(owner_kw.aliases)
    all_article_ids = list(owner_kw.article_ids)

    if alias_owner_key is not None and alias_owner_key != owner_canonical:
        # alias_norm is an existing canonical of another entry: fold that whole entry in.
        victim = keywords.pop(alias_owner_key)
        for term in [victim.canonical, *victim.aliases]:
            if term != owner_canonical and term not in new_aliases:
                new_aliases.append(term)
            term_owner[term] = owner_canonical
        all_article_ids = _merge_unique(all_article_ids, victim.article_ids)
        # Also move victim's created_from_article_id attribution into article_ids if missing.
        if victim.created_from_article_id:
            all_article_ids = _merge_unique(all_article_ids, [victim.created_from_article_id])
    else:
        if alias_norm not in new_aliases:
            new_aliases.append(alias_norm)
        term_owner[alias_norm] = owner_canonical

    new_aliases = sorted(a for a in set(new_aliases) if a != owner_canonical)
    keywords[owner_canonical] = owner_kw.model_copy(
        update={
            "aliases": new_aliases,
            "article_ids": sorted(set(all_article_ids)),
        }
    )
    return KeywordRegistry(updated_at=now_iso, keywords=keywords)


def apply_knowledge_delta(
    *,
    concepts: ConceptRegistry,
    theories: TheoryRegistry,
    keywords: KeywordRegistry,
    article: Article,
    delta: KnowledgeDelta,
    now_iso: str | None = None,
) -> tuple[
    ConceptRegistry,
    TheoryRegistry,
    KeywordRegistry,
    KnowledgeDeltaArchive,
]:
    """Atomically apply KnowledgeDelta in memory; returns validated new registries.

    Raises ValueError on dangling explicit concept_mappings IDs or prerequisite cycles,
    without mutating any input registry (all-or-nothing).
    """
    ts = now_iso or utc_now_iso()
    working: dict[str, Concept] = {
        cid: c.model_copy(deep=True) for cid, c in concepts.concepts.items()
    }

    # 1. Validate explicit concept mappings up front (hard reference integrity).
    explicit_map: dict[str, str] = {}
    for mapping in delta.concept_mappings:
        if mapping.existing_concept_id not in working:
            raise ValueError(
                f"KnowledgeDelta concept_mapping references unknown existing_concept_id: "
                f"{mapping.existing_concept_id}"
            )
        explicit_map[normalize_keyword(mapping.mentioned_name)] = mapping.existing_concept_id

    term_index = _build_term_index(working)
    new_names_to_ids: dict[str, str] = {}
    new_concept_ids_created: set[str] = set()
    touched_concept_ids: set[str] = set()

    # 2. Create or reuse proposed new concepts.
    for prop in delta.new_concepts:
        canon = normalize_keyword(prop.name)
        existing_id = term_index.get(canon) or explicit_map.get(canon)
        if existing_id is not None:
            cid = existing_id
            aliases_to_add: list[str] = []
            for al in prop.aliases:
                na = normalize_keyword(al)
                if na and na not in term_index and na != working[cid].canonical_name:
                    aliases_to_add.append(na)
                    term_index[na] = cid
            merged_aliases = sorted(set(working[cid].aliases) | set(aliases_to_add))
            working[cid] = working[cid].model_copy(
                update={
                    "aliases": merged_aliases,
                    "article_ids": sorted(set(working[cid].article_ids) | {article.article_id}),
                    "updated_at": ts,
                }
            )
        else:
            cid = make_concept_id(canon)
            clean_aliases: list[str] = []
            for al in prop.aliases:
                na = normalize_keyword(al)
                if na and na != canon and na not in term_index and na not in clean_aliases:
                    clean_aliases.append(na)
            working[cid] = Concept(
                concept_id=cid,
                name=prop.name,
                canonical_name=canon,
                aliases=sorted(clean_aliases),
                description=prop.description,
                discipline_ids=list(dict.fromkeys(prop.discipline_ids)),
                article_ids=[article.article_id],
                relations=[],
                first_seen_at=ts,
                updated_at=ts,
            )
            term_index[canon] = cid
            for na in clean_aliases:
                term_index.setdefault(na, cid)
            new_concept_ids_created.add(cid)
        new_names_to_ids[canon] = cid
        touched_concept_ids.add(cid)

    # 3. Apply deepening notes and article attribution on mapped/deepened concepts.
    for dep in delta.deepened_concepts:
        cid = dep.concept_id
        if cid not in working:
            raise ValueError(f"deepened_concepts references unknown concept_id: {cid}")
        c = working[cid]
        notes = list(c.deepening_notes)
        if not any(n.article_id == article.article_id and n.note == dep.note for n in notes):
            notes.append(DeepeningNote(article_id=article.article_id, note=dep.note, added_at=ts))
        working[cid] = c.model_copy(
            update={
                "deepening_notes": notes,
                "article_ids": sorted(set(c.article_ids) | {article.article_id}),
                "updated_at": ts,
            }
        )
        touched_concept_ids.add(cid)

    for mapping in delta.concept_mappings:
        cid = mapping.existing_concept_id
        c = working[cid]
        mentioned_norm = normalize_keyword(mapping.mentioned_name)
        aliases = list(c.aliases)
        if (
            mentioned_norm != c.canonical_name
            and mentioned_norm not in aliases
            and mentioned_norm not in term_index
        ):
            aliases.append(mentioned_norm)
            term_index[mentioned_norm] = cid
        working[cid] = c.model_copy(
            update={
                "aliases": sorted(set(aliases)),
                "article_ids": sorted(set(c.article_ids) | {article.article_id}),
                "updated_at": ts,
            }
        )
        touched_concept_ids.add(cid)

    # 4. Helper to add a relation safely (dedup by target + type, no self-loop).
    def add_relation(holder_id: str, target_id: str, rtype, note: str) -> None:
        if holder_id == target_id or target_id not in working:
            return
        holder = working[holder_id]
        if any(
            r.target_concept_id == target_id and r.relation_type == rtype for r in holder.relations
        ):
            return
        rel = ConceptRelation(
            target_concept_id=target_id,
            relation_type=rtype,
            note=note[:500],
            source_article_id=article.article_id,
            created_at=ts,
        )
        working[holder_id] = holder.model_copy(
            update={"relations": [*holder.relations, rel], "updated_at": ts}
        )

    # 5. Suggested prerequisites from new concept proposals.
    for prop in delta.new_concepts:
        holder_id = new_names_to_ids[normalize_keyword(prop.name)]
        for prereq_name in prop.suggested_prerequisite_names:
            target_id = resolve_concept_id(term_index, explicit_map, prereq_name)
            if target_id is not None:
                add_relation(
                    holder_id,
                    target_id,
                    RelationType.REQUIRES_PREREQUISITE,
                    f"Suggested prerequisite of {prop.name}",
                )

    # 6. Explicit relation proposals.
    for rel_prop in delta.new_relations:
        holder_name, target_name, rtype = relation_from_proposal(rel_prop)
        holder_id = resolve_concept_id(term_index, explicit_map, holder_name)
        target_id = resolve_concept_id(term_index, explicit_map, target_name)
        if holder_id is not None and target_id is not None:
            add_relation(holder_id, target_id, rtype, rel_prop.rationale)
            touched_concept_ids.add(holder_id)

    # Construct ConceptRegistry now to run global uniqueness + prerequisite DAG checks.
    next_concepts = ConceptRegistry(updated_at=ts, concepts=working)

    # 7. Theories: merge by canonical_name, verify related concepts exist.
    next_theories_dict: dict[str, Theory] = {
        tid: t.model_copy(deep=True) for tid, t in theories.theories.items()
    }
    theory_canon_to_id = {t.canonical_name: tid for tid, t in next_theories_dict.items()}
    touched_theory_ids: set[str] = set()
    for tp in delta.covered_theories:
        tcanon = normalize_keyword(tp.name)
        rel_cids: list[str] = []
        for rn in tp.related_concept_names:
            rcid = resolve_concept_id(term_index, explicit_map, rn)
            if rcid is not None and rcid in next_concepts.concepts and rcid not in rel_cids:
                rel_cids.append(rcid)
        if tcanon in theory_canon_to_id:
            tid = theory_canon_to_id[tcanon]
            t = next_theories_dict[tid]
            next_theories_dict[tid] = t.model_copy(
                update={
                    "related_concept_ids": sorted(set(t.related_concept_ids) | set(rel_cids)),
                    "article_ids": sorted(set(t.article_ids) | {article.article_id}),
                    "discipline_ids": sorted(set(t.discipline_ids) | set(tp.discipline_ids)),
                    "updated_at": ts,
                }
            )
        else:
            tid = make_theory_id(tcanon)
            next_theories_dict[tid] = Theory(
                theory_id=tid,
                name=tp.name,
                canonical_name=tcanon,
                description=tp.description,
                related_concept_ids=sorted(rel_cids),
                article_ids=[article.article_id],
                discipline_ids=list(dict.fromkeys(tp.discipline_ids)),
                created_at=ts,
                updated_at=ts,
            )
            theory_canon_to_id[tcanon] = tid
        touched_theory_ids.add(tid)
    next_theories = TheoryRegistry(updated_at=ts, theories=next_theories_dict)

    # 8. Keywords: ensure article keywords exist, then apply confirmed merges.
    kw_working: dict[str, Keyword] = {
        k: v.model_copy(deep=True) for k, v in keywords.keywords.items()
    }
    term_owner: dict[str, str] = {}
    for key, kw in kw_working.items():
        term_owner[kw.canonical] = key
        for al in kw.aliases:
            term_owner[al] = key
    for k in article.keywords:
        _upsert_keyword_entry(kw_working, term_owner, k, article_id=article.article_id)
    next_keywords = KeywordRegistry(updated_at=ts, keywords=kw_working)
    for km in delta.keyword_merges:
        next_keywords = merge_keyword_into(
            next_keywords, km.alias_keyword, km.canonical_keyword, now_iso=ts
        )

    archive = KnowledgeDeltaArchive(
        article_id=article.article_id,
        run_id=article.run_id,
        applied_at=ts,
        delta=delta,
        applied_concept_ids=sorted(touched_concept_ids | new_concept_ids_created),
        applied_theory_ids=sorted(touched_theory_ids),
    )
    return next_concepts, next_theories, next_keywords, archive
