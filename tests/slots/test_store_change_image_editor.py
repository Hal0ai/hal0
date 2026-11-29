"""The image editor does not start while the model store is being changed (#3987).

The editor writes under ``<store>/comfyui`` and mounts folders from it. A store change
moves that tree and only starts while the editor is stopped; a load of the editor's slot
that comes in during the change is refused, also one that queued for the slot's lock
before the change claimed the store.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hal0.errors import Conflict
from hal0.providers.comfyui import ComfyUIProvider
from hal0.registry import model_store
from hal0.slots._cfg_helpers import is_image_editor_cfg
from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotState
from tests.slots.conftest import FakeContainerProvider


@pytest.fixture(autouse=True)
def _comfyui_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """ComfyUI's readiness wait polls ``/system_stats`` on the slot port; no server is behind it."""

    async def ready(self: ComfyUIProvider, port: int) -> None:
        return None

    monkeypatch.setattr(ComfyUIProvider, "wait_ready", ready)


def _write_img_slot(slot_root: Path) -> None:
    (slot_root / "img.toml").write_text(
        "\n".join(
            [
                'name = "img"',
                'type = "image"',
                'provider = "comfyui"',
                'device = "gpu-rocm"',
                "port = 8188",
                "[model]",
                'default = "sdxl-lightning"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def _manager() -> SlotManager:
    async def no_pull(_model_id: str) -> None:
        return None

    return SlotManager(pull_runner=no_pull, model_cache_check=lambda _mid: True)


async def test_the_image_editor_does_not_load_during_a_store_change(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    _write_img_slot(slot_root)
    sm = _manager()
    model_store.begin_store_change(source="/srv/old-store", target="/srv/new-store")

    with pytest.raises(Conflict) as refused:
        await asyncio.wait_for(sm.load("img"), timeout=5.0)

    assert refused.value.code == "models.store_migration_running"
    assert container_stub.load_calls == []
    assert (await sm.status("img")).state == SlotState.OFFLINE

    model_store.end_store_change()
    snap = await asyncio.wait_for(sm.load("img"), timeout=5.0)
    assert snap.state == SlotState.READY


async def test_other_slots_still_load_during_a_store_change(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = _manager()
    model_store.begin_store_change(source="/srv/old-store", target="/srv/new-store")

    snap = await asyncio.wait_for(sm.load("chat"), timeout=5.0)

    assert snap.state == SlotState.READY


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        ({"type": "image"}, True),
        ({"provider": "comfyui"}, True),
        ({"profile": "comfyui"}, True),
        ({"slot": {"provider": "comfyui"}}, True),
        ({"slot": {"type": "image"}}, True),
        ({"type": "llm", "provider": "llama-server"}, False),
        ({}, False),
    ],
)
def test_the_image_editor_is_recognised_in_either_config_shape(
    cfg: dict[str, object], expected: bool
) -> None:
    assert is_image_editor_cfg(cfg) is expected


async def test_a_store_move_does_not_start_while_an_editor_load_is_on_its_way(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between its check and ``starting`` the editor's slot still reads ``offline``.

    The load holds the store over that stretch, so a move asked for meanwhile
    gets 409 ``models.store_busy`` naming it, and runs once the editor is
    unloaded again.
    """
    import httpx

    from hal0.api import create_app
    from hal0.config import paths as cfg_paths

    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)
    _write_img_slot(slot_root)
    store = cfg_paths.models_dir()
    (store / "Model").mkdir(parents=True, exist_ok=True)
    (store / "Model" / "x.gguf").write_bytes(b"x" * 1024)
    target = tmp_path / "new-store"
    target.mkdir()
    sm = _manager()
    entered = asyncio.Event()
    release = asyncio.Event()
    real_guard = sm._guard_fabric_clock

    async def held_guard(slot_name: str, cfg: dict[str, object]) -> object:
        entered.set()
        await asyncio.wait_for(release.wait(), 5.0)
        return await real_guard(slot_name, cfg)

    monkeypatch.setattr(sm, "_guard_fabric_clock", held_guard)
    app = create_app()
    app.state.slot_manager = sm
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        load = asyncio.create_task(sm.load("img"))
        try:
            await asyncio.wait_for(entered.wait(), 5.0)
            assert (await sm.status("img")).state == SlotState.OFFLINE
            refused = await asyncio.wait_for(
                client.post(
                    "/api/settings/models/store", json={"path": str(target), "migrate": True}
                ),
                5.0,
            )
        finally:
            release.set()
        loaded = await asyncio.wait_for(load, 5.0)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "models.store_busy"
    assert refused.json()["error"]["details"]["writers"] == ["image editor load img"]
    assert (store / "Model" / "x.gguf").exists()
    assert loaded.state == SlotState.READY
    assert dict(model_store._STORE_WRITERS) == {}


def test_a_renamed_profile_that_runs_comfyui_is_the_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clone profile of another name carrying the ComfyUI runner, with no ``type = image``."""
    import hal0.slots.config_write as config_write

    monkeypatch.setattr(
        config_write,
        "_cfg_effective_provider",
        lambda cfg: "comfyui" if cfg.get("profile") == "my-comfy" else "llama-server",
    )
    assert is_image_editor_cfg({"profile": "my-comfy"}) is True
    assert is_image_editor_cfg({"profile": "my-llama"}) is False


async def test_a_store_move_does_not_start_while_a_ready_editor_is_reconverged(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ready editor whose config drifted is torn down and started again inside the load.

    Between the teardown to ``offline`` and ``starting`` the load holds the
    store too, so a move asked for meanwhile gets 409 ``models.store_busy``.
    """
    import httpx

    from hal0.api import create_app
    from hal0.config import paths as cfg_paths

    monkeypatch.setattr("hal0.templates.seed_chat_templates", lambda: None)
    _write_img_slot(slot_root)
    store = cfg_paths.models_dir()
    (store / "Model").mkdir(parents=True, exist_ok=True)
    (store / "Model" / "x.gguf").write_bytes(b"x" * 1024)
    target = tmp_path / "new-store"
    target.mkdir()
    sm = _manager()
    assert (await asyncio.wait_for(sm.load("img"), 5.0)).state == SlotState.READY

    async def drifted(slot_name: str, cfg: dict[str, object]) -> bool:
        return True

    monkeypatch.setattr(sm, "_should_converge", drifted)
    entered = asyncio.Event()
    release = asyncio.Event()
    real_guard = sm._guard_fabric_clock

    async def held_guard(slot_name: str, cfg: dict[str, object]) -> object:
        entered.set()
        await asyncio.wait_for(release.wait(), 5.0)
        return await real_guard(slot_name, cfg)

    monkeypatch.setattr(sm, "_guard_fabric_clock", held_guard)
    app = create_app()
    app.state.slot_manager = sm
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        load = asyncio.create_task(sm.load("img"))
        try:
            await asyncio.wait_for(entered.wait(), 5.0)
            assert (await sm.status("img")).state == SlotState.OFFLINE
            refused = await asyncio.wait_for(
                client.post(
                    "/api/settings/models/store", json={"path": str(target), "migrate": True}
                ),
                5.0,
            )
        finally:
            release.set()
        await asyncio.wait_for(load, 5.0)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["details"]["writers"] == ["image editor load img"]
    assert (store / "Model" / "x.gguf").exists()
    assert dict(model_store._STORE_WRITERS) == {}


@pytest.mark.parametrize("step", ["_resolve_model_info", "_check_load", "_guard_fabric_clock"])
@pytest.mark.parametrize("how", ["raises", "cancelled"])
async def test_the_editor_hold_is_released_however_the_load_ends(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    how: str,
) -> None:
    _write_img_slot(slot_root)
    sm = _manager()
    seen: dict[str, object] = {}

    async def fails(*_args: object, **_kwargs: object) -> object:
        seen["writers"] = dict(model_store._STORE_WRITERS)
        if how == "cancelled":
            raise asyncio.CancelledError()
        raise RuntimeError(f"{step} failed")

    monkeypatch.setattr(sm, step, fails)
    expected = asyncio.CancelledError if how == "cancelled" else RuntimeError
    with pytest.raises(expected):
        await asyncio.wait_for(sm.load("img"), 5.0)

    assert seen["writers"] == {"image editor load img": 1}
    assert dict(model_store._STORE_WRITERS) == {}


async def test_the_moves_unit_probe_raises_when_it_cannot_tell(
    slot_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status probe reads a failed ``is-active`` as "not running"; the move's probe raises."""
    import subprocess

    from hal0.providers import container

    _write_img_slot(slot_root)
    sm = _manager()

    def no_answer(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(args), 1, stdout="", stderr="Failed to connect to bus"
        )

    monkeypatch.setattr(
        container.ContainerProvider, "_run", lambda self, *a, **kw: no_answer(*a, **kw)
    )
    assert await sm._is_active("img") is False  # the status probe, unchanged
    with pytest.raises(RuntimeError, match="gave no state"):
        await sm.unit_is_active("img")

    def inactive(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 3, stdout="inactive\n", stderr="")

    monkeypatch.setattr(
        container.ContainerProvider, "_run", lambda self, *a, **kw: inactive(*a, **kw)
    )
    assert await sm.unit_is_active("img") is False


@pytest.mark.parametrize(
    ("stdout", "running"),
    [
        ("activating\n", True),
        ("deactivating\n", True),
        ("reloading\n", True),
        ("maintenance\n", True),
        ("failed\n", False),
    ],
)
async def test_the_moves_unit_probe_reads_each_state_word(
    slot_root: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, running: bool
) -> None:
    """A unit on its way up or down still runs: only ``inactive`` and ``failed`` are stopped."""
    import subprocess

    from hal0.providers import container

    _write_img_slot(slot_root)
    sm = _manager()

    def answer(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 0 if running else 3, stdout=stdout)

    monkeypatch.setattr(container.ContainerProvider, "_run", lambda self, *a, **kw: answer(*a))
    assert await sm.unit_is_active("img") is running


async def test_the_moves_unit_probe_raises_on_unknown_and_on_a_timeout(
    slot_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither is an answer: ``unknown`` comes from no systemd hal0 runs on, a timeout from none."""
    import subprocess

    from hal0.providers import container

    _write_img_slot(slot_root)
    sm = _manager()

    def unknown(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 3, stdout="unknown\n")

    monkeypatch.setattr(container.ContainerProvider, "_run", lambda self, *a, **kw: unknown(*a))
    with pytest.raises(RuntimeError, match="unknown"):
        await sm.unit_is_active("img")

    def wedged(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(list(args), kwargs.get("timeout") or 1.0)

    monkeypatch.setattr(
        container.ContainerProvider, "_run", lambda self, *a, **kw: wedged(*a, **kw)
    )
    with pytest.raises(subprocess.TimeoutExpired):
        await sm.unit_is_active("img")


async def test_a_move_that_lands_between_the_converge_and_the_loads_check_wins_cleanly(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The move claims while the reconverged editor is offline and holds nothing yet.

    The claim succeeds (no writer holds the store), the load's check then sees
    the change and refuses with ``store_migration_running``, and the slot is
    left offline, holding nothing.
    """
    import hal0.slots.manager as manager_mod

    _write_img_slot(slot_root)
    sm = _manager()
    assert (await asyncio.wait_for(sm.load("img"), 5.0)).state == SlotState.READY

    async def drifted(slot_name: str, cfg: dict[str, object]) -> bool:
        return True

    monkeypatch.setattr(sm, "_should_converge", drifted)
    looked = 0
    claimed: dict[str, object] = {}
    real_by_config = manager_mod.image_editor_by_config

    def by_config(cfg: dict[str, object]) -> bool:
        # A ready slot's load first looks after the converge's offline
        # transition: the move claims there, before the load's check and hold.
        nonlocal looked
        looked += 1
        if looked == 1:
            assert sm._current_state("img") == SlotState.OFFLINE
            claimed["writers"] = dict(model_store._STORE_WRITERS)
            model_store.begin_store_change(source="/srv/old-store", target="/srv/new-store")
        return real_by_config(cfg)

    monkeypatch.setattr(manager_mod, "image_editor_by_config", by_config)
    try:
        with pytest.raises(Conflict) as refused:
            await asyncio.wait_for(sm.load("img"), 5.0)
        assert refused.value.code == "models.store_migration_running"
        assert claimed["writers"] == {}
        assert (await sm.status("img")).state == SlotState.OFFLINE
        assert dict(model_store._STORE_WRITERS) == {}
    finally:
        model_store.end_store_change()
