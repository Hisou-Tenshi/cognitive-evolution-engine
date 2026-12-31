"""Version 2 reading feedback. Keep the legacy quiz contract separate."""

from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.article import ART_RE
from cognitive_engine.schemas.base import StrictModel
from cognitive_engine.utils.jsonio import read_json

SURVEY = read_json(Path(__file__).with_name("survey.json"))
ISSUES = {k: v for group in SURVEY["issues"].values() for k, v in group.items()}
CHANGES = SURVEY["changes"]
Score = Annotated[int, Field(strict=True, ge=1, le=5)]
Domain = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")]


class SurveyAnswers(StrictModel):
    familiarity: dict[Domain, Score] = Field(min_length=1, max_length=4)
    knowledge: Score
    language: Score
    understanding: Score
    gain: Score
    depth: Score
    curiosity: Score
    issues: list[Literal[*ISSUES, "none"]] = Field(min_length=1, max_length=len(ISSUES))
    changes: list[Literal[*CHANGES, "none"]] = Field(min_length=1, max_length=len(CHANGES))

    @model_validator(mode="after")
    def check_groups(self):
        for group in (self.issues, self.changes):
            if len(group) != len(set(group)) or ("none" in group and len(group) != 1):
                raise ValueError("Use distinct choices or 'none' alone")
            group.sort()
        return self


class SurveySubmission(StrictModel):
    format_version: Literal[2]
    article_id: str = Field(pattern=ART_RE)
    exported_at: str
    survey: SurveyAnswers

    @model_validator(mode="after")
    def validate_date(self):
        if datetime.fromisoformat(self.exported_at).tzinfo is None:
            raise ValueError("Timestamp must include timezone")
        return self


class SurveyRecord(StrictModel):
    feedback_id: str = Field(pattern=r"^fb_[0-9a-f]{16}$")
    article_id: str = Field(pattern=ART_RE)
    received_at: str
    source: Literal["web_export", "cli"]
    weights: dict[Domain, float]
    survey: SurveyAnswers
