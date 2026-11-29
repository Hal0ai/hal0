"""Unit tests for the model_store service module.

Covers:
  * describe_store_state — present/missing dirs, files vs dirs, free-bytes
    against deepest existing ancestor when target is missing.
  * build_suggestions — order, deduplication, current-path surfacing.
  * plan_migration — needed when source has data + paths differ; not
    needed for no-prior / same-path / empty / missing.
  * execute_migration — moves entries, skips dot-entries, records
    per-entry failures without aborting the whole migration; across
    filesystems, copies under a temporary name and clears what a cut-off
    move left behind, so running it again finishes it (#3987).
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from hal0.config import paths as cfg_paths
from hal0.registry import model_store
from hal0.registry.model_store import (
    build_suggestions,
    describe_store_state,
    execute_migration,
    plan_migration,
)

# ── describe_store_state ──────────────────────────────────────────────────


def test_describe_state_for_missing_path_surfaces_ancestor_free(tmp_path: Path) -> None:
    target = tmp_path / "deeply" / "nested" / "missing"
    state = describe_store_state(target)
    assert state.exists is False
    assert state.is_dir is False
    assert state.writable is False
    assert state.files_count == 0
    # Free bytes computed against tmp_path's mount, which always exists.
    assert state.free_bytes > 0


def test_describe_state_for_directory_with_files(tmp_path: Path) -> None:
    p = tmp_path / "store"
    p.mkdir()
    (p / "a.gguf").write_bytes(b"x" * 100)
    (p / "b.gguf").write_bytes(b"y" * 200)
    state = describe_store_state(p)
    assert state.exists is True
    assert state.is_dir is True
    assert state.writable is True
    assert state.files_count == 2
    assert state.size_bytes == 300


def test_describe_state_for_file_not_a_dir(tmp_path: Path) -> None:
    f = tmp_path / "blob"
    f.write_text("hi")
    state = describe_store_state(f)
    assert state.exists is True
    assert state.is_dir is False
    # files_count + size_bytes stay at zero because we only walk dirs.
    assert state.files_count == 0


# ── build_suggestions ────────────────────────────────────────────────────


def test_suggestions_includes_canonical_defaults(tmp_hal0_home: str) -> None:
    sug = build_suggestions()
    paths = [s["path"] for s in sug]
    assert "/mnt/ai-models" in paths
    assert str(cfg_paths.models_dir()) in paths


def test_suggestions_marks_current(tmp_hal0_home: str) -> None:
    current = str(cfg_paths.models_dir())
    sug = build_suggestions(current=current)
    matching = [s for s in sug if s["path"] == current]
    assert matching
    assert matching[0]["is_current"] is True


def test_suggestions_dedupes_when_current_matches_default(tmp_hal0_home: str) -> None:
    current = str(cfg_paths.models_dir())
    sug = build_suggestions(current=current)
    paths = [s["path"] for s in sug]
    assert paths.count(current) == 1


# ── plan_migration ───────────────────────────────────────────────────────


def test_plan_no_migration_when_current_unset(tmp_path: Path) -> None:
    plan = plan_migration(current=None, target=str(tmp_path / "new"))
    assert plan.needed is False
    assert plan.reason == "no_prior_store"


def test_plan_no_migration_when_paths_match(tmp_path: Path) -> None:
    target = tmp_path / "shared"
    target.mkdir()
    plan = plan_migration(current=str(target), target=str(target))
    assert plan.needed is False
    assert plan.reason == "same_path"


def test_plan_no_migration_when_source_empty(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    plan = plan_migration(current=str(src), target=str(dst))
    assert plan.needed is False
    assert plan.reason == "source_empty"


def test_plan_no_migration_when_source_missing(tmp_path: Path) -> None:
    plan = plan_migration(
        current=str(tmp_path / "ghost"),
        target=str(tmp_path / "dst"),
    )
    assert plan.needed is False
    assert plan.reason == "source_missing"


def test_plan_migration_needed_when_source_has_files(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "model.gguf").write_bytes(b"x" * 50)
    dst = tmp_path / "dst"
    plan = plan_migration(current=str(src), target=str(dst))
    assert plan.needed is True
    assert plan.files_count == 1
    assert plan.size_bytes == 50
    assert plan.reason == "has_data"


# ── execute_migration ────────────────────────────────────────────────────


def test_execute_moves_entries_and_records_them(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "Qwen3-8B").mkdir()
    (src / "Qwen3-8B" / "weights.gguf").write_bytes(b"x" * 100)
    (src / "Whisper").mkdir()
    (src / "Whisper" / "w.gguf").write_bytes(b"y" * 50)
    dst = tmp_path / "dst"

    plan = plan_migration(current=str(src), target=str(dst))
    assert plan.needed
    result = execute_migration(plan)

    assert sorted(result.moved) == ["Qwen3-8B", "Whisper"]
    assert result.failed == []
    assert (dst / "Qwen3-8B" / "weights.gguf").read_bytes() == b"x" * 100
    assert not (src / "Qwen3-8B").exists()
    assert not (src / "Whisper").exists()


def test_execute_skips_dot_entries(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / ".tmp").mkdir()
    (src / ".tmp" / "stage.part").write_bytes(b"in-flight")
    (src / "model").mkdir()
    (src / "model" / "x.gguf").write_bytes(b"x")
    dst = tmp_path / "dst"

    plan = plan_migration(current=str(src), target=str(dst))
    result = execute_migration(plan)

    assert "model" in result.moved
    # .tmp left where it was — never mirrored into the new store.
    assert (src / ".tmp" / "stage.part").read_bytes() == b"in-flight"
    assert not (dst / ".tmp").exists()


def test_execute_records_failure_when_target_already_exists(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "model").mkdir()
    (src / "model" / "a.gguf").write_bytes(b"new")
    (src / "model2").mkdir()
    (src / "model2" / "b.gguf").write_bytes(b"new")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "model").mkdir()  # collision
    (dst / "model" / "existing.gguf").write_bytes(b"old")

    plan = plan_migration(current=str(src), target=str(dst))
    result = execute_migration(plan)

    # model2 moved, model recorded as failed (target_exists).
    assert "model2" in result.moved
    assert any(row["name"] == "model" for row in result.failed)
    # Existing target file untouched.
    assert (dst / "model" / "existing.gguf").read_bytes() == b"old"
    # The source for the failed entry stays put — operator can retry.
    assert (src / "model" / "a.gguf").read_bytes() == b"new"


def test_execute_noop_when_plan_says_not_needed(tmp_path: Path) -> None:
    plan = plan_migration(current=None, target=str(tmp_path / "dst"))
    result = execute_migration(plan)
    assert result.moved == []
    assert result.failed == []


# ── A move across filesystems, cut off and run again (#3987) ─────────────


def _two_filesystems(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Make a rename between two directories fail as it does across filesystems.

    A rename inside one directory (a temporary name to the final one, a
    source entry to its done-name) still works, as it does on one
    filesystem. Returns the renames tried.
    """
    real = os.rename
    tried: list[tuple[str, str]] = []

    def rename(src: Any, dst: Any) -> None:
        tried.append((str(src), str(dst)))
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real(src, dst)

    monkeypatch.setattr(model_store.os, "rename", rename)
    return tried


