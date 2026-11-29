"""#3985: a load whose readiness wait timed out is finished, not torn down.

A model that takes longer than the readiness wait (180 s) to answer ``/health``
left the slot in WARMING, and the next load (the next request, usually) read
that as the residue of a load that never converged: it stopped the engine and
started the load again, so a slow model never came up.

Such a load now leaves the engine running. Its WARMING record carries the
adopted-WARMING mark, so the next load asks ``/health`` instead of tearing it
down, and the promotion poll watches it. A second mark says the load's
readiness gates have not run: both the poll and ``load()`` run them before the
slot is READY, a failure goes through the load's own failure path, and an
inconclusive result is left for the next load to restart, as after any load
whose gate was inconclusive. Adoption after an api restart keeps the gates
owed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from hal0.slots import manager as mgr_mod
from hal0.slots import output_sanity
from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotNotReady, SlotOutputSanityFailed, SlotState
from hal0.upstreams.registry import UpstreamRegistry

from .conftest import FakeContainerProvider

_ADOPTED = "adopted_warming"
_TIMED_OUT = "ready_wait_timed_out"


@pytest.fixture(autouse=True)
def _slow_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    # load() is under test unless a test asks for the poll: keep the poll from
    # racing it to READY.
    monkeypatch.setattr(mgr_mod, "_ADOPTED_WARMING_POLL_INTERVAL_S", 3600.0)


@pytest.fixture
def fast_promote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mgr_mod, "_ADOPTED_WARMING_POLL_INTERVAL_S", 0.02)


async def _wait_for(pred: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return bool(pred())


async def _timed_out_load(sm: SlotManager, stub: FakeContainerProvider) -> None:
    """A load whose readiness wait gave up while the model server still loads."""

    async def never_ready(port: int, timeout_s: float | None = None) -> None:
        raise TimeoutError("health wait exceeded")

    stub.wait_ready = never_ready  # type: ignore[method-assign]
    stub.healthy = False
    await sm.load("chat")
    stub.wait_ready = FakeContainerProvider.wait_ready.__get__(  # type: ignore[method-assign]
        stub, FakeContainerProvider
    )
    assert sm._current_state("chat") is SlotState.WARMING
    stub.load_calls.clear()
    stub.unload_calls.clear()
    stub.sanity_probes.clear()


def _extra(sm: SlotManager) -> dict[str, Any]:
    return sm._states[sm._key("chat")].extra


# ── the load that timed out ──────────────────────────────────────────────────


async def test_a_timed_out_load_leaves_the_engine_running_and_says_so(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)

    rec = sm._states[sm._key("chat")]
    assert rec.extra.get(_ADOPTED) is True
    assert rec.extra.get(_TIMED_OUT) is True
    assert rec.extra.get("health_ok") is False
    # The record names the bound on this state and what to do past it.
    assert "still loading after 180 s" in rec.message
    assert "900 s" in rec.message and "faster storage" in rec.message
    assert "chat" in container_stub.active
    assert sm._key("chat") in sm._adopt_promoters, "the promotion poll is armed"


# ── load(): an operator's load, a request's on-demand load, start() ─────────


async def test_the_next_load_leaves_a_still_loading_engine_alone(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)

    with pytest.raises(SlotNotReady) as excinfo:
        await sm.load("chat")

    assert container_stub.unload_calls == [], "the loading engine must not be stopped"
    assert container_stub.load_calls == [], "and nothing is spawned again"
    assert sm._current_state("chat") is SlotState.WARMING
    assert _extra(sm).get(_TIMED_OUT) is True
    assert excinfo.value.status == 503
    assert container_stub.sanity_probes == [], "no check runs before /health answers"


async def test_start_meets_it_the_same_way(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """``start()`` is the wake path some callers use; WARMING goes to load()."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)

    with pytest.raises(SlotNotReady):
        await sm.start("chat")
    assert container_stub.unload_calls == []


