"""``inside_model_roots``: the one test for "inside a directory hal0 manages models in" (#4261)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hal0.config import paths


@pytest.fixture
def roots(tmp_path: Path) -> list[str]:
    store = tmp_path / "store"
    (store / "sub").mkdir(parents=True)
    return [str(store)]


def test_dot_dot_segments_are_resolved_before_the_check(roots: list[str]) -> None:
    got = paths.inside_model_roots(roots[0] + "/sub/../sub/m.gguf", roots)
    assert got == os.path.realpath(os.path.join(roots[0], "sub", "m.gguf"))
    assert paths.inside_model_roots(roots[0], roots) == os.path.realpath(roots[0])
    assert paths.inside_model_roots(roots[0] + "/sub/../../escape.gguf", roots) is None


def test_a_path_that_does_not_exist_yet_is_checked_through_its_parent(roots: list[str]) -> None:
    assert not os.path.exists(roots[0] + "/sub/new.gguf")
    got = paths.inside_model_roots(roots[0] + "/sub/new.gguf", roots)
    assert got == os.path.realpath(roots[0]) + "/sub/new.gguf"


@pytest.mark.parametrize("rel", ["/../outside.gguf", "-sibling/m.gguf"])
def test_outside_or_a_name_sharing_the_prefix_is_refused(roots: list[str], rel: str) -> None:
    assert paths.inside_model_roots(roots[0] + rel, roots) is None


@pytest.mark.parametrize("value", ["", "relative/m.gguf", "/a\x00b"])
def test_empty_relative_or_nul_is_refused(roots: list[str], value: str) -> None:
    assert paths.inside_model_roots(value, roots) is None


def test_a_link_inside_a_root_that_leads_out_is_refused(roots: list[str], tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.gguf").write_bytes(b"GGUF")
    (Path(roots[0]) / "out").symlink_to(outside)
    assert paths.inside_model_roots(roots[0] + "/out/x.gguf", roots) is None


def test_a_link_inside_a_root_to_another_place_inside_returns_the_target(roots: list[str]) -> None:
    """The returned path is the one that was checked: the link's target, not the link."""
    (Path(roots[0]) / "sub" / "real.gguf").write_bytes(b"GGUF")
    (Path(roots[0]) / "alias.gguf").symlink_to(Path(roots[0]) / "sub" / "real.gguf")
    got = paths.inside_model_roots(roots[0] + "/alias.gguf", roots)
    assert got == os.path.realpath(Path(roots[0]) / "sub" / "real.gguf")


