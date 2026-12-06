"""``hal0 update --rollback`` puts back the hal0.toml the update replaced (#4442)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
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
