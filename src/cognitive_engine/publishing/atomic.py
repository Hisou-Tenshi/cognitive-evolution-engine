"""Atomic publication of the 5 public swap units with journal rollback and crash recovery.

Swap units (all under the public repository root):
  data/articles, data/knowledge, data/exploration, data/embeddings, site

Protocol (POSIX ``os.replace`` cannot replace non-empty directories):
1. Under exclusive ``<repo>/.publish.lock``, write ``.backup/<run_id>/manifest.json`` with
   status ``committing``.
2. For each unit: rename existing official dir -> ``.backup/<run_id>/<unit>`` (if it exists),
   then rename ``.staging/<run_id>/<unit>`` -> official dir. Every step is recorded in
   ``.backup/<run_id>/journal.jsonl`` (O_APPEND + flush + fsync).
3. On any failure, roll back in reverse order (installed new dirs back to staging, backups back
   to official paths), mark manifest ``rolled_back`` and re-raise.
4. On success mark manifest ``completed`` and clean ``.backup/<run_id>`` and ``.staging/<run_id>``.
5. ``recover_if_needed`` rolls back any leftover ``committing`` backup on startup.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

from cognitive_engine.utils.jsonio import atomic_write_json, read_json
from cognitive_engine.utils.locking import FileLock
from cognitive_engine.utils.time import utc_now_iso

SWAP_UNITS: tuple[str, ...] = (
    "data/articles",
    "data/knowledge",
    "data/exploration",
    "data/embeddings",
    "site",
)


class AtomicPublisher:
    """Two-step directory rename publisher for the 5 public swap units."""

    def __init__(self, public_repo_root: str | Path) -> None:
        self.root = Path(public_repo_root).resolve()
        self.staging_root = self.root / ".staging"
        self.backup_root = self.root / ".backup"
        self.lock_path = self.root / ".publish.lock"

    def staging_dir(self, run_id: str) -> Path:
        return self.staging_root / run_id

    def backup_dir(self, run_id: str) -> Path:
        return self.backup_root / run_id

    def publish(self, staging_dir: str | Path, run_id: str) -> dict[str, Any]:
        staging = Path(staging_dir).resolve()
        for unit in SWAP_UNITS:
            if not (staging / unit).is_dir():
                raise ValueError(f"Staging is missing required swap unit '{unit}': {staging}")

        with FileLock(self.lock_path, timeout_seconds=10.0):
            bdir = self.backup_dir(run_id)
            if bdir.exists():
                shutil.rmtree(bdir)
            bdir.mkdir(parents=True, exist_ok=True)
            journal_path = bdir / "journal.jsonl"
            manifest_path = bdir / "manifest.json"
            manifest: dict[str, Any] = {
                "run_id": run_id,
                "status": "committing",
                "units": list(SWAP_UNITS),
                "started_at": utc_now_iso(),
                "finished_at": None,
            }
            atomic_write_json(manifest_path, manifest, private=False)

            def _journal(event: str, unit: str, **extra: Any) -> None:
                line = json.dumps(
                    {"event": event, "unit": unit, "at": utc_now_iso(), **extra},
                    ensure_ascii=False,
                )
                with open(journal_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())

            states: dict[str, dict[str, bool]] = {}
            try:
                for unit in SWAP_UNITS:
                    src = staging / unit
                    dst = self.root / unit
                    bak = bdir / unit
                    states[unit] = {"existed": False, "backed_up": False, "installed": False}
                    _journal("backup_start", unit)
                    existed = dst.exists()
                    states[unit]["existed"] = existed
                    if existed:
                        bak.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(dst, bak)
                        states[unit]["backed_up"] = True
                    _journal("backup_done", unit, existed=existed)
                    _journal("install_start", unit)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(src, dst)
                    states[unit]["installed"] = True
                    _journal("install_done", unit)
            except BaseException as exc:
                self._rollback(self.root, staging, bdir, states)
                manifest["status"] = "rolled_back"
                manifest["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                manifest["finished_at"] = utc_now_iso()
                atomic_write_json(manifest_path, manifest, private=False)
                raise

            manifest["status"] = "completed"
            manifest["finished_at"] = utc_now_iso()
            atomic_write_json(manifest_path, manifest, private=False)
            shutil.rmtree(bdir, ignore_errors=True)
            shutil.rmtree(staging, ignore_errors=True)
            return manifest

    @staticmethod
    def _rollback(
        root: Path,
        staging: Path,
        backup_dir: Path,
        states: dict[str, dict[str, bool]],
    ) -> None:
        for unit, state in reversed(list(states.items())):
            src = staging / unit
            dst = root / unit
            bak = backup_dir / unit
            if state["installed"] and dst.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                if src.exists():
                    shutil.rmtree(src, ignore_errors=True)
                os.rename(dst, src)
            if state["backed_up"] and bak.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(bak, dst)


def recover_if_needed(public_repo_root: str | Path) -> list[str]:
    """Roll back leftover ``committing`` publications; clean processed backup/staging dirs.

    Returns the list of recovered run_ids. Safe to call when no backup exists.
    """
    root = Path(public_repo_root).resolve()
    backup_root = root / ".backup"
    staging_root = root / ".staging"
    recovered: list[str] = []
    if not backup_root.is_dir():
        return recovered
    for bdir in sorted(backup_root.iterdir()):
        if not bdir.is_dir():
            continue
        manifest_path = bdir / "manifest.json"
        if not manifest_path.is_file():
            shutil.rmtree(bdir, ignore_errors=True)
            continue
        try:
            manifest = read_json(manifest_path)
        except Exception:
            shutil.rmtree(bdir, ignore_errors=True)
            continue
        run_id = str(manifest.get("run_id") or bdir.name)
        status = manifest.get("status")
        if status == "committing":
            journal_path = bdir / "journal.jsonl"
            events: list[dict[str, Any]] = []
            if journal_path.is_file():
                for line in journal_path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        try:
                            events.append(json.loads(line))
                        except ValueError:
                            continue
            backed = {
                e.get("unit")
                for e in events
                if e.get("event") == "backup_done" and e.get("existed")
            }
            installed = {e.get("unit") for e in events if e.get("event") == "install_done"}
            staging = staging_root / run_id
            for unit in reversed(SWAP_UNITS):
                dst = root / unit
                bak = bdir / unit
                src = staging / unit
                if unit in installed and dst.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    if src.exists():
                        shutil.rmtree(src, ignore_errors=True)
                    with contextlib.suppress(OSError):
                        os.rename(dst, src)
                if unit in backed and bak.exists() and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with contextlib.suppress(OSError):
                        os.rename(bak, dst)
            recovered.append(run_id)
        shutil.rmtree(bdir, ignore_errors=True)
        shutil.rmtree(staging_root / run_id, ignore_errors=True)
    return recovered
