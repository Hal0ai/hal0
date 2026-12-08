from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hal0.projects import Project, ProjectStore


def run_git(path: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def commit_file(path: Path, name: str, text: str, msg: str = "c") -> str:
    target = path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    run_git(path, "add", "-A")
    run_git(path, "commit", "-q", "-m", msg)
    return run_git(path, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.invalid")


@pytest.fixture
def project(tmp_path: Path) -> Project:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    commit_file(repo, "a.txt", "one\ntwo\nthree\n", "init")
    return ProjectStore(tmp_path / "hal0.db").register(repo)
