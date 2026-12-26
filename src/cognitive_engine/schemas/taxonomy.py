"""Controlled taxonomy configuration schemas (Discipline and Subdiscipline)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

_DISCIPLINE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_SUBDISCIPLINE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,79}$")


class TaxonomyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Subdiscipline(TaxonomyModel):
    subdiscipline_id: str
    name_zh: str = Field(min_length=1)
    name_en: str = Field(min_length=1)
    description: str = Field(min_length=5)

    @model_validator(mode="after")
    def _check_id(self) -> Subdiscipline:
        if not _SUBDISCIPLINE_ID_RE.match(self.subdiscipline_id):
            raise ValueError(f"Invalid subdiscipline_id: {self.subdiscipline_id}")
        return self


class Discipline(TaxonomyModel):
    discipline_id: str
    name_zh: str = Field(min_length=1)
    name_en: str = Field(min_length=1)
    description: str = Field(min_length=5)
    target_share: float | None = Field(default=None, ge=0.0, le=1.0)
    reference_standard: str | None = None
    # The single open buffer (v2) may accept new, pending-review Level-2 tags that are not
    # listed here yet. Every formal discipline keeps a closed, controlled vocabulary.
    accepts_unlisted_tags: bool = False
    subdisciplines: list[Subdiscipline] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_id_and_children(self) -> Discipline:
        if not _DISCIPLINE_ID_RE.match(self.discipline_id):
            raise ValueError(f"Invalid discipline_id: {self.discipline_id}")
        child_ids = [sub.subdiscipline_id for sub in self.subdisciplines]
        if len(child_ids) != len(set(child_ids)):
            raise ValueError(f"Duplicate subdiscipline_id within {self.discipline_id}")
        if not self.subdisciplines and not self.accepts_unlisted_tags:
            raise ValueError(
                "subdisciplines must be non-empty unless accepts_unlisted_tags is true"
            )
        return self


class DisciplinesFile(TaxonomyModel):
    version: int = Field(ge=1)
    description: str = Field(min_length=1)
    disciplines: list[Discipline] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_uniqueness(self) -> DisciplinesFile:
        d_ids = [d.discipline_id for d in self.disciplines]
        if len(d_ids) != len(set(d_ids)):
            raise ValueError("Duplicate discipline_id in disciplines.yaml")
        all_sub_ids = [s.subdiscipline_id for d in self.disciplines for s in d.subdisciplines]
        if len(all_sub_ids) != len(set(all_sub_ids)):
            raise ValueError("subdiscipline_id must be globally unique across all disciplines")
        explicit_shares = [d.target_share for d in self.disciplines if d.target_share is not None]
        if explicit_shares and sum(explicit_shares) > 1.0 + 1e-6:
            raise ValueError("Explicit target_share values cannot exceed 1.0 in total")
        if (
            explicit_shares
            and len(explicit_shares) == len(d_ids)
            and abs(sum(explicit_shares) - 1.0) > 1e-6
        ):
            raise ValueError("Explicit target_share values must sum to 1.0")
        return self

    def discipline_ids(self) -> list[str]:
        return [d.discipline_id for d in self.disciplines]

    def effective_target_shares(self) -> dict[str, float]:
        explicit = {
            d.discipline_id: d.target_share for d in self.disciplines if d.target_share is not None
        }
        remaining = [d.discipline_id for d in self.disciplines if d.target_share is None]
        rest = max(0.0, 1.0 - sum(explicit.values()))
        share = rest / len(remaining) if remaining else 0.0
        result = {
            d.discipline_id: float(explicit.get(d.discipline_id, share)) for d in self.disciplines
        }
        return result