def _model_dir(root: Path, name: str = "Model") -> Path:
    model = root / name
    model.mkdir(parents=True)
    (model / "a.gguf").write_bytes(b"a" * 4096)
    (model / "b.gguf").write_bytes(b"b" * 4096)
    return model


def test_a_copy_to_another_filesystem_takes_the_models_name_only_once_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    _two_filesystems(monkeypatch)
    real_copytree = shutil.copytree
    seen: dict[str, Any] = {}

    def copytree(source: Any, target: Any, **kwargs: Any) -> Any:
        seen["target"] = Path(target).name
        seen["final_name_during_copy"] = (dst / "Model").exists()
        return real_copytree(source, target, **kwargs)

    monkeypatch.setattr(model_store.shutil, "copytree", copytree)

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == ["Model"]
    assert result.failed == []
    assert seen == {"target": ".Model.hal0-move-partial", "final_name_during_copy": False}
    assert (dst / "Model" / "a.gguf").read_bytes() == b"a" * 4096
    assert (dst / "Model" / "b.gguf").read_bytes() == b"b" * 4096
    assert sorted(p.name for p in dst.iterdir()) == ["Model"]
    assert sorted(p.name for p in src.iterdir()) == []


def test_a_copy_cut_off_by_a_stop_is_done_again_on_the_next_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a killed hal0-api leaves mid-copy: the source whole, half a copy under the temporary name."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    partial = dst / ".Model.hal0-move-partial"
    partial.mkdir(parents=True)
    (partial / "a.gguf").write_bytes(b"a" * 100)  # cut off part-way
    _two_filesystems(monkeypatch)

    plan = plan_migration(current=str(src), target=str(dst))
    assert plan.needed  # the source still holds the model
    result = execute_migration(plan)

    assert result.moved == ["Model"]
    assert result.failed == []
    assert (dst / "Model" / "a.gguf").read_bytes() == b"a" * 4096
    assert (dst / "Model" / "b.gguf").read_bytes() == b"b" * 4096
    assert not partial.exists()
    assert not (src / "Model").exists()


