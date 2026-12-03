"""#4287: two processes must never move flm's cache into the store at the same time.

The move (#4207) copies across filesystems to ``.hal0-moving-<name>``, renames
it into place and removes the source; a run first clears any such temporary
whose source is still present, taking it for an interrupted move. It was
serialised by a thread lock only. A second process (``doctor perms --fix``
beside a running API, two CLI runs) took the first one's copy in progress for
an interrupted one, removed it, and moved the model itself, so the first run
then published or removed the wrong thing.

These tests use two real processes, not threads: the first is held in the
middle of its copy while the second runs.
"""

from __future__ import annotations

import contextlib
import errno
import multiprocessing
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from hal0.providers import flm

_NAME = "Phi4-mini-Instruct-NPU2"


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    default = tmp_path / "home" / ".config" / "flm" / "models"
    store = tmp_path / "mnt" / "flm-store"
    model = default / _NAME
    (model / "sub").mkdir(parents=True)
    (model / "model.q4nx").write_bytes(b"w" * 4096)
    (model / "config.json").write_text("{}", encoding="utf-8")
    (model / "sub" / "tok.bin").write_bytes(b"t" * 512)
    store.mkdir(parents=True)
    return default, store


def _patch_paths(monkeypatch: pytest.MonkeyPatch, default: Path, store: Path) -> None:
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr("hal0.config.paths.flm_models_dir", lambda: str(store))
    real_rename = os.rename

    def _rename(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        # The direct rename out of flm's cache fails as it does across mounts.
        if Path(src).parent == default or k.get("src_dir_fd") is not None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst, *a, **k)

    monkeypatch.setattr(flm.os, "rename", _rename)


def _first_mover(go: str, done: str) -> None:
    """Run in a child: move, pausing half-way through the copy until ``go`` exists."""
    real_copy = flm._copy_source

    def _slow_copy(tree: Any, dst: Any) -> None:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "model.q4nx").write_bytes(b"w" * 100)  # partial, for now
        deadline = time.monotonic() + 30
        while not os.path.exists(go) and time.monotonic() < deadline:
            time.sleep(0.02)
        shutil.rmtree(dst)
        real_copy(tree, dst)

    flm._copy_source = _slow_copy  # type: ignore[assignment]
    try:
        flm.ensure_host_flm_store_link()
    except Exception as exc:  # reported to the parent through the exit code
        Path(done).write_text(f"failed: {type(exc).__name__}: {exc}", encoding="utf-8")
        os._exit(1)
    Path(done).write_text("ok", encoding="utf-8")
    os._exit(0)


def _wait_for(path: Path, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not os.path.lexists(path):
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(), reason="needs fork to share the patches"
)
def test_a_second_process_never_touches_a_move_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    monkeypatch.setattr(flm, "_FLM_STORE_LOCK_WAIT_S", 0.5, raising=False)
    go, done = tmp_path / "go", tmp_path / "done"

    first = multiprocessing.get_context("fork").Process(
        target=_first_mover, args=(str(go), str(done))
    )
    first.start()
    try:
        _wait_for(store / f"{flm._MOVING_PREFIX}{_NAME}")

        # The second mover runs while the first is half-way through its copy.
        # It must wait or stop with a message; it must never proceed.
        with pytest.raises(flm.FLMStoreLinkError) as excinfo:
            flm.ensure_host_flm_store_link()
        assert "another" in str(excinfo.value).lower()
        # It left the first one's copy alone, and the source too.
        assert (store / f"{flm._MOVING_PREFIX}{_NAME}").exists()
        assert (default / _NAME / "model.q4nx").read_bytes() == b"w" * 4096
    finally:
        go.touch()
        first.join(30)
        if first.is_alive():  # a failing run leaves nothing behind
            first.terminate()
            first.join(5)
    assert first.exitcode == 0, done.read_text(encoding="utf-8") if done.exists() else "no report"

    moved = store / _NAME
    assert (moved / "model.q4nx").read_bytes() == b"w" * 4096
    assert (moved / "sub" / "tok.bin").read_bytes() == b"t" * 512
    assert (moved / "config.json").read_text(encoding="utf-8") == "{}"
    assert not [p for p in store.iterdir() if p.name.startswith(flm._MOVING_PREFIX)]
    assert default.is_symlink() and default.resolve() == store.resolve()

    # Once the first has finished, a second run is a no-op that succeeds.
    assert flm.ensure_host_flm_store_link() == str(store)


