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
from typing import Any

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


# ── the start whose gates passed (#4086, #4274) ─────────────────────────────


def _gated(sm: SlotManager) -> list[str] | None:
    return sm._states[sm._key("chat")].extra.get(mgr_mod._GATED_INVOCATION_KEY)


async def test_a_load_whose_gates_pass_records_its_unit_start(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    assert _gated(sm) == ["inv-chat-1", "2000"]
    from hal0.slots.state import read_state

    on_disk = read_state(sm._state_file_for("chat"))
    assert on_disk is not None and on_disk.extra.get(mgr_mod._GATED_INVOCATION_KEY) == _gated(sm)


@pytest.mark.parametrize("when", ["before the strikes", "after the strikes"])
async def test_an_engine_systemd_restarted_is_reloaded_not_adopted(
    slot_root: Path, container_stub: FakeContainerProvider, when: str
) -> None:
    """Two refused probes are what an engine reloading after a crash looks
    like. Restarted before the ERROR or after it, the new start never ran the
    gates, so the load tears it down and runs them."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    if when == "before the strikes":
        await sm.load("chat")
        container_stub.restart_by_systemd("chat")
        container_stub.healthy = False
        assert await _wait_for(sm, SlotState.ERROR) is SlotState.ERROR
        container_stub.unload_calls.clear()
        container_stub.load_calls.clear()
    else:
        await _strike_into_error(sm, container_stub)
        container_stub.restart_by_systemd("chat")
    container_stub.healthy = True

    slot = await sm.load("chat")

    assert container_stub.unload_calls, "the restarted engine is torn down"
    assert container_stub.load_calls, "and loaded again, through the gates"
    assert slot.state is SlotState.READY


async def test_a_manual_restart_with_an_unchanged_restart_count_is_not_adopted(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """A stop and start by hand leaves NRestarts at 0 but is a new start: a new
    InvocationID and main start time."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.active.discard("chat")
    container_stub.restart_by_systemd("chat")  # stopped and started again outside hal0
    container_stub.healthy = True

    await sm.load("chat")
    assert container_stub.unload_calls


@pytest.mark.parametrize("missing", ["unreadable now", "never recorded"])
async def test_an_identity_that_cannot_be_compared_is_not_adopted(
    slot_root: Path, container_stub: FakeContainerProvider, missing: str
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    if missing == "unreadable now":
        container_stub.identity_unreadable = True
    else:
        sm._states[sm._key("chat")].extra.pop(mgr_mod._GATED_INVOCATION_KEY, None)
    container_stub.healthy = True

    await sm.load("chat")
    assert container_stub.unload_calls, "cannot tell is never a match"


async def test_the_same_start_is_adopted(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    assert _gated(sm) == ["inv-chat-1", "2000"], "the ERROR keeps the gated start"
    container_stub.healthy = True

    slot = await sm.load("chat")
    assert slot.state is SlotState.READY
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


async def test_a_quiet_engine_of_another_start_is_torn_down_not_left_warming(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adopted WARMING is promoted by its poll on /health alone, so it may
    only be entered for the gated start; another start is the teardown."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.restart_by_systemd("chat")
    answers = iter([True, False])

    async def flaky(_slot: str, *, strict: bool = False) -> bool:
        return next(answers, True)

    monkeypatch.setattr(sm, "_probe_health", flaky)
    await sm.load("chat")
    assert container_stub.unload_calls, "torn down, not left in an adopted WARMING"


async def test_a_halogen_health_strike_error_is_adopted_by_load(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered health-strike error keeps the already gated halogen start."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.healthy = True
    rec = sm._states[sm._key("chat")]
    assert await sm._gated_start_matches("chat", rec)

    from hal0.providers import halogen

    monkeypatch.setattr(
        "hal0.providers.container._spec_provider_for", lambda _cfg: halogen.HalogenProvider()
    )
    assert await sm._gated_start_matches("chat", rec)

    slot = await sm.load("chat")
    assert slot.state is SlotState.READY
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


# ── status() adopting an ERROR record (#4274) ───────────────────────────────


async def test_status_does_not_publish_a_restarted_halogen_engine_as_ready(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.restart_by_systemd("chat")
    container_stub.healthy = True

    from hal0.providers import halogen

    monkeypatch.setattr(
        "hal0.providers.container._spec_provider_for", lambda _cfg: halogen.HalogenProvider()
    )

    snap = await sm.status("chat")
    assert snap.state is SlotState.ERROR, "a new start waits for a load that runs the gates"


async def test_status_still_adopts_the_gated_start(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.healthy = True
    assert (await sm.status("chat")).state is SlotState.READY


async def test_status_adopts_a_recovered_halogen_health_strike(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _strike_into_error(sm, container_stub)
    container_stub.healthy = True

    from hal0.providers import halogen

    monkeypatch.setattr(
        "hal0.providers.container._spec_provider_for", lambda _cfg: halogen.HalogenProvider()
    )
    snap = await sm.status("chat")
    assert snap.state is SlotState.READY
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


async def test_status_does_not_adopt_a_load_whose_gate_raised(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's second way into #4274: a gate that raises something other
    than SlotOutputSanityFailed leaves the unit running in ERROR. No gate
    passed for it, so no identity was recorded and status() leaves it."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())

    async def boom(*_a: object, **_k: object) -> SlotState:
        raise RuntimeError("gate blew up")

    monkeypatch.setattr(sm, "_run_ready_gates", boom)
    with contextlib.suppress(Exception):
        await sm.load("chat")
    assert sm._current_state("chat") is SlotState.ERROR
    assert "chat" in container_stub.active, "the unit was left running"

    assert (await sm.status("chat")).state is not SlotState.READY


async def test_a_ready_record_without_the_key_still_adopts_at_startup(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """Out of scope by design: a record written before the key existed, prior
    READY, after an api restart. It keeps adopting as before, or every slot
    would reload on the first start after an update."""
    first = SlotManager(upstreams_registry=UpstreamRegistry())
    await first.load("chat")
    rec = first._states[first._key("chat")]
    rec.extra.pop(mgr_mod._GATED_INVOCATION_KEY, None)
    from hal0.slots.state import write_state_atomic as write_state

    write_state(first._state_file_for("chat"), rec)

    second = SlotManager(upstreams_registry=UpstreamRegistry())
    assert (await second.status("chat")).state is SlotState.READY


async def test_a_restart_while_the_gates_run_leaves_no_stamp(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity is read before the first gate probe and after the last; a
    start that changed in between is not recorded, so a later ERROR of it is
    reloaded, not adopted."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    real_gates = sm._run_ready_gates

    async def restart_inside(*a: Any, **k: Any) -> SlotState:
        state = await real_gates(*a, **k)
        container_stub.restart_by_systemd("chat")  # after the gate's answer
        return state

    monkeypatch.setattr(sm, "_run_ready_gates", restart_inside)
    await sm.load("chat")
    assert _gated(sm) is None, "no stamp for a start the gates did not see throughout"