def test_a_root_that_is_itself_a_link_still_admits_its_files(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    disk.mkdir()
    (tmp_path / "store").symlink_to(disk)
    got = paths.inside_model_roots(str(tmp_path / "store" / "m.gguf"), [str(tmp_path / "store")])
    assert got == str(disk.resolve() / "m.gguf")


def test_a_path_recorded_under_the_real_path_of_a_linked_store_is_inside(tmp_path: Path) -> None:
    """A store that links to a data disk records its models under the disk's path."""
    disk = tmp_path / "disk"
    disk.mkdir()
    (tmp_path / "store").symlink_to(disk)
    got = paths.inside_model_roots(str(disk / "m.gguf"), [str(tmp_path / "store")])
    assert got == str(disk.resolve() / "m.gguf")


def test_a_path_outside_every_root_is_not_looked_up(
    roots: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    looked: list[str] = []
    real = os.path.realpath
    monkeypatch.setattr(
        os.path, "realpath", lambda p, *a, **k: looked.append(p) or real(p, *a, **k)
    )
    assert paths.inside_model_roots("/etc/hostname", roots) is None
    assert looked == roots  # only the root was resolved, never the path


def test_model_roots_include_the_configured_scan_roots(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = tmp_path / "extra-models"
    from hal0.config import loader

    cfg = loader.load_hal0_config()
    cfg.models.roots = [str(extra), "~/models", "relative"]
    monkeypatch.setattr(loader, "load_hal0_config", lambda: cfg)
    got = paths.model_roots()
    assert got[0] == os.path.normpath(paths.model_store_root())
    assert str(extra) in got
    assert os.path.expanduser("~/models") in got
    assert "relative" not in got


def test_a_link_loop_is_refused_without_an_exception(roots: list[str]) -> None:
    a, b = Path(roots[0]) / "loop-a", Path(roots[0]) / "loop-b"
    a.symlink_to(b)
    b.symlink_to(a)
    assert paths.inside_model_roots(str(a), roots) is None
    assert paths.inside_model_roots(str(a / "m.gguf"), roots) is None


def test_a_leading_double_slash_is_the_root_slash(roots: list[str]) -> None:
    assert paths.inside_model_roots("/" + roots[0] + "/sub/m.gguf", roots) == os.path.realpath(
        roots[0] + "/sub/m.gguf"
    )
    assert paths.inside_model_roots("//etc/passwd", roots) is None


def test_a_root_of_slash_admits_every_absolute_path(tmp_path: Path) -> None:
    assert paths.inside_model_roots(str(tmp_path / "x.gguf"), ["/"]) == os.path.realpath(
        tmp_path / "x.gguf"
    )


def test_a_root_that_does_not_exist_admits_only_paths_below_it(tmp_path: Path) -> None:
    missing = str(tmp_path / "not-created")
    assert (
        paths.inside_model_roots(missing + "/m.gguf", [missing])
        == os.path.realpath(missing) + "/m.gguf"
    )
    assert paths.inside_model_roots(str(tmp_path / "m.gguf"), [missing]) is None


def test_nested_roots(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    roots = [str(inner), str(outer)]
    assert paths.inside_model_roots(str(inner / "m.gguf"), roots) == str(inner.resolve() / "m.gguf")
    assert paths.inside_model_roots(str(outer / "n.gguf"), roots) == str(outer.resolve() / "n.gguf")


def test_a_dangling_link_that_points_outside_is_refused(roots: list[str], tmp_path: Path) -> None:
    (Path(roots[0]) / "dangling.gguf").symlink_to(tmp_path / "nowhere" / "x.gguf")
    assert paths.inside_model_roots(roots[0] + "/dangling.gguf", roots) is None


def test_a_missing_file_under_a_link_that_leads_outside_is_refused(
    roots: list[str], tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (Path(roots[0]) / "outdir").symlink_to(outside)
    assert paths.inside_model_roots(roots[0] + "/outdir/not-yet.gguf", roots) is None


def test_tilde_is_not_expanded_in_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "m.gguf").write_bytes(b"GGUF")
    assert paths.inside_model_roots("~/m.gguf", [str(tmp_path)]) is None


@pytest.mark.parametrize("value", [b"/store/m.gguf", 42, None])
def test_a_value_that_is_not_a_str_path_is_outside(roots: list[str], value: object) -> None:
    assert paths.inside_model_roots(value, roots) is None  # type: ignore[arg-type]


def test_a_path_like_str_path_is_accepted(roots: list[str]) -> None:
    assert paths.inside_model_roots(Path(roots[0]) / "sub" / "m.gguf", roots) == os.path.realpath(
        roots[0] + "/sub/m.gguf"
    )


def test_model_roots_include_the_pull_root_and_the_store_override(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "override-store"
    pull = tmp_path / "pull-root"
    monkeypatch.setenv("HAL0_MODEL_STORE", str(store))
    from hal0.config import loader

    cfg = loader.load_hal0_config()
    cfg.models.pull_root = str(pull)
    cfg.models.roots = []
    monkeypatch.setattr(loader, "load_hal0_config", lambda: cfg)
    assert paths.model_roots()[:2] == [str(store), str(pull)]


def test_model_roots_fall_back_to_the_store_when_the_config_fails_to_load(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "override-store"
    monkeypatch.setenv("HAL0_MODEL_STORE", str(store))
    from hal0.config import loader

    def broken() -> None:
        raise ValueError("bad hal0.toml")

    monkeypatch.setattr(loader, "load_hal0_config", broken)
    assert paths.model_roots() == [str(store)]


def test_model_roots_keep_a_store_nested_under_the_pull_root(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store under pull_root that links to another disk stays a root of its own,
    so files in it are inside (``model_mount_roots`` would fold it into pull_root)."""
    pool = tmp_path / "pool"
    disk = tmp_path / "disk"
    pool.mkdir()
    disk.mkdir()
    (pool / "store").symlink_to(disk)
    (disk / "m.gguf").write_bytes(b"GGUF")
    monkeypatch.setenv("HAL0_MODEL_STORE", str(pool / "store"))
    from hal0.config import loader

    cfg = loader.load_hal0_config()
    cfg.models.pull_root = str(pool)
    cfg.models.roots = []
    monkeypatch.setattr(loader, "load_hal0_config", lambda: cfg)
    roots = paths.model_roots()
    assert roots == [str(pool / "store"), str(pool)]
    assert paths.inside_model_roots(str(pool / "store" / "m.gguf"), roots) == str(
        disk.resolve() / "m.gguf"
    )
