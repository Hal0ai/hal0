from __future__ import annotations

from hal0.runs.scheduler import Now, Queued, QueuedForSwap, Scheduler


class FakeResidency:
    def __init__(self, loaded: dict[str, float], fits: set[str], busy: set[str] = frozenset()):
        self._loaded, self._fits, self._busy = loaded, fits, set(busy)

    def loaded(self) -> set[str]:
        return set(self._loaded)

    def fits(self, slot: str) -> bool:
        return slot in self._fits

    def in_flight(self, slot: str) -> int:
        return 1 if slot in self._busy else 0

    def last_used(self, slot: str) -> float:
        return self._loaded[slot]

    async def swap_in(self, slot: str, evict: str | None) -> None:
        pass


def test_parallel_when_loaded_or_fits() -> None:
    s = Scheduler(FakeResidency({"a": 1.0}, fits={"b"}))
    assert s.admit("a") == Now() and s.admit("b") == Now()


def test_swap_picks_least_recently_used_idle() -> None:
    s = Scheduler(FakeResidency({"a": 5.0, "b": 1.0, "c": 3.0}, fits=set()))
    assert s.admit("d") == QueuedForSwap(evict="b")


def test_never_evicts_slot_with_in_flight_requests() -> None:
    s = Scheduler(FakeResidency({"a": 5.0, "b": 1.0}, fits=set(), busy={"b"}))
    assert s.admit("d") == QueuedForSwap(evict="a")
    s = Scheduler(FakeResidency({"b": 1.0}, fits=set(), busy={"b"}))
    assert s.admit("d") == Queued("waiting for b to go idle")


def test_lead_waiting_on_child_holds_no_pin() -> None:
    # The lead's slot "lead" has nothing in flight while its child waits: the
    # child's slot may evict it.
    s = Scheduler(FakeResidency({"lead": 1.0}, fits=set()))
    assert s.admit("child") == QueuedForSwap(evict="lead")


def test_outside_and_upstream_runs_skip_residency() -> None:
    s = Scheduler(FakeResidency({"a": 1.0}, fits=set(), busy={"a"}), external=lambda x: x == "up")
    assert s.admit("") == Now() and s.admit("up") == Now()


def test_queue_is_fifo_per_slot() -> None:
    res = FakeResidency({"a": 1.0}, fits=set(), busy={"a"})
    s = Scheduler(res)
    s.enqueue("d", "r1")
    s.enqueue("d", "r2")
    assert s.busy_slots() == ["a"]
    assert s.ahead("d", "r1") is None
    assert s.ahead("d", "r2") == "r1"
    assert s.on_slot_idle("a") == []
    res._busy.clear()
    assert s.busy_slots() == []
    assert s.on_slot_idle("a") == ["r1"]
    assert s.on_slot_idle("a") == ["r2"]


def test_dequeue_removes_cancelled_waiter_without_disturbing_order() -> None:
    res = FakeResidency({"a": 1.0}, fits=set(), busy={"a"})
    s = Scheduler(res)
    s.enqueue("d", "r1")
    s.enqueue("d", "r2")
    s.enqueue("d", "r3")
    s.dequeue("d", "r2")
    s.dequeue("d", "missing")
    assert s.ahead("d", "r3") == "r1"
    res._busy.clear()
    assert s.on_slot_idle("a") == ["r1"]
    assert s.on_slot_idle("a") == ["r3"]
