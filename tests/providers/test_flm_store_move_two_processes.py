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
        if Path(src).parent == default:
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


def test_the_lock_is_not_taken_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link planted where the lock file goes is refused, never followed."""
    default, store = _layout(tmp_path)
    _patch_paths(monkeypatch, default, store)
    target = tmp_path / "elsewhere"
    target.write_text("", encoding="utf-8")
    (default.parent / flm._FLM_STORE_LOCK_NAME).symlink_to(target)

    with pytest.raises(flm.FLMStoreLinkError):
        flm.ensure_host_flm_store_link()
    assert (default / _NAME).is_dir(), "nothing was moved"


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
