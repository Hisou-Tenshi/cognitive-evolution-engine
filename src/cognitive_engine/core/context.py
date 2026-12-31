"""Context Assembly: per-stage minimal working sets with deterministic size budgets.

Rules (task book §9 and architecture §5.2):
- Only the fields required by each stage are injected — never whole histories or chat logs.
- Explorer / candidate value / dedup / research contexts NEVER contain DomainProfile or
  FeedbackRecord (topic selection and user ability profiles are strictly separated).
- ZPD context receives aggregate ProfileSignals ONLY (no individual question answers).
- Context snapshots are returned as plain dicts; callers persist them only under the
  private runtime directory when ``runtime.save_full_contexts`` is true.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from cognitive_engine.core.config import ResearchSettings, Settings
from cognitive_engine.feedback.learner_profile import learner_prompt_context
from cognitive_engine.knowledge.zpd import ProfileSignals
from cognitive_engine.schemas.article import Article, ArticleSummary, QuestionPlanItem
from cognitive_engine.schemas.difficulty import TeachingSpec, ZPDReport
from cognitive_engine.schemas.exploration import RecallPacket, TopicCandidate
from cognitive_engine.schemas.knowledge import Concept, Theory
from cognitive_engine.schemas.learner import LearnerContext
from cognitive_engine.schemas.workflow import (
    DraftArticle,
    LearningPlan,
    ResearchDossier,
    ResearchPlan,
    ReviewReport,
)
from cognitive_engine.selection.coverage import CoverageSnapshot
from cognitive_engine.selection.scoring import mode_deficit
from cognitive_engine.selection.taxonomy import Taxonomy
from cognitive_engine.utils.text import estimate_tokens, truncate_to_token_budget

EXPLORER_MAX_TOKENS = 8000
MAX_CANDIDATES_PER_BATCH = 15
MAX_RECALL_ARTICLES_PER_CANDIDATE = 5
MAX_ZPD_ANCHOR_CONCEPTS = 15
MAX_ZPD_SUBGRAPH_NODES = 30
MAX_UPDATER_EXISTING_CONCEPTS = 40
MAX_UPDATER_KEYWORD_PAIRS = 30


def context_to_json(payload: Mapping[str, Any]) -> str:
    """Serialize a context payload deterministically for LLM user messages."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)


def context_token_size(payload: Mapping[str, Any]) -> int:
    return estimate_tokens(context_to_json(payload))


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def _teaching_spec_dict(ts: TeachingSpec) -> dict[str, Any]:
    return ts.model_dump(mode="json")


