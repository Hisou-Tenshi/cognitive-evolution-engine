"""Export Pydantic models to validated JSON Schema Draft 2020-12 files."""

from __future__ import annotations

from pathlib import Path

from jsonschema import Draft202012Validator
from pydantic import BaseModel

from cognitive_engine.core.config import Settings
from cognitive_engine.schemas.runtime import (
    BudgetLedger,
    RunState,
    RunStatePointer,
    StageState,
)
from cognitive_engine.schemas.taxonomy import DisciplinesFile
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
