"""#4316: a store move that carries the FLM store takes flm's cache-move lock.

``doctor perms --fix`` moves flm's cache into the FLM store under a lock
(#4287). The store move's own file move renames or copies that same folder,
so it must not run while another process holds the lock. These tests hold the
lock in a real second process.
"""

from __future__ import annotations

import multiprocessing
import time
from pathlib import Path

import pytest

from hal0.api.routes.settings import _execute_migration
from hal0.providers import flm
from hal0.registry.model_store import MigrationPlan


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


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(), reason="needs fork to share the patches"
)
def test_the_file_move_waits_for_another_process_holding_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "home" / ".config" / "flm" / "models"
    default.parent.mkdir(parents=True)
    default.parent.chmod(0o755)
    source, target = tmp_path / "old-store", tmp_path / "new-store"
    (source / "flm" / "models" / "m").mkdir(parents=True)
    (source / "flm" / "models" / "m" / "model.q4nx").write_bytes(b"w" * 64)
    monkeypatch.setattr("hal0.config.paths.default_flm_models_dir", lambda: str(default))
    monkeypatch.setattr(flm, "_FLM_STORE_LOCK_WAIT_S", 0.5)
    plan = MigrationPlan(needed=True, source=str(source), target=str(target))
    held, release = tmp_path / "held", tmp_path / "release"

    other = multiprocessing.get_context("fork").Process(
        target=_holder, args=(str(default), str(held), str(release))
    )
    other.start()
    try:
        _wait_for(held)
        with pytest.raises(flm.FLMStoreLinkError):
            _execute_migration(plan, holds_flm_store=True)
        # Stopped before it changed anything.
        assert (source / "flm" / "models" / "m" / "model.q4nx").is_file()
        assert not target.exists()
    finally:
        release.touch()
        other.join(30)
        if other.is_alive():
            other.terminate()
            other.join(5)

    result = _execute_migration(plan, holds_flm_store=True)
    assert result.moved == ["flm"]
    assert (target / "flm" / "models" / "m" / "model.q4nx").is_file()
