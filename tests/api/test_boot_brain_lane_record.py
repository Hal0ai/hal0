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
from hal0.memory import brain_lane_record
from tests.api.test_memory_admin_routes import client, recorder  # noqa: F401 — fixtures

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
    assert not brain_lane_record.record_path().exists()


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
    path = brain_lane_record.record_path()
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


# ── A bank hal0 empties or recreates gets its records again ───────────────────

_FULL = ["namespace_register", "brain_profile_seed", "self_report"]


@pytest.mark.parametrize(
    "route",
    ["/api/memory/banks/shared/memories?confirm=shared", "/api/memory/banks/shared?confirm=shared"],
    ids=["wipe-memories", "delete-bank"],
)
async def test_a_bank_reset_through_hal0_publishes_again_on_the_next_start(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,  # noqa: F811 — fixture
    recorder: Any,  # noqa: F811 — fixture
    route: str,
) -> None:
    lane = _Lane(monkeypatch)
    await lane.boot()
    await lane.boot()  # a plain restart in between writes nothing
    assert lane.calls == _FULL

    r = client.delete(route)
    assert r.status_code < 300, r.text
    assert any(rq["method"] == "DELETE" for rq in recorder.requests)
    assert not brain_lane_record.record_path().exists()

    await lane.boot()
    assert lane.calls == _FULL * 2


async def test_a_refused_reset_keeps_the_record(
    monkeypatch: pytest.MonkeyPatch,
    client: Any,  # noqa: F811 — fixture
    recorder: Any,  # noqa: F811 — fixture
) -> None:
    """Without the echoed confirm nothing is deleted, so nothing is republished."""
    lane = _Lane(monkeypatch)
    await lane.boot()
    assert client.delete("/api/memory/banks/shared/memories").status_code == 400
    await lane.boot()
    assert lane.calls == _FULL


async def test_seeding_a_missing_bank_publishes_again_on_the_next_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bank wiped outside hal0 comes back through the seed, which drops the record."""
    from hal0.memory import bank_seed

    lane = _Lane(monkeypatch)
    await lane.boot()

    class _Engine:
        async def request_json(self, method: str, path: str, **kw: Any) -> Any:
            if method == "GET":
                raise _NotFound()
            return {}

    class _NotFound(Exception):
        pass

    async def _get(_client: Any, path: str, **kw: Any) -> Any:
        return None  # the bank is missing

    monkeypatch.setattr(bank_seed, "_get", _get)
    out = await bank_seed.seed_missing_banks(_Engine(), {"shared": {"bank": {}}})
    assert out == {"shared": bank_seed.SEEDED}
    assert not brain_lane_record.record_path().exists()

    await lane.boot()
    assert lane.calls == _FULL * 2


async def test_a_seed_that_seeds_nothing_keeps_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.memory import bank_seed

    lane = _Lane(monkeypatch)
    await lane.boot()

    async def _held(_client: Any, bank: str) -> bool:
        return False

    monkeypatch.setattr(bank_seed, "_wants_seeding", _held)
    await bank_seed.seed_missing_banks(object(), {"shared": {"bank": {}}})
    await lane.boot()
    assert lane.calls == _FULL


def test_forget_never_follows_a_linked_state_directory(tmp_path: Path) -> None:
    """``forget`` can run as root (the installer's bank seed). With the state
    directory swapped for a link, a file of the record's name behind it stays."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    planted = elsewhere / brain_lane_record.RECORD_NAME
    planted.write_text("{}", encoding="utf-8")
    state = brain_lane_record.record_path().parent
    state.parent.mkdir(parents=True, exist_ok=True)
    # Like /var/lib/hal0 (hal0:hal0 2775): a group-writable parent is one root
    # does not trust, so nofollow.open_dir does not follow a link inside it.
    state.parent.chmod(0o2775)
    state.symlink_to(elsewhere)

    brain_lane_record.forget("test")

    assert planted.exists()


def test_forget_removes_the_record_in_a_plain_directory() -> None:
    path = brain_lane_record.record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    brain_lane_record.forget("test")
    assert not path.exists()
    brain_lane_record.forget("again")  # nothing to remove: quiet
