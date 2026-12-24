"""Atomic JSON file read/write helpers and canonical hashing."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from cognitive_engine.utils.ids import sha256_text


def to_jsonable(data: Any) -> Any:
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json")
    return data


def atomic_write_json(
    path: str | Path,
    data: Any,
    *,
    indent: int = 2,
    private: bool = False,
) -> Path:
    """Write JSON atomically via a temporary file in the same directory + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(to_jsonable(data), ensure_ascii=False, indent=indent, sort_keys=True)
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600 if private else 0o644)
        os.replace(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return target


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def hash_object(data: Any) -> str:
    canonical = json.dumps(
        to_jsonable(data), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256_text(canonical)
