"""Shared pytest fixtures. All tests run offline with isolated temp directories."""

from __future__ import annotations

from pathlib import Path

import pytest

from cognitive_engine.core.config import Settings, load_settings


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture
def config_dir(repo_root: Path) -> Path:
    return repo_root / "config"


@pytest.fixture
def base_environ() -> dict[str, str]:
    # Never inherit host shell secrets in unit tests.
    return {}


@pytest.fixture
def settings(config_dir: Path, base_environ: dict[str, str]) -> Settings:
    return load_settings(config_dir=config_dir, environ=base_environ)


@pytest.fixture
def public_repo_dir(tmp_path: Path) -> Path:
    path = tmp_path / "public-repo"
    path.mkdir()
    return path


@pytest.fixture
def private_state_dir(tmp_path: Path, public_repo_dir: Path) -> Path:
    # Sibling of public_repo_dir -> guaranteed outside public repo working tree.
    path = tmp_path / "private-state"
    path.mkdir()
    return path
