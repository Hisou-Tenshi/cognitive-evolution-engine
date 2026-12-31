"""Knowledge registry schemas: Keyword, Concept, Theory, KnowledgeDelta and archives."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import ProposalRelationType, RelationType
from cognitive_engine.utils.ids import sha256_text
from cognitive_engine.utils.text import normalize_keyword

CPT_RE = r"^cpt_[0-9a-f]{12}$"
THY_RE = r"^thy_[0-9a-f]{12}$"
KW_RE = r"^kw_[0-9a-f]{10}$"
ART_RE = r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"
DISC_RE = r"^[a-z][a-z0-9_]{1,63}$"


def make_keyword_id(canonical: str) -> str:
    return f"kw_{sha256_text(normalize_keyword(canonical))[:10]}"


def make_concept_id(canonical_name: str) -> str:
    return f"cpt_{sha256_text(normalize_keyword(canonical_name))[:12]}"


def make_theory_id(canonical_name: str) -> str:
    return f"thy_{sha256_text(normalize_keyword(canonical_name))[:12]}"


def _require_unique(items: list[str], label: str) -> None:
    if len(items) != len(set(items)):
        raise ValueError(f"{label} contains duplicate entries")


def _find_prerequisite_cycle(concepts: dict[str, Concept]) -> list[str] | None:
    """DFS over requires_prerequisite edges; returns a cycle path if one exists."""
    visiting: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        visiting.add(node)
        stack.append(node)
        for rel in concepts[node].relations:
            if rel.relation_type != RelationType.REQUIRES_PREREQUISITE:
                continue
            nxt = rel.target_concept_id
            if nxt not in concepts:
                raise ValueError(f"Relation target_concept_id not found in registry: {nxt}")
            if nxt in visiting:
                return stack[stack.index(nxt) :] + [nxt]
            if nxt not in visited:
                found = visit(nxt)
                if found is not None:
                    return found
        stack.pop()
        visiting.remove(node)
        visited.add(node)
        return None

    for cid in sorted(concepts):
        if cid not in visited:
            cycle = visit(cid)
            if cycle is not None:
                return cycle
    return None


class Keyword(StrictModel):
    keyword_id: str = Field(pattern=KW_RE)
    canonical: str = Field(min_length=1, max_length=120)
    aliases: list[str] = Field(default_factory=list)
    created_from_article_id: str | None = None
    article_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_keyword(self) -> Keyword:
        if not self.canonical or normalize_keyword(self.canonical) != self.canonical:
            raise ValueError("Keyword.canonical must already be normalized")
        if self.keyword_id != make_keyword_id(self.canonical):
            raise ValueError("Keyword.keyword_id must match hash of canonical")
        norm_aliases = [normalize_keyword(a) for a in self.aliases]
        if any(not a for a in norm_aliases):
            raise ValueError("Keyword aliases cannot be empty")
        if norm_aliases != self.aliases:
            raise ValueError("Keyword aliases must be stored in normalized form")
        if self.canonical in self.aliases:
            raise ValueError("Keyword canonical cannot appear in its own aliases")
        _require_unique(self.aliases, "aliases")
        _require_unique(self.article_ids, "article_ids")
        return self


class KeywordRegistry(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    keywords: dict[str, Keyword] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_registry(self) -> KeywordRegistry:
        seen_terms: dict[str, str] = {}  # term -> canonical owner
        for key, kw in self.keywords.items():
            if key != kw.canonical:
                raise ValueError(f"KeywordRegistry key '{key}' != canonical '{kw.canonical}'")
            for term in [kw.canonical, *kw.aliases]:
                owner = seen_terms.get(term)
                if owner is not None and owner != kw.canonical:
                    raise ValueError(
                        f"Keyword/alias '{term}' conflicts between '{owner}' and '{kw.canonical}'"
                    )
                seen_terms[term] = kw.canonical
        return self


class ConceptRelation(StrictModel):
    target_concept_id: str = Field(pattern=CPT_RE)
    relation_type: RelationType
    note: str = Field(default="", max_length=500)
    source_article_id: str | None = None
    created_at: str


class DeepeningNote(StrictModel):
    article_id: str = Field(pattern=ART_RE)
    note: str = Field(min_length=1, max_length=1000)
    added_at: str


class Concept(StrictModel):
    concept_id: str = Field(pattern=CPT_RE)
    name: str = Field(min_length=1, max_length=120)
    canonical_name: str = Field(min_length=1, max_length=120)
    aliases: list[str] = Field(default_factory=list)
    description: str = Field(min_length=30, max_length=500)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    article_ids: list[str] = Field(default_factory=list)
    deepening_notes: list[DeepeningNote] = Field(default_factory=list)
    relations: list[ConceptRelation] = Field(default_factory=list)
    first_seen_at: str
    updated_at: str

    @model_validator(mode="after")
    def _check_concept(self) -> Concept:
        if normalize_keyword(self.canonical_name) != self.canonical_name:
            raise ValueError("Concept.canonical_name must be normalized")
        if self.concept_id != make_concept_id(self.canonical_name):
            raise ValueError("Concept.concept_id must match hash of canonical_name")
        _require_unique(self.discipline_ids, "discipline_ids")
        for d in self.discipline_ids:
            if not d or len(d) < 2 or len(d) > 64:
                raise ValueError(f"Invalid discipline_id: {d}")
        norm_aliases = [normalize_keyword(a) for a in self.aliases]
        if norm_aliases != self.aliases or any(not a for a in self.aliases):
            raise ValueError("Concept aliases must be non-empty and normalized")
        if self.canonical_name in self.aliases:
            raise ValueError("Concept canonical_name cannot be its own alias")
        _require_unique(self.aliases, "aliases")
        _require_unique(self.article_ids, "article_ids")
        return self


class ConceptRegistry(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    concepts: dict[str, Concept] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_registry(self) -> ConceptRegistry:
        seen_terms: dict[str, str] = {}
        for key, cpt in self.concepts.items():
            if key != cpt.concept_id:
                raise ValueError(f"ConceptRegistry key '{key}' != concept_id '{cpt.concept_id}'")
            for term in [cpt.canonical_name, *cpt.aliases]:
                owner = seen_terms.get(term)
                if owner is not None and owner != cpt.concept_id:
                    raise ValueError(
                        f"Concept term/alias '{term}' conflicts between '{owner}' and "
                        f"'{cpt.concept_id}'"
                    )
                seen_terms[term] = cpt.concept_id
            for rel in cpt.relations:
                if rel.target_concept_id == cpt.concept_id:
                    raise ValueError(f"Concept {key} cannot have a self relation")
        cycle = _find_prerequisite_cycle(self.concepts)
        if cycle is not None:
            raise ValueError(f"Prerequisite relation graph has a cycle: {' -> '.join(cycle)}")
        return self


class Theory(StrictModel):
    theory_id: str = Field(pattern=THY_RE)
    name: str = Field(min_length=1, max_length=120)
    canonical_name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=5, max_length=800)
    related_concept_ids: list[str] = Field(default_factory=list)
    article_ids: list[str] = Field(default_factory=list)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    created_at: str
    updated_at: str

    @model_validator(mode="after")
    def _check_theory(self) -> Theory:
        if normalize_keyword(self.canonical_name) != self.canonical_name:
            raise ValueError("Theory.canonical_name must be normalized")
        if self.theory_id != make_theory_id(self.canonical_name):
            raise ValueError("Theory.theory_id must match hash of canonical_name")
        _require_unique(self.related_concept_ids, "related_concept_ids")
        _require_unique(self.article_ids, "article_ids")
        return self


class TheoryRegistry(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    theories: dict[str, Theory] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_registry(self) -> TheoryRegistry:
        canonicals: set[str] = set()
        for key, thy in self.theories.items():
            if key != thy.theory_id:
                raise ValueError(f"TheoryRegistry key '{key}' != theory_id '{thy.theory_id}'")
            if thy.canonical_name in canonicals:
                raise ValueError(f"Duplicate theory canonical_name: {thy.canonical_name}")
            canonicals.add(thy.canonical_name)
        return self


class NewConceptProposal(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=30, max_length=500)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    aliases: list[str] = Field(default_factory=list)
    suggested_prerequisite_names: list[str] = Field(default_factory=list)


class ConceptMapping(StrictModel):
    mentioned_name: str = Field(min_length=1)
    existing_concept_id: str = Field(pattern=CPT_RE)


class DeepenedConcept(StrictModel):
    concept_id: str = Field(pattern=CPT_RE)
    note: str = Field(min_length=5, max_length=1000)


class TheoryProposal(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=5, max_length=800)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    related_concept_names: list[str] = Field(default_factory=list)


class RelationProposal(StrictModel):
    subject_concept_name: str = Field(min_length=1)
    relation_type: ProposalRelationType
    object_concept_name: str = Field(min_length=1)
    rationale: str = Field(default="", max_length=500)


class KeywordMergeProposal(StrictModel):
    alias_keyword: str = Field(min_length=1)
    canonical_keyword: str = Field(min_length=1)


class KnowledgeDelta(StrictModel):
    additional_subdiscipline_ids: list[str] = Field(default_factory=list, max_length=8)
    covered_topic_statement: str = Field(min_length=30, max_length=200)
    new_concepts: list[NewConceptProposal] = Field(default_factory=list, max_length=10)
    concept_mappings: list[ConceptMapping] = Field(default_factory=list)
    deepened_concepts: list[DeepenedConcept] = Field(default_factory=list)
    covered_theories: list[TheoryProposal] = Field(default_factory=list, max_length=6)
    new_relations: list[RelationProposal] = Field(default_factory=list, max_length=20)
    keyword_merges: list[KeywordMergeProposal] = Field(default_factory=list, max_length=30)
    future_exploration_leads: list[str] = Field(min_length=2, max_length=4)


class KnowledgeDeltaArchive(StrictModel):
    schema_version: Literal[1] = 1
    article_id: str = Field(pattern=ART_RE)
    run_id: str
    applied_at: str
    delta: KnowledgeDelta
    applied_concept_ids: list[str] = Field(default_factory=list)
    applied_theory_ids: list[str] = Field(default_factory=list)


class ExplorationState(StrictModel):
    """Persisted objective exploration statistics snapshot (no user profile data)."""

    schema_version: Literal[1] = 1
    updated_at: str
    total_articles: int = Field(ge=0)
    recent_window: int = Field(ge=1)
    long_term_discipline_shares: dict[str, float] = Field(default_factory=dict)
    recent_discipline_shares: dict[str, float] = Field(default_factory=dict)
    long_term_discipline_counts: dict[str, float] = Field(default_factory=dict)
    mode_shares: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_shares(self) -> ExplorationState:
        for label, mapping in (
            ("long_term_discipline_shares", self.long_term_discipline_shares),
            ("recent_discipline_shares", self.recent_discipline_shares),
            ("mode_shares", self.mode_shares),
        ):
            if mapping:
                for k, v in mapping.items():
                    if not (0.0 <= v <= 1.0):
                        raise ValueError(f"{label}[{k}] out of [0, 1]: {v}")
                if abs(sum(mapping.values()) - 1.0) > 1e-6:
                    raise ValueError(f"{label} values must sum to 1.0")
        return self
