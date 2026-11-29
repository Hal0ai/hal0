"""SlotManager.create holds every caller to the slot name rule, not only the route."""

from __future__ import annotations

from pathlib import Path

import pytest

from hal0.errors import Hal0Error
from hal0.slots.manager import SlotManager
from hal0.slots.naming import is_valid_slot_name


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("a", True),
        ("a" * 32, True),
        ("a-b_c9", True),
        ("0x", True),
        ("a" * 33, False),
        ("", False),
        ("-a", False),
        ("_a", False),
        ("A", False),
        ("a.b", False),
        ("a/b", False),
        ("a\n", False),
        ("a\r\n", False),
        ("\na", False),
        ("a b", False),
        (None, False),
        (7, False),
    ],
)
def test_is_valid_slot_name(name: object, ok: bool) -> None:
    assert is_valid_slot_name(name) is ok


@pytest.mark.parametrize("name", ["../outside", "sub/dir", "fresh\n", "UPPER"])
async def test_create_refuses_a_name_outside_the_rule(tmp_hal0_home: str, name: str) -> None:
    home = Path(tmp_hal0_home)
    before = {str(p) for p in home.rglob("*")}
    with pytest.raises(Hal0Error) as exc:
        await SlotManager().create(name, {"device": "gpu-vulkan", "profile": "chat"})
    assert exc.value.code == "slot.invalid_name"
    assert {str(p) for p in home.rglob("*")} == before


# ── identity keys on the shared write path ──────────────────────────────────


@pytest.mark.parametrize(
    "updates",
    [{"name": "other"}, {"id": "x"}, {"id": 3}, {"slot": {"name": "other"}}, {"slot": {"id": "x"}}],
)
def test_reconcile_refuses_to_change_name_or_id(updates: dict) -> None:
    from hal0.slots.config_write import reconcile_slot_updates

    with pytest.raises(Hal0Error) as exc:
        reconcile_slot_updates({"name": "chat", "port": 8081}, updates)
    assert exc.value.code == "slot.identity_key_denied"


def test_reconcile_allows_the_values_the_slot_already_has() -> None:
    from hal0.slots.config_write import reconcile_slot_updates

    out = reconcile_slot_updates({"name": "chat", "id": 4, "port": 8081}, {"name": "chat", "id": 4})
    assert out["name"] == "chat"
    assert out["id"] == 4


async def test_update_config_refuses_to_change_the_name(tmp_hal0_home: str) -> None:
    sm = SlotManager()
    await sm.create("chat", {"device": "gpu-rocm", "profile": "chat", "port": 18081})
    with pytest.raises(Hal0Error) as exc:
        await sm.update_config("chat", {"name": "../outside"})
    assert exc.value.code == "slot.identity_key_denied"
    assert (await sm.get_config("chat"))["name"] == "chat"


# ── runtime artefact names are built from a checked token ───────────────────


@pytest.mark.parametrize("token", ["../outside", "a/b", "..", ".", "", "a\x00b"])
def test_artefact_names_refuse_a_token_that_is_not_one_path_component(token: str) -> None:
    from hal0.slots.naming import slot_container_name, slot_quadlet_name, slot_unit_name

    for build in (slot_unit_name, slot_quadlet_name, slot_container_name):
        with pytest.raises(Hal0Error) as exc:
            build(token)
        assert exc.value.code == "slot.invalid_name"


@pytest.mark.parametrize("token", ["chat", "12", "Not Valid"])
def test_artefact_names_keep_any_token_that_stays_one_component(token: str) -> None:
    from hal0.slots.naming import slot_container_name, slot_quadlet_name, slot_unit_name

    assert slot_unit_name(token) == f"hal0-slot@{token}.service"
    assert slot_quadlet_name(token) == f"hal0-slot@{token}.container"
    assert slot_container_name(token) == f"hal0-slot-{token}"


def test_a_lookup_by_a_key_that_is_not_one_component_finds_nothing(tmp_hal0_home: str) -> None:
    from hal0.config import paths
    from hal0.slots.layout import resolve_slot_stem

    assert resolve_slot_stem(paths.slots_config_dir(), "../outside") is None
    assert resolve_slot_stem(paths.slots_config_dir(), "a/b") is None
