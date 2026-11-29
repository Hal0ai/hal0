"""``ship_bundled_skills``: the update's copy of the installer's skills step (#4091).

The real function on real directories under ``tmp_path``. Links are planted on
both sides with targets inside ``tmp_path`` (a ``victim`` directory), so a
wrong implementation that followed one writes into the test's own tree, never
outside it, and the test sees it there.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.agents import bundled_skills as bs
from hal0.security.nofollow import UnsafePathError


def _release(tmp_path: Path) -> Path:
    release = tmp_path / "release"
    src = release / "installer" / "agent-skills"
    (src / "hal0-tune").mkdir(parents=True)
    (src / "hal0-tune" / "SKILL.md").write_text("-fa on -lm none\n")
    (src / "hal0-bench" / "scripts").mkdir(parents=True)
    (src / "hal0-bench" / "SKILL.md").write_text("bench\n")
    script = src / "hal0-bench" / "scripts" / "run.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    return release


@pytest.fixture
def ship(tmp_path: Path) -> Path:
    root = tmp_path / "share" / "skills"
    root.mkdir(parents=True)
    root.chmod(0o755)
    return root


@pytest.fixture
def victim(tmp_path: Path) -> Path:
    v = tmp_path / "victim"
    v.mkdir()
    (v / "SKILL.md").write_text("victim, untouched\n")
    return v


def _tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def test_ships_the_release_skills_over_the_old_copies(tmp_path: Path, ship: Path) -> None:
    (ship / "hal0-tune").mkdir()
    (ship / "hal0-tune" / "SKILL.md").write_text("-fa on --no-mmap\n")  # the stale copy
    (ship / "hal0-tune" / "NOTES.md").write_text("kept, like cp -rf\n")
    result = bs.ship_bundled_skills(_release(tmp_path), ship_root=ship, mirror=tmp_path / "mirror")
    assert result["status"] == "shipped"
    assert result["skills"] == ["hal0-bench", "hal0-tune"]
    assert result["files"] == 3
    assert (ship / "hal0-tune" / "SKILL.md").read_text() == "-fa on -lm none\n"
    assert (ship / "hal0-tune" / "NOTES.md").read_text() == "kept, like cp -rf\n"
    assert (ship / "hal0-bench" / "scripts" / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (ship / "hal0-tune" / "SKILL.md").stat().st_mode & 0o777 == 0o644


def test_a_release_without_skills_ships_nothing(tmp_path: Path, ship: Path) -> None:
    (tmp_path / "release").mkdir()
    assert bs.ship_bundled_skills(tmp_path / "release", ship_root=ship) == {"status": "no-source"}
    assert list(ship.iterdir()) == []


def test_the_retired_set_and_only_it_is_pruned(
    tmp_path: Path, ship: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bs, "RETIRED_BUNDLED_SKILLS", frozenset({"hal0-quantize"}))
    (ship / "hal0-quantize").mkdir()
    (ship / "hal0-quantize" / "SKILL.md").write_text("retired\n")
    (ship / "operator-own").mkdir()
    (ship / "operator-own" / "SKILL.md").write_text("never shipped by hal0\n")
    result = bs.ship_bundled_skills(_release(tmp_path), ship_root=ship, mirror=tmp_path / "mirror")
    assert str(ship / "hal0-quantize") in result["pruned"]
    assert not (ship / "hal0-quantize").exists()
    assert (ship / "operator-own" / "SKILL.md").read_text() == "never shipped by hal0\n"


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_a_link_in_the_source_refuses_the_ship(
    tmp_path: Path, ship: Path, victim: Path, kind: str
) -> None:
    release = _release(tmp_path)
    src = release / "installer" / "agent-skills"
    if kind == "file":
        (src / "hal0-tune" / "leak.md").symlink_to(victim / "SKILL.md")
    else:
        (src / "hal0-leak").symlink_to(victim)
    with pytest.raises(UnsafePathError):
        bs.ship_bundled_skills(release, ship_root=ship)
    assert list(ship.iterdir()) == []  # refused before anything was written
    assert _tree(victim) == {"SKILL.md": "victim, untouched\n"}


@pytest.mark.parametrize("where", ["skill-directory", "file", "sub-directory"])
def test_a_link_in_the_ship_root_refuses_the_ship(
    tmp_path: Path, ship: Path, victim: Path, where: str
) -> None:
    if where == "skill-directory":
        (ship / "hal0-tune").symlink_to(victim)
    elif where == "file":
        (ship / "hal0-tune").mkdir()
        (ship / "hal0-tune" / "SKILL.md").symlink_to(victim / "SKILL.md")
    else:
        (ship / "hal0-bench").mkdir()
        (ship / "hal0-bench" / "scripts").symlink_to(victim)
    with pytest.raises(UnsafePathError):
        bs.ship_bundled_skills(_release(tmp_path), ship_root=ship)
    assert _tree(victim) == {"SKILL.md": "victim, untouched\n"}
    assert not (victim / "run.sh").exists()


def test_a_ship_root_others_can_write_is_refused(tmp_path: Path, ship: Path) -> None:
    ship.chmod(0o777)
    with pytest.raises(UnsafePathError):
        bs.ship_bundled_skills(_release(tmp_path), ship_root=ship)
    assert list(ship.iterdir()) == []


def test_the_ship_root_itself_as_a_link_is_refused(tmp_path: Path, victim: Path) -> None:
    holder = tmp_path / "share"
    holder.mkdir()
    holder.chmod(0o777)  # someone else may have placed the link, so it is not followed
    (holder / "skills").symlink_to(victim)
    with pytest.raises(UnsafePathError):
        bs.ship_bundled_skills(_release(tmp_path), ship_root=holder / "skills")
    assert _tree(victim) == {"SKILL.md": "victim, untouched\n"}


def test_a_missing_ship_root_is_created_0755(tmp_path: Path) -> None:
    root = tmp_path / "share" / "skills"
    (tmp_path / "share").mkdir()
    os.chmod(tmp_path / "share", 0o755)
    bs.ship_bundled_skills(_release(tmp_path), ship_root=root, mirror=tmp_path / "mirror")
    assert root.stat().st_mode & 0o777 == 0o755
    assert (root / "hal0-tune" / "SKILL.md").exists()
