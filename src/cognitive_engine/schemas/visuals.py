"""Bounded Writer instructions and the separate, resolved public image contract."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from pydantic import Field, model_validator

from cognitive_engine.schemas.base import StrictModel

SLOT = re.compile(r"\[\[visual:([a-z][a-z0-9_-]{0,23})\]\]")


class VisualSlot(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,23}$")
    title: str = Field(min_length=2, max_length=72)


class VisualItem(StrictModel):
    label: str = Field(min_length=1, max_length=32)
    detail: str = Field(default="", max_length=140)
    value: float | None = Field(default=None, ge=0, le=1e15, allow_inf_nan=False, strict=True)


class Diagram(VisualSlot):
    kind: Literal["steps", "compare", "bars", "explore"]
    source_id: str = Field(pattern=r"^src_[0-9a-f]{12}$")
    items: list[VisualItem] = Field(min_length=2, max_length=8)
    unit: str = Field(default="", max_length=16)
    caption: str = Field(default="", max_length=140)

    @model_validator(mode="after")
    def _consistent_items(self) -> Diagram:
        if len({i.label for i in self.items}) != len(self.items):
            raise ValueError("Use distinct visual labels")
        if self.kind == "bars":
            if not self.unit or any(i.value is None for i in self.items):
                raise ValueError("bars require a shared unit and a number for every item")
            if not any(i.value for i in self.items):
                raise ValueError("bars require a positive maximum")
        elif self.unit or any(i.value is not None or not i.detail for i in self.items):
            raise ValueError("Use label and detail only for steps, compare and explore")
        return self


class ImageRequest(VisualSlot):
    kind: Literal["commons"]
    query: str = Field(
        min_length=2, max_length=80, pattern=r"^[A-Za-z0-9一-鿿][A-Za-z0-9一-鿿 .'-]*$"
    )


class CommonsImage(VisualSlot):
    """Only backend-selected metadata. Never part of the Writer output schema."""

    kind: Literal["commons"]
    filename: str = Field(min_length=1, max_length=255)
    page: str = Field(
        pattern=r"^https://commons\.wikimedia\.org/wiki/File:[^\s?#]+$", max_length=1200
    )
    thumbnail: str = Field(
        pattern=r"^https://(thumb|upload)\.wikimedia\.org/wikipedia/commons/thumb/[^\s#]+$",
        max_length=2400,
    )
    width: int = Field(ge=1, le=4096)
    height: int = Field(ge=1, le=4096)
    artist: str = Field(min_length=1, max_length=320)
    attribution: str = Field(default="", max_length=500)
    credit: str = Field(default="", max_length=320)
    license: str = Field(pattern=r"^(Public domain|CC0|CC BY(-SA)? (2\.0|2\.5|3\.0|4\.0))$")

    @property
    def license_url(self) -> str:
        if self.license == "Public domain":
            return "https://creativecommons.org/publicdomain/mark/1.0/"
        if self.license == "CC0":
            return "https://creativecommons.org/publicdomain/zero/1.0/"
        _, family, version = self.license.split()
        return f"https://creativecommons.org/licenses/{family.lower()}/{version}/"


type DraftVisual = Diagram | ImageRequest
type PublishedVisual = Diagram | CommonsImage


def validate_slots(body: str, visuals: Sequence[VisualSlot]) -> None:
    ids = [v.id for v in visuals]
    slots = SLOT.findall(body)
    if (
        sorted(slots) != sorted(ids)
        or len(ids) != len(set(ids))
        or len(slots) != body.count("[[visual:")
    ):
        raise ValueError("Each [[visual:id]] must correspond to exactly one unique visual")
    if not ids:
        return
    blocks = re.split(r"\r?\n[ \t]*\r?\n", body)
    if any(f"[[visual:{key}]]" not in blocks for key in ids):
        raise ValueError("Place each [[visual:id]] alone between blank lines")
    requests = [v for v in visuals if isinstance(v, ImageRequest)]
    if len(requests) > 2 or len({v.query.casefold() for v in requests}) != len(requests):
        raise ValueError("Use at most two distinct Commons searches")
    for v in visuals:
        if isinstance(v, Diagram) and f"[^{v.source_id}]" not in body:
            raise ValueError("Each diagram must reference a source also cited in body_markdown")


def prose_length(body: str) -> int:
    return len(SLOT.sub("", body).strip())
