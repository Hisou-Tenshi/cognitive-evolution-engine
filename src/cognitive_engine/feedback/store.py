"""Private-state feedback persistence with atomic writes, FileLock and idempotency.

NEVER writes into the public repository: ``private_state_dir`` is verified to resolve
outside ``public_repo_root`` on initialization (including symlink traversal).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from cognitive_engine.core.config import FeedbackSettings, assert_private_state_outside_public
from cognitive_engine.core.errors import SchemaValidationError
from cognitive_engine.feedback.grading import validate_submission_against_article
from cognitive_engine.feedback.learner_profile import (
    empty_learner_context,
    load_learner_context,
    update_difficulty_calibration,
    write_learner_context,
)
from cognitive_engine.feedback.update import (
    apply_feedback_to_profile_store,
    compute_feedback_id,
    make_empty_domain_profile_store,
)
from cognitive_engine.schemas.article import Article
from cognitive_engine.schemas.feedback import (
    DomainProfileStore,
    FeedbackRecord,
    FeedbackSubmission,
)
from cognitive_engine.schemas.survey import SurveyRecord, SurveySubmission
from cognitive_engine.utils.jsonio import atomic_write_json, hash_object, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso

_FB_ID_RE = re.compile(r"^fb_[0-9a-f]{16}$")


class FeedbackStore:
    """Stores ``feedback/domain_profiles.json`` and ``feedback/records/<fb_id>.json``."""

    def __init__(
        self,
        private_state_dir: str | Path,
        public_repo_root: str | Path,
        *,
        allow_inside_public_with_git_exclusion: bool = False,
    ) -> None:
        resolved = assert_private_state_outside_public(
            private_state_dir,
            public_repo_root,
            allow_inside_public_with_git_exclusion=(allow_inside_public_with_git_exclusion),
        )
        self.base_dir = resolved
        self.feedback_dir = resolved / "feedback"
        self.profiles_path = self.feedback_dir / "domain_profiles.json"
        self.records_dir = self.feedback_dir / "records"
        self.lock_path = self.feedback_dir / ".feedback.lock"

    def load_profiles(self, settings: FeedbackSettings) -> DomainProfileStore:
        if not self.profiles_path.is_file():
            return make_empty_domain_profile_store(settings)
        try:
            return DomainProfileStore.model_validate(read_json(self.profiles_path))
        except Exception as exc:
            raise SchemaValidationError(f"Invalid domain_profiles.json: {exc}") from exc

    def load_record(self, feedback_id: str) -> FeedbackRecord | None:
        if not _FB_ID_RE.match(feedback_id):
            raise ValueError(f"Invalid feedback_id format: {feedback_id}")
        path = self.records_dir / f"{feedback_id}.json"
        if not path.is_file():
            return None
        return FeedbackRecord.model_validate(read_json(path))

    def list_record_ids(self) -> list[str]:
        if not self.records_dir.is_dir():
            return []
        return sorted(p.stem for p in self.records_dir.glob("*.json") if _FB_ID_RE.match(p.stem))

    def submit_survey(
        self,
        submission: SurveySubmission,
        article: Article,
        *,
        source: Literal["web_export", "cli"] = "web_export",
    ) -> tuple[SurveyRecord, bool]:
        if submission.article_id != article.article_id or set(submission.survey.familiarity) != set(
            article.discipline_ids
        ):
            raise SchemaValidationError("Survey must cover exactly the article's disciplines")
        content = submission.model_dump(mode="json", exclude={"exported_at"})
        feedback_id = "fb_" + hash_object(content)[:16]
        path = self.feedback_dir / "surveys" / f"{article.article_id}.json"
        with FileLock(self.lock_path):
            if path.is_file():
                previous = SurveyRecord.model_validate(read_json(path))
                if (
                    previous.feedback_id == feedback_id
                    and previous.weights == article.discipline_weights
                ):
                    return previous, False
            record = SurveyRecord(
                feedback_id=feedback_id,
                article_id=article.article_id,
                received_at=utc_now_iso(),
                weights=article.discipline_weights,
                survey=submission.survey,
                source=source,
            )
            atomic_write_json(path, record, private=True)
            return record, True

    def submit(
        self,
        submission: FeedbackSubmission,
        article: Article,
        settings: FeedbackSettings,
        *,
        source: Literal["web_export", "cli"] = "web_export",
        partial_credit: bool = False,
        now_iso: str | None = None,
    ) -> tuple[FeedbackRecord, bool]:
        """Persist feedback and update DomainProfile atomically.

        Returns ``(record, applied_new)``. When an identical ``feedback_id`` was already
        recorded, returns ``(existing_record, False)`` and leaves ``domain_profiles.json``
        byte-for-byte unchanged (content-hash idempotency, no timestamp in hash).
        """
        # Validate before touching filesystem (invalid submissions create zero files).
        validate_submission_against_article(submission, article)
        fb_id = compute_feedback_id(
            article.article_id, submission.responses, submission.difficulty_ratings
        )

        with FileLock(self.lock_path):
            existing = self.load_record(fb_id)
            if existing is not None:
                return existing, False

            store = self.load_profiles(settings)
            next_store, record = apply_feedback_to_profile_store(
                store,
                article,
                submission,
                settings,
                source=source,
                partial_credit=partial_credit,
                now_iso=now_iso or utc_now_iso(),
            )
            updated_learner = None
            if submission.difficulty_ratings is not None:
                learner = load_learner_context(self.base_dir)
                if learner is None:
                    learner = empty_learner_context(now_iso=record.received_at)
                updated_learner = update_difficulty_calibration(
                    learner,
                    submission.difficulty_ratings,
                    discipline_weights=article.discipline_weights,
                    now_iso=record.received_at,
                )
                record = record.model_copy(update={"learner_profile_updated": True})
            atomic_write_json(self.profiles_path, next_store, private=True)
            if updated_learner is not None:
                write_learner_context(self.base_dir, updated_learner)
            atomic_write_json(self.records_dir / f"{fb_id}.json", record, private=True)
            return record, True