def test_a_copy_that_fails_leaves_no_copy_and_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    _two_filesystems(monkeypatch)
    real_copytree = shutil.copytree

    def copytree_runs_out_of_space(source: Any, target: Any, **kwargs: Any) -> Any:
        Path(target).mkdir()
        (Path(target) / "a.gguf").write_bytes(b"a" * 10)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(model_store.shutil, "copytree", copytree_runs_out_of_space)
    failed = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert failed.moved == []
    assert [row["name"] for row in failed.failed] == ["Model"]
    assert sorted(p.name for p in dst.iterdir()) == []
    assert (src / "Model" / "b.gguf").read_bytes() == b"b" * 4096

    # Space freed: the next move copies it afresh.
    monkeypatch.setattr(model_store.shutil, "copytree", real_copytree)
    again = execute_migration(plan_migration(current=str(src), target=str(dst)))
    assert again.moved == ["Model"]
    assert (dst / "Model" / "a.gguf").read_bytes() == b"a" * 4096


def test_a_source_a_stop_left_half_deleted_is_not_moved_and_is_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a killed hal0-api leaves mid-delete: the copy complete, the source under its done-name."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(dst)  # the copy had completed and taken its name
    done = src / ".Model.hal0-move-done"
    done.mkdir(parents=True)
    (done / "b.gguf").write_bytes(b"b" * 4096)  # a.gguf already deleted
    _model_dir(src, "Other")
    _two_filesystems(monkeypatch)

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == ["Other"]
    assert result.failed == []
    assert not done.exists()
    assert sorted(p.name for p in dst.iterdir()) == ["Model", "Other"]
    assert (dst / "Model" / "a.gguf").read_bytes() == b"a" * 4096


def test_a_move_on_one_filesystem_is_a_rename_and_never_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)

    def no_copy(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("copied on one filesystem")

    monkeypatch.setattr(model_store.shutil, "copytree", no_copy)
    monkeypatch.setattr(model_store.shutil, "copy2", no_copy)

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == ["Model"]
    assert (dst / "Model" / "a.gguf").exists()


def test_a_rename_that_fails_for_another_reason_fails_the_entry_without_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)

    def denied(src_path: Any, dst_path: Any) -> None:
        raise OSError(errno.EACCES, "Permission denied")

    def no_copy(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("fell back to a copy")

    monkeypatch.setattr(model_store.os, "rename", denied)
    monkeypatch.setattr(model_store.shutil, "copytree", no_copy)

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["name"] for row in result.failed] == ["Model"]
    assert (src / "Model" / "a.gguf").exists()


def test_a_whole_copy_already_at_the_target_counts_as_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a kill between the rename into place and the rename aside leaves: the entry in both stores.

    The rerun sees the same copy at the target, drops the source copy and
    finishes, instead of failing with ``target_exists`` on every run.
    """
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    dst.mkdir()
    shutil.copytree(src / "Model", dst / "Model")  # keeps sizes and modification times
    _two_filesystems(monkeypatch)

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == ["Model"]
    assert result.failed == []
    assert not (src / "Model").exists()
    assert (dst / "Model" / "a.gguf").read_bytes() == b"a" * 4096


def test_a_different_entry_of_the_same_name_still_fails(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    (dst / "Model").mkdir(parents=True)
    (dst / "Model" / "a.gguf").write_bytes(b"other")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "Model" / "a.gguf").exists()


@pytest.mark.parametrize("change", ["extra_file", "other_size", "other_mtime"])
def test_a_target_that_is_not_the_same_copy_still_fails(tmp_path: Path, change: str) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    dst.mkdir()
    shutil.copytree(src / "Model", dst / "Model")
    if change == "extra_file":
        (dst / "Model" / "extra.gguf").write_bytes(b"e")
    elif change == "other_size":
        (dst / "Model" / "a.gguf").write_bytes(b"a" * 4095)
        st = (src / "Model" / "a.gguf").stat()
        os.utime(dst / "Model" / "a.gguf", (st.st_atime, st.st_mtime))
    else:
        st = (src / "Model" / "a.gguf").stat()
        os.utime(dst / "Model" / "a.gguf", (st.st_atime, st.st_mtime - 3))

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "Model" / "a.gguf").exists()


def _same_size_and_time_other_bytes(source: Path, target: Path) -> None:
    """Write at ``target`` a file of ``source``'s size and time, with other bytes (#4286)."""
    data = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(bytes(b ^ 0xFF for b in data[:1]) + data[1:])
    st = source.stat()
    os.utime(target, (st.st_atime, st.st_mtime + 1))


