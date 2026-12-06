"""An engine killed from outside and restarted by systemd leaves a line (#4104).

Slot units run with ``Restart=always``. When systemd has the unit active again
before the fail-watcher's re-check under the slot lock, the watcher's stamp is
declined and the ``slot.unit_exited`` line of #4082 is never written. The
watcher now reads the unit's ``NRestarts`` and writes the line when the count
has risen since it last looked, and it keeps watching the slot afterwards.

The restarted engine cold-loads its model, so a slot whose engine does not yet
answer ``/health`` is moved to WARMING with the adopted-WARMING mark: no health
strike can stamp ERROR on the loading engine, and the manager's adopted-WARMING
poll promotes the slot once ``/health`` answers.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from hal0.slots import manager as mgr_mod
from hal0.slots import watchdog as wd_mod
from hal0.slots.manager import SlotManager
from hal0.slots.state import SlotState
from hal0.upstreams.registry import UpstreamRegistry
from tests.slots.conftest import FakeContainerProvider

PREFIX = "slot.unit_exited "


class Unit:
    """What systemd would report for the slot's unit, settable by the test."""

    def __init__(self, stub: FakeContainerProvider, restarts: str = "0") -> None:
        self.stub = stub
        self.restarts = restarts
        self.reads = 0
        self.inactive_seen = 0
        stub.unit_status = self.status  # type: ignore[attr-defined]

    def status(self, _cfg: Any) -> dict[str, str]:
        self.reads += 1
        return {"NRestarts": self.restarts, "Result": "signal", "ExecMainStatus": "9"}

    def killed_and_restarted(self, real_is_active: Any, *, inactive_reads: int = 1) -> None:
        """The engine dies; the watcher's next ``inactive_reads`` polls see it
        down; then systemd's Restart= has it active again, one restart later."""
        left = {"n": inactive_reads}

        def is_active(slot: Any) -> bool:
            if left["n"] > 0:
                left["n"] -= 1
                self.inactive_seen += 1
                return False
            self.restarts = str(int(self.restarts) + 1) if left["n"] == 0 else self.restarts
            left["n"] = -1
            return real_is_active(slot)

        self.stub.is_active = is_active  # type: ignore[method-assign]


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(PREFIX)]


async def _until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wd_mod, "_FAIL_WATCH_INTERVAL_S", 0.02)


async def _ready(unit: Unit) -> SlotManager:
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    assert sm._current_state("chat") is SlotState.READY
    # The watcher takes its baseline when it starts, before the first poll.
    await _until(lambda: unit.reads >= 1)
    return sm


def _watcher_alive(sm: SlotManager) -> bool:
    task = sm._fail_watchers.get(sm._key("chat"))
    return task is not None and not task.done()


async def test_a_kill_that_systemd_restarts_before_the_recheck_leaves_a_line(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine answers /health again by the time the restart is noted (the
    model loads fast), so the slot stays READY."""
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 2)
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        # One poll sees the unit down; by the re-check under the lock it is up.
        unit.killed_and_restarted(real)
        await _until(lambda: bool(_lines(caplog)))
        # Three more reads of the counter at the same value: no second line.
        reads = unit.reads
        await _until(lambda: unit.reads >= reads + 3)

    lines = _lines(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert "slot=chat" in line and "state=ready" in line
    assert "stopped_by=not_hal0" in line
    assert "restarted_by=systemd" in line and "n_restarts=1" in line
    assert "result=signal" in line and "exit_status=9" in line
    # The stamp was declined: the slot is still live, hal0 stopped nothing,
    # and the slot is still watched.
    assert sm._current_state("chat") is SlotState.READY
    assert container_stub.unload_calls == []
    assert _watcher_alive(sm)


async def test_the_watcher_still_catches_a_later_stop_after_an_automatic_restart(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
) -> None:
    """Before #4104 a declined stamp ended the watcher, so a slot whose engine
    systemd had restarted was left unwatched."""
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        unit.killed_and_restarted(real)
        await _until(lambda: bool(_lines(caplog)))
        container_stub.is_active = real  # type: ignore[method-assign]
        container_stub.active.discard("chat")  # now it stops and stays down
        await _until(lambda: sm._current_state("chat") is SlotState.OFFLINE)

    lines = _lines(caplog)
    assert len(lines) == 2, lines
    assert "restarted_by=systemd" in lines[0]
    assert "restarted_by" not in lines[1] and "stopped_by=not_hal0" in lines[1]


async def test_a_restart_that_fell_between_two_polls_is_still_reported(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A starved host can miss the whole inactive window. The counter is
    re-read every few active polls, so the line is late, not missing."""
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 3)
    unit = Unit(container_stub)
    sm = await _ready(unit)

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        unit.restarts = "1"  # the unit never read inactive to the watcher
        await _until(lambda: bool(_lines(caplog)))
        reads = unit.reads
        await _until(lambda: unit.reads >= reads + 3)  # three more reads

    lines = _lines(caplog)
    assert len(lines) == 1, lines
    assert "stopped_by=not_hal0 restarted_by=systemd n_restarts=1" in lines[0]
    assert "result=" not in lines[0]  # no exit evidence was read for this one
    assert sm._current_state("chat") is SlotState.READY


