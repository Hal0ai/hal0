"""A model store move carries the FLM (NPU) store when it lies below the store (#4174).

The installer puts ``[models].flm_store`` at ``<store>/flm/models``. A move of the
store moved those files with the rest, but rewrote ``[models].store`` only, so
the NPU slot went on mounting the old place, re-created empty. The switch now
rewrites ``flm_store`` in the same write and points flm's host cache link at the
new place; an FLM store elsewhere is left alone; a move does not start while an
NPU slot uses an FLM store it would carry.
"""

from __future__ import annotations

import asyncio
import os
import tomllib
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from hal0.api import create_app
from hal0.config import paths as cfg_paths
from hal0.registry.model import Model
from hal0.registry.store import ModelRegistry
from hal0.slots.state import SlotState

_STORE = "/api/settings/models/store"
_BOUND_S = 5.0
_BUSY = "models.store_busy"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAL0_FLM_MODELS_DIR", raising=False)
    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)
    # The ownership walk asks whether uid 1000 (the FLM container) can write
    # what the test wrote, which depends on the account the tests run as. The
    # warning it drives has its own test below; everywhere else it is quiet.
    monkeypatch.setattr(
        "hal0.providers.flm._folders_the_container_cannot_write", lambda store: (0, 0)
    )


class _Slots:
    """A slot manager double: slot configs, their states, and the strict unit probe."""

    def __init__(
        self,
        configs: Iterable[dict[str, Any]],
        states: dict[str, SlotState],
        *,
        unit_active: bool = False,
        unit_raises: bool = False,
    ) -> None:
        self._configs = list(configs)
        self._states = states
        self._unit_active = unit_active
        self._unit_raises = unit_raises

    async def iter_configs_detailed(self) -> tuple[list[dict[str, Any]], list[str]]:
        return list(self._configs), []

    async def list(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=n, state=s) for n, s in self._states.items()]

    async def unit_is_active(self, name: str) -> bool:
        if self._unit_raises:
            raise RuntimeError("systemd reports its unit state as unknown")
        return self._unit_active


def _asgi_client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _models() -> dict[str, Any]:
    return tomllib.loads(cfg_paths.hal0_toml().read_text(encoding="utf-8")).get("models", {})


def _write_models(**keys: str) -> None:
    toml = cfg_paths.hal0_toml()
    toml.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f'{key} = "{value}"\n' for key, value in keys.items())
    toml.write_text(f"[models]\n{body}", encoding="utf-8")


def _flm_folder(flm: Path, name: str = "qwen3-0.6b-npu") -> Path:
    folder = flm / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "model.q4nx").write_bytes(b"FLM" + b"\0" * 1024)
    return folder


def _gguf(store: Path) -> Path:
    model = store / "Model" / "x.gguf"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(b"GGUF" + b"\0" * 1024)
    return model


def _cache_link(target: Path) -> Path:
    link = Path(cfg_paths.default_flm_models_dir())
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def _app(slots: _Slots | None = None) -> Any:
    app = create_app()
    app.state.slot_manager = slots or _Slots([], {})
    return app


async def _move(app: Any, target: Path) -> httpx.Response:
    target.mkdir(parents=True, exist_ok=True)  # the route moves into an existing directory
    async with _asgi_client(app) as client:
        return await asyncio.wait_for(
            client.post(_STORE, json={"path": str(target), "migrate": True}), _BOUND_S
        )