async def test_the_next_load_runs_the_output_check_before_ready(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    reg = UpstreamRegistry()
    sm = SlotManager(upstreams_registry=reg)
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True

    slot = await sm.load("chat")

    assert slot.state is SlotState.READY
    assert container_stub.sanity_probes, "the output check ran before the slot was READY"
    assert container_stub.unload_calls == [] and container_stub.load_calls == []
    rec = sm._states[sm._key("chat")]
    assert _ADOPTED not in rec.extra and _TIMED_OUT not in rec.extra
    assert rec.message == "model server ready after a slow load (readiness check passed)"
    assert reg.get("chat") is not None


async def test_a_failed_check_takes_the_load_failure_path(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True
    container_stub.sanity_output = "))))))))))))"

    with pytest.raises(SlotOutputSanityFailed):
        await sm.load("chat")

    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.ERROR
    assert output_sanity.gate_failed(rec.extra), "the verdict is stamped, as for any load"
    assert rec.extra.get("load_failures") == 1, "and the breaker counts it"
    assert container_stub.unload_calls, "the unit that talks nonsense is stopped"
    assert container_stub.load_calls == [], "nothing was spawned again"
    assert _ADOPTED not in rec.extra and _TIMED_OUT not in rec.extra


async def test_an_inconclusive_check_is_left_for_the_next_load_to_restart(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True
    container_stub.sanity_timeout = True

    slot = await sm.load("chat")

    assert slot.state is SlotState.WARMING
    rec = sm._states[sm._key("chat")]
    assert rec.extra.get(_TIMED_OUT) is True, "adoption must still not publish it"
    assert _ADOPTED not in rec.extra, "so the next load restarts it"
    assert "next load restarts the slot" in rec.message
    assert "output_sanity = false" in rec.message
    assert container_stub.unload_calls == [] and container_stub.load_calls == []
    assert sm._key("chat") not in sm._adopt_promoters, "the poll does not run the check again"

    container_stub.sanity_timeout = False
    slot = await sm.load("chat")
    assert slot.state is SlotState.READY
    assert container_stub.unload_calls and container_stub.load_calls


async def test_the_record_is_stamped_again_before_the_check_runs(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale-WARMING ceiling counts from the last transition and decides
    without the slot lock, so a server that answers near the ceiling must not
    have its check run into an unload queued behind the lock."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    key = sm._key("chat")
    sm._states[key].updated_at = time.time() - 899.0
    seen: dict[str, Any] = {}
    real_probe = container_stub.output_sanity_probe

    async def probe(port: int, **kw: Any) -> Any:
        rec = sm._states[key]
        seen["age_s"] = time.time() - rec.updated_at
        seen["message"] = rec.message
        return await real_probe(port, **kw)

    monkeypatch.setattr("hal0.slots.output_sanity.probe", probe)
    container_stub.healthy = True

    await sm.load("chat")

    assert seen["age_s"] < 60.0
    assert "running its readiness check" in seen["message"]


async def test_a_load_of_another_model_still_tears_it_down(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True

    # The stub may not know the model; the teardown is what is asserted.
    with contextlib.suppress(Exception):
        await sm.load("chat", model_id="some-other-model")

    assert container_stub.unload_calls, "a swap the caller asked for tears it down"


async def test_a_request_meets_it_with_a_retryable_503(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """The dispatcher's on-demand load for an incoming request."""
    from hal0.dispatcher.router import Dispatcher, SlotLoading, UpstreamCall

    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    dispatcher = Dispatcher(slot_manager=sm)
    call = UpstreamCall(
        upstream_name="chat",
        target_url="http://127.0.0.1:8081/v1/chat/completions",
        body=json.dumps({"model": "chat"}).encode(),
        slot_name="chat",
    )

    with pytest.raises(SlotLoading) as excinfo:
        await dispatcher.forward(call)

    assert excinfo.value.status == 503
    assert container_stub.unload_calls == [] and container_stub.load_calls == []
    assert sm._current_state("chat") is SlotState.WARMING


# ── the promotion poll ───────────────────────────────────────────────────────


async def test_the_poll_promotes_it_once_the_check_passes(
    slot_root: Path, container_stub: FakeContainerProvider, fast_promote: None
) -> None:
    reg = UpstreamRegistry()
    sm = SlotManager(upstreams_registry=reg)
    await _timed_out_load(sm, container_stub)
    await asyncio.sleep(0.1)
    assert sm._current_state("chat") is SlotState.WARMING, "not while /health is down"

    container_stub.healthy = True
    assert await _wait_for(lambda: sm._current_state("chat") is SlotState.READY)

    assert container_stub.sanity_probes, "the output check ran before the slot was READY"
    assert container_stub.unload_calls == [] and container_stub.load_calls == []
    assert reg.get("chat") is not None


async def test_the_poll_takes_the_same_failure_path(
    slot_root: Path, container_stub: FakeContainerProvider, fast_promote: None
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.sanity_output = "))))))))))))"
    container_stub.healthy = True

    assert await _wait_for(lambda: sm._current_state("chat") is SlotState.ERROR)

    rec = sm._states[sm._key("chat")]
    assert output_sanity.gate_failed(rec.extra)
    assert rec.extra.get("load_failures") == 1
    assert container_stub.unload_calls
    assert _ADOPTED not in rec.extra and _TIMED_OUT not in rec.extra


async def test_the_poll_never_promotes_on_health_alone_once_the_check_was_inconclusive(
    slot_root: Path, container_stub: FakeContainerProvider, fast_promote: None
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.sanity_timeout = True
    container_stub.healthy = True

    assert await _wait_for(lambda: _ADOPTED not in _extra(sm))
    probes = len(container_stub.sanity_probes)
    await asyncio.sleep(0.2)

    assert sm._current_state("chat") is SlotState.WARMING
    assert len(container_stub.sanity_probes) == probes == 1, "the check ran once"


# ── restart, swap, unload, the re-admission sweep ───────────────────────────


async def test_restart_recycles_it_and_drops_the_marks(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True

    slot = await sm.restart("chat")

    assert slot.state is SlotState.READY
    assert container_stub.unload_calls and container_stub.load_calls
    assert _ADOPTED not in _extra(sm) and _TIMED_OUT not in _extra(sm)
    assert sm._key("chat") not in sm._adopt_promoters


async def test_swap_recycles_it_and_drops_the_marks(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True
    running = sm._states[sm._key("chat")].model_id
    assert running

    slot = await sm.swap("chat", running)

    assert slot.state is SlotState.READY
    assert container_stub.unload_calls and container_stub.load_calls
    assert _ADOPTED not in _extra(sm) and _TIMED_OUT not in _extra(sm)


async def test_unload_drops_the_marks_and_stops_the_poll(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    poll = sm._adopt_promoters[sm._key("chat")]

    await sm.unload("chat")
    await asyncio.sleep(0)

    assert sm._current_state("chat") is SlotState.OFFLINE
    assert _ADOPTED not in _extra(sm) and _TIMED_OUT not in _extra(sm)
    assert poll.cancelled() or poll.done()
    assert sm._key("chat") not in sm._adopt_promoters


async def test_the_readmission_sweep_cannot_meet_it(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    """The sweep retries ERROR records refused by admission; this is WARMING."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)

    assert await sm.readmit_refused_once() == ()
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


async def test_any_transition_that_does_not_set_the_mark_drops_it(
    slot_root: Path, container_stub: FakeContainerProvider
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)

    # An adoption's WARMING sets only its own mark.
    await sm._transition("chat", SlotState.WARMING, extra={_ADOPTED: True}, force=True)
    assert _TIMED_OUT not in _extra(sm)

    await sm.unload("chat")
    await _timed_out_load(sm, container_stub)
    await sm._transition("chat", SlotState.ERROR, message="unit died", force=True)
    assert _ADOPTED not in _extra(sm) and _TIMED_OUT not in _extra(sm)


# ── an api restart ───────────────────────────────────────────────────────────


async def test_adoption_after_an_api_restart_keeps_the_check_owed(
    slot_root: Path, container_stub: FakeContainerProvider, fast_promote: None
) -> None:
    """The record is on disk with its marks; the new process has no poll. An
    answering /health must not publish it before the output check passes."""
    old = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(old, container_stub)
    for task in [*old._adopt_promoters.values(), *old._fail_watchers.values()]:
        task.cancel()
    await asyncio.sleep(0)
    container_stub.healthy = True

    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.reconcile_container_upstreams()

    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.WARMING, "/health alone is not the proof READY needs"
    assert rec.extra.get(_ADOPTED) is True and rec.extra.get(_TIMED_OUT) is True
    assert "readiness check still owed" in rec.message

    assert await _wait_for(lambda: sm._current_state("chat") is SlotState.READY)
    assert container_stub.sanity_probes, "the output check ran first"
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


# ── review round: no config, the wait that applied, both race orders, FLM ───


async def test_an_unreadable_config_leaves_it_warming_never_ready(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No configuration means no gate can run: inconclusive, not READY."""
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    container_stub.healthy = True

    async def no_config(_name: str) -> None:
        return None

    monkeypatch.setattr(sm, "_maybe_load_config", no_config)
    async with sm._lock("chat"):
        state = await sm._finish_timed_out_load("chat")

    assert state is SlotState.WARMING
    rec = sm._states[sm._key("chat")]
    assert rec.state is SlotState.WARMING
    assert rec.extra.get(_TIMED_OUT) is True and _ADOPTED not in rec.extra
    assert "configuration could not be read" in rec.message
    assert container_stub.sanity_probes == []


async def test_the_message_names_the_wait_that_applied(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider with its own waiter declares its bound (halogen waits 600 s)."""
    from types import SimpleNamespace

    async def never_ready(port: int) -> None:
        raise TimeoutError("not ready")

    waiter = SimpleNamespace(READY_TIMEOUT_S=600.0, wait_ready=never_ready)
    monkeypatch.setattr("hal0.providers.container._spec_provider_for", lambda _cfg: waiter)
    sm = SlotManager(upstreams_registry=UpstreamRegistry())

    assert await sm._await_ready("chat", 8081) is SlotState.WARMING
    assert sm._ready_wait_timeouts["chat"] == 600.0
    assert "still loading after 600 s" in mgr_mod._ready_wait_timed_out_message(600.0)


async def test_a_load_that_arrives_while_the_poll_runs_the_check_runs_none(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    fast_promote: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    entered, release = asyncio.Event(), asyncio.Event()
    probes: list[int] = []

    async def slow_probe(port: int, **_kw: Any) -> Any:
        probes.append(port)
        entered.set()
        await release.wait()
        return output_sanity.classify("Paris")

    monkeypatch.setattr("hal0.slots.output_sanity.probe", slow_probe)
    container_stub.healthy = True
    await asyncio.wait_for(entered.wait(), timeout=3.0)  # the poll holds the lock

    load = asyncio.create_task(sm.load("chat"))
    await asyncio.sleep(0.1)
    assert not load.done(), "the load waits for the lock the poll holds"
    release.set()
    slot = await asyncio.wait_for(load, timeout=3.0)

    assert slot.state is SlotState.READY
    assert len(probes) == 1, "the check ran once"
    assert container_stub.unload_calls == [] and container_stub.load_calls == []


async def test_a_poll_that_wakes_while_a_load_runs_the_check_runs_none(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    fast_promote: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await _timed_out_load(sm, container_stub)
    poll = sm._adopt_promoters[sm._key("chat")]
    poll_probing = asyncio.Event()
    entered, release = asyncio.Event(), asyncio.Event()
    probes: list[int] = []

    async def health(_slot: str, *, strict: bool = False) -> bool:
        if asyncio.current_task() is poll:
            poll_probing.set()
            await asyncio.Event().wait()  # the poll's /health read is in flight
        return True

    async def slow_probe(port: int, **_kw: Any) -> Any:
        probes.append(port)
        entered.set()
        await release.wait()
        return output_sanity.classify("Paris")

    monkeypatch.setattr(sm, "_probe_health", health)
    monkeypatch.setattr("hal0.slots.output_sanity.probe", slow_probe)
    await asyncio.wait_for(poll_probing.wait(), timeout=3.0)

    load = asyncio.create_task(sm.load("chat"))
    await asyncio.wait_for(entered.wait(), timeout=3.0)  # the load is in the check
    await asyncio.sleep(0.05)
    assert poll.cancelled() or poll.done(), "the load's stamp ends the poll"
    release.set()
    slot = await asyncio.wait_for(load, timeout=3.0)

    assert slot.state is SlotState.READY
    assert len(probes) == 1, "the check ran once"


def _write_npu_slot(root: Path) -> None:
    (root / "npu.toml").write_text(
        "\n".join(
            [
                'name = "npu"',
                "port = 8088",
                'device = "npu"',
                'runtime = "container"',
                'profile = "flm"',
                "[model]",
                'default = "gemma3:4b"',
                "",
            ]
        ),
        encoding="utf-8",
    )


async def test_an_npu_slot_with_an_inconclusive_inference_check(
    slot_root: Path, container_stub: FakeContainerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The FLM gate on the timed-out path: run once, and its own wording."""
    from unittest.mock import AsyncMock

    from hal0.providers.flm import FLMProvider

    _write_npu_slot(slot_root)
    gate = AsyncMock(return_value={"ok": False, "status": "timeout", "detail": "no token"})
    monkeypatch.setattr(FLMProvider, "verify_inference", gate)
    monkeypatch.setattr(
        "hal0.providers.flm.flm_served_models",
        lambda *a, **k: [{"tag": "gemma3:4b", "installed": True}],
    )
    monkeypatch.setattr("hal0.agents.hermes_refresh.spawn_context_refresh", lambda *a, **k: None)

    async def never_ready(port: int, timeout_s: float | None = None) -> None:
        raise TimeoutError("health wait exceeded")

    container_stub.wait_ready = never_ready  # type: ignore[method-assign]
    container_stub.healthy = False
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("npu", "gemma3:4b")
    rec = sm._states[sm._key("npu")]
    assert rec.state is SlotState.WARMING and rec.extra.get(_TIMED_OUT) is True
    assert gate.call_count == 0, "no inference check before /health answers"

    container_stub.healthy = True
    slot = await sm.load("npu", "gemma3:4b")

    assert slot.state is SlotState.WARMING
    assert gate.call_count == 1, "the NPU check runs once"
    rec = sm._states[sm._key("npu")]
    assert "did not pass its NPU inference check" in rec.message
    assert "output_sanity" not in rec.message, "an NPU slot has no output-check switch"
