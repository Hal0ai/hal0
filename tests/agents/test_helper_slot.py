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
