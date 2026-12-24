"""Shared strict Pydantic base model for all persisted and exchanged schemas."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    """Rejects unknown fields (e.g. forged is_correct in feedback) and strips outer whitespace."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
