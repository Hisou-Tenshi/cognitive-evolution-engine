#!/usr/bin/env python3
"""Prepare an isolated temporary public root for a CI pipeline run.

The pipeline's AtomicPublisher writes to a temporary directory, never directly to the live
Pages checkout. This helper snapshots the current live public data from
``<pages-repo>/horizons/data`` (excluding private/local artifacts), or seeds from the code
repository's empty data skeleton on first deployment. The Pages checkout itself stays clean
until publish_horizons.py promotes the finished run in one reviewed subpath commit.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

DATA_SUBDIRS = ("articles", "knowledge", "exploration", "embeddings")
_EXCLUDES = {".gitkeep", ".DS_Store", "__pycache__", "embeddings"}
_SUFFIXES = (".lock", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".tmp")


def _ignore(directory: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _EXCLUDES or n.endswith(_SUFFIXES)}


def _copy_missing_files(src: Path, dst: Path) -> None:
    """Fill structural gaps from a seed without ever overwriting a live file."""
    for path in src.rglob("*"):
        rel = path.relative_to(src)
        if any(part in _EXCLUDES for part in rel.parts) or path.name.endswith(_SUFFIXES):
            continue
        if not path.is_file():
            continue
        target = dst / rel
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def prepare_public_root(
    *, pages_repo: Path, output: Path, seed_data_dir: Path | None = None
) -> dict:
    output = output.resolve()
    if (
        output == Path("/")
        or output == Path.home().resolve()
        or output == Path(__file__).resolve().parents[1]
    ):
        raise ValueError(f"refusing unsafe public root output: {output}")
    live_data = pages_repo.resolve() / "horizons" / "data"
    if output.exists():
        shutil.rmtree(output)
    data_out = output / "data"
    data_out.mkdir(parents=True, exist_ok=True)

    source = (
        live_data if live_data.is_dir() else (seed_data_dir.resolve() if seed_data_dir else None)
    )
    copied = 0
    if source is not None and source.is_dir():
        for sub in DATA_SUBDIRS:
            src = source / sub
            dst = data_out / sub
            dst.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=_ignore)
        if seed_data_dir is not None and seed_data_dir.resolve() != source.resolve():
            # The code repo's empty skeleton only fills structural gaps, never overrides live data.
            for sub in DATA_SUBDIRS:
                src = seed_data_dir.resolve() / sub
                dst = data_out / sub
                if src.is_dir():
                    _copy_missing_files(src, dst)
        copied = sum(1 for p in data_out.rglob("*") if p.is_file())
        # Strictly drop anything private that a broad ignore rule could miss.
        for sub in DATA_SUBDIRS:
            dst = data_out / sub
            if sub == "embeddings":
                for child in dst.iterdir():
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
    else:
        for sub in DATA_SUBDIRS:
            (data_out / sub).mkdir(parents=True, exist_ok=True)
    for sub in DATA_SUBDIRS:
        (data_out / sub).mkdir(parents=True, exist_ok=True)
    return {
        "status": "prepared",
        "source": str(source) if source else "empty",
        "output": str(output),
        "files": copied,
        "live_data_present": live_data.is_dir(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages-repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed-data-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    print(
        json.dumps(
            prepare_public_root(
                pages_repo=args.pages_repo, output=args.output, seed_data_dir=args.seed_data_dir
            ),
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
