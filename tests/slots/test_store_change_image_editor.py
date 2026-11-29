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
