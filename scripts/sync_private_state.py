#!/usr/bin/env python3
"""Commit and optionally push the private state repository after a pipeline/feedback run.

Runs in Actions with the private checkout already authenticated by actions/checkout, or
locally with the user's existing git credential. Only the private worktree is touched.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

AUTHOR = "Hisou-Tenshi"
EMAIL = "97383295+Hisou-Tenshi@users.noreply.github.com"


def _run(args: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=str(cwd), text=True, capture_output=True, check=check)


def sync_private_state(
    *,
    state_dir: Path,
    branch: str = "main",
    push: bool = True,
    message: str | None = None,
    max_attempts: int = 3,
) -> dict:
    root = state_dir.resolve()
    if not (root / ".git").exists():
        raise ValueError(f"not a git worktree: {root}")
    top = _run(["git", "rev-parse", "--show-toplevel"], root)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root:
        raise ValueError("state-dir must be the private repository root")
    message = message or f"chore(state): record run {datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"

    add = _run(["git", "add", "-A"], root)
    if add.returncode != 0:
        raise RuntimeError(f"git add failed: {add.stderr.strip()[:300]}")
    diff = _run(["git", "diff", "--cached", "--quiet"], root)
    if diff.returncode == 0:
        return {"status": "no_changes", "commit": None, "pushed": False}

    commit = _run(
        [
            "git",
            "-c",
            f"user.name={AUTHOR}",
            "-c",
            f"user.email={EMAIL}",
            "commit",
            "-m",
            message,
        ],
        root,
    )
    if commit.returncode != 0:
        raise RuntimeError(f"private state commit failed: {commit.stderr.strip()[:500]}")
    sha = _run(["git", "rev-parse", "HEAD"], root).stdout.strip()

    pushed = False
    last_error = ""
    if push:
        for attempt in range(1, max_attempts + 1):
            res = _run(["git", "push", "origin", f"HEAD:{branch}"], root)
            if res.returncode == 0:
                pushed = True
                break
            last_error = (res.stderr or res.stdout).strip()[-500:]
            if attempt >= max_attempts:
                break
            fetch = _run(["git", "fetch", "origin", branch], root)
            if fetch.returncode == 0:
                rebase = _run(["git", "rebase", "--autostash", f"origin/{branch}"], root)
                if rebase.returncode != 0:
                    _run(["git", "rebase", "--abort"], root)
                    raise RuntimeError(
                        "private state push rejected and rebase conflicted: "
                        f"{rebase.stderr.strip()[:500]}"
                    )
            time.sleep(min(2 ** (attempt - 1), 4))
    if push and not pushed:
        raise RuntimeError(f"private state push failed after retries: {last_error}")
    return {"status": "pushed" if pushed else "committed", "commit": sha, "pushed": pushed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--message", default=None)
    parser.add_argument("--push", action="store_true")
    args = parser.parse_args(argv)
    result = sync_private_state(
        state_dir=args.state_dir, branch=args.branch, push=args.push, message=args.message
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
