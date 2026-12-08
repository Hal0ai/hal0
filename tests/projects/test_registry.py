from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hal0.projects import DEFAULT_PROTECTED_PATHS, ProjectStore


def _repo(path: Path, remote: str | None = None) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    return ProjectStore(tmp_path / "hal0.db")


def test_slug_from_remote(store: ProjectStore, tmp_path: Path) -> None:
    p = store.register(_repo(tmp_path / "checkout", "git@github.com:me/site.git"))
    assert p.slug == "site"


def test_slug_from_https_remote(store: ProjectStore, tmp_path: Path) -> None:
    p = store.register(_repo(tmp_path / "x", "https://example.com/me/My-App.git"))
    assert p.slug == "my-app"


def test_slug_falls_back_to_folder(store: ProjectStore, tmp_path: Path) -> None:
    assert store.register(_repo(tmp_path / "folder-name")).slug == "folder-name"


def test_non_git_folder_refused(store: ProjectStore, tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(ValueError, match="not a git repository"):
        store.register(tmp_path / "plain")


def test_subfolder_of_repo_refused(store: ProjectStore, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    (repo / "sub").mkdir()
    with pytest.raises(ValueError, match="not a git repository"):
        store.register(repo / "sub")


def test_defaults(store: ProjectStore, tmp_path: Path) -> None:
    p = store.register(_repo(tmp_path / "d"))
    assert p.merge_mode == "smart"
    assert p.network_lockdown is False
    assert p.judge_slot is None and p.test_command is None
    assert p.protected_paths == DEFAULT_PROTECTED_PATHS
    assert ".github/**" in p.protected_paths


def test_get_list_update_roundtrip(store: ProjectStore, tmp_path: Path) -> None:
    p = store.register(_repo(tmp_path / "a"))
    store.register(_repo(tmp_path / "b"))
    assert [x.slug for x in store.list()] == ["a", "b"]
    u = store.update(p.slug, merge_mode="auto", judge_slot="judge", test_command="pytest -q")
    assert store.get(p.slug) == u
    assert u.merge_mode == "auto" and u.judge_slot == "judge"


def test_update_rejects_unknown_field_and_mode(store: ProjectStore, tmp_path: Path) -> None:
    p = store.register(_repo(tmp_path / "a"))
    with pytest.raises(ValueError):
        store.update(p.slug, path="/elsewhere")
    with pytest.raises(ValueError):
        store.update(p.slug, merge_mode="yolo")
    with pytest.raises(KeyError):
        store.update("nope", merge_mode="auto")


def test_register_twice_refused(store: ProjectStore, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "a")
    store.register(repo)
    with pytest.raises(ValueError, match="already registered"):
        store.register(repo)
