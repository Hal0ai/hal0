"""Residency-aware admission: which slot a run may start on, and when."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Now:
    pass


@dataclass(frozen=True)
class QueuedForSwap:
    evict: str


@dataclass(frozen=True)
class Queued:
    reason: str


Admission = Now | QueuedForSwap | Queued


class Residency(Protocol):
    """What the scheduler needs from the slot layer."""

    def loaded(self) -> set[str]: ...
    def fits(self, slot: str) -> bool: ...
    def in_flight(self, slot: str) -> int: ...
    def last_used(self, slot: str) -> float: ...
    async def swap_in(self, slot: str, evict: str | None) -> None: ...


class Scheduler:
    def __init__(
        self, residency: Residency, *, external: Callable[[str], bool] = lambda _slot: False
    ) -> None:
        self._res = residency
        self._external = external
        self._queues: dict[str, deque[str]] = defaultdict(deque)

    def admit(self, slot: str) -> Admission:
        # Upstream-backed and outside-CLI runs (no slot) never touch residency.
        if not slot or self._external(slot):
            return Now()
        loaded = self._res.loaded()
        if slot in loaded or self._res.fits(slot):
            return Now()
        # A lead waiting on a child has no request in flight, so its slot is a
        # normal eviction candidate: it holds no pin.
        idle = sorted((s for s in loaded if self._res.in_flight(s) == 0), key=self._res.last_used)
        if idle:
            return QueuedForSwap(evict=idle[0])
        busy = next(iter(sorted(loaded)), "a slot")
        return Queued(f"waiting for {busy} to go idle")

    def enqueue(self, slot: str, run_id: str) -> None:
        self._queues[slot].append(run_id)

    def dequeue(self, slot: str, run_id: str) -> None:
        """Remove a run from ``slot``'s wait queue if it is still queued."""
        queue = self._queues.get(slot)
        if not queue:
            return
        try:
            queue.remove(run_id)
        except ValueError:
            return

    def busy_slots(self) -> list[str]:
        """Loaded slots with requests in flight, sorted by name."""
        return sorted(s for s in self._res.loaded() if self._res.in_flight(s) > 0)

    def ahead(self, slot: str, run_id: str) -> str | None:
        """The run id immediately ahead of ``run_id`` in ``slot``'s queue, if any."""
        queue = self._queues.get(slot)
        if not queue:
            return None
        prev: str | None = None
        for queued_id in queue:
            if queued_id == run_id:
                return prev
            prev = queued_id
        return None

    def on_slot_idle(self, slot: str) -> list[str]:
        """Run ids that may now start, first come first served.

        Called when any slot goes idle: every queue whose slot is admissible
        now drains in order.
        """
        ready: list[str] = []
        for wanted, queue in self._queues.items():
            while queue and isinstance(self.admit(wanted), Now | QueuedForSwap):
                ready.append(queue.popleft())
                break
        return ready


class AlwaysFits:
    """Residency until the slot layer is wired in: every slot admits at once."""

    def loaded(self) -> set[str]:
        return set()

    def fits(self, slot: str) -> bool:
        return True

    def in_flight(self, slot: str) -> int:
        return 0

    def last_used(self, slot: str) -> float:
        return 0.0

    async def swap_in(self, slot: str, evict: str | None) -> None:
        return None
