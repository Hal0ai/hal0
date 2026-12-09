"""#4605: after an api restart a meant-to-be-up slot that is offline comes back;
one whose unit is already live is adopted, not restarted."""

from __future__ import annotations

from typing import Any

import pytest

from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotState


@pytest.fixture
def slot_manager(container_stub: Any) -> SlotManager:
    return SlotManager(preload_evict_headroom_mb=0.0)


class _Slot:
    def __init__(self, state: SlotState) -> None:
        self.state = state


def _spy(
    sm: SlotManager, monkeypatch: pytest.MonkeyPatch, states: dict[str, SlotState]
) -> list[str]:
    loads: list[str] = []

    async def cfgs() -> list[dict[str, Any]]:
        return [
            {"name": n, "autoload": a, "pinned": p, "model": {"default": "m"}}
            for n, a, p in (("memory", True, False), ("lazy", False, False), ("agent", True, True))
        ]

    async def status(name: str) -> _Slot:
        return _Slot(states[name])

    async def load(name: str, *a: Any, **k: Any) -> None:
        loads.append(name)

    monkeypatch.setattr(sm, "iter_configs", cfgs)
    monkeypatch.setattr(sm, "status", status)
    monkeypatch.setattr(sm, "load", load)
    monkeypatch.setattr(sm, "_readmit_blocked_by_arbiter", lambda _n: False)
    return loads


@pytest.mark.asyncio
async def test_an_offline_autoload_slot_is_loaded(
    slot_manager: SlotManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    loads = _spy(
        slot_manager,
        monkeypatch,
        {"memory": SlotState.OFFLINE, "lazy": SlotState.OFFLINE, "agent": SlotState.OFFLINE},
    )
    restored = await slot_manager.restore_meant_to_be_up_slots()
    assert sorted(loads) == ["agent", "memory"]  # `lazy` is not meant to be up
    assert sorted(restored) == ["agent", "memory"]


@pytest.mark.asyncio
async def test_a_running_slot_is_adopted_not_restarted(
    slot_manager: SlotManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    loads = _spy(
        slot_manager,
        monkeypatch,
        {"memory": SlotState.READY, "lazy": SlotState.OFFLINE, "agent": SlotState.ERROR},
    )
    assert await slot_manager.restore_meant_to_be_up_slots() == ()
    assert loads == []


@pytest.mark.asyncio
async def test_one_failing_load_does_not_stop_the_pass(
    slot_manager: SlotManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    loads = _spy(
        slot_manager,
        monkeypatch,
        {"memory": SlotState.OFFLINE, "lazy": SlotState.OFFLINE, "agent": SlotState.OFFLINE},
    )

    async def load(name: str, *a: Any, **k: Any) -> None:
        loads.append(name)
        if name == "memory":
            raise RuntimeError("no room")

    monkeypatch.setattr(slot_manager, "load", load)
    restored = await slot_manager.restore_meant_to_be_up_slots()
    assert sorted(loads) == ["agent", "memory"]
    assert restored == ("agent",)
