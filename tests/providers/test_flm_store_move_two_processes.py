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
    real_copytree = shutil.copytree

    def _slow_copytree(src: Any, dst: Any, *rest: Any, **kw: Any) -> Any:
        if rest:  # shutil's own recursion into a subdirectory
            return real_copytree(src, dst, *rest, **kw)
        Path(dst).mkdir(parents=True)
        (Path(dst) / "model.q4nx").write_bytes(b"w" * 100)  # partial, for now
        deadline = time.monotonic() + 30
        while not os.path.exists(go) and time.monotonic() < deadline:
            time.sleep(0.02)
        return real_copytree(src, dst, dirs_exist_ok=True, **kw)

    flm.shutil.copytree = _slow_copytree  # type: ignore[assignment]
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
    real_copytree = shutil.copytree

    def _short_copy(src: Any, dst: Any, *rest: Any, **kw: Any) -> Any:
        if rest:  # shutil's own recursion into a subdirectory
            return real_copytree(src, dst, *rest, **kw)
        out = real_copytree(src, dst, **kw)
        (Path(dst) / "model.q4nx").write_bytes(b"w" * 10)  # a copy that came out short
        return out

    monkeypatch.setattr(flm.shutil, "copytree", _short_copy)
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
    real_copytree = shutil.copytree

    def _copy(src: Any, dst: Any, *rest: Any, **kw: Any) -> Any:
        if rest:
            return real_copytree(src, dst, *rest, **kw)
        out = real_copytree(src, dst, **kw)
        change(Path(src), Path(dst))
        return out

    monkeypatch.setattr(flm.shutil, "copytree", _copy)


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

    real_remove = flm._remove_listed

    def _remove(root: Path, listing: Any, **kw: Any) -> None:
        seen["remove"] = _lock_is_held(default)
        real_remove(root, listing, **kw)

    monkeypatch.setattr(flm.os, "rename", _rename)
    monkeypatch.setattr(flm, "_remove_listed", _remove)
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
