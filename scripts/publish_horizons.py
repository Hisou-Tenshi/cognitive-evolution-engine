#!/usr/bin/env python3
"""Atomically publish a built Horizons site into the Pages repository subpath.

The public code repository never drives git for Pages and never holds a Pages deploy key.
This narrow script is the only writer for ``<pages-repo>/horizons/``: it copies the already
gated static site + selected public data into a sibling staging directory, swaps the whole
subpath (with rollback), stages only that subpath, commits with an explicit identity and
pushes with a small rebase/retry loop. Legacy files elsewhere in the Pages repository are
never staged by this script.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

AUTHOR = "Hisou-Tenshi"
EMAIL = "97383295+Hisou-Tenshi@users.noreply.github.com"
SWAP_STATE = ".cee-horizons-swap.json"
DEFAULT_SUBDIR = "horizons"

# Private runtime or local artifacts that must never reach a public Pages branch.
_PUBLIC_DATA_EXCLUDES = {
    ".gitkeep",
    ".DS_Store",
    "__pycache__",
    "embeddings",
    "runtime",
    "feedback",
    "contexts",
}
_PUBLIC_DATA_SUFFIXES = (".lock", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".tmp")


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def _identity_git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            f"user.email={EMAIL}",
            *args,
        ],
        text=True,
        capture_output=True,
        check=check,
    )


def _ignore_public_data(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in _PUBLIC_DATA_EXCLUDES or name.endswith(_PUBLIC_DATA_SUFFIXES):
            ignored.add(name)
    return ignored


def _validate_subdir(subdir: str) -> Path:
    rel = Path(subdir)
    if (
        rel.is_absolute()
        or not rel.parts
        or any(part in {"", ".", "..", ".git"} for part in rel.parts)
    ):
        raise ValueError(f"unsafe target subdirectory: {subdir!r}")
    if rel.parts[0].startswith(".cee-"):
        raise ValueError(f"reserved target subdirectory: {subdir!r}")
    return rel


def _is_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _remove_path(root: Path, path: Path) -> None:
    """Remove a staging/backup directory only if it is a safe direct child of root."""
    if path.parent.resolve() != root.resolve() or not path.name.startswith(".cee-"):
        raise ValueError(f"refusing to clean unexpected path: {path}")
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _cleanup_swap(root: Path, target: Path, state_path: Path) -> None:
    """Recover an interrupted swap before starting a new publication."""
    if not state_path.is_file():
        return
    state = json.loads(state_path.read_text(encoding="utf-8"))
    recorded_target = root / str(state.get("target", ""))
    stage = root / str(state.get("stage", ""))
    backup = root / str(state.get("backup", ""))
    if recorded_target.resolve() != target.resolve():
        raise RuntimeError("swap journal targets a different directory; refusing to continue")
    if backup.exists() and not target.exists():
        # Crashed after moving the previous live subpath out, before promoting staging.
        backup.rename(target)
    # If target exists, the promoted tree is complete. Whatever remains is disposable.
    if target.exists():
        for leftover in (stage, backup):
            if leftover.exists():
                _remove_path(root, leftover)
        state_path.unlink()
    else:
        raise RuntimeError(
            f"cannot recover interrupted publication: neither {target} nor backup exists"
        )


def _write_bytes(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def sync_pages_repo(
    *,
    pages_repo: Path,
    site_dir: Path,
    data_dir: Path | None,
    target_subdir: str = DEFAULT_SUBDIR,
    branch: str = "main",
    push: bool = True,
    run_id: str | None = None,
    message: str | None = None,
    max_push_attempts: int = 3,
) -> dict[str, object]:
    root = pages_repo.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Pages repository not found: {root}")
    toplevel = _git(root, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(toplevel).resolve() != root:
        raise ValueError(f"pages-repo must be the repository root, got {toplevel}")
    rel_target = _validate_subdir(target_subdir)
    target = (root / rel_target).resolve()
    if not _is_within(root, target) or target == root:
        raise ValueError("target escapes Pages repository")
    if target == root / ".git":
        raise ValueError("invalid target")

    site_dir = site_dir.resolve()
    if not (site_dir / "index.html").is_file():
        raise FileNotFoundError(f"built site has no index.html: {site_dir}")
    if data_dir is not None:
        data_dir = data_dir.resolve()
        if not data_dir.is_dir():
            raise FileNotFoundError(f"public data dir not found: {data_dir}")

    run_id = run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    commit_message = message or f"chore(horizons): publish {run_id}"
    state_path = root / SWAP_STATE

    # Make sure untracked staging/backup directories from this script are never staged.
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing_exclude = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    additions = [
        line
        for line in (".cee-horizons-stage-*", ".cee-horizons-backup-*", SWAP_STATE)
        if line not in existing_exclude
    ]
    if additions:
        with exclude.open("a", encoding="utf-8") as fh:
            if existing_exclude and not existing_exclude.endswith("\n"):
                fh.write("\n")
            fh.write("\n".join(additions) + "\n")

    _cleanup_swap(root, target, state_path)

    token = uuid.uuid4().hex[:12]
    stage = root / f".cee-horizons-stage-{token}"
    backup = root / f".cee-horizons-backup-{token}"
    try:
        shutil.copytree(site_dir, stage, dirs_exist_ok=True)
        if data_dir is not None:
            shutil.copytree(
                data_dir,
                stage / "data",
                dirs_exist_ok=True,
                ignore=_ignore_public_data,
            )
        if not (stage / "index.html").is_file():
            raise RuntimeError("staged site is missing index.html")
        # Guard against symlinks pointing back at private state or the code checkout.
        for path in stage.rglob("*"):
            if path.is_symlink():
                raise RuntimeError(f"symlink not allowed in public site: {path.relative_to(stage)}")

        state = {
            "target": str(rel_target),
            "stage": stage.name,
            "backup": backup.name,
            "run_id": run_id,
        }
        _write_bytes(state_path, json.dumps(state, ensure_ascii=False))
        if target.exists():
            target.rename(backup)
        stage.rename(target)
    except Exception:
        # Best-effort synchronous rollback for the small window covered by this process.
        if backup.exists() and not target.exists():
            backup.rename(target)
        for leftover in (stage, backup):
            if leftover.exists():
                _remove_path(root, leftover)
        if target.exists() and state_path.exists():
            state_path.unlink()
        raise

    # The swap is complete. Drop the previous live tree and journal before touching git.
    if backup.exists():
        _remove_path(root, backup)
    if state_path.exists():
        state_path.unlink()

    target_arg = rel_target.as_posix()
    _git(root, "add", "--all", "--", target_arg)
    staged = _git(root, "diff", "--cached", "--name-only", "-z", "--", target_arg).stdout
    staged_paths = [p for p in staged.split("\0") if p]
    if not staged_paths:
        return {"status": "no_changes", "target": target_arg, "run_id": run_id, "commit": None}
    if any(not (p == target_arg or p.startswith(target_arg + "/")) for p in staged_paths):
        raise RuntimeError("refusing to commit: staged paths escaped the target subdirectory")

    cwd_identity = os.environ.copy()
    cwd_identity["GIT_AUTHOR_NAME"] = AUTHOR
    cwd_identity["GIT_AUTHOR_EMAIL"] = EMAIL
    cwd_identity["GIT_COMMITTER_NAME"] = AUTHOR
    cwd_identity["GIT_COMMITTER_EMAIL"] = EMAIL
    commit = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            f"user.email={EMAIL}",
            "commit",
            "-m",
            commit_message,
            "--",
            target_arg,
        ],
        text=True,
        capture_output=True,
        env=cwd_identity,
    )
    if commit.returncode != 0:
        raise RuntimeError(f"Pages commit failed: {commit.stderr.strip()[:500]}")
    commit_sha = _git(root, "rev-parse", "HEAD").stdout.strip()
    if _git(root, "status", "--porcelain", "--", target_arg).stdout.strip():
        raise RuntimeError("target subdirectory still has uncommitted changes after commit")

    pushed = False
    last_error = ""
    if push:
        for attempt in range(1, max_push_attempts + 1):
            result = _git(root, "push", "origin", f"HEAD:{branch}", check=False)
            if result.returncode == 0:
                pushed = True
                break
            last_error = (result.stderr or result.stdout).strip()[-500:]
            if attempt >= max_push_attempts:
                break
            # Another actor moved origin/branch. Rebase only our commit(s) on top and retry.
            fetch = _git(root, "fetch", "origin", branch, check=False)
            if fetch.returncode != 0:
                last_error = fetch.stderr.strip()[-500:]
                time.sleep(min(2 ** (attempt - 1), 4))
                continue
            rebase = _git(root, "rebase", "--autostash", f"origin/{branch}", check=False)
            if rebase.returncode != 0:
                _git(root, "rebase", "--abort", check=False)
                raise RuntimeError(
                    f"Pages push rejected and rebase conflicted: {rebase.stderr.strip()[:500]}"
                )
            time.sleep(min(2 ** (attempt - 1), 4))

    if push and not pushed:
        raise RuntimeError(f"Pages push failed after retries: {last_error}")

    return {
        "status": "pushed" if pushed else "committed",
        "target": target_arg,
        "run_id": run_id,
        "commit": commit_sha,
        "files": len(staged_paths),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages-repo", type=Path, required=True)
    parser.add_argument("--site-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--source-public-root", type=Path, default=None)
    parser.add_argument("--target-subdir", default=DEFAULT_SUBDIR)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--message", default=None)
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--max-push-attempts", type=int, default=3)
    args = parser.parse_args(argv)
    site_dir = args.site_dir
    data_dir = args.data_dir
    if args.source_public_root is not None:
        root = args.source_public_root
        site_dir = site_dir or root / "site"
        data_dir = data_dir or root / "data"
    if site_dir is None:
        parser.error("provide --site-dir or --source-public-root")
    result = sync_pages_repo(
        pages_repo=args.pages_repo,
        site_dir=site_dir,
        data_dir=data_dir,
        target_subdir=args.target_subdir,
        branch=args.branch,
        push=args.push,
        run_id=args.run_id,
        message=args.message,
        max_push_attempts=args.max_push_attempts,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