def _co_located(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """``(old store, flm store, model folder, cache link)``: the installer's layout."""
    old = cfg_paths.models_dir()
    flm = old / "flm" / "models"
    folder = _flm_folder(flm)
    _write_models(flm_store=str(flm))
    return old, flm, folder, _cache_link(flm)


@pytest.mark.asyncio
async def test_a_co_located_flm_store_moves_and_its_key_and_link_follow(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old, flm, folder, link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    app = _app()

    r = await _move(app, target)

    assert r.status_code == 200, r.text
    new_flm = target / "flm" / "models"
    assert _models()["store"] == str(target)
    assert _models()["flm_store"] == str(new_flm)
    assert (new_flm / folder.name / "model.q4nx").is_file()
    assert not (old / "flm").exists()
    assert os.readlink(link) == str(new_flm)
    assert r.json()["flm_store"] == {
        "state": "moved",
        "from": str(flm),
        "to": str(new_flm),
        "link": {"link": "repointed", "target": str(new_flm)},
    }
    async with _asgi_client(app) as client:
        last = (await client.get(_STORE)).json()["last_change"]
    assert last["flm_store"]["state"] == "moved"
    assert last["flm_store"]["to"] == str(new_flm)


@pytest.mark.asyncio
async def test_an_flm_store_deeper_below_the_store_moves_too(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old = cfg_paths.models_dir()
    flm = old / "npu" / "weights" / "flm"
    folder = _flm_folder(flm)
    _write_models(flm_store=str(flm))
    target = tmp_path / "new-store"

    r = await _move(_app(), target)

    assert r.status_code == 200, r.text
    new_flm = target / "npu" / "weights" / "flm"
    assert _models()["flm_store"] == str(new_flm)
    assert (new_flm / folder.name).is_dir()
    assert r.json()["flm_store"]["state"] == "moved"


@pytest.mark.asyncio
async def test_an_flm_store_outside_the_store_is_left_alone(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _gguf(cfg_paths.models_dir())
    flm = tmp_path / "elsewhere" / "flm"
    folder = _flm_folder(flm)
    _write_models(flm_store=str(flm))
    link = _cache_link(flm)

    r = await _move(_app(), tmp_path / "new-store")

    assert r.status_code == 200, r.text
    assert _models()["flm_store"] == str(flm)
    assert (folder / "model.q4nx").is_file()
    assert os.readlink(link) == str(flm)
    assert r.json()["flm_store"] == {
        "state": "left_alone",
        "from": str(flm),
        "reason": "outside_the_store",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("inside", [False, True])
async def test_an_flm_store_the_environment_names_is_never_moved(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inside: bool
) -> None:
    """HAL0_FLM_MODELS_DIR wins over the key, and hal0 cannot rewrite it."""
    old = cfg_paths.models_dir()
    model = _gguf(old)
    env_flm = old / "flm" / "models" if inside else tmp_path / "env-flm"
    folder = _flm_folder(env_flm)
    monkeypatch.setenv("HAL0_FLM_MODELS_DIR", str(env_flm))

    r = await _move(_app(), tmp_path / "new-store")

    assert (folder / "model.q4nx").is_file()
    if inside:
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "models.flm_store_pinned"
        assert model.is_file()
    else:
        assert r.status_code == 200, r.text
        assert r.json()["flm_store"] == {
            "state": "left_alone",
            "from": str(env_flm),
            "reason": "environment",
        }


@pytest.mark.asyncio
async def test_an_unset_flm_store_is_reported_as_not_in_the_store(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _gguf(cfg_paths.models_dir())
    _write_models()

    r = await _move(_app(), tmp_path / "new-store")

    assert r.status_code == 200, r.text
    assert r.json()["flm_store"] == {
        "state": "not_in_store",
        "from": cfg_paths.default_flm_models_dir(),
    }


@pytest.mark.asyncio
async def test_a_cache_link_to_another_place_is_left(tmp_hal0_home: str, tmp_path: Path) -> None:
    old = cfg_paths.models_dir()
    flm = old / "flm" / "models"
    _flm_folder(flm)
    _write_models(flm_store=str(flm))
    theirs = tmp_path / "operator-flm"
    theirs.mkdir()
    link = _cache_link(theirs)
    target = tmp_path / "new-store"

    r = await _move(_app(), target)

    assert r.status_code == 200, r.text
    assert _models()["flm_store"] == str(target / "flm" / "models")
    assert os.readlink(link) == str(theirs)
    assert r.json()["flm_store"]["link"] == {"link": "points_elsewhere", "target": str(theirs)}


def test_the_link_is_not_repointed_past_model_folders_the_new_store_lacks(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """The rule of every re-point: a link that would hide model folders is left and named."""
    from hal0.providers.flm import repoint_flm_link_after_store_move

    old = tmp_path / "old-flm"
    _flm_folder(old, "only-here")
    new = tmp_path / "new-flm"
    _flm_folder(new, "another")
    link = _cache_link(old)

    out = repoint_flm_link_after_store_move(str(old), str(new))

    assert out["link"] == "left"
    assert "only-here" in out["reason"]
    assert os.readlink(link) == str(old)


def test_the_link_follows_when_the_old_place_holds_only_the_same_folders(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """An old copy a move could not remove hides nothing the new store lacks."""
    from hal0.providers.flm import repoint_flm_link_after_store_move

    old, new = tmp_path / "old-flm", tmp_path / "new-flm"
    _flm_folder(old, "same")
    _flm_folder(new, "same")
    link = _cache_link(old)

    out = repoint_flm_link_after_store_move(str(old), str(new))

    assert out == {"link": "repointed", "target": str(new)}
    assert os.readlink(link) == str(new)


@pytest.mark.parametrize("old_copy_left", [False, True])
def test_a_link_made_through_an_alias_of_the_old_store_follows(
    tmp_hal0_home: str, tmp_path: Path, old_copy_left: bool
) -> None:
    """#4294: a cache link written through a directory link that leads to the
    old store is a link to the old store, and follows the move: when the old
    place is gone, and when it still holds a copy of what moved."""
    from hal0.providers.flm import repoint_flm_link_after_store_move

    disk = tmp_path / "old-disk"
    old = disk / "flm" / "models"
    alias = tmp_path / "alias"
    disk.mkdir()
    alias.symlink_to(disk, target_is_directory=True)
    link = _cache_link(alias / "flm" / "models")
    new = tmp_path / "new-flm"
    _flm_folder(new, "moved")
    if old_copy_left:
        _flm_folder(old, "moved")

    out = repoint_flm_link_after_store_move(str(old), str(new))

    assert out == {"link": "repointed", "target": str(new)}
    assert os.readlink(link) == str(new)


def test_a_cache_that_is_no_link_is_left_for_the_next_pull(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    from hal0.providers.flm import repoint_flm_link_after_store_move

    cache = Path(cfg_paths.default_flm_models_dir())
    cache.mkdir(parents=True)

    out = repoint_flm_link_after_store_move(str(tmp_path / "old"), str(tmp_path / "new"))

    assert out == {"link": "not_a_link"}
    assert cache.is_dir() and not cache.is_symlink()


@pytest.mark.asyncio
async def test_a_failed_config_write_leaves_the_store_the_flm_store_and_the_link(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files moved, the write failed: the NPU slot stays off, and the rerun finishes."""
    from hal0.config import loader
    from hal0.registry import model_store

    _old, flm, folder, link = _co_located(tmp_path)
    before = _models()
    target = tmp_path / "new-store"
    new_flm = target / "flm" / "models"
    real_save = loader.Hal0ConfigTxn.save

    def no_space(self: Any, cfg: Any = None) -> Any:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(loader.Hal0ConfigTxn, "save", no_space)

    r = await _move(_app(), target)

    assert r.status_code != 200
    assert "could not persist hal0 config" in r.text
    assert _models() == before
    assert os.readlink(link) == str(flm)
    assert (new_flm / folder.name).is_dir()
    record = model_store.recorded_store_change()
    assert record["state"] == "failed"
    assert record["flm_store"] == {"state": "not_switched", "from": str(flm), "to": str(new_flm)}
    assert model_store.flm_store_moved_away() == {
        "source": str(cfg_paths.models_dir()),
        "target": str(target),
        "from": str(flm),
        "to": str(new_flm),
    }

    monkeypatch.setattr(loader.Hal0ConfigTxn, "save", real_save)
    again = await _move(_app(), target)

    assert again.status_code == 200, again.text
    assert _models()["flm_store"] == str(new_flm)
    assert os.readlink(link) == str(new_flm)
    assert model_store.flm_store_moved_away() is None


@pytest.mark.asyncio
async def test_a_graceful_stop_after_the_flm_folder_moved_keeps_the_npu_slot_off(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop cancels the change's task; its copy thread runs on and finishes the folder."""
    import threading

    from hal0.api.routes import settings
    from hal0.registry import model_store

    old, flm, folder, link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    target.mkdir()
    new_flm = target / "flm" / "models"
    real_migration = settings.execute_migration
    moved, release, finished = threading.Event(), threading.Event(), threading.Event()

    def move_then_hang(plan: Any) -> Any:
        try:
            os.replace(old / "flm", target / "flm")  # as the copy thread moves the entry
            moved.set()
            release.wait(5.0)
            return real_migration(plan)
        finally:
            finished.set()

    monkeypatch.setattr(settings, "execute_migration", move_then_hang)
    async with _asgi_client(_app()) as client:
        request = asyncio.create_task(
            client.post(_STORE, json={"path": str(target), "migrate": True})
        )
        assert await asyncio.wait_for(asyncio.to_thread(moved.wait, 5.0), _BOUND_S)
        # What a stop of hal0-api does to the change: its task is cancelled.
        for task in list(settings._STORE_CHANGES):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, _BOUND_S)
    release.set()
    assert await asyncio.to_thread(finished.wait, 5.0)

    record = model_store.recorded_store_change()
    assert record["state"] == "failed"
    assert record["flm_store"] == {"state": "not_switched", "from": str(flm), "to": str(new_flm)}
    assert _models()["flm_store"] == str(flm)
    found = model_store.flm_store_moved_away()
    assert found is not None
    assert found["to"] == str(new_flm)

    monkeypatch.setattr(settings, "execute_migration", real_migration)
    again = await _move(_app(), target)

    assert again.status_code == 200, again.text
    assert _models()["flm_store"] == str(new_flm)
    assert (new_flm / folder.name).is_dir()
    assert os.readlink(link) == str(new_flm)
    assert model_store.flm_store_moved_away() is None


@pytest.mark.asyncio
async def test_a_kill_after_the_config_write_does_not_lock_the_npu_slot(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killed before the link step and its outcome: the setting already names the new place.

    The record reads ``interrupted``, which alone must not lock the NPU slot.
    Running the same move again re-points the link the kill left on the old
    place, from what the record still names.
    """
    from hal0.api.routes import settings
    from hal0.providers import flm as flm_mod
    from hal0.registry import model_store

    _old, flm, _folder, link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    new_flm = target / "flm" / "models"
    real_record = settings.record_store_change
    real_repoint = flm_mod.repoint_flm_link_after_store_move
    # A kill after the write: no link step, and the outcome never reaches disk.
    monkeypatch.setattr(
        settings,
        "record_store_change",
        lambda record: real_record(record) if record.get("state") == "running" else True,
    )
    monkeypatch.setattr(
        flm_mod, "repoint_flm_link_after_store_move", lambda old, new, **_: {"link": "killed"}
    )

    r = await _move(_app(), target)

    assert r.status_code == 200, r.text
    assert _models()["flm_store"] == str(new_flm)
    assert os.readlink(link) == str(flm)
    assert model_store.recorded_store_change()["state"] == "interrupted"
    assert model_store.flm_store_moved_away() is None

    monkeypatch.setattr(settings, "record_store_change", real_record)
    monkeypatch.setattr(flm_mod, "repoint_flm_link_after_store_move", real_repoint)
    again = await _move(_app(), target)

    assert again.status_code == 200, again.text
    assert again.json()["flm_store"] == {
        "state": "moved",
        "from": str(flm),
        "to": str(new_flm),
        "link": {"link": "repointed", "target": str(new_flm)},
    }
    assert os.readlink(link) == str(new_flm)


@pytest.mark.asyncio
async def test_a_stop_after_the_config_write_is_recorded_as_switched(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped during the link step: the record says what the setting says, not "not switched"."""
    import threading

    from hal0.api.routes import settings
    from hal0.providers import flm as flm_mod
    from hal0.registry import model_store

    _old, flm, _folder, link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    new_flm = target / "flm" / "models"
    real_repoint = flm_mod.repoint_flm_link_after_store_move
    entered, release = threading.Event(), threading.Event()

    def hang(old: str, new: str, **_: bool) -> dict[str, str]:
        entered.set()
        release.wait(5.0)
        return {"link": "stopped"}

    monkeypatch.setattr(flm_mod, "repoint_flm_link_after_store_move", hang)
    target.mkdir()
    async with _asgi_client(_app()) as client:
        request = asyncio.create_task(
            client.post(_STORE, json={"path": str(target), "migrate": True})
        )
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 5.0), _BOUND_S)
        for task in list(settings._STORE_CHANGES):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, _BOUND_S)
    release.set()

    record = model_store.recorded_store_change()
    assert record["state"] == "failed"
    assert "after it switched the store" in record["error"]
    assert record["flm_store"] == {"state": "moved", "from": str(flm), "to": str(new_flm)}
    assert _models()["flm_store"] == str(new_flm)
    assert model_store.flm_store_moved_away() is None

    monkeypatch.setattr(flm_mod, "repoint_flm_link_after_store_move", real_repoint)
    again = await _move(_app(), target)

    assert again.status_code == 200, again.text
    assert again.json()["flm_store"]["state"] == "moved"
    assert again.json()["flm_store"]["from"] == str(flm)
    assert os.readlink(link) == str(new_flm)


@pytest.mark.asyncio
async def test_saving_the_same_store_again_reports_nothing_moved_and_walks_nothing(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.providers import flm as flm_mod

    _co_located(tmp_path)
    target = tmp_path / "new-store"
    new_flm = target / "flm" / "models"
    first = await _move(_app(), target)
    assert first.json()["flm_store"]["state"] == "moved"
    walked: list[str] = []
    real_walk = flm_mod._folders_the_container_cannot_write

    def counting_walk(store: str) -> tuple[int, int]:
        walked.append(store)
        return real_walk(store)

    monkeypatch.setattr(flm_mod, "_folders_the_container_cannot_write", counting_walk)

    again = await _move(_app(), target)

    assert again.status_code == 200, again.text
    assert again.json()["flm_store"] == {"state": "unchanged", "from": str(new_flm)}
    assert walked == []


@pytest.mark.asyncio
async def test_an_operators_hand_repair_unlocks_the_npu_slot(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.config import loader
    from hal0.registry import model_store

    _co_located(tmp_path)
    target = tmp_path / "new-store"
    new_flm = target / "flm" / "models"

    def no_space(self: Any, cfg: Any = None) -> Any:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(loader.Hal0ConfigTxn, "save", no_space)
    await _move(_app(), target)
    assert model_store.flm_store_moved_away() is not None

    # The operator sets the key to where the folder went, by hand.
    _write_models(store=str(target), flm_store=str(new_flm))

    assert model_store.flm_store_moved_away() is None


@pytest.mark.asyncio
async def test_a_target_made_beforehand_with_the_old_disk_gone_does_not_lock_the_npu_slot(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change failed before it reached the FLM folder; a pre-made target holds nothing."""
    from hal0.api.routes import settings
    from hal0.registry import model_store

    old, _flm, _folder, _link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    (target / "flm" / "models").mkdir(parents=True)  # made beforehand, empty

    def fails(plan: Any) -> Any:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(settings, "execute_migration", fails)
    r = await _move(_app(), target)
    assert r.status_code != 200
    assert model_store.recorded_store_change()["state"] == "failed"
    os.replace(old / "flm", tmp_path / "unmounted-elsewhere")  # the old disk is not there now

    assert model_store.flm_store_moved_away() is None


@pytest.mark.asyncio
async def test_an_flm_folder_that_stayed_is_reported_and_its_key_kept(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old, flm, folder, link = _co_located(tmp_path)
    _gguf(old)
    target = tmp_path / "new-store"
    clash = target / "flm" / "other"
    clash.mkdir(parents=True)  # the name is taken in the new store: the entry stays

    r = await _move(_app(), target)

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "partial"
    assert r.json()["flm_store"] == {"state": "left_alone", "from": str(flm), "reason": "not_moved"}
    assert _models()["flm_store"] == str(flm)
    assert (folder / "model.q4nx").is_file()
    assert os.readlink(link) == str(flm)


@pytest.mark.asyncio
async def test_an_flm_store_that_is_the_store_itself_stops_a_move(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    old = cfg_paths.models_dir()
    model = _gguf(old)
    _flm_folder(old)
    _write_models(flm_store=str(old))

    r = await _move(_app(), tmp_path / "new-store")

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "models.flm_store_is_the_store"
    assert model.is_file()


@pytest.mark.asyncio
async def test_the_pinned_refusal_names_the_file_the_variable_lives_in(
    tmp_hal0_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = cfg_paths.models_dir()
    _gguf(old)
    pinned = old / "flm" / "models"
    _flm_folder(pinned)
    monkeypatch.setenv("HAL0_FLM_MODELS_DIR", str(pinned))

    r = await _move(_app(), tmp_path / "new-store")

    assert r.status_code == 409, r.text
    message = r.json()["error"]["message"]
    assert str(cfg_paths.api_env()) in message
    assert "restart hal0-api" in message


_NPU_UP = [
    pytest.param(
        _Slots([{"name": "npu", "provider": "flm"}], {"npu": SlotState.READY}),
        ["npu"],
        id="flm-provider-ready",
    ),
    pytest.param(
        _Slots([{"name": "npu", "device": "npu", "type": "llm"}], {"npu": SlotState.STARTING}),
        ["npu"],
        id="npu-device-starting",
    ),
    pytest.param(
        _Slots([{"name": "npu", "provider": "flm"}], {"npu": SlotState.ERROR}),
        ["npu"],
        id="error-may-still-run",
    ),
    pytest.param(
        _Slots([{"name": "npu", "provider": "flm"}], {"npu": SlotState.OFFLINE}, unit_active=True),
        ["npu"],
        id="offline-but-its-unit-runs",
    ),
    pytest.param(
        _Slots([{"name": "npu", "provider": "flm"}], {"npu": SlotState.OFFLINE}, unit_raises=True),
        None,
        id="unit-probe-cannot-tell",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "named"), _NPU_UP)
async def test_a_move_does_not_start_while_an_npu_slot_uses_the_flm_store_it_carries(
    tmp_hal0_home: str, tmp_path: Path, slots: _Slots, named: list[str] | None
) -> None:
    _old, flm, folder, _link = _co_located(tmp_path)

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == _BUSY
    assert r.json()["error"]["details"]["npu_slots"] == named
    assert (folder / "model.q4nx").is_file()
    assert _models()["flm_store"] == str(flm)


@pytest.mark.asyncio
async def test_an_npu_slot_over_an_flm_store_elsewhere_does_not_hold_up_a_move(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _gguf(cfg_paths.models_dir())
    flm = tmp_path / "elsewhere" / "flm"
    _flm_folder(flm)
    _write_models(flm_store=str(flm))
    slots = _Slots([{"name": "npu", "provider": "flm"}], {"npu": SlotState.READY})

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_an_npu_slot_with_its_own_flm_store_elsewhere_does_not_hold_up_a_move(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """#4295: the move carries the shared FLM store, but this slot mounts its own
    ``[_paths].flm_models`` outside the store, so nothing it uses moves."""
    _old, _flm, _folder, _link = _co_located(tmp_path)
    own = tmp_path / "own-flm"
    _flm_folder(own)
    slot = {"name": "npu", "provider": "flm", "_paths": {"flm_models": str(own)}}
    slots = _Slots([slot], {"npu": SlotState.READY})

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 200, r.text
    assert _models()["flm_store"] == str(tmp_path / "new-store" / "flm" / "models")
    assert (own / "qwen3-0.6b-npu").is_dir(), "the slot's own store was left alone"


@pytest.mark.asyncio
async def test_an_npu_slot_whose_own_flm_store_is_the_moving_one_still_holds_up_a_move(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _old, flm, folder, _link = _co_located(tmp_path)
    slot = {"name": "npu", "provider": "flm", "_paths": {"flm_models": str(flm)}}
    slots = _Slots([slot], {"npu": SlotState.READY})

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 409, r.text
    assert r.json()["error"]["details"]["npu_slots"] == ["npu"]
    assert (folder / "model.q4nx").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("through_alias", [False, True])
@pytest.mark.parametrize("shared_inside", [False, True])
async def test_an_npu_slot_with_an_override_inside_the_moving_store_blocks_it(
    tmp_hal0_home: str, tmp_path: Path, through_alias: bool, shared_inside: bool
) -> None:
    old, _flm, _folder, _link = _co_located(tmp_path)
    if not shared_inside:
        shared = tmp_path / "shared-elsewhere"
        _flm_folder(shared)
        _write_models(flm_store=str(shared))
    own = old / "own-flm"
    folder = _flm_folder(own)
    mount = own
    if through_alias:
        mount = tmp_path / "flm-alias"
        mount.symlink_to(own, target_is_directory=True)
    slot = {"name": "npu", "provider": "flm", "_paths": {"flm_models": str(mount)}}
    slots = _Slots([slot], {"npu": SlotState.READY})

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == _BUSY
    assert r.json()["error"]["details"]["npu_slots"] == ["npu"]
    assert (folder / "model.q4nx").is_file()


@pytest.mark.asyncio
async def test_an_xdna_slot_does_not_count_as_an_flm_slot(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    _co_located(tmp_path)
    xdna = {"name": "xd", "device": "npu", "type": "llm", "binary": "xdna"}
    slots = _Slots([xdna], {"xd": SlotState.READY})

    r = await _move(_app(slots), tmp_path / "new-store")

    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_running_a_cut_off_move_again_rewrites_the_flm_store(
    tmp_hal0_home: str, tmp_path: Path
) -> None:
    """A stopped run had already moved the FLM folder; the rerun moves the rest and switches."""
    old, _flm, folder, link = _co_located(tmp_path)
    _gguf(old)
    target = tmp_path / "new-store"
    target.mkdir()
    os.replace(old / "flm", target / "flm")  # what the stopped run had moved

    r = await _move(_app(), target)

    assert r.status_code == 200, r.text
    new_flm = target / "flm" / "models"
    assert _models()["flm_store"] == str(new_flm)
    assert (new_flm / folder.name).is_dir()
    assert os.readlink(link) == str(new_flm)
    assert r.json()["flm_store"]["state"] == "moved"


def test_the_registry_flm_rows_follow_the_rewritten_key(tmp_hal0_home: str, tmp_path: Path) -> None:
    """#4191 re-points the rows below the old store; they land under the new flm_store."""
    _old, _flm, folder, _link = _co_located(tmp_path)
    target = tmp_path / "new-store"
    target.mkdir()
    with TestClient(create_app()) as client:
        ModelRegistry().add(
            Model(
                id="qwen3:0.6b",
                name="qwen3:0.6b",
                path=str(folder),
                provider="flm",
                metadata={"runtime": "flm"},
            )
        )
        r = client.post(_STORE, json={"path": str(target), "migrate": True})

    assert r.status_code == 200, r.text
    assert ModelRegistry().get("qwen3:0.6b").path == os.path.join(
        _models()["flm_store"], folder.name
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocked", "warned"), [((3, 0), True), ((0, 1), True), ((0, 0), False)])
async def test_a_moved_flm_store_the_container_cannot_write_names_the_repair(
    monkeypatch: pytest.MonkeyPatch, blocked: tuple[int, int], warned: bool
) -> None:
    """hal0-api cannot hand copied folders to the FLM container's account; it says who can.

    Checked whenever the FLM store ended up moved, also by a rerun that only
    finishes a copy a stopped run began across filesystems.
    """
    from hal0.api.routes import settings
    from hal0.providers import flm as flm_mod

    monkeypatch.setattr(
        flm_mod,
        "repoint_flm_link_after_store_move",
        lambda old, new, **_: {"link": "repointed", "target": new},
    )
    monkeypatch.setattr(flm_mod, "_folders_the_container_cannot_write", lambda store: blocked)
    reply: dict[str, Any] = {}

    await settings._follow_moved_flm_store("/t/flm/models", reply, old_store="/s/flm/models")

    assert reply["link"] == {"link": "repointed", "target": "/t/flm/models"}
    if warned:
        assert "sudo hal0 doctor perms --fix" in reply["warning"]
    else:
        assert "warning" not in reply
