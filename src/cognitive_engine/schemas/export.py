"""Export Pydantic models to validated JSON Schema Draft 2020-12 files."""

from __future__ import annotations

from pathlib import Path

from jsonschema import Draft202012Validator
from pydantic import BaseModel

from cognitive_engine.core.config import Settings
from cognitive_engine.schemas.article import Article, ArticleIndex
from cognitive_engine.schemas.difficulty import TeachingSpec, ZPDReport
from cognitive_engine.schemas.embedding import EmbeddingManifest
from cognitive_engine.schemas.exploration import (
    CandidateValueBatch,
    DedupDecisionBatch,
    RecallPacket,
    TopicCandidate,
    TopicCandidatePool,
)
from cognitive_engine.schemas.feedback import (
    DomainProfileStore,
    FeedbackRecord,
    FeedbackSubmission,
)
from cognitive_engine.schemas.knowledge import (
    ConceptRegistry,
    ExplorationState,
    KeywordRegistry,
    KnowledgeDelta,
    TheoryRegistry,
)
from cognitive_engine.schemas.learner import LearnerContext
from cognitive_engine.schemas.runtime import (
    BudgetLedger,
    RunState,
    RunStatePointer,
    StageState,
)
from cognitive_engine.schemas.survey import SurveyRecord, SurveySubmission
from cognitive_engine.schemas.taxonomy import DisciplinesFile
from cognitive_engine.schemas.workflow import (
    CandidateBatch,
    DraftArticle,
    ExplorationHints,
    LearningPlan,
    PlanAmendment,
    ResearchDossier,
    ResearchPlan,
    ReviewReport,
)
from cognitive_engine.utils.jsonio import atomic_write_json

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_BASE_ID = "https://cognitive-evolution-engine.local/schemas"

EXPORTED_MODELS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("settings.schema.json", Settings),
    ("disciplines.schema.json", DisciplinesFile),
    ("run_state.schema.json", RunState),
    ("run_state_pointer.schema.json", RunStatePointer),
    ("stage_state.schema.json", StageState),
    ("budget_ledger.schema.json", BudgetLedger),
    ("article.schema.json", Article),
    ("article_index.schema.json", ArticleIndex),
    ("concept_registry.schema.json", ConceptRegistry),
    ("theory_registry.schema.json", TheoryRegistry),
    ("keyword_registry.schema.json", KeywordRegistry),
    ("knowledge_delta.schema.json", KnowledgeDelta),
    ("exploration_state.schema.json", ExplorationState),
    ("topic_candidate.schema.json", TopicCandidate),
    ("topic_candidate_pool.schema.json", TopicCandidatePool),
    ("teaching_spec.schema.json", TeachingSpec),
    ("zpd_report.schema.json", ZPDReport),
    ("embedding_manifest.schema.json", EmbeddingManifest),
    ("recall_packet.schema.json", RecallPacket),
    ("domain_profiles.schema.json", DomainProfileStore),
    ("survey_submission.schema.json", SurveySubmission),
    ("survey_record.schema.json", SurveyRecord),
    ("feedback_submission.schema.json", FeedbackSubmission),
    ("feedback_record.schema.json", FeedbackRecord),
    ("learner_context.schema.json", LearnerContext),
    ("exploration_hints.schema.json", ExplorationHints),
    ("candidate_batch.schema.json", CandidateBatch),
    ("candidate_value_batch.schema.json", CandidateValueBatch),
    ("dedup_decision_batch.schema.json", DedupDecisionBatch),
    ("learning_plan.schema.json", LearningPlan),
    ("plan_amendment.schema.json", PlanAmendment),
    ("research_plan.schema.json", ResearchPlan),
    ("research_dossier.schema.json", ResearchDossier),
    ("draft_article.schema.json", DraftArticle),
    ("review_report.schema.json", ReviewReport),
)


def export_json_schemas(output_dir: str | Path) -> list[Path]:
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, model in EXPORTED_MODELS:
        schema = model.model_json_schema()
        schema["$schema"] = SCHEMA_DIALECT
        schema["$id"] = f"{SCHEMA_BASE_ID}/{filename}"
        Draft202012Validator.check_schema(schema)
        written.append(atomic_write_json(directory / filename, schema))
    return written
