"""Shared enumerations used across deterministic and language-intelligence layers."""

from enum import StrEnum


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    SKIPPED = "skipped"


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    SKIPPED = "skipped"


TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.SKIPPED}
)
TERMINAL_STAGE_STATUSES: frozenset[StageStatus] = frozenset(
    {StageStatus.COMPLETED, StageStatus.FAILED, StageStatus.SKIPPED}
)

# Canonical stage keys of the daily DAG (Phase 4 orchestrator registers implementations).
DAILY_STAGE_NAMES: tuple[str, ...] = (
    "explore",
    "candidates",
    "score",
    "dedup",
    "zpd",
    "select_plan",
    "research",
    "write_review",
    "knowledge_update",
    "publish",
)


class ExplorationMode(StrEnum):
    DEEPENING = "deepening"
    ADJACENT = "adjacent"
    INTERDISCIPLINARY = "interdisciplinary"
    FRONTIER = "frontier"


class AbilityDimension(StrEnum):
    CONCEPT = "concept"
    MECHANISM = "mechanism"
    TRANSFER = "transfer"


class QuestionType(StrEnum):
    SINGLE_CHOICE = "single_choice"
    MULTIPLE_CHOICE = "multiple_choice"


class ConfidenceState(StrEnum):
    SURE = "sure"
    GUESSING = "guessing"
    UNKNOWN_UNREADABLE = "unknown_unreadable"
    UNKNOWN_UNSOLVABLE = "unknown_unsolvable"


class DedupCategory(StrEnum):
    FULLY_COVERED = "fully_covered"
    DEEPEN = "deepen"
    NEW_CASE = "new_case"
    RELATED_NEW = "related_new"
    BRAND_NEW = "brand_new"


class PublishedDedupCategory(StrEnum):
    DEEPEN = "deepen"
    NEW_CASE = "new_case"
    RELATED_NEW = "related_new"
    BRAND_NEW = "brand_new"


class CandidateStatus(StrEnum):
    PROPOSED = "proposed"
    ELIGIBLE = "eligible"
    EXCLUDED = "excluded"
    SELECTED = "selected"
    EXPIRED = "expired"


class VerdictStatus(StrEnum):
    ELIGIBLE = "eligible"
    EXCLUDED = "excluded"


class RelationType(StrEnum):
    REQUIRES_PREREQUISITE = "requires_prerequisite"
    PART_OF = "part_of"
    RELATED_TO = "related_to"
    CONTRASTS_WITH = "contrasts_with"
    APPLIES_TO = "applies_to"


class ProposalRelationType(StrEnum):
    PREREQUISITE_OF = "prerequisite_of"
    PART_OF = "part_of"
    RELATED_TO = "related_to"
    CONTRASTS_WITH = "contrasts_with"
    APPLIES_TO = "applies_to"


class SourceCategory(StrEnum):
    FOUNDATIONAL = "foundational"
    EVIDENCE = "evidence"


class SourceKind(StrEnum):
    TEXTBOOK_COURSE = "textbook_course"
    ENCYCLOPEDIA_REFERENCE = "encyclopedia_reference"
    INSTITUTION_DOC = "institution_doc"
    JOURNAL_PAPER = "journal_paper"
    PREPRINT = "preprint"
    DATASET_REPORT = "dataset_report"
    WEB_ARTICLE = "web_article"


class AccessLevel(StrEnum):
    FULLTEXT = "fulltext"
    ABSTRACT_AND_METADATA = "abstract_and_metadata"
    LANDING_PAGE = "landing_page"


class CredibilityTier(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class EmbeddingNamespace(StrEnum):
    ARTICLE_TITLE = "article_title"
    ARTICLE_SUMMARY = "article_summary"
    CONCEPT_DESCRIPTION = "concept_description"
    TOPIC_DESCRIPTION = "topic_description"


class EntityType(StrEnum):
    ARTICLE = "article"
    CONCEPT = "concept"
    TOPIC = "topic"


class ConfidenceBand(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# Shared regex fragments (without anchors where composed).
DISCIPLINE_ID_PATTERN = r"^[a-z][a-z0-9_]{1,63}$"
SUBDISCIPLINE_ID_PATTERN = r"^[a-z][a-z0-9_]{1,79}$"
ARTICLE_ID_PATTERN = r"^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"
RUN_ID_PATTERN = r"^\d{8}T\d{6}Z-[0-9a-f]{6}$"
CONCEPT_ID_PATTERN = r"^cpt_[0-9a-f]{12}$"
THEORY_ID_PATTERN = r"^thy_[0-9a-f]{12}$"
SOURCE_ID_PATTERN = r"^src_[0-9a-f]{12}$"
KEYWORD_ID_PATTERN = r"^kw_[0-9a-f]{10}$"
CANDIDATE_ID_PATTERN = r"^cand_[0-9a-f]{12}$"
QUESTION_ID_PATTERN = r"^q[1-8]$"
OPTION_ID_PATTERN = r"^o[1-5]$"
FEEDBACK_ID_PATTERN = r"^fb_[0-9a-f]{16}$"

ALL_EMBEDDING_NAMESPACES: tuple[EmbeddingNamespace, ...] = (
    EmbeddingNamespace.ARTICLE_TITLE,
    EmbeddingNamespace.ARTICLE_SUMMARY,
    EmbeddingNamespace.CONCEPT_DESCRIPTION,
    EmbeddingNamespace.TOPIC_DESCRIPTION,
)
