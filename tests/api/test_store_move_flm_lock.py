"""#4316: a store move that carries the FLM store holds flm's cache-move lock.

``doctor perms --fix`` moves flm's cache into the FLM store under a lock
(#4287). The store move's own file move renames or copies that same folder,
so it must not run while another process holds the lock, and it keeps the lock
until the setting and the link have followed. These tests use a real second
process.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import threading
import time
from pathlib import Path

import pytest

from hal0.api.routes.settings import _hold_flm_store_lock
from hal0.providers import flm


def _holder(default: str, held: str, release: str) -> None:
    import os

    with flm._flm_store_lock(default):
        Path(held).write_text("held", encoding="utf-8")
        deadline = time.monotonic() + 30
        while not os.path.lexists(release) and time.monotonic() < deadline:
            time.sleep(0.02)
    os._exit(0)


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


_FORK = pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(), reason="needs fork to share the patches"
)


def _doctor(default: str, setting: str, waiting: str, result: str) -> None:
    """What ``doctor perms --fix`` runs: reconcile flm's cache with the FLM store setting."""
    # Forked while the parent's worker thread holds the thread lock: this
    # process owns a fresh one, as a separate ``hal0 doctor`` would.
    flm._FLM_STORE_LINK_LOCK = threading.Lock()  # type: ignore[assignment]
    real_lock = flm._flm_store_lock

    def lock(d: str):  # type: ignore[no-untyped-def]
        Path(waiting).write_text("waiting", encoding="utf-8")
        return real_lock(d)

    flm._flm_store_lock = lock  # type: ignore[assignment]
    flm._host_flm_models_dir = lambda: Path(setting).read_text(encoding="utf-8")  # type: ignore[assignment]
    try:
        Path(result).write_text(flm.ensure_host_flm_store_link(), encoding="utf-8")
    finally:
        os._exit(0)


def _patch_default(monkeypatch: pytest.MonkeyPatch, default: Path) -> None:
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))


@_FORK
def test_a_second_mover_stops_the_move_before_it_changes_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "home" / ".config" / "flm" / "models"
    default.parent.mkdir(parents=True)
    default.parent.chmod(0o755)
    _patch_default(monkeypatch, default)
    monkeypatch.setattr(flm, "_FLM_STORE_LOCK_WAIT_S", 0.5)
    held, release = tmp_path / "held", tmp_path / "release"

    other = multiprocessing.get_context("fork").Process(
        target=_holder, args=(str(default), str(held), str(release))
    )
    other.start()
    try:
        _wait_for(held)

        async def attempt() -> None:
            async with _hold_flm_store_lock():
                raise AssertionError("the lock was held by another process")

        with pytest.raises(flm.FLMStoreLinkError):
            asyncio.run(attempt())
    finally:
        release.touch()
        other.join(30)
        if other.is_alive():
            other.terminate()
            other.join(5)

    async def again() -> None:
        async with _hold_flm_store_lock():
            pass

    asyncio.run(again())


@_FORK
def test_a_waiting_doctor_reconciles_into_the_new_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's scenario: doctor waits on the lock while the store moves.

    It read the old setting before it waited. The move holds the lock through
    the switch of the setting, so when doctor gets it the setting names the new
    store and the cached model goes there, not into the old folder.
    """
    default = tmp_path / "home" / ".config" / "flm" / "models"
    default.mkdir(parents=True)
    default.parent.chmod(0o755)
    (default / "cached").mkdir()
    (default / "cached" / "model.q4nx").write_bytes(b"c" * 32)
    old_store, new_store = tmp_path / "old" / "flm", tmp_path / "new" / "flm"
    (old_store / "m").mkdir(parents=True)
    (old_store / "m" / "model.q4nx").write_bytes(b"w" * 32)
    setting, waiting, result = tmp_path / "setting", tmp_path / "waiting", tmp_path / "result"
    setting.write_text(str(old_store), encoding="utf-8")
    _patch_default(monkeypatch, default)

    async def move() -> None:
        async with _hold_flm_store_lock():
            doctor = multiprocessing.get_context("fork").Process(
                target=_doctor, args=(str(default), str(setting), str(waiting), str(result))
            )
            doctor.start()
            _wait_for(waiting)
            await asyncio.sleep(0.5)  # doctor is now blocked on the lock
            new_store.parent.mkdir(parents=True)
            os.rename(old_store, new_store)
            setting.write_text(str(new_store), encoding="utf-8")
        doctor.join(30)
        assert doctor.exitcode == 0

    asyncio.run(move())

    assert result.read_text(encoding="utf-8") == str(new_store)
    assert (new_store / "cached" / "model.q4nx").is_file()
    assert (new_store / "m" / "model.q4nx").is_file()
    assert not old_store.exists()