def test_a_copy_that_does_not_match_its_source_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source is removed only after the published copy was checked."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_copy = flm._copy_source

    def _short_copy(tree: Any, dst: Any) -> None:
        real_copy(tree, dst)
        (Path(dst) / "model.q4nx").write_bytes(b"w" * 10)  # a copy that came out short

    monkeypatch.setattr(flm, "_copy_source", _short_copy)
    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()

    assert not (store / _NAME).exists(), "a short copy is never renamed into place"
    assert (default / _NAME / "model.q4nx").read_bytes() == b"w" * 4096, "the source is kept"


def test_the_lock_directory_is_not_taken_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``~/.config/flm`` as a link is refused, never followed, and nothing moves."""
    real = tmp_path / "real-flm"
    real.mkdir()
    default = tmp_path / "home" / ".config" / "flm" / "models"
    default.parent.parent.mkdir(parents=True)
    default.parent.symlink_to(real)
    store = tmp_path / "mnt" / "flm-store"
    store.mkdir(parents=True)
    (default / _NAME).mkdir(parents=True)
    (default / _NAME / "model.q4nx").write_bytes(b"w" * 64)
    _patch_paths(monkeypatch, default, store)

    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "not a link" in str(excinfo.value)
    assert (real / "models" / _NAME / "model.q4nx").exists()
    assert not (store / _NAME).exists()


def test_a_lock_directory_others_can_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    default.parent.chmod(0o777)
    try:
        with pytest.raises(flm.FLMStoreLinkError) as excinfo:
            flm.ensure_host_flm_store_link()
    finally:
        default.parent.chmod(0o755)
    assert "writable" in str(excinfo.value)
    assert (default / _NAME).is_dir()


def _short_copy_patch(monkeypatch: pytest.MonkeyPatch, change: Any) -> None:
    real_copy = flm._copy_source

    def _copy(tree: Any, dst: Any) -> None:
        real_copy(tree, dst)
        change(Path(tree.path), Path(dst))

    monkeypatch.setattr(flm, "_copy_source", _copy)


@pytest.mark.parametrize(
    "change",
    [
        # One file overwritten with other bytes of the same size.
        lambda src, dst: (dst / "model.q4nx").write_bytes(b"x" * 4096),
        # One file ten bytes shorter, another ten longer: the totals still match.
        lambda src, dst: (
            (dst / "model.q4nx").write_bytes(b"w" * 4086),
            (dst / "sub" / "tok.bin").write_bytes(b"t" * 522),
        ),
        # A link with other text.
        lambda src, dst: ((dst / "lnk").unlink(), (dst / "lnk").symlink_to("elsewhere")),
        # An empty directory missing from the copy.
        lambda src, dst: (dst / "empty").rmdir(),
    ],
    ids=["same-size-other-bytes", "totals-match", "link-text", "empty-dir"],
)
def test_a_copy_with_other_content_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Any
) -> None:
    default, store = _layout(tmp_path)
    (default / _NAME / "lnk").symlink_to("config.json")
    (default / _NAME / "empty").mkdir()
    _patch_paths(monkeypatch, default, store)
    _short_copy_patch(monkeypatch, change)

    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "nothing was removed" in str(excinfo.value)
    assert not (store / _NAME).exists()
    assert (default / _NAME / "model.q4nx").read_bytes() == b"w" * 4096


def test_a_file_that_lands_in_the_cache_during_the_move_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only what the copy was checked against is removed from the cache."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    _short_copy_patch(monkeypatch, lambda src, dst: (src / "arrived-late.bin").write_bytes(b"new"))

    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "arrived" in str(excinfo.value)
    assert (default / _NAME / "arrived-late.bin").read_bytes() == b"new"
    assert (store / _NAME / "model.q4nx").read_bytes() == b"w" * 4096


def _lock_is_held(default: Path) -> bool:
    """Whether the reconcile lock is held, asked through a separate open of the directory."""
    import fcntl

    fd = os.open(default.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def test_the_lock_is_held_through_the_rename_and_the_source_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    seen: dict[str, bool] = {}
    patched_rename = flm.os.rename

    def _rename(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        if Path(src).name.startswith(flm._MOVING_PREFIX):
            seen["rename"] = _lock_is_held(default)
        patched_rename(src, dst, *a, **k)

    real_remove = flm._SourceTree.remove

    def _remove(tree: Any) -> None:
        seen["remove"] = _lock_is_held(default)
        real_remove(tree)

    monkeypatch.setattr(flm.os, "rename", _rename)
    monkeypatch.setattr(flm._SourceTree, "remove", _remove)
    flm.ensure_host_flm_store_link()
    assert seen == {"rename": True, "remove": True}
    assert not _lock_is_held(default), "released afterwards"


def _hold_lock(lock_dir: str, held: str, release: str) -> None:
    import fcntl

    fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    Path(held).touch()
    deadline = time.monotonic() + 30
    while not os.path.exists(release) and time.monotonic() < deadline:
        time.sleep(0.02)
    os._exit(0)


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="needs fork")
def test_a_re_point_while_another_process_holds_the_lock_is_left_and_says_how(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "home" / ".config" / "flm" / "models"
    old, new = tmp_path / "old-store", tmp_path / "new-store"
    old.mkdir()
    new.mkdir()
    default.parent.mkdir(parents=True)
    default.symlink_to(old)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr(flm, "_FLM_STORE_LOCK_WAIT_S", 0.3)
    held, release = tmp_path / "held", tmp_path / "release"
    holder = multiprocessing.get_context("fork").Process(
        target=_hold_lock, args=(str(default.parent), str(held), str(release))
    )
    holder.start()
    try:
        _wait_for(held)
        out = flm.repoint_flm_link_after_store_move(str(old), str(new))
    finally:
        release.touch()
        holder.join(10)
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
    assert out["link"] == "failed"
    assert "another hal0 process" in out["error"]
    assert "hal0 doctor perms --fix" in out["error"]
    assert os.readlink(default) == str(old), "the link is left as it was"


def test_the_store_is_resolved_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A setting that changes from the default to a relocated store between
    the lock decision and the reconcile must not start an unlocked move."""
    default, store = _layout(tmp_path)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    answers = iter([str(default)])
    monkeypatch.setattr(flm, "_host_flm_models_dir", lambda: next(answers, str(store)))

    assert flm.ensure_host_flm_store_link() == str(default)
    assert (default / _NAME).is_dir() and not default.is_symlink(), "nothing moved"
    assert not (store / _NAME).exists()


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="needs fork")
def test_replacing_a_file_in_the_lock_directory_does_not_let_a_second_mover_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's probe of the first version: with the lock held, its file was
    unlinked and recreated, and a second mover then ran in full. The lock is
    now on the directory itself, so no file in it can stand in for it."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    monkeypatch.setattr(flm, "_FLM_STORE_LOCK_WAIT_S", 0.3)
    held, release = tmp_path / "held", tmp_path / "release"
    holder = multiprocessing.get_context("fork").Process(
        target=_hold_lock, args=(str(default.parent), str(held), str(release))
    )
    holder.start()
    try:
        _wait_for(held)
        stand_in = default.parent / ".hal0-flm-store.lock"
        stand_in.write_text("", encoding="utf-8")
        stand_in.unlink()
        stand_in.write_text("", encoding="utf-8")
        with pytest.raises(flm.FLMStoreLinkError) as excinfo:
            flm.ensure_host_flm_store_link()
        assert "another hal0 process" in str(excinfo.value)
        assert (default / _NAME / "model.q4nx").read_bytes() == b"w" * 4096
    finally:
        release.touch()
        holder.join(10)
        if holder.is_alive():
            holder.terminate()
            holder.join(5)


