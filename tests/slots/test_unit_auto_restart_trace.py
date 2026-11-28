"""An engine killed from outside and restarted by systemd leaves a line (#4104).

Slot units run with ``Restart=always``. When systemd has the unit active again
before the fail-watcher's re-check under the slot lock, the watcher's stamp is
declined and the ``slot.unit_exited`` line of #4082 is never written. The
watcher now reads the unit's ``NRestarts`` and writes the line when the count
has risen since it last looked, and it keeps watching the slot afterwards.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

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
    # The watcher's first active poll takes the baseline.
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
) -> None:
    unit = Unit(container_stub)
    sm = await _ready(unit)
    real = container_stub.is_active

    with caplog.at_level(logging.INFO, logger="hal0.slots"):
        # One poll sees the unit down; by the re-check under the lock it is up.
        unit.killed_and_restarted(real)
        await _until(lambda: bool(_lines(caplog)))
        await asyncio.sleep(0.2)  # several more polls: the line must not repeat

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
        async with sm._lock("chat"):
            container_stub.active.discard("chat")
            await asyncio.sleep(0.1)  # the watcher sees it and queues for the lock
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
