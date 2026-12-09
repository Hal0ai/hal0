"""Helper calls on a one-slot box (#4535): one resolver, written to every profile."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from hal0.agents import hermes_provision as hp
from hal0.agents.role_slots import (
    RoleSlotCandidate,
    candidate_from_slot_mapping,
    resolve_helper_slot,
)

BASE = "http://127.0.0.1:8080/v1"


def _slot(name: str, **values: Any) -> RoleSlotCandidate:
    defaults: dict[str, Any] = {
        "slot_id": f"slot-{name}",
        "label": name,
        "name": name,
        "model": f"model-{name}",
        "ready": True,
        "capabilities": ("llm",),
    }
    defaults.update(values)
    return RoleSlotCandidate(**defaults)


def _mappings(*slots: RoleSlotCandidate) -> list[dict[str, Any]]:
    return [
        {
            "id": s.slot_id,
            "name": s.name,
            "label": s.label,
            "model": s.model,
            "ready": True,
            "state": "ready",
            "capabilities": list(s.capabilities),
        }
        for s in slots
    ]


def test_one_slot_box_has_no_helper_slot() -> None:
    assert resolve_helper_slot("", [_slot("agent")]) is None


def test_two_slot_box_picks_the_second_slot() -> None:
    pick = resolve_helper_slot("", [_slot("agent"), _slot("small")])
    assert pick is not None and pick.name == "small"


def test_a_slot_without_a_model_is_not_a_helper() -> None:
    assert resolve_helper_slot("", [_slot("agent"), _slot("empty", model="")]) is None


def test_a_non_text_slot_is_not_a_helper() -> None:
    assert resolve_helper_slot("", [_slot("agent"), _slot("img", capabilities=("image",))]) is None


def test_explicit_name_names_a_slot_and_a_missing_name_gives_none() -> None:
    slots = [_slot("agent"), _slot("a"), _slot("b")]
    chosen = resolve_helper_slot("b", slots)
    assert chosen is not None and chosen.name == "b"
    assert resolve_helper_slot("gone", slots) is None


def test_off_never_picks_a_slot() -> None:
    assert resolve_helper_slot("off", [_slot("agent"), _slot("small")]) is None


def test_one_slot_provisions_the_model_title_step_off() -> None:
    aux = hp.helper_auxiliary(_mappings(_slot("agent")), "", hal0_base_url=BASE)
    assert aux["title_generation"]["model_upgrade_enabled"] is False
    assert all(aux[t]["model"] == "" for t in ("title_generation", "compression", "mcp"))


def test_two_slots_point_the_helper_tasks_at_the_second() -> None:
    aux = hp.helper_auxiliary(_mappings(_slot("agent"), _slot("small")), "", hal0_base_url=BASE)
    assert aux["title_generation"]["model_upgrade_enabled"] is True
    assert {aux[t]["model"] for t in ("title_generation", "compression", "mcp")} == {"model-small"}


def test_candidate_mapping_round_trips() -> None:
    assert candidate_from_slot_mapping(_mappings(_slot("x"))[0]).name == "x"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("hal0.service_identity.service_key", lambda prefer=None: "svc-key")
    h = tmp_path / "hh"
    (h / "profiles" / "coder").mkdir(parents=True)
    return h


def _doc(home: Path) -> dict[str, Any]:
    return yaml.safe_load((home / "profiles" / "coder" / "config.yaml").read_text())


def test_reprovision_changes_only_hals_helper_entries(home: Path) -> None:
    cfg = home / "profiles" / "coder" / "config.yaml"
    cfg.write_text(
        "model:\n  default: a\n"
        "auxiliary:\n  vision:\n    model: mine\n  compression:\n    threshold: 0.7\n"
        "agent:\n  disabled_toolsets: [terminal]\n  max_turns: 9\n"
    )
    one = hp.helper_auxiliary(_mappings(_slot("agent")), "", hal0_base_url=BASE)
    hp.wire_named_profiles(home, terminal_enabled=False, auxiliary=one)
    first = _doc(home)
    assert first["auxiliary"]["title_generation"]["model_upgrade_enabled"] is False
    assert first["auxiliary"]["vision"] == {"model": "mine"}
    assert first["auxiliary"]["compression"]["threshold"] == 0.7
    assert first["agent"]["max_turns"] == 9
    toolsets = first["agent"]["disabled_toolsets"]

    # a second slot appears: the same loop repoints the helper tasks
    two = hp.helper_auxiliary(_mappings(_slot("agent"), _slot("small")), "", hal0_base_url=BASE)
    hp.wire_named_profiles(home, terminal_enabled=False, auxiliary=two)
    second = _doc(home)
    assert second["auxiliary"]["compression"]["model"] == "model-small"
    assert second["auxiliary"]["compression"]["threshold"] == 0.7
    assert second["auxiliary"]["title_generation"]["model_upgrade_enabled"] is True
    assert second["auxiliary"]["vision"] == {"model": "mine"}
    assert second["agent"]["disabled_toolsets"] == toolsets

    # it goes away again: nothing stale points at it
    hp.wire_named_profiles(home, terminal_enabled=False, auxiliary=one)
    third = _doc(home)
    assert third["auxiliary"]["compression"]["model"] == ""
    assert third["auxiliary"]["title_generation"]["model_upgrade_enabled"] is False
    assert third["agent"]["disabled_toolsets"] == toolsets


# ── resolve_extraction_slot: memory extraction falls back to the helper slot (#4535) ──


def _rows(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [{"name": n, "model_id": f"m-{n}", "context_length": c} for n, c in pairs]


def _extraction(slots: list[dict[str, Any]], helper: str | None = "", **kw: Any):
    from hal0.agents.role_slots import resolve_extraction_slot

    args: dict[str, Any] = {
        "extraction_model": None,
        "extraction_slot": "memory",
        "helper_setting": helper,
        "slots": slots,
        "min_context": 8192,
    }
    args.update(kw)
    return resolve_extraction_slot(**args)


def test_extraction_prefers_the_memory_slot_when_it_has_a_model() -> None:
    pick = _extraction(_rows(("agent", 65536), ("memory", 32768), ("utility", 32768)))
    assert (pick.slot, pick.reason) == ("memory", "memory slot")


def test_extraction_uses_the_helper_slot_when_memory_has_no_model() -> None:
    pick = _extraction(_rows(("agent", 65536), ("utility", 32768)))
    assert (pick.slot, pick.reason) == ("utility", "helper slot")


def test_extraction_uses_the_named_helper_slot() -> None:
    pick = _extraction(_rows(("agent", 65536), ("small", 16384), ("utility", 32768)), "small")
    assert pick.slot == "small"


def test_extraction_waits_on_a_one_slot_box() -> None:
    """#4591: no model on memory and no helper means wait, not the agent."""
    pick = _extraction(_rows(("agent", 65536)))
    assert (pick.slot, pick.serving, pick.reason) == (
        "memory",
        "waiting",
        "waiting for a memory model",
    )


def test_extraction_ignores_a_helper_that_is_off() -> None:
    pick = _extraction(_rows(("agent", 65536), ("utility", 32768)), "off")
    assert (pick.slot, pick.serving) == ("memory", "waiting")


def test_extraction_skips_a_helper_whose_window_is_too_small() -> None:
    pick = _extraction(_rows(("agent", 65536), ("utility", 4096)))
    assert (pick.slot, pick.serving) == ("memory", "waiting")
    assert "window too small" in pick.reason


def test_extraction_explicit_slot_and_upstream_win_over_the_helper() -> None:
    rows = _rows(("agent", 65536), ("utility", 32768), ("other", 32768))
    assert _extraction(rows, extraction_slot="other").slot == "other"
    up = _extraction(rows, extraction_model="MiniMax-M2.5")
    assert (up.upstream, up.reason) == ("MiniMax-M2.5", "upstream model")