def _swap_cache_for_link_to_store(default: Path, store: Path) -> Path:
    """Rename ``~/.config/flm`` away and put a new one whose ``models`` links to the store."""
    away = default.parent.with_name("flm-away")
    default.parent.rename(away)
    default.parent.mkdir(mode=0o755)
    default.symlink_to(store)
    return away


@pytest.mark.parametrize("when", ["before the rename", "after the rename"])
def test_a_cache_directory_swapped_under_the_lock_never_costs_the_store_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The review's two interleavings: while the first mover holds the lock,
    ``~/.config/flm`` is renamed away and a new one made, with ``models`` a
    link to the store (as a second mover would leave it). The first mover's
    removals used to walk its listed names through that link into the store
    and delete the copy it had just published. It must stop instead, and the
    model must survive in full."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    patched_rename = flm.os.rename
    state: dict[str, Path] = {}

    def _rename(src: Any, dst: Any, *a: Any, **k: Any) -> None:
        publishing = Path(src).name.startswith(flm._MOVING_PREFIX)
        if publishing and when == "before the rename":
            state["away"] = _swap_cache_for_link_to_store(default, store)
        patched_rename(src, dst, *a, **k)
        if publishing and when == "after the rename":
            state["away"] = _swap_cache_for_link_to_store(default, store)

    monkeypatch.setattr(flm.os, "rename", _rename)
    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "replaced" in str(excinfo.value)

    away = state["away"]
    source = away / "models" / _NAME
    published = store / _NAME
    # Whichever copies exist are whole; at least one does, and nothing was
    # deleted through the new link.
    copies = [c for c in (source, published) if c.exists()]
    assert copies, "the model must survive somewhere"
    for copy in copies:
        assert (copy / "model.q4nx").read_bytes() == b"w" * 4096
        assert (copy / "sub" / "tok.bin").read_bytes() == b"t" * 512
    if when == "after the rename":
        assert published.exists(), "the published copy is never removed through the link"
    assert source.exists(), "the source is kept: nothing was removed after the swap"


