from __future__ import annotations

import os
from pathlib import Path

from hal0.projects.files import list_project_files


def _paths(root: Path, **kw: int) -> list[str]:
    return [str(f["path"]) for f in list_project_files(root, **kw).files]


def test_lists_relative_sorted_and_skips_tooling_folders(tmp_path: Path) -> None:
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "x.py").write_text("1")
    (tmp_path / "a.txt").write_text("22")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "m.js").write_text("x")
    listing = list_project_files(tmp_path)
    assert [f["path"] for f in listing.files] == ["a.txt", "b/x.py"]
    assert listing.files[0]["size"] == 2


def test_a_symlink_to_a_file_outside_is_not_listed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ok.txt").write_text("o")
    os.symlink(outside / "secret.txt", root / "link.txt")
    assert _paths(root) == ["ok.txt"]


def test_a_symlink_to_a_directory_outside_is_not_entered(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ok.txt").write_text("o")
    os.symlink(outside, root / "escape")
    os.symlink("..", root / "up")
    assert _paths(root) == ["ok.txt"]


def test_a_dotdot_name_cannot_reach_beyond_the_root(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f.txt").write_text("x")
    (tmp_path / "sibling.txt").write_text("y")
    assert _paths(root / "sub" / "..") == ["sub/f.txt"]


def test_the_listing_stops_at_the_cap_and_says_so(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("x")
    listing = list_project_files(tmp_path, limit=3)
    assert len(listing.files) == 3 and listing.truncated is True
    assert list_project_files(tmp_path, limit=5).truncated is False


def test_unregister_removes_only_the_row(project, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    from hal0.projects import ProjectStore

    store = ProjectStore(tmp_path / "hal0.db")
    assert store.unregister(project.slug) is True
    assert store.get(project.slug) is None
    assert store.unregister(project.slug) is False
    assert (project.path / "a.txt").exists()