@pytest.mark.parametrize(
    ("after", "why"),
    [
        ("0", "the same count: an operator's systemctl restart is not counted"),
        ("", "an unreadable count is not evidence"),
        ("n/a", "a count that is not a number is not evidence"),
    ],
)
async def test_no_line_without_a_higher_count(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
    after: str,
    why: str,
) -> None:
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 3)
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        left = {"n": 1}

        def is_active(slot: Any) -> bool:
            if left["n"] > 0:
                left["n"] -= 1
                return False
            return real(slot)

        container_stub.is_active = is_active  # type: ignore[method-assign]
        unit.restarts = after
        reads = unit.reads
        await _until(lambda: unit.reads >= reads + 4)

    assert _lines(caplog) == [], why
    assert sm._current_state("chat") is SlotState.READY
    assert _watcher_alive(sm)


async def test_the_first_read_is_only_the_baseline(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A unit that already restarted four times before this watcher started
    (hal0-api came up and adopted it) says nothing about now."""
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 2)
    unit = Unit(container_stub, restarts="4")
    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        await _ready(unit)
        await _until(lambda: unit.reads >= 4)
    assert _lines(caplog) == []


async def test_a_count_that_was_reset_is_not_a_restart_and_a_later_rise_is(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``reset-failed`` and a full stop zero the counter. The comparison is
    with the count last read, so a fall says nothing and the next rise does."""
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 2)
    unit = Unit(container_stub, restarts="3")
    await _ready(unit)

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        unit.restarts = "0"
        reads = unit.reads
        await _until(lambda: unit.reads >= reads + 2)
        assert _lines(caplog) == []
        unit.restarts = "1"
        await _until(lambda: bool(_lines(caplog)))

    assert "n_restarts=1" in _lines(caplog)[0]