def test_a_lock_directory_replaced_while_waiting_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check right after the lock is taken: the directory at the path is
    no longer the one locked, so the move does not start."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_flock = __import__("fcntl").flock
    swapped = {"done": False}

    def _flock(fd: int, op: int) -> None:
        real_flock(fd, op)
        if not swapped["done"] and op & __import__("fcntl").LOCK_EX:
            swapped["done"] = True
            default.parent.rename(default.parent.with_name("flm-away"))
            default.parent.mkdir(mode=0o755)

    monkeypatch.setattr("fcntl.flock", _flock)
    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "replaced while waiting" in str(excinfo.value)
    assert (default.parent.with_name("flm-away") / "models" / _NAME / "model.q4nx").exists()
    assert not (store / _NAME).exists()


def test_a_lock_that_cannot_be_taken_is_a_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An flock failure that is not "held by another" (no flock on this fs) is
    reported with the path, and the re-point still never raises."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)

    def _flock(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr("fcntl.flock", _flock)
    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "cannot lock" in str(excinfo.value) and str(default.parent) in str(excinfo.value)

    linked = tmp_path / "relink" / ".config" / "flm" / "models"
    linked.parent.mkdir(parents=True)
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    linked.symlink_to(old)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(linked))
    out = flm.repoint_flm_link_after_store_move(str(old), str(new))
    assert out["link"] == "failed" and "cannot lock" in out["error"]


def test_a_conflict_after_kept_late_files_never_advises_deleting_them(
    tmp_path: Path,
) -> None:
    """A run kept late files in the cache on purpose; the store holds the full
    copy. The next run's conflict must name those files and must not say to
    keep the store's (larger) copy and remove the cache's."""
    cache, store = tmp_path / "cache", tmp_path / "store"
    (cache / _NAME).mkdir(parents=True)
    (cache / _NAME / "arrived-late.bin").write_bytes(b"new")
    (store / _NAME / "sub").mkdir(parents=True)
    (store / _NAME / "model.q4nx").write_bytes(b"w" * 4096)
    message = flm._conflict_message(cache, store, [_NAME])
    assert "arrived-late.bin" in message
    assert "do not delete the cache's copy" in message
    assert "keep the larger copy, in the store" not in message


