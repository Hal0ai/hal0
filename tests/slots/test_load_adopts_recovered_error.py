"""#4086: ``load()`` adopts an ERROR slot whose engine has recovered instead of stopping it.

Two refused ``/health`` probes in a row stamp a live slot ERROR (the
fail-watcher's health strikes), whether or not it is serving requests. The
next request's lazy ``load()`` used to terminate the unit and start it again,
even when the engine was answering by then, cutting off its requests in
flight. Now a slot whose unit is active and whose ``/health`` answers a strict
probe is adopted back to READY with nothing stopped or spawned. A dead unit, a
silent engine, a swap to another model, a TOML that moved under the unit, the
stall ceiling, a failed output-sanity verdict and the crash-loop breaker all
keep their old handling.

The fail-watcher half of the decision ("one successful probe clears the
strikes") is pinned here too.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

import pytest

from hal0.slots import manager as mgr_mod
from hal0.slots import watchdog as wd_mod
from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotCrashLooping, SlotNotReady, SlotState
from hal0.upstreams.registry import UpstreamRegistry

from .conftest import FakeContainerProvider


@pytest.fixture(autouse=True)
def _fast_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wd_mod, "_FAIL_WATCH_INTERVAL_S", 0.05)
    # Keep the adopted-WARMING promotion poll out of these tests.
    monkeypatch.setattr(mgr_mod, "_ADOPTED_WARMING_POLL_INTERVAL_S", 3600.0)


async def _wait_for(sm: SlotManager, target: SlotState, timeout_s: float = 5.0) -> SlotState:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        rec = sm._states.get(sm._key("chat"))
        if rec is not None and rec.state is target:
            return rec.state
        await asyncio.sleep(0.02)
    rec = sm._states.get(sm._key("chat"))
    return rec.state if rec is not None else SlotState.OFFLINE


async def _strike_into_error(sm: SlotManager, stub: FakeContainerProvider) -> None:
    """Load the slot, then fail /health until the watcher stamps ERROR."""
    await sm.load("chat")
    assert sm._current_state("chat") is SlotState.READY
    stub.healthy = False
    assert await _wait_for(sm, SlotState.ERROR) is SlotState.ERROR
    assert "chat" in stub.active, "the unit stayed up: only /health failed"
    stub.unload_calls.clear()
    stub.load_calls.clear()


async def test_a_recovered_engine_is_adopted_not_terminated(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    reg = UpstreamRegistry()
    sm = SlotManager(upstreams_registry=reg)
    await _strike_into_error(sm, container_stub)

    container_stub.healthy = True  # the engine answers again a moment later
    slot = await sm.load("chat")

    assert slot.state is SlotState.READY
    assert container_stub.unload_calls == [], "the serving engine must not be stopped"
    assert container_stub.load_calls == [], "and nothing is re-spawned"
    assert "chat" in container_stub.active
    rec = sm._states[sm._key("chat")]
    assert rec.extra.get("health_ok") is True
    assert reg.get("chat") is not None


async def test_an_engine_still_failing_is_torn_down_as_before(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)

    # Still refusing when the next load comes; the stub answers again once
    # re-spawned, so the reload can finish.
    original_load = container_stub.load_sync

    def load_and_recover(cfg: dict, model_info: dict) -> None:
        container_stub.healthy = True
        original_load(cfg, model_info)

    container_stub.load_sync = load_and_recover  # type: ignore[method-assign]
    slot = await sm.load("chat")

    assert container_stub.unload_calls, "a silent engine is torn down"
    assert slot.state is SlotState.READY


async def test_a_dead_unit_is_reloaded_as_before(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.active.discard("chat")
    container_stub.healthy = True

    slot = await sm.load("chat")

    assert slot.state is SlotState.READY
    assert container_stub.load_calls, "the unit was spawned again"


async def test_a_load_of_another_model_is_still_a_swap(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    running = sm._states[sm._key("chat")].model_id
    container_stub.healthy = True

    with contextlib.suppress(Exception):
        await sm.load("chat", model_id=f"{running}-other")

    assert container_stub.unload_calls, "a swap tears the running unit down"


async def test_a_moved_toml_is_still_re_rendered(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.healthy = True

    async def drifted(_slot: str, _cfg: dict) -> bool:
        return True

    monkeypatch.setattr(sm, "_should_converge", drifted)
    await sm.load("chat")

    assert container_stub.unload_calls, "the unit is re-rendered from the new TOML"


async def test_the_crash_loop_breaker_still_comes_first(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.healthy = True
    sm._load_failures[sm._key("chat")] = (3, time.monotonic())

    with pytest.raises(SlotCrashLooping):
        await sm.load("chat")
    assert container_stub.unload_calls == []


async def test_a_failed_output_sanity_verdict_still_sticks(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    from hal0.slots.output_sanity import SANITY_FAILED_KEY

    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    rec = sm._states[sm._key("chat")]
    rec.extra[SANITY_FAILED_KEY] = True
    container_stub.healthy = True

    with contextlib.suppress(Exception):
        await sm.load("chat")

    assert container_stub.unload_calls, "adoption refuses a slot the gate failed (#1922)"


async def test_an_engine_that_goes_quiet_between_probes_is_left_running(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    answers = iter([True, False])

    async def flaky(_slot: str, *, strict: bool = False) -> bool:
        return next(answers, False)

    monkeypatch.setattr(sm, "_probe_health", flaky)

    with pytest.raises(SlotNotReady):
        await sm.load("chat")
    assert container_stub.unload_calls == []
    assert sm._current_state("chat") is SlotState.WARMING


async def test_one_good_probe_clears_the_strikes(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """Refused, answered, refused, answered...: never two strikes in a row."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    results = iter([False, True] * 20)

    async def alternating(_slot: str) -> tuple[bool, bool]:
        return next(results, True), False

    sm._watchdog._probe_health_detail = alternating  # type: ignore[method-assign]
    await asyncio.sleep(1.0)  # ~20 polls at 0.05 s

    assert sm._current_state("chat") is SlotState.READY
