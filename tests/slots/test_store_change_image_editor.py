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