def test_rounded_copy_timestamp_does_not_mark_identical_file_as_missing(
    tmp_path: Path,
) -> None:
    cache, store = tmp_path / "cache", tmp_path / "store"
    cache.mkdir()
    store.mkdir()
    cached, stored = cache / "model.bin", store / "model.bin"
    cached.write_bytes(b"same model bytes")
    stored.write_bytes(b"same model bytes")
    os.utime(cached, ns=(1_700_000_000_900_000_000, 1_700_000_000_900_000_000))
    os.utime(stored, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    assert flm._entries_missing_from(cache, store) == []


def test_same_size_changed_file_is_still_reported_when_timestamps_differ(
    tmp_path: Path,
) -> None:
    cache, store = tmp_path / "cache", tmp_path / "store"
    cache.mkdir()
    store.mkdir()
    cached, stored = cache / "model.bin", store / "model.bin"
    cached.write_bytes(b"cache contents")
    stored.write_bytes(b"store contents")
    os.utime(cached, ns=(1_700_000_000_900_000_000, 1_700_000_000_900_000_000))
    os.utime(stored, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    assert flm._entries_missing_from(cache, store) == ["model.bin"]


def test_matching_symlink_text_is_compared_without_following_targets(tmp_path: Path) -> None:
    cache, store = tmp_path / "cache", tmp_path / "store"
    cache.mkdir()
    store.mkdir()
    (cache / "target").write_bytes(b"cache target")
    (store / "target").write_bytes(b"store target")
    os.utime(cache / "target", ns=(1_700_000_000_900_000_000, 1_700_000_000_900_000_000))
    os.utime(store / "target", ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    (cache / "model.link").symlink_to("target")
    (store / "model.link").symlink_to("target")

    assert flm._entries_missing_from(cache, store) == ["target"]


@pytest.mark.parametrize("link_model_directory", [False, True])
def test_conflict_with_linked_model_data_recommends_manual_comparison(
    tmp_path: Path,
    link_model_directory: bool,
) -> None:
    cache, store = tmp_path / "cache", tmp_path / "store"
    complete = tmp_path / "complete-model"
    (cache / _NAME).mkdir(parents=True)
    (store / _NAME).mkdir(parents=True)
    complete.mkdir()
    (complete / "weights.gguf").write_bytes(b"complete weights" * 64)
    (store / _NAME / "weights.gguf").write_bytes(b"partial")
    if link_model_directory:
        (cache / _NAME).rmdir()
        (cache / _NAME).symlink_to(complete, target_is_directory=True)
    else:
        (cache / _NAME / "weights.gguf").symlink_to(complete / "weights.gguf")

    message = flm._conflict_message(cache, store, [_NAME])

    assert "contain links; compare them by hand" in message
    assert "keep the larger copy" not in message


def test_a_2775_lock_directory_is_repaired_by_the_permission_table_then_moves(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A box once run under the root-era unit (umask 0002) has ``~/.config/flm``
    at 2775. The lock refuses it; ``doctor perms --fix`` applies the ownership
    table, whose row brings it to 0755 (setgid kept), and the next reconcile
    goes through."""
    import dataclasses
    import grp
    import pwd

    from hal0.config import paths
    from hal0.install import perms

    flm_dir = paths.var_lib() / ".config" / "flm"
    default = flm_dir / "models"
    (default / _NAME).mkdir(parents=True)
    (default / _NAME / "model.q4nx").write_bytes(b"w" * 64)
    flm_dir.chmod(0o2775)
    store = tmp_path / "mnt" / "flm-store"
    store.mkdir(parents=True)
    _patch_paths(monkeypatch, default, store)

    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    assert "sudo hal0 doctor perms --fix" in str(excinfo.value)

    (row,) = [r for r in perms.ownership_table() if r.target == flm_dir]
    me = pwd.getpwuid(os.getuid()).pw_name
    mine = grp.getgrgid(os.getgid()).gr_name
    row = dataclasses.replace(row, owner=me, group=mine)  # the table's account here
    perms.commit(perms.plan([row]))
    mode = flm_dir.stat().st_mode
    assert mode & 0o777 == 0o755 and mode & 0o2000, "0755, setgid kept as found"

    flm.ensure_host_flm_store_link()
    assert (store / _NAME / "model.q4nx").read_bytes() == b"w" * 64


def _level(default: Path, level: str) -> Path:
    return {
        "models": default,
        ".config/flm": default.parent,
        ".config": default.parent.parent,
        "models/<name>": default / _NAME,
    }[level]


def _swap_in_stand_in(default: Path, level: str) -> Path:
    """Move the real path at ``level`` aside and put a stand-in with other bytes there."""
    real = _level(default, level)
    aside = real.with_name(real.name + ".real")
    os.replace(real, aside)  # not os.rename: the tests patch it for EXDEV
    stand_in = default / _NAME
    (stand_in / "sub").mkdir(parents=True)
    (stand_in / "model.q4nx").write_bytes(b"s" * 4096)
    (stand_in / "config.json").write_text("{}", encoding="utf-8")
    (stand_in / "sub" / "tok.bin").write_bytes(b"u" * 512)
    return aside


def _swap_back(default: Path, level: str, aside: Path) -> Path:
    """Put the real path back; return where the stand-in now is."""
    real = _level(default, level)
    parked = real.with_name(real.name + ".stand-in")
    os.replace(real, parked)
    os.replace(aside, real)
    return parked


def _stand_in_model(parked: Path, level: str) -> Path:
    relative = {
        "models": Path(_NAME),
        ".config/flm": Path("models") / _NAME,
        ".config": Path("flm") / "models" / _NAME,
        "models/<name>": Path(),
    }[level]
    return parked / relative


LEVELS = ["models", ".config/flm", ".config", "models/<name>"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_stand_in_swapped_in_and_back_during_the_copy_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    """The review's double swap: a stand-in is put at some level of the cache's
    path after the guard and the original put back before the next one. The
    copy, the comparison and the removal all go through the descriptors held
    on the original, so the store gets the original's bytes, the original is
    removed only as the copy it was checked against, and the stand-in is never
    read or touched."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_copy = flm._copy_source
    parked: dict[str, Path] = {}

    def _copy_under_swap(tree: Any, dst: Any) -> None:
        aside = _swap_in_stand_in(default, level)
        try:
            real_copy(tree, dst)
        finally:
            parked["at"] = _swap_back(default, level, aside)

    monkeypatch.setattr(flm, "_copy_source", _copy_under_swap)
    if level == "models/<name>":
        # The test parks the stand-in inside flm's cache, so the cache is not
        # empty afterwards and the link step stops, as it should.
        with pytest.raises(flm.FLMStoreLinkError):
            flm.ensure_host_flm_store_link()
    else:
        flm.ensure_host_flm_store_link()

    published = store / _NAME
    assert (published / "model.q4nx").read_bytes() == b"w" * 4096, "the original's bytes"
    assert (published / "sub" / "tok.bin").read_bytes() == b"t" * 512
    stand_in = _stand_in_model(parked["at"], level)
    assert (stand_in / "model.q4nx").read_bytes() == b"s" * 4096, "the stand-in is untouched"
    assert (stand_in / "sub" / "tok.bin").read_bytes() == b"u" * 512


def test_a_swap_between_the_last_guard_and_the_removal_removes_only_the_checked_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the last guard nothing is done by path: the removal walks the
    descriptors held on the original, so a stand-in put at ``models`` then is
    left as it is, and the store copy is whole."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_remove = flm._SourceTree.remove
    seen: dict[str, Path] = {}

    def _remove_after_swap(tree: Any) -> None:
        seen["aside"] = _swap_in_stand_in(default, "models")
        real_remove(tree)

    monkeypatch.setattr(flm._SourceTree, "remove", _remove_after_swap)
    with contextlib.suppress(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()

    assert (store / _NAME / "model.q4nx").read_bytes() == b"w" * 4096
    assert (default / _NAME / "model.q4nx").read_bytes() == b"s" * 4096, "stand-in untouched"
    assert not (seen["aside"] / _NAME).exists(), "the checked original was removed"


def test_a_fifo_swapped_in_after_the_listing_stops_the_move_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FIFO put where a listed file was must not hold the copy's open (and the
    lock) until someone writes to it: the mover stops at once, nothing is
    removed, and the lock is released."""
    import signal

    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_copy = flm._copy_source

    def _copy_after_fifo(tree: Any, dst: Any) -> None:
        target = default / _NAME / "config.json"
        target.unlink()
        os.mkfifo(target)
        real_copy(tree, dst)

    monkeypatch.setattr(flm, "_copy_source", _copy_after_fifo)

    def _hung(*_a: Any) -> None:
        raise AssertionError("the mover blocked on a FIFO")

    old = signal.signal(signal.SIGALRM, _hung)
    signal.alarm(5)
    try:
        with pytest.raises(flm.FLMStoreLinkError) as excinfo:
            flm.ensure_host_flm_store_link()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert "changed during the move" in str(excinfo.value)
    assert (default / _NAME / "model.q4nx").read_bytes() == b"w" * 4096, "nothing removed"
    assert not (store / _NAME).exists()
    assert not _lock_is_held(default), "the lock is released"


def test_a_file_rewritten_after_the_comparison_is_kept_and_the_next_run_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same inode, same size, other bytes, written after the copy was checked:
    the pin alone would pass. The file is kept and named, and the next run's
    conflict does not advise deleting it."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    real_mismatch = flm._SourceTree.mismatch
    target = default / _NAME / "model.q4nx"

    def _rewrite_after(tree: Any, copy: Any) -> Any:
        out = real_mismatch(tree, copy)
        time.sleep(0.01)  # a coarse clock must still see a new mtime
        with open(target, "r+b") as f:  # in place: same inode, same size
            f.write(b"n" * 4096)
        return out

    monkeypatch.setattr(flm._SourceTree, "mismatch", _rewrite_after)
    with pytest.raises(flm.FLMStoreLinkError) as excinfo:
        flm.ensure_host_flm_store_link()
    message = str(excinfo.value)
    assert "model.q4nx" in message and "changed or arrived during the move" in message
    assert target.read_bytes() == b"n" * 4096, "the newer bytes are kept"
    assert (store / _NAME / "model.q4nx").read_bytes() == b"w" * 4096
    assert not (default / _NAME / "sub" / "tok.bin").exists(), "the unchanged files were moved"

    monkeypatch.setattr(flm._SourceTree, "mismatch", real_mismatch)
    with pytest.raises(flm.FLMStoreLinkError) as again:
        flm.ensure_host_flm_store_link()
    advice = str(again.value)
    assert "model.q4nx" in advice and "do not delete the cache's copy" in advice
    assert "keep the larger copy, in the store" not in advice
    assert target.read_bytes() == b"n" * 4096


@pytest.mark.parametrize("outside_name", [False, True], ids=["two-names", "third-name-outside"])
def test_hard_linked_names_are_both_moved_and_nothing_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outside_name: bool
) -> None:
    """Unlinking the first of two hard-linked names moves the shared inode's
    change time. That is the mover's own doing, not a write, so the second name
    is removed too: no "kept" error, and the next run is clean. With a third
    name outside the tree the link count never reaches zero."""
    default, store = _layout(tmp_path)
    model = default / _NAME
    os.link(model / "model.q4nx", model / "twin.q4nx")
    outside = tmp_path / "outside.q4nx"
    if outside_name:
        os.link(model / "model.q4nx", outside)
    _patch_paths(monkeypatch, default, store)

    flm.ensure_host_flm_store_link()

    for name in ("model.q4nx", "twin.q4nx"):
        assert (store / _NAME / name).read_bytes() == b"w" * 4096
    assert default.is_symlink(), "the cache was emptied and linked"
    if outside_name:
        assert outside.read_bytes() == b"w" * 4096
    assert flm.ensure_host_flm_store_link() == str(store), "the next run is clean"