async def test_a_reload_hal0_runs_is_never_reported_as_an_automatic_restart(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load()'s in-place reload stops the unit under the slot lock with the
    slot still READY, then brings it back. The watcher sees the unit down and
    then up again, exactly like an automatic restart, but the slot left the
    live states on the way, and systemd's counter did not rise."""
    monkeypatch.setattr(wd_mod, "_RESTART_COUNT_EVERY", 2)
    unit = Unit(container_stub)
    sm = await _ready(unit)

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        seen = {"inactive": 0}
        real = container_stub.is_active

        def counting(slot: Any) -> bool:
            up = real(slot)
            if not up:
                seen["inactive"] += 1
            return up

        container_stub.is_active = counting  # type: ignore[method-assign]
        async with sm._lock("chat"):
            container_stub.active.discard("chat")
            # The watcher sees the unit down and queues for the lock.
            await _until(lambda: seen["inactive"] >= 1)
            await sm._transition("chat", SlotState.OFFLINE, force=True)
            await sm._transition("chat", SlotState.STARTING, force=True)
            container_stub.active.add("chat")
            await sm._transition("chat", SlotState.WARMING, force=True)
            await sm._transition("chat", SlotState.READY, force=True)
        reads = unit.reads
        await _until(lambda: unit.reads >= reads + 3)

    assert _lines(caplog) == []
    assert sm._current_state("chat") is SlotState.READY
    assert _watcher_alive(sm)


# ── After the restart: the engine is loading (#4104 review) ─────────────────


async def test_a_restarted_engine_that_is_still_loading_moves_the_slot_to_warming(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While it loads: WARMING with the adopted-WARMING mark, never ERROR, and
    nothing unloaded. Once /health answers, the adopted-WARMING poll promotes
    it to READY."""
    monkeypatch.setattr(mgr_mod, "_ADOPTED_WARMING_POLL_INTERVAL_S", 0.02)
    monkeypatch.setattr(wd_mod, "_HEALTH_FAIL_STRIKES", 1)  # the strictest strike rule
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active
    states: list[SlotState] = []
    real_transition = sm._transition

    async def recording(name: str, to_state: SlotState, **kw: Any) -> Any:
        states.append(to_state)
        return await real_transition(name, to_state, **kw)

    sm._transition = recording  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        # The model is loading again, but only once the engine has been killed:
        # until the watcher has seen the unit down, the old engine still
        # answers. Flipping ``healthy`` outright let a poll already past its
        # is-active read see the old engine fail /health and, with one strike
        # allowed, stamp ERROR before the restart was ever noted (#4443).
        old_engine_health = container_stub.health

        async def health_of_the_engine_now(port: int, cfg: Any = None) -> dict[str, Any]:
            if unit.inactive_seen == 0:
                return {"ok": True}
            return await old_engine_health(port, cfg)

        container_stub.health = health_of_the_engine_now  # type: ignore[method-assign]
        container_stub.healthy = False
        unit.killed_and_restarted(real)
        await _until(lambda: sm._current_state("chat") is SlotState.WARMING)
        rec = sm._states[sm._key("chat")]
        assert rec.extra.get(mgr_mod._ADOPTED_WARMING_KEY) is True
        assert rec.extra.get("health_ok") is False
        # Ten failed /health probes by the adopted-WARMING poll while the
        # watcher keeps polling the unit: no strike, no ERROR.
        probes = {"n": 0}
        real_health = container_stub.health

        async def counting(port: int, cfg: Any = None) -> dict[str, Any]:
            probes["n"] += 1
            return await real_health(port, cfg)

        container_stub.health = counting  # type: ignore[method-assign]
        await _until(lambda: probes["n"] >= 10)
        assert sm._current_state("chat") is SlotState.WARMING
        assert SlotState.ERROR not in states
        assert container_stub.unload_calls == []

        container_stub.healthy = True  # the model has loaded
        await _until(lambda: sm._current_state("chat") is SlotState.READY)

    assert SlotState.ERROR not in states
    assert states[-2:] == [SlotState.WARMING, SlotState.READY]
    assert sm._states[sm._key("chat")].message == "engine restarted by systemd (model server ready)"
    assert len([line for line in _lines(caplog) if "restarted_by=systemd" in line]) == 1
    assert _watcher_alive(sm)


async def test_a_request_during_the_reload_leaves_the_loading_engine_alone(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load() on the re-warmed slot probes /health once and refuses, retryably,
    rather than tearing the loading engine down for a second cold load."""
    monkeypatch.setattr(mgr_mod, "_ADOPTED_WARMING_POLL_INTERVAL_S", 60.0)  # no promotion here
    unit = Unit(container_stub)
    sm = await _ready(unit)
    container_stub.healthy = False
    unit.killed_and_restarted(container_stub.is_active)
    await _until(lambda: sm._current_state("chat") is SlotState.WARMING)

    from hal0.slots.state import SlotNotReady

    with pytest.raises(SlotNotReady):
        await sm.load("chat")
    assert container_stub.unload_calls == []
    assert sm._current_state("chat") is SlotState.WARMING


async def test_counts_from_before_the_restart_do_not_carry_over(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    fast: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two stalled probes before the kill and two after, with a ceiling of
    three: before the review fix the count carried over and the third stalled
    probe, the restarted engine's first, stamped ERROR."""
    monkeypatch.setattr(wd_mod, "_STALL_CEILING_STRIKES", 3)
    monkeypatch.setattr(wd_mod, "_STALL_CEILING_S", 0.0)

    # Only the counters are under test here: the re-warm step (its own tests
    # above) would take one /health answer out of the script below.
    async def no_rewarm(self: Any, slot_name: str) -> None:
        return None

    # raising=False: on a watcher without the re-warm step this test must fail
    # by its assertion (the stall count carried over), not by AttributeError.
    monkeypatch.setattr(wd_mod.SlotWatchdog, "_rewarm_after_restart", no_rewarm, raising=False)
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active

    stalled = {"status": "stalled"}
    script: list[dict[str, Any]] = [
        stalled,  # before the kill
        stalled,  # before the kill
        stalled,  # after: the restarted engine's first probe
        stalled,  # after: second (without the fix: the stamp's re-check)
    ]
    calls = {"n": 0}

    async def health(_port: int, _cfg: Any = None) -> dict[str, Any]:
        calls["n"] += 1
        return script.pop(0) if script else {"ok": True}

    container_stub.health = health  # type: ignore[method-assign]
    ticks = {"n": 0}

    def is_active(slot: Any) -> bool:
        # Down exactly once, after the two stalled probes; restarted by systemd.
        ticks["n"] += 1
        if calls["n"] == 2 and unit.inactive_seen == 0:
            unit.inactive_seen += 1
            unit.restarts = "1"
            return False
        return real(slot)

    container_stub.is_active = is_active  # type: ignore[method-assign]
    # Either the script ran out with the slot still watched, or an ERROR was
    # stamped (the watcher then stops probing, so wait for either).
    await _until(
        lambda: (not script and calls["n"] >= 6) or sm._current_state("chat") is SlotState.ERROR
    )
    assert unit.inactive_seen == 1
    assert sm._current_state("chat") is SlotState.READY


async def test_a_restart_the_first_poll_sees_is_measured_against_the_start_baseline(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The baseline is read when the watcher starts, before its first poll, so
    a unit already down at the first poll and back up by the re-check is
    still reported (before the review fix the first read was the baseline and
    this restart went unreported)."""
    monkeypatch.setattr(wd_mod, "_FAIL_WATCH_INTERVAL_S", 0.3)
    unit = Unit(container_stub)
    sm = SlotManager(upstreams_registry=UpstreamRegistry())
    await sm.load("chat")
    # The baseline is in before the first 0.3 s poll.
    await _until(lambda: unit.reads >= 1, timeout_s=0.25)
    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        unit.killed_and_restarted(container_stub.is_active)  # the first poll sees it down
        await _until(lambda: bool(_lines(caplog)))
    assert "restarted_by=systemd n_restarts=1" in _lines(caplog)[0]


# ── Re-warm only on a definitive not-ok (#4162) ─────────────────────────────


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ({"ok": False, "status": "stalled"}, "a stall is judged on the stall ceiling, in READY"),
        (RuntimeError("probe blew up"), "a probe that raises is inconclusive"),
    ],
)
async def test_an_inconclusive_answer_after_a_restart_leaves_the_slot_ready(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    caplog: pytest.LogCaptureFixture,
    fast: None,
    answer: object,
    why: str,
) -> None:
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active
    states: list[SlotState] = []
    real_transition = sm._transition

    async def recording(name: str, to_state: SlotState, **kw: Any) -> Any:
        states.append(to_state)
        return await real_transition(name, to_state, **kw)

    sm._transition = recording  # type: ignore[method-assign]
    probes = {"n": 0}

    async def health(_port: int, _cfg: Any = None) -> dict[str, Any]:
        probes["n"] += 1
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)  # type: ignore[call-overload]

    container_stub.health = health  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        unit.killed_and_restarted(real)
        await _until(lambda: bool(_lines(caplog)))  # the restart was noted
        start = probes["n"]
        await _until(lambda: probes["n"] >= start + 3)  # several polls later

    assert "restarted_by=systemd" in _lines(caplog)[0]
    assert SlotState.WARMING not in states, why
    assert sm._current_state("chat") is SlotState.READY, why
    assert _watcher_alive(sm)


async def test_a_definitive_not_ok_after_a_restart_still_rewarms(
    slot_root: Path,
    container_stub: FakeContainerProvider,
    fast: None,
) -> None:
    """A refused connection and a loading engine are answers, not doubts: the
    provider reports both as ok False without raising."""
    unit = Unit(container_stub)
    sm = await _ready(unit)

    async def health(_port: int, _cfg: Any = None) -> dict[str, Any]:
        return {"ok": False, "status": "All connection attempts failed"}

    container_stub.health = health  # type: ignore[method-assign]
    unit.killed_and_restarted(container_stub.is_active)
    await _until(lambda: sm._current_state("chat") is SlotState.WARMING)
