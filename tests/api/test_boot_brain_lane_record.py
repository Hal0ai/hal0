"""#4225: the brain lane writes a card only when it changed, one self-report per
version, and nothing while memory writes are paused.

The lane's three publishing phases are fakes that count their calls (the same
shape as ``test_boot_brain_lane_replay.py``); the cards' real builders supply
the content the record compares. The record lives in each test's temp
directory (``tests/conftest.py``); no memory engine is involved.
"""

from __future__ import annotations

import itertools
import json
import types
from pathlib import Path
from typing import Any

import pytest

import hal0.agents.hermes_provision as hp
import hal0.api as api
from hal0.api import BootState, _boot_brain_lane

_STEPS = (
    ("namespace_register", "registered"),
    ("brain_profile_seed", "registered"),
    ("self_report", "published"),
)


class _Result:
    def __init__(self, details: dict[str, Any]) -> None:
        self.details = details


class _Healthy:
    degraded = False


class _Degraded:
    degraded = True

    def __init__(self) -> None:
        self.volatile_writes = 0


def _app(provider: Any) -> Any:
    return types.SimpleNamespace(state=types.SimpleNamespace(memory_provider=provider))


class _Lane:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, failing: frozenset[str] = frozenset()
    ) -> None:
        self.calls: list[str] = []
        self.provider: Any = _Healthy()
        self.failing = failing
        for name, key in _STEPS:
            monkeypatch.setattr(hp, f"_phase_{name}", self._phase(name, key))

    def _phase(self, name: str, key: str) -> Any:
        def phase(ctx: Any, *a: Any, **k: Any) -> _Result:
            self.calls.append(name)
            if getattr(self.provider, "degraded", False):
                self.provider.volatile_writes += 1
            return _Result({key: name not in self.failing})

        return phase

    async def boot(self) -> tuple[str, ...]:
        return await _boot_brain_lane(_app(self.provider), BootState())


@pytest.fixture(autouse=True)
def _ticking_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each card build gets a new registered_at, as on a real start."""
    ticks = itertools.count()
    monkeypatch.setattr(hp, "_utcnow", lambda: f"2026-11-29T00:00:{next(ticks):02d}Z")


@pytest.fixture(autouse=True)
def _gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.memory import write_gate

    monkeypatch.setattr(write_gate, "read_gate", lambda path=None: None)


async def test_a_second_start_with_nothing_changed_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane = _Lane(monkeypatch)
    await lane.boot()
    await lane.boot()
    assert lane.calls == ["namespace_register", "brain_profile_seed", "self_report"]


async def test_a_changed_card_is_written_again(monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(monkeypatch)
    await lane.boot()
    real = hp._build_brain_identity_card

    def _new_text() -> dict[str, Any]:
        card = real()
        card["text"] += " It now also runs benchmarks."
        return card

    monkeypatch.setattr(hp, "_build_brain_identity_card", _new_text)
    await lane.boot()
    assert lane.calls[3:] == ["brain_profile_seed"]


async def test_a_new_version_writes_both_cards_and_one_more_self_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane = _Lane(monkeypatch)
    await lane.boot()
    monkeypatch.setattr(hp, "_hal0_version_string", lambda: "9.9.9")
    await lane.boot()
    await lane.boot()
    assert lane.calls[3:] == ["namespace_register", "brain_profile_seed", "self_report"]


async def test_nothing_is_written_while_memory_writes_are_paused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hal0.memory import write_gate

    monkeypatch.setattr(write_gate, "read_gate", lambda path=None: {"reason": "embedder_switch"})
    lane = _Lane(monkeypatch)
    assert await lane.boot() == ()
    assert lane.calls == []
    assert not api._brain_lane_record_path().exists()


async def test_a_write_the_volatile_fallback_swallowed_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane = _Lane(monkeypatch)
    lane.provider = _Degraded()
    await lane.boot()
    lane.provider = _Healthy()
    await lane.boot()
    assert lane.calls == ["namespace_register", "brain_profile_seed", "self_report"] * 2


async def test_a_failed_publish_is_tried_again_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(monkeypatch, failing=frozenset({"self_report"}))
    await lane.boot()
    lane.failing = frozenset()
    await lane.boot()
    assert lane.calls[3:] == ["self_report"]


async def test_an_unreadable_record_writes_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(monkeypatch)
    path = api._brain_lane_record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    await lane.boot()
    assert lane.calls == ["namespace_register", "brain_profile_seed", "self_report"]
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {
        "namespace_register",
        "brain_profile_seed",
        "self_report",
    }


def test_the_fingerprint_ignores_only_the_build_time() -> None:
    card = {"text": "a", "metadata": {"hal0_state": {"registered_at": "t1", "hal0_version": "1"}}}
    later = {"text": "a", "metadata": {"hal0_state": {"registered_at": "t2", "hal0_version": "1"}}}
    changed = {
        "text": "b",
        "metadata": {"hal0_state": {"registered_at": "t1", "hal0_version": "1"}},
    }
    assert api._card_fingerprint(card) == api._card_fingerprint(later)
    assert api._card_fingerprint(card) != api._card_fingerprint(changed)
    assert card["metadata"]["hal0_state"]["registered_at"] == "t1"  # input untouched
