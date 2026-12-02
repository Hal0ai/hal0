"""#3512: stale health_ok=false must not survive READY/IDLE/SERVING recovery.

A confirmed /health failure stamps ``extra.health_ok=false``. Later transitions
used to carry that false forward, so Prometheus kept ``hal0_slot_up=0`` while
the FSM said idle/ready/serving. The READY/IDLE/SERVING owner in
``_transition`` refreshes the verdict; #791's fold-in on an explicit false
stays.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from hal0.slots.manager import SlotManager
from hal0.slots.metrics import render_slot_metrics
from hal0.slots.state import SlotState
from hal0.upstreams.registry import UpstreamRegistry

from .conftest import FakeContainerProvider


async def _ready_with_stale_false(sm: SlotManager) -> None:
    """Land the slot in READY carrying a stale health_ok=false."""
    await sm.load("chat")
    assert sm._current_state("chat") is SlotState.READY
    # Simulate a prior fail-watcher stamp that outlived recovery: force the
    # false onto the record without going through ERROR (the recovery paths
    # under test are soft demotion / serving / idempotent READY refresh).
    rec = sm._states[sm._key("chat")]
    rec.extra["health_ok"] = False
    assert rec.extra.get("health_ok") is False


async def test_ready_to_idle_demotion_refreshes_stale_health_ok(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """Reaper soft demotion READY → IDLE must clear a stale false (#3512)."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _ready_with_stale_false(sm)

    await sm._transition("chat", SlotState.IDLE, message="idle for 300s")

    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.IDLE
    assert rec.extra.get("health_ok") is True
    body = render_slot_metrics(
        [SimpleNamespace(name="chat", state=rec.state, metadata=dict(rec.extra))]
    )
    assert 'hal0_slot_up{slot="chat"} 1' in body
    assert "hal0_slots_ready_total 1" in body


async def test_serving_enter_refreshes_stale_health_ok(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """IDLE/READY → SERVING must not keep a stale false for the serve (#3512)."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _ready_with_stale_false(sm)

    await sm._transition("chat", SlotState.SERVING)

    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.SERVING
    assert rec.extra.get("health_ok") is True


async def test_serving_exit_to_ready_refreshes_stale_health_ok(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """SERVING → READY refresh is the same owner (#3512)."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    await sm._transition("chat", SlotState.SERVING)
    # Plant the stale false mid-serve (as if a concurrent path wrote it).
    sm._states[sm._key("chat")].extra["health_ok"] = False

    await sm._transition("chat", SlotState.READY)

    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.READY
    assert rec.extra.get("health_ok") is True


async def test_load_completion_refreshes_stale_health_ok_without_explicit_flag(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """load()'s READY transition does not pass health_ok; the owner supplies it."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    # Park an ERROR with health_ok=false (fail-watcher shape), then recover
    # via a full reload so the success path hits _transition(READY) with no
    # health_ok in extra.
    await sm._transition(
        "chat",
        SlotState.ERROR,
        message="model server failed /health probe",
        extra={"health_ok": False},
        force=True,
    )
    assert sm._states[sm._key("chat")].extra.get("health_ok") is False

    slot = await sm.load("chat")

    assert slot.state is SlotState.READY
    rec = sm._states[sm._key("chat")]
    assert rec.extra.get("health_ok") is True


async def test_caller_supplied_false_still_wins_on_warming(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """Adoption / timed-out load may stamp health_ok=False into WARMING; keep it."""
    sm = SlotManager()
    await sm._transition("chat", SlotState.OFFLINE, force=True)
    await sm._transition(
        "chat",
        SlotState.WARMING,
        force=True,
        extra={"health_ok": False},
    )
    rec = sm._states[sm._key("chat")]
    assert rec.extra.get("health_ok") is False


async def test_metrics_still_force_down_on_explicit_false() -> None:
    """#791 fold-in is unchanged: explicit false on a ready-looking slot → up=0."""
    slot = SimpleNamespace(name="utility", state=SlotState.IDLE, metadata={"health_ok": False})
    body = render_slot_metrics([slot])
    assert 'hal0_slot_up{slot="utility"} 0' in body
    assert "hal0_slots_ready_total 0" in body


async def test_absent_health_ok_stays_absent_on_ready(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """READY alone must not invent health_ok=True (NPU trio shadow shape)."""
    sm = SlotManager()
    await sm._transition(
        "chat",
        SlotState.READY,
        model_id="m",
        port=8081,
        force=True,
    )
    assert "health_ok" not in sm._states[sm._key("chat")].extra


async def test_boot_reconcile_refreshes_persisted_stale_false(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """Already-dispatchable + active unit at reconcile refreshes a stale false."""
    reg = UpstreamRegistry()
    sm = SlotManager(upstreams_registry=reg)
    await sm.load("chat")
    # Simulate state.json re-hydrated after an api restart with the stale
    # verdict still on the record (reconcile does not re-transition unless
    # it notices the contradiction).
    sm._states[sm._key("chat")].extra["health_ok"] = False

    restored = await sm.reconcile_container_upstreams()

    assert "chat" in restored
    rec = sm._states[sm._key("chat")]
    assert rec.extra.get("health_ok") is True
