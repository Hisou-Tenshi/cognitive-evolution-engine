"""Controlled Discipline/Subdiscipline validation and fractional weight normalization.

Level 1 (discipline) and the fixed Level 2 (subdiscipline) vocabularies are closed. The one
buffer discipline (`accepts_unlisted_tags: true`) is last-resort only: it may only be used
standalone (never mixed with formal disciplines), does not require creating a new tag, and
optionally carries an unlisted snake_case tag pending human review. Formal disciplines and
other topics must never mix into a buffer selection.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from cognitive_engine.schemas.article import Article, ArticleSummary
from cognitive_engine.schemas.common import ExplorationMode
from cognitive_engine.schemas.taxonomy import DisciplinesFile

_NEW_SUB_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,79}$")


class Taxonomy:
    """Immutable lookup wrapper around the validated controlled disciplines file."""

    def __init__(self, file: DisciplinesFile) -> None:
        self.file = file
        self._discipline_ids: tuple[str, ...] = tuple(file.discipline_ids())
        self._discipline_set = frozenset(self._discipline_ids)
        self._sub_parent: dict[str, str] = {
            sub.subdiscipline_id: disc.discipline_id
            for disc in file.disciplines
            for sub in disc.subdisciplines
        }
        self._open_discipline_ids = frozenset(
            disc.discipline_id for disc in file.disciplines if disc.accepts_unlisted_tags
        )
        self._target_shares = dict(file.effective_target_shares())

    def discipline_ids(self) -> list[str]:
        return list(self._discipline_ids)

    def has_discipline(self, discipline_id: str) -> bool:
        return discipline_id in self._discipline_set

    def has_subdiscipline(self, subdiscipline_id: str) -> bool:
        return subdiscipline_id in self._sub_parent

    def accepts_unlisted_tags(self, discipline_id: str) -> bool:
        """Whether this Level-1 discipline is an open buffer for pending-review tags."""
        return discipline_id in self._open_discipline_ids

    def parent_of(self, subdiscipline_id: str) -> str:
        if subdiscipline_id not in self._sub_parent:
            raise ValueError(f"Unknown subdiscipline_id: {subdiscipline_id}")
        return self._sub_parent[subdiscipline_id]

    def target_shares(self) -> dict[str, float]:
        return dict(self._target_shares)

    def validate_tags(
        self,
        discipline_ids: list[str] | tuple[str, ...],
        subdiscipline_ids: list[str] | tuple[str, ...] = (),
        exploration_mode: ExplorationMode | str | None = None,
    ) -> None:
        if not (1 <= len(discipline_ids) <= 4):
            raise ValueError("discipline_ids length must be between 1 and 4")
        if len(set(discipline_ids)) != len(discipline_ids):
            raise ValueError("discipline_ids must be unique")
        unknown = [d for d in discipline_ids if d not in self._discipline_set]
        if unknown:
            raise ValueError(f"Unknown controlled discipline_ids: {unknown}")

        if len(subdiscipline_ids) != len(set(subdiscipline_ids)):
            raise ValueError("subdiscipline_ids must be unique")
        if len(subdiscipline_ids) > 8:
            raise ValueError("subdiscipline_ids cannot exceed 8")
        buffer_selected = any(d in self._open_discipline_ids for d in discipline_ids)
        if buffer_selected and len(discipline_ids) != 1:
            raise ValueError(
                "Buffer discipline is last-resort only and must be used alone "
                "without formal discipline_ids"
            )
        for sub_id in subdiscipline_ids:
            if buffer_selected:
                if sub_id in self._sub_parent:
                    raise ValueError(
                        f"Buffer discipline cannot use fixed subdiscipline_id '{sub_id}' "
                        "from another discipline"
                    )
                if not _NEW_SUB_ID_RE.match(sub_id):
                    raise ValueError(
                        "New buffer subdiscipline_id must match "
                        f"^[a-z][a-z0-9_]{{1,79}}$: {sub_id}"
                    )
                continue
            if sub_id not in self._sub_parent:
                raise ValueError(f"Unknown controlled subdiscipline_id: {sub_id}")
            if self._sub_parent[sub_id] not in discipline_ids:
                raise ValueError(
                    f"Subdiscipline '{sub_id}' parent '{self._sub_parent[sub_id]}' "
                    f"not in article discipline_ids {list(discipline_ids)}"
                )

        if exploration_mode is not None:
            mode = ExplorationMode(exploration_mode)
            if mode == ExplorationMode.INTERDISCIPLINARY and len(discipline_ids) < 2:
                raise ValueError("interdisciplinary mode requires at least 2 discipline_ids")

    def extend_article_tags(self, article: Article, suggestions: list[str]) -> Article:
        """Append known tags in review order without changing the original topic or mode."""
        self.validate_article_tags(article)
        if self.accepts_unlisted_tags(article.discipline_ids[0]):
            return article
        disciplines = list(article.discipline_ids)
        subs = list(article.subdiscipline_ids)
        for tag in suggestions:
            if len(subs) >= 8:
                break
            if tag in subs or not self.has_subdiscipline(tag):
                continue
            parent = self.parent_of(tag)
            if parent not in disciplines:
                if len(disciplines) >= 4 or self.accepts_unlisted_tags(parent):
                    continue
                disciplines.append(parent)
            subs.append(tag)
        if subs == article.subdiscipline_ids:
            return article
        changes: dict[str, object] = {"subdiscipline_ids": subs}
        if disciplines != article.discipline_ids:
            changes["discipline_ids"] = disciplines
            changes["discipline_weights"] = self.normalize_discipline_weights(disciplines)
        updated = Article.model_validate({**article.model_dump(), **changes})
        self.validate_article_tags(updated)
        return updated

    def normalize_discipline_weights(
        self,
        discipline_ids: list[str] | tuple[str, ...],
        weights: Mapping[str, float] | None = None,
    ) -> dict[str, float]:
        self.validate_tags(discipline_ids)
        keys = list(discipline_ids)
        if weights is None:
            # Equal fractional shares with exact residual on last key so sum == 1.0.
            k = len(keys)
            result: dict[str, float] = {}
            acc = 0.0
            for d in keys[:-1]:
                w = round(1.0 / k, 12)
                result[d] = w
                acc += w
            result[keys[-1]] = round(1.0 - acc, 12)
            return result

        if set(weights) != set(keys):
            raise ValueError("weights keys must equal discipline_ids")
        values = {d: float(weights[d]) for d in keys}
        if any(v <= 0.0 for v in values.values()):
            raise ValueError("discipline weights must be strictly positive")
        total = sum(values.values())
        if total <= 0.0:
            raise ValueError("discipline weights sum must be positive")
        norm = {d: v / total for d, v in values.items()}
        residual = 1.0 - sum(list(norm.values())[:-1])
        norm[keys[-1]] = residual
        return norm

    def validate_article_tags(self, article: Article | ArticleSummary) -> None:
        self.validate_tags(
            article.discipline_ids,
            article.subdiscipline_ids,
            article.exploration_mode,
        )
        if set(article.discipline_weights) != set(article.discipline_ids):
            raise ValueError("article discipline_weights keys must match discipline_ids")
