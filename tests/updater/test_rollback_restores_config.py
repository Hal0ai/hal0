"""``hal0 update --rollback`` puts back the hal0.toml the update replaced (#4442)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any

import pytest

from hal0.config import paths
from hal0.updater import updater as updater_module
from tests.updater.test_activate_survives_old_tree import (
    _old_tree_perms,
    _release_trees,
    _root_activation,
)

STABLE = 'schema_version = 1\n[telemetry]\nchannel = "stable"\n'
NIGHTLY = 'schema_version = 1\n[telemetry]\nchannel = "nightly"\n'


def _write_snapshot(release: Path, text: str) -> None:
    snap = updater_module._config_snapshot_path()
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text(json.dumps({"release": str(release), "toml": text}), encoding="utf-8")


def _setup_rollback(tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    old, new = _release_trees()
    os.symlink(new, updater_module._current_symlink())
    record = updater_module._previous_record()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(str(old), encoding="utf-8")
    _root_activation(monkeypatch, old_perms=_old_tree_perms(), converge=lambda **_k: [])

    async def _noop(job_id: str | None) -> None:
        return None

    monkeypatch.setattr(updater_module, "_rerender_units_after_swap", _noop)
    monkeypatch.setattr(updater_module, "_refresh_api_unit_after_swap", _noop)
    toml = paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(NIGHTLY, encoding="utf-8")
    return old, new


def _rollback() -> dict[str, Any]:
    return asyncio.run(updater_module.Updater().rollback())


def test_rollback_restores_the_saved_config_and_channel(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)

    result = _rollback()

    assert result["config_restored"] is True
    assert result["config_note"] is None
    assert paths.hal0_toml().read_text(encoding="utf-8") == STABLE


def test_rollback_without_a_saved_copy_leaves_the_file_and_says_so(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_rollback(tmp_hal0_home, monkeypatch)

    result = _rollback()

    assert result["config_restored"] is False
    assert "not restored" in result["config_note"]
    assert "channel" in result["config_note"]
    assert paths.hal0_toml().read_text(encoding="utf-8") == NIGHTLY


def test_rollback_ignores_a_copy_recorded_for_another_release(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old.parent / "hal0-1.0.0", STABLE)

    result = _rollback()

    assert result["config_restored"] is False
    assert "different release" in result["config_note"]
    assert paths.hal0_toml().read_text(encoding="utf-8") == NIGHTLY


def test_restore_keeps_owner_and_mode(tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    toml = paths.hal0_toml()
    toml.chmod(0o640)
    before = toml.stat()
    _write_snapshot(old, STABLE)

    assert _rollback()["config_restored"] is True

    after = toml.stat()
    assert stat.S_IMODE(after.st_mode) == 0o640
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)


def test_a_second_rollback_restores_the_config_the_first_replaced(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)

    _rollback()
    assert _rollback()["config_restored"] is True

    assert paths.hal0_toml().read_text(encoding="utf-8") == NIGHTLY
    assert updater_module._previous_record().read_text(encoding="utf-8") == str(old)
    assert new.exists()


def test_config_before_update_prefers_the_channel_switch_preimage(
    tmp_hal0_home: str,
) -> None:
    toml = paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(STABLE, encoding="utf-8")
    before = toml.read_bytes()
    toml.write_text(NIGHTLY, encoding="utf-8")

    updater_module.remember_config_before_channel_switch(before)

    assert updater_module._config_before_update() == STABLE
    # Kept until commit() has activated and written the snapshot (#4444).
    assert updater_module._channel_preimage_path().exists()
    updater_module._discard_channel_preimage()
    assert not updater_module._channel_preimage_path().exists()


def test_config_before_update_ignores_a_stale_preimage(tmp_hal0_home: str) -> None:
    toml = paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(NIGHTLY, encoding="utf-8")
    updater_module.remember_config_before_channel_switch(STABLE.encode())
    # Something else rewrote the file after the switch.
    newer = NIGHTLY + "[extra]\nx = 1\n"
    toml.write_text(newer, encoding="utf-8")

    assert updater_module._config_before_update() == newer


def test_restore_runs_off_the_event_loop(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)
    seen: list[int] = []
    real = updater_module._restore_config_snapshot

    def spy(release: str) -> tuple[bool, str | None]:
        seen.append(threading.get_ident())
        return real(release)

    monkeypatch.setattr(updater_module, "_restore_config_snapshot", spy)
    loop_thread: list[int] = []

    async def go() -> None:
        loop_thread.append(threading.get_ident())
        await updater_module.Updater().rollback()

    asyncio.run(go())

    assert seen
    assert seen[0] != loop_thread[0]


def test_units_are_rendered_from_the_restored_config(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)
    monkeypatch.setattr(updater_module, "_is_editable_install", lambda: False)
    read_at_render: list[str] = []

    async def render(job_id: str | None) -> None:
        read_at_render.append(paths.hal0_toml().read_text(encoding="utf-8"))

    monkeypatch.setattr(updater_module, "_rerender_units_after_swap", render)

    _rollback()

    assert read_at_render == [STABLE]


def test_a_failed_restore_still_finishes_the_rollback(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)

    real_mkstemp = updater_module.tempfile.mkstemp

    def boom(*args: Any, **kwargs: Any) -> tuple[int, str]:
        if str(kwargs.get("prefix", "")).startswith(".hal0.toml"):
            raise OSError("no space left")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(updater_module.tempfile, "mkstemp", boom)
    result = _rollback()
    assert result["config_restored"] is False
    assert "no space left" in result["config_note"]
    assert paths.hal0_toml().read_text(encoding="utf-8") == NIGHTLY
    assert updater_module._previous_record().read_text(encoding="utf-8") == str(new)


def test_a_failing_config_lock_still_finishes_the_rollback(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _setup_rollback(tmp_hal0_home, monkeypatch)
    _write_snapshot(old, STABLE)

    def locked() -> None:
        raise PermissionError("lock file is not writable")

    monkeypatch.setattr(updater_module, "hal0_config_file_lock", locked)
    result = _rollback()
    assert result["config_restored"] is False
    assert "lock file" in result["config_note"]
    assert updater_module._previous_record().read_text(encoding="utf-8") == str(new)


def test_a_relative_release_in_the_snapshot_matches_the_resolved_one(
    tmp_hal0_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _new = _setup_rollback(tmp_hal0_home, monkeypatch)
    relative = os.path.relpath(old, updater_module._current_symlink().parent)
    assert not os.path.isabs(relative)
    _write_snapshot(Path(relative), STABLE)

    assert _rollback()["config_restored"] is True
    assert paths.hal0_toml().read_text(encoding="utf-8") == STABLE
