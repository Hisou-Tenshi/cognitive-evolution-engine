"""Article, Source, Question/Option, Topic and ArticleIndex schemas (public facts)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.schemas.common import (
    AbilityDimension,
    AccessLevel,
    CredibilityTier,
    ExplorationMode,
    PublishedDedupCategory,
    QuestionType,
    SourceCategory,
    SourceKind,
)
from cognitive_engine.schemas.difficulty import TeachingSpec
from cognitive_engine.schemas.visuals import PublishedVisual, validate_slots
from cognitive_engine.utils.text import normalize_keyword

ART_RE = r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"
SLUG_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
RUN_RE = r"^\d{8}T\d{6}Z-[0-9a-f]{6}$"
SRC_RE = r"^src_[0-9a-f]{12}$"
CPT_RE = r"^cpt_[0-9a-f]{12}$"
THY_RE = r"^thy_[0-9a-f]{12}$"
CAND_RE = r"^cand_[0-9a-f]{12}$"
Q_RE = r"^q[1-8]$"
O_RE = r"^o[1-5]$"
HTML_PATH_RE = r"^articles/[A-Za-z0-9_-]+/index\.html$"

_CITATION_RE = re.compile(r"\[\^(src_[0-9a-f]{12})\]")


class Source(StrictModel):
    source_id: str = Field(pattern=SRC_RE)
    title: str = Field(min_length=1)
    url: str = Field(pattern=r"^https?://")
    doi: str | None = Field(pattern=r"^10\.\d{4,9}/\S+$")
    authors: list[str]
    published_year: int | None = Field(ge=1500, le=2100)
    container_title: str | None
    source_category: SourceCategory
    source_kind: SourceKind
    access_level: AccessLevel
    verified_doi: bool
    url_reachable: bool
    http_status: int | None = Field(ge=100, le=599)
    credibility_tier: CredibilityTier
    used_for: str = Field(min_length=4)
    retrieved_at: str = Field(min_length=10)


class Option(StrictModel):
    option_id: str = Field(pattern=O_RE)
    text: str = Field(min_length=2, max_length=200)
    note: str = Field(min_length=4, max_length=300)
    misconception: str | None = Field(max_length=120)

    @model_validator(mode="after")
    def _check_misconception(self) -> Option:
        if self.misconception is not None and not self.misconception.strip():
            raise ValueError("Option.misconception cannot be blank when provided")
        return self


class DraftOption(StrictModel):
    """LLM-proposed option before code option_id normalization and shuffling."""

    option_id: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=2, max_length=200)
    note: str = Field(min_length=4, max_length=300)
    misconception: str | None = Field(default=None, max_length=120)


class Question(StrictModel):
    question_id: str = Field(pattern=Q_RE)
    question_type: QuestionType
    dimension: AbilityDimension
    question: str = Field(min_length=5, max_length=300)
    options: list[Option] = Field(min_length=4, max_length=5)
    correct_option_ids: list[str] = Field(min_length=1, max_length=4)
    explanation: str = Field(min_length=20, max_length=500)
    objective_index: int = Field(ge=0, le=4)

    @model_validator(mode="after")
    def _check_question(self) -> Question:
        option_ids = [o.option_id for o in self.options]
        if len(option_ids) != len(set(option_ids)):
            raise ValueError(f"Question {self.question_id} has duplicate option_id")
        if len(self.correct_option_ids) != len(set(self.correct_option_ids)):
            raise ValueError(f"Question {self.question_id} has duplicate correct_option_ids")
        option_id_set = set(option_ids)
        correct_set = set(self.correct_option_ids)
        if not correct_set.issubset(option_id_set):
            raise ValueError(f"Question {self.question_id} correct_option_ids not in options")

        if self.question_type == QuestionType.SINGLE_CHOICE:
            if len(self.options) != 4 or len(correct_set) != 1:
                raise ValueError(
                    f"Single choice {self.question_id} must have 4 options and exactly 1 correct"
                )
        else:
            if not (2 <= len(correct_set) <= len(self.options) - 1):
                raise ValueError(
                    f"Multiple choice {self.question_id} correct count must be in "
                    f"[2, len(options)-1]"
                )

        norm_texts = [normalize_keyword(o.text) for o in self.options]
        if len(norm_texts) != len(set(norm_texts)):
            raise ValueError(f"Question {self.question_id} has duplicate option text")

        for opt in self.options:
            is_correct = opt.option_id in correct_set
            if is_correct and opt.misconception is not None:
                raise ValueError(f"Correct option {opt.option_id} must have misconception=null")
            if not is_correct and not opt.misconception:
                raise ValueError(f"Distractor option {opt.option_id} requires a misconception")
        return self


class QuestionPlanItem(StrictModel):
    question_id: str = Field(pattern=Q_RE)
    question_type: QuestionType
    dimension: AbilityDimension


class DraftQuestion(StrictModel):
    """LLM output before code validates against question_plan and shuffles options."""

    question_id: str = Field(pattern=Q_RE)
    question_type: QuestionType
    dimension: AbilityDimension
    question: str = Field(min_length=5, max_length=300)
    options: list[DraftOption] = Field(min_length=4, max_length=5)
    correct_option_ids: list[str] = Field(min_length=1, max_length=5)
    explanation: str = Field(min_length=20, max_length=500)
    objective_index: int = Field(ge=0, le=4)


class Topic(StrictModel):
    topic_id: str = Field(pattern=CAND_RE)
    title: str = Field(min_length=2, max_length=120)
    topic_description: str = Field(min_length=30, max_length=600)
    exploration_mode: ExplorationMode
    primary_discipline_id: str
    origin_candidate_id: str = Field(pattern=CAND_RE)
    selected_run_id: str = Field(pattern=RUN_RE)
    selection_score: float = Field(ge=0.0, le=1.0)
    dedup_category: PublishedDedupCategory
    dedup_angle: str = ""


class ArticleCredits(StrictModel):
    """Models actually credited for the first draft, reviews, and planning."""

    author: str = ""
    editors: list[str] = Field(default_factory=list, max_length=16)
    planners: list[str] = Field(default_factory=list, max_length=16)


class Article(StrictModel):
    schema_version: Literal[1] = 1
    article_id: str = Field(pattern=ART_RE)
    title: str = Field(min_length=1, max_length=120)
    slug: str = Field(pattern=SLUG_RE, max_length=64)
    summary: str = Field(min_length=80, max_length=400)
    published_at: str = Field(min_length=10)
    publish_date: str = Field(pattern=DATE_RE)
    visuals: list[PublishedVisual] = Field(default_factory=list, max_length=4)
    body_markdown: str = Field(min_length=500)
    topic: Topic
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    subdiscipline_ids: list[str] = Field(default_factory=list, max_length=8)
    discipline_weights: dict[str, float]
    keywords: list[str] = Field(min_length=3, max_length=10)
    concept_ids: list[str] = Field(min_length=1, max_length=20)
    theory_ids: list[str] = Field(default_factory=list, max_length=8)
    exploration_mode: ExplorationMode
    sources: list[Source] = Field(min_length=1)
    foundational_source_ids: list[str] = Field(default_factory=list)
    evidence_source_ids: list[str] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list, max_length=8)
    teaching_spec: TeachingSpec
    learning_objectives: list[str] = Field(min_length=3, max_length=5)
    credits: ArticleCredits = Field(default_factory=ArticleCredits)
    html_path: str = Field(pattern=HTML_PATH_RE)
    url_path: str = Field(min_length=1)
    run_id: str = Field(pattern=RUN_RE)

    @model_validator(mode="after")
    def _check_article(self) -> Article:
        validate_slots(self.body_markdown, self.visuals)
        if len(self.discipline_ids) != len(set(self.discipline_ids)):
            raise ValueError("discipline_ids must be unique")
        if set(self.discipline_weights) != set(self.discipline_ids):
            raise ValueError("discipline_weights keys must equal discipline_ids")
        for d, w in self.discipline_weights.items():
            if not (0.0 < w <= 1.0):
                raise ValueError(f"discipline_weights[{d}] must be in (0, 1]")
        if abs(sum(self.discipline_weights.values()) - 1.0) > 1e-6:
            raise ValueError("discipline_weights values must sum to 1.0")

        if self.primary_discipline_mismatch():
            raise ValueError("topic.primary_discipline_id must equal discipline_ids[0]")
        if self.topic.exploration_mode != self.exploration_mode:
            raise ValueError("exploration_mode must match topic.exploration_mode")
        if (
            self.exploration_mode == ExplorationMode.INTERDISCIPLINARY
            and len(self.discipline_ids) < 2
        ):
            raise ValueError("interdisciplinary mode requires at least 2 discipline_ids")

        if len(self.subdiscipline_ids) != len(set(self.subdiscipline_ids)):
            raise ValueError("subdiscipline_ids must be unique")
        if len(self.keywords) != len(set(self.keywords)):
            raise ValueError("keywords must be unique")
        if any(normalize_keyword(k) != k for k in self.keywords):
            raise ValueError("keywords must be normalized canonical strings")

        for field_name, ids in (("concept_ids", self.concept_ids), ("theory_ids", self.theory_ids)):
            if len(ids) != len(set(ids)):
                raise ValueError(f"{field_name} must not contain duplicates")

        src_by_id: dict[str, Source] = {}
        for src in self.sources:
            if src.source_id in src_by_id:
                raise ValueError(f"Duplicate source_id: {src.source_id}")
            if not (src.verified_doi or src.url_reachable):
                raise ValueError(
                    f"Source {src.source_id} has neither verified DOI nor reachable URL"
                )
            src_by_id[src.source_id] = src

        f_set = set(self.foundational_source_ids)
        e_set = set(self.evidence_source_ids)
        if len(f_set) != len(self.foundational_source_ids) or len(e_set) != len(
            self.evidence_source_ids
        ):
            raise ValueError("foundational/evidence source IDs must be unique")
        if f_set & e_set:
            raise ValueError("foundational_source_ids and evidence_source_ids must be disjoint")
        if (f_set | e_set) != set(src_by_id):
            raise ValueError("Union of foundational/evidence source IDs must equal all source IDs")
        for sid in f_set:
            if src_by_id[sid].source_category != SourceCategory.FOUNDATIONAL:
                raise ValueError(f"Source {sid} category is not foundational")
        for sid in e_set:
            if src_by_id[sid].source_category != SourceCategory.EVIDENCE:
                raise ValueError(f"Source {sid} category is not evidence")

        for cited in _CITATION_RE.findall(self.body_markdown):
            if cited not in src_by_id:
                raise ValueError(f"body_markdown cites unknown source_id: {cited}")

        if self.questions and len(self.questions) < 4:
            raise ValueError("Legacy quizzes require at least four questions")
        q_ids = [q.question_id for q in self.questions]
        expected_q_ids = {f"q{i}" for i in range(1, len(self.questions) + 1)}
        if len(q_ids) != len(set(q_ids)) or set(q_ids) != expected_q_ids:
            raise ValueError("question_id must be unique and form continuous q1..qN")
        dims = {q.dimension for q in self.questions}
        expected_dims = {
            AbilityDimension.CONCEPT,
            AbilityDimension.MECHANISM,
            AbilityDimension.TRANSFER,
        }
        if self.questions and dims != expected_dims:
            raise ValueError("questions must cover concept, mechanism and transfer dimensions")
        for q in self.questions:
            if q.objective_index >= len(self.learning_objectives):
                raise ValueError(f"{q.question_id} objective_index exceeds learning_objectives")
        return self

    def primary_discipline_mismatch(self) -> bool:
        return self.topic.primary_discipline_id != self.discipline_ids[0]


class ArticleSummary(StrictModel):
    """Lightweight public index entry (no body/sources), used for coverage & reconciliation."""

    article_id: str = Field(pattern=ART_RE)
    title: str = Field(min_length=1, max_length=120)
    slug: str = Field(pattern=SLUG_RE, max_length=64)
    summary: str = Field(min_length=80, max_length=400)
    published_at: str
    publish_date: str = Field(pattern=DATE_RE)
    discipline_ids: list[str] = Field(min_length=1, max_length=4)
    discipline_weights: dict[str, float]
    subdiscipline_ids: list[str] = Field(default_factory=list, max_length=8)
    keywords: list[str] = Field(min_length=3, max_length=10)
    concept_ids: list[str] = Field(default_factory=list, max_length=20)
    topic_id: str = Field(pattern=CAND_RE)
    exploration_mode: ExplorationMode
    run_id: str = Field(pattern=RUN_RE)

    @classmethod
    def from_article(cls, article: Article) -> ArticleSummary:
        return cls(
            article_id=article.article_id,
            title=article.title,
            slug=article.slug,
            summary=article.summary,
            published_at=article.published_at,
            publish_date=article.publish_date,
            discipline_ids=list(article.discipline_ids),
            discipline_weights=dict(article.discipline_weights),
            subdiscipline_ids=list(article.subdiscipline_ids),
            keywords=list(article.keywords),
            concept_ids=list(article.concept_ids),
            topic_id=article.topic.topic_id,
            exploration_mode=article.exploration_mode,
            run_id=article.run_id,
        )

    @model_validator(mode="after")
    def _check_summary_weights(self) -> ArticleSummary:
        if set(self.discipline_weights) != set(self.discipline_ids):
            raise ValueError("ArticleSummary discipline_weights keys must match discipline_ids")
        if abs(sum(self.discipline_weights.values()) - 1.0) > 1e-6:
            raise ValueError("ArticleSummary discipline_weights must sum to 1.0")
        return self


class ArticleIndex(StrictModel):
    schema_version: Literal[1] = 1
    updated_at: str
    articles: list[ArticleSummary] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_index(self) -> ArticleIndex:
        ids = [a.article_id for a in self.articles]
        if len(ids) != len(set(ids)):
            raise ValueError("ArticleIndex contains duplicate article_id")
        return self