class ContextAssembler:
    """Builds minimal, budget-bounded Context payloads for each Agent stage."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------ Explorer
    def explorer_context(
        self,
        *,
        coverage: CoverageSnapshot,
        taxonomy: Taxonomy,
        recent_articles: Sequence[ArticleSummary],
        anchor_concepts: Sequence[Concept] = (),
        max_tokens: int = EXPLORER_MAX_TOKENS,
        hints_text: str | None = None,
        avoid_titles: Sequence[str] = (),
        target_count: int | None = None,
    ) -> dict[str, Any]:
        targets = taxonomy.target_shares()
        sub_by_disc: dict[str, list[str]] = {}
        for disc in taxonomy.file.disciplines:
            sub_by_disc[disc.discipline_id] = [s.subdiscipline_id for s in disc.subdisciplines]
        name_zh = {d.discipline_id: d.name_zh for d in taxonomy.file.disciplines}

        discipline_stats = []
        for d in taxonomy.discipline_ids():
            lt = coverage.long_term_shares.get(d, 0.0)
            discipline_stats.append(
                {
                    "discipline_id": d,
                    "name_zh": name_zh.get(d, d),
                    "target_share": round(targets.get(d, 0.0), 4),
                    "long_term_share": round(lt, 6),
                    "recent_share": round(coverage.recent_shares.get(d, 0.0), 6),
                    "is_cold": (
                        False
                        if taxonomy.accepts_unlisted_tags(d)
                        else lt < self.settings.selection.cold_discipline_threshold
                    ),
                    "subdiscipline_ids": sub_by_disc.get(d, []),
                    "accepts_unlisted_tags": taxonomy.accepts_unlisted_tags(d),
                }
            )
        # Sort by under-coverage first (most starved disciplines at top of prompt).
        discipline_stats.sort(
            key=lambda x: (x["long_term_share"] - x["target_share"], x["discipline_id"])
        )

        recent_sorted = sorted(
            recent_articles, key=lambda a: (a.publish_date, a.article_id), reverse=True
        )[:20]

        def _recent_payload(limit: int, summary_chars: int) -> list[dict[str, Any]]:
            return [
                {
                    "article_id": a.article_id,
                    "publish_date": a.publish_date,
                    "title": a.title,
                    "summary": _short(a.summary, summary_chars),
                    "discipline_ids": list(a.discipline_ids),
                    "keywords": list(a.keywords[:6]),
                    "exploration_mode": a.exploration_mode.value,
                }
                for a in recent_sorted[:limit]
            ]

        anchors = [
            {
                "name": c.name,
                "canonical_name": c.canonical_name,
                "discipline_ids": list(c.discipline_ids[:2]),
                "description": _short(c.description, 90),
            }
            for c in sorted(anchor_concepts, key=lambda c: c.canonical_name)[:15]
        ]

        mode_targets = {
            k: round(float(v), 4) for k, v in self.settings.selection.mode_targets.items()
        }
        deficits = mode_deficit(
            coverage.mode_shares if coverage.total_articles > 0 else None, mode_targets
        )
        payload: dict[str, Any] = {
            "stage_role": "explorer",
            "target_candidate_count": target_count or self.settings.candidates.target_count,
            "total_published_articles": coverage.total_articles,
            "recent_window_size": coverage.recent_window,
            "discipline_coverage": discipline_stats,
            "exploration_mode_targets": mode_targets,
            "exploration_mode_shares": {k: round(v, 6) for k, v in coverage.mode_shares.items()},
            "exploration_mode_deficit": {k: round(v, 4) for k, v in deficits.items()},
            "recent_articles": _recent_payload(20, 140),
            "knowledge_anchors": anchors,
            "avoid_titles": [_short(t, 120) for t in list(avoid_titles)[:20]],
        }
        if hints_text:
            payload["exploration_hints"] = hints_text

        # Deterministic budget squeeze: drop oldest recent entries and shorten summaries.
        for limit, chars in ((20, 140), (15, 100), (10, 80), (8, 50)):
            payload["recent_articles"] = _recent_payload(limit, chars)
            if context_token_size(payload) <= max_tokens:
                break
        return payload

    # ------------------------------------------------------- Value & dedup judge
    @staticmethod
    def candidate_batch_payload(
        candidates: Sequence[TopicCandidate], max_items: int = MAX_CANDIDATES_PER_BATCH
    ) -> dict[str, Any]:
        return {
            "candidates": [
                {
                    "candidate_id": c.candidate_id,
                    "title": c.title,
                    "topic_description": _short(c.topic_description, 400),
                    "discipline_ids": list(c.discipline_ids),
                    "primary_discipline_id": c.primary_discipline_id,
                    "exploration_mode": c.exploration_mode.value,
                    "keywords": list(c.keywords),
                }
                for c in candidates[:max_items]
            ]
        }

    @staticmethod
    def dedup_judge_context(
        pairs: Sequence[tuple[TopicCandidate, RecallPacket]],
        articles_by_id: Mapping[str, ArticleSummary],
        concepts_by_id: Mapping[str, Concept],
        *,
        max_items: int = MAX_CANDIDATES_PER_BATCH,
        max_articles_per_candidate: int = MAX_RECALL_ARTICLES_PER_CANDIDATE,
    ) -> dict[str, Any]:
        out_candidates: list[dict[str, Any]] = []
        for cand, packet in pairs[:max_items]:
            # Aggregate best cosine rank per article_id across article-bearing namespaces,
            # then take top-K deterministically (without exposing raw scores to the LLM so
            # it judges conceptually rather than thresholding on similarity numbers).
            best_rank: dict[str, tuple[int, float]] = {}
            for ns_hits in packet.hits_by_namespace.values():
                for pos, hit in enumerate(ns_hits):
                    if hit.article_id and hit.article_id in articles_by_id:
                        key = (pos, -float(hit.score))
                        prev = best_rank.get(hit.article_id)
                        if prev is None or key < prev:
                            best_rank[hit.article_id] = key
            ordered_aids = [
                aid
                for aid, _ in sorted(best_rank.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))
            ][:max_articles_per_candidate]
            # Also guarantee explicit overlap whitelist covers packet.recalled_article_ids.
            allowed_overlap_ids = sorted(
                {aid for aid in packet.recalled_article_ids if aid in articles_by_id}
            )
            recalled_articles = [
                {
                    "article_id": aid,
                    "title": articles_by_id[aid].title,
                    "summary": _short(articles_by_id[aid].summary, 180),
                    "discipline_ids": list(articles_by_id[aid].discipline_ids),
                }
                for aid in ordered_aids
            ]
            recalled_concepts = []
            for entity_id in packet.recalled_entity_ids[:6]:
                c = concepts_by_id.get(entity_id)
                if c is not None:
                    recalled_concepts.append(
                        {
                            "name": c.name,
                            "canonical_name": c.canonical_name,
                            "description": _short(c.description, 90),
                        }
                    )
            out_candidates.append(
                {
                    "candidate_id": cand.candidate_id,
                    "title": cand.title,
                    "topic_description": _short(cand.topic_description, 300),
                    "keywords": list(cand.keywords),
                    "discipline_ids": list(cand.discipline_ids),
                    "exploration_mode": cand.exploration_mode.value,
                    "recalled_articles": recalled_articles,
                    "recalled_concepts": recalled_concepts,
                    "allowed_overlapping_article_ids": allowed_overlap_ids,
                }
            )
        return {"candidates": out_candidates}

    # ---------------------------------------------------------------------- ZPD
    def zpd_context(
        self,
        candidate: TopicCandidate,
        signals: Sequence[ProfileSignals],
        anchor_concepts: Sequence[Concept],
        subgraph_nodes: Mapping[str, Concept],
        already_exposed_names: Sequence[str],
        learner_context: LearnerContext | None = None,
    ) -> dict[str, Any]:
        # Aggregate profile signals ONLY (never individual feedback answers).
        profile_summary = [
            {
                "discipline_id": s.discipline_id,
                "mean_overall": round(s.mean_overall, 4),
                "confidence_overall": round(s.confidence_overall, 4),
                "guessing_ratio": round(s.guessing_ratio, 4),
                "unreadable_ratio": round(s.unreadable_ratio, 4),
                "top_misconceptions": list(s.top_misconceptions)[:5],
            }
            for s in signals
        ]
        anchors = [
            {
                "concept_id": c.concept_id,
                "name": c.name,
                "canonical_name": c.canonical_name,
                "description": _short(c.description, 140),
            }
            for c in sorted(anchor_concepts, key=lambda c: c.concept_id)[:MAX_ZPD_ANCHOR_CONCEPTS]
        ]
        nodes = list(subgraph_nodes.values())[:MAX_ZPD_SUBGRAPH_NODES]
        node_set = {c.concept_id for c in nodes}
        edges: list[dict[str, str]] = []
        for c in sorted(nodes, key=lambda x: x.canonical_name):
            for rel in c.relations:
                if rel.target_concept_id in node_set:
                    target = subgraph_nodes.get(rel.target_concept_id)
                    if target is not None:
                        edges.append(
                            {
                                "subject": c.canonical_name,
                                "predicate": rel.relation_type.value,
                                "object": target.canonical_name,
                            }
                        )
        payload: dict[str, Any] = {
            "stage_role": "zpd_assessor",
            "candidate": {
                "title": candidate.title,
                "topic_description": candidate.topic_description,
                "discipline_ids": list(candidate.discipline_ids),
                "primary_discipline_id": candidate.primary_discipline_id,
                "keywords": list(candidate.keywords),
            },
            "profile_summary": profile_summary,
            "knowledge_anchors": anchors,
            "concept_subgraph": {
                "nodes": [
                    {"concept_id": c.concept_id, "canonical_name": c.canonical_name}
                    for c in sorted(nodes, key=lambda c: c.canonical_name)
                ],
                "relations": edges[:40],
            },
            "already_exposed_concepts": list(dict.fromkeys(already_exposed_names))[:40],
        }
        learner_view = learner_prompt_context(
            learner_context,
            discipline_ids=candidate.discipline_ids,
            subdiscipline_ids=candidate.subdiscipline_ids,
        )
        if learner_view is not None:
            payload["learner_context"] = learner_view
        return payload

    # ------------------------------------------------------------------ Planner
    @staticmethod
    def learning_plan_context(
        candidate: TopicCandidate,
        *,
        exploration_score: float,
        teaching_spec: TeachingSpec,
        zpd_report: ZPDReport | None,
    ) -> dict[str, Any]:
        return {
            "stage_role": "learning_plan",
            "selected_candidate": {
                "candidate_id": candidate.candidate_id,
                "title": candidate.title,
                "topic_description": candidate.topic_description,
                "discipline_ids": list(candidate.discipline_ids),
                "subdiscipline_ids": list(candidate.subdiscipline_ids),
                "keywords": list(candidate.keywords),
                "exploration_mode": candidate.exploration_mode.value,
                "dedup_category": (
                    candidate.dedup_verdict.category.value if candidate.dedup_verdict else None
                ),
                "dedup_angle": candidate.dedup_verdict.angle if candidate.dedup_verdict else "",
            },
            "exploration_score": round(float(exploration_score), 6),
            "teaching_spec": _teaching_spec_dict(teaching_spec),
            "zpd_scaffold_suggestions": list(zpd_report.scaffold_suggestions)[:6]
            if zpd_report
            else [],
        }

    # --------------------------------------------------------------- Researcher
    def research_plan_context(
        self, candidate: TopicCandidate, learning_plan: LearningPlan
    ) -> dict[str, Any]:
        rs: ResearchSettings = self.settings.research
        return {
            "stage_role": "research_plan",
            "topic": {
                "title": candidate.title,
                "topic_description": candidate.topic_description,
                "discipline_ids": list(candidate.discipline_ids),
                "keywords": list(candidate.keywords),
            },
            "learning_plan": learning_plan.model_dump(mode="json"),
            "source_requirements": {
                "min_verified_sources": rs.min_verified_sources,
                "min_foundational_sources": rs.min_foundational_sources,
                "max_kept_sources": rs.max_kept_sources,
                "max_queries": rs.max_search_queries,
                "foundational_source_types": [
                    "textbook_course",
                    "encyclopedia_reference",
                    "institution_doc",
                ],
                "evidence_source_types": ["journal_paper", "preprint", "dataset_report"],
                "priority_domains": list(rs.allowed_domains_priority),
            },
        }

    def research_synthesis_context(
        self,
        candidate: TopicCandidate,
        learning_plan: LearningPlan,
        research_plan: ResearchPlan,
        sources_payload: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        rs = self.settings.research
        budget_left = rs.max_total_material_chars
        kept_sources: list[dict[str, Any]] = []
        for item in sources_payload[: rs.max_kept_sources]:
            text = _short(str(item.get("text", "")), min(rs.max_chars_per_source, budget_left))
            if len(text) > budget_left:
                text = text[: max(0, budget_left)]
            budget_left = max(0, budget_left - len(text))
            entry = dict(item)
            entry["text"] = text
            kept_sources.append(entry)
        return {
            "stage_role": "research_synthesize",
            "topic": {"title": candidate.title, "description": candidate.topic_description},
            "learning_objectives": list(learning_plan.learning_objectives),
            "research_focus": list(learning_plan.research_focus),
            "research_plan": {
                "foundational_focus": list(research_plan.foundational_focus),
                "evidence_focus": list(research_plan.evidence_focus),
            },
            "verified_sources": kept_sources,
        }

    # ------------------------------------------------------------------ Writer
    def writer_context(
        self,
        candidate: TopicCandidate,
        *,
        article_id: str,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        question_plan: Sequence[QuestionPlanItem],
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        current_draft: DraftArticle | None = None,
        review_report: ReviewReport | None = None,
        learner_context: LearnerContext | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stage_role": "writer",
            "commons_configured": all(
                self.settings._environ.get(k, "").strip()
                for k in ("WIKIMEDIA_KEY", "WIKIMEDIA_SECRET")
            ),
            "topic": {
                "title": candidate.title,
                "topic_description": candidate.topic_description,
                "discipline_ids": list(candidate.discipline_ids),
                "subdiscipline_ids": list(candidate.subdiscipline_ids),
                "discipline_weights": {
                    d: round(1.0 / len(candidate.discipline_ids), 6)
                    for d in candidate.discipline_ids
                },
                "keywords": list(candidate.keywords),
                "exploration_mode": candidate.exploration_mode.value,
            },
            "learning_objectives": list(learning_plan.learning_objectives),
            "core_thesis": learning_plan.core_thesis,
            "core_questions": list(learning_plan.core_questions),
            "teaching_spec": _teaching_spec_dict(teaching_spec),
            "question_plan": [q.model_dump(mode="json") for q in question_plan],
            "article_id_for_references": article_id,
            "length_bounds_chars": {
                "min": self.settings.review.min_article_chars,
                "max": self.settings.review.max_article_chars,
            },
            "dossier": dossier.model_dump(mode="json"),
            "allowed_sources": [
                {
                    "source_id": s["source_id"],
                    "title": s["title"],
                    "url": s["url"],
                    "doi": s.get("doi"),
                    "source_category": s["source_category"],
                    "source_kind": s["source_kind"],
                    "access_level": s["access_level"],
                    "published_year": s.get("published_year"),
                }
                for s in allowed_sources
            ],
        }
        learner_view = learner_prompt_context(
            learner_context,
            discipline_ids=candidate.discipline_ids,
            subdiscipline_ids=candidate.subdiscipline_ids,
        )
        if learner_view is not None:
            payload["learner_context"] = learner_view
        if current_draft is not None and review_report is not None:
            payload["revision"] = {
                "current_draft": current_draft.model_dump(mode="json"),
                "review_report": review_report.model_dump(mode="json"),
            }
        return payload

    # ----------------------------------------------------------------- Reviewer
    def review_context(
        self,
        draft: DraftArticle,
        *,
        learning_plan: LearningPlan,
        teaching_spec: TeachingSpec,
        question_plan: Sequence[QuestionPlanItem],
        dossier: ResearchDossier,
        allowed_sources: Sequence[dict[str, Any]],
        code_gate_issues: Sequence[str] = (),
    ) -> dict[str, Any]:
        return {
            "stage_role": "reviewer",
            "learning_objectives": list(learning_plan.learning_objectives),
            "core_thesis": learning_plan.core_thesis,
            "teaching_spec": _teaching_spec_dict(teaching_spec),
            "question_plan": [q.model_dump(mode="json") for q in question_plan],
            "draft": draft.model_dump(mode="json"),
            "code_gate_issues": list(code_gate_issues),
            "dossier_summary": {
                "core_mechanism_summary": dossier.core_mechanism_summary,
                "mechanisms": [m.model_dump(mode="json") for m in dossier.mechanisms],
                "data_points": [d.model_dump(mode="json") for d in dossier.data_points],
                "boundary_conditions": list(dossier.boundary_conditions),
                "common_misconceptions": list(dossier.common_misconceptions),
            },
            "verified_sources_for_factcheck": [
                {
                    "source_id": s["source_id"],
                    "title": s["title"],
                    "doi": s.get("doi"),
                    "url": s["url"],
                    "verified_doi": s.get("verified_doi"),
                    "url_reachable": s.get("url_reachable"),
                    "excerpt": _short(str(s.get("excerpt", "")), 1200),
                }
                for s in allowed_sources[: self.settings.research.max_kept_sources]
            ],
        }

    # -------------------------------------------------------- Knowledge Updater
    def knowledge_updater_context(
        self,
        article: Article,
        candidate_concepts: Iterable[Concept],
        keyword_pairs: Iterable[Any],
        existing_theories: Iterable[Theory],
        taxonomy: Taxonomy,
    ) -> dict[str, Any]:
        concepts = sorted(candidate_concepts, key=lambda c: c.canonical_name)[
            :MAX_UPDATER_EXISTING_CONCEPTS
        ]
        pairs = list(keyword_pairs)[:MAX_UPDATER_KEYWORD_PAIRS]
        theories = sorted(existing_theories, key=lambda t: t.canonical_name)[:20]
        body_trimmed = truncate_to_token_budget(article.body_markdown, 16000)
        return {
            "stage_role": "knowledge_updater",
            "formal_subdisciplines": {
                d.discipline_id: [s.subdiscipline_id for s in d.subdisciplines]
                for d in taxonomy.file.disciplines
                if not d.accepts_unlisted_tags
            },
            "article": {
                "article_id": article.article_id,
                "title": article.title,
                "summary": article.summary,
                "body_markdown": body_trimmed,
                "discipline_ids": list(article.discipline_ids),
                "subdiscipline_ids": list(article.subdiscipline_ids),
                "keywords": list(article.keywords),
            },
            "existing_concepts": [
                {
                    "concept_id": c.concept_id,
                    "name": c.name,
                    "canonical_name": c.canonical_name,
                    "aliases": list(c.aliases[:5]),
                    "description": _short(c.description, 160),
                    "discipline_ids": list(c.discipline_ids),
                }
                for c in concepts
            ],
            "keyword_merge_candidates": [
                (
                    p.model_dump(mode="json")
                    if hasattr(p, "model_dump")
                    else {
                        "existing": getattr(p, "existing", str(p)),
                        "candidate": getattr(p, "candidate", str(p)),
                        "similarity": getattr(p, "similarity", None),
                    }
                )
                for p in pairs
            ],
            "existing_theories": [
                {
                    "theory_id": t.theory_id,
                    "name": t.name,
                    "canonical_name": t.canonical_name,
                    "description": _short(t.description, 120),
                }
                for t in theories
            ],
        }

    # ----------------------------------------------------------------- Helpers
    @staticmethod
    def question_plan_summary(plan: Sequence[QuestionPlanItem]) -> list[dict[str, Any]]:
        return [q.model_dump(mode="json") for q in plan]