def test_a_same_sized_file_with_other_bytes_keeps_the_source(tmp_path: Path) -> None:
    """#4286: size and modification time are not the same file. The source is
    dropped only when the target holds the same bytes; else both stay."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "single.gguf").write_bytes(b"s" * 64)
    _same_size_and_time_other_bytes(src / "single.gguf", dst / "single.gguf")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "single.gguf").read_bytes() == b"s" * 64
    assert (dst / "single.gguf").read_bytes() != b"s" * 64


def test_a_folder_with_one_file_of_other_bytes_keeps_the_source(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    dst.mkdir()
    shutil.copytree(src / "Model", dst / "Model")
    _same_size_and_time_other_bytes(src / "Model" / "b.gguf", dst / "Model" / "b.gguf")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "Model" / "a.gguf").exists() and (src / "Model" / "b.gguf").exists()


def test_a_target_that_cannot_be_read_keeps_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No proof of the same bytes is not the same bytes."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "single.gguf").write_bytes(b"s" * 64)
    shutil.copy2(src / "single.gguf", dst / "single.gguf")
    real_open = open

    def refuse_target(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == dst / "single.gguf":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse_target)
    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "single.gguf").exists()


def test_a_target_that_is_a_hard_link_of_the_source_keeps_both_names(tmp_path: Path) -> None:
    """Two names of one file are not a copy: dropping the "source" would delete
    the only copy, so both names stay and the entry is a name already taken."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "single.gguf").write_bytes(b"s" * 64)
    os.link(src / "single.gguf", dst / "single.gguf")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == []
    assert [row["reason"] for row in result.failed] == ["target_exists"]
    assert (src / "single.gguf").read_bytes() == b"s" * 64
    assert os.path.samefile(src / "single.gguf", dst / "single.gguf")


def test_one_folder_reached_twice_is_not_a_copy_of_itself(tmp_path: Path) -> None:
    from hal0.registry.model_store import _same_copy

    model = _model_dir(tmp_path / "src")

    assert _same_copy(model, model) is False
    assert _same_copy(model / "a.gguf", model / "a.gguf") is False


def test_a_target_that_is_the_same_directory_by_another_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One directory reached by two paths that resolve apart (a second mount or
    bind does that; a link stands in for one here, with resolving switched off
    so the two paths stay apart) is refused before anything is walked."""
    from hal0.errors import BadRequest

    src = tmp_path / "src"
    _model_dir(src)
    alias = tmp_path / "alias"
    alias.symlink_to(src, target_is_directory=True)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)

    with pytest.raises(BadRequest) as excinfo:
        plan_migration(current=str(src), target=str(alias))

    assert excinfo.value.code == "models.store_same_directory"
    assert "one directory" in str(excinfo.value)
    assert (src / "Model" / "a.gguf").exists()


def test_a_single_file_and_a_symlink_found_whole_at_the_target_count_as_moved(
    tmp_path: Path,
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "single.gguf").write_bytes(b"s" * 64)
    shutil.copy2(src / "single.gguf", dst / "single.gguf")
    (src / "link.gguf").symlink_to("single.gguf")
    (dst / "link.gguf").symlink_to("single.gguf")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert sorted(result.moved) == ["link.gguf", "single.gguf"]
    assert result.failed == []
    assert result.left_behind == []
    assert sorted(p.name for p in src.iterdir()) == []


def test_a_source_that_cannot_be_removed_is_reported_as_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _model_dir(src)
    _two_filesystems(monkeypatch)
    monkeypatch.setattr(model_store, "_drop_source", lambda entry: "Permission denied")

    result = execute_migration(plan_migration(current=str(src), target=str(dst)))

    assert result.moved == ["Model"]
    assert [row["name"] for row in result.left_behind] == ["Model"]
    assert (dst / "Model" / "a.gguf").exists()
    assert (src / "Model" / "a.gguf").exists()


def test_a_path_directly_below_the_filesystem_root_is_rebased(tmp_path: Path) -> None:
    """``/dir/x.gguf`` with ``/`` as the old root: the root already ends in a separator."""
    from hal0.registry.sqlite_store import _rebased

    gone = "/hal0-no-such-dir-4206/x.gguf"
    assert not os.path.lexists(gone)
    assert _rebased(gone, [("/", str(tmp_path))]) is None  # nothing at the new place yet
    moved = tmp_path / "hal0-no-such-dir-4206" / "x.gguf"
    moved.parent.mkdir()
    moved.write_bytes(b"x")
    assert _rebased(gone, [("/", str(tmp_path))]) == str(moved)
