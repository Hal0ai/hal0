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


@pytest.mark.parametrize(
    ("base", "updates"),
    [
        ({"name": "chat", "id": 4}, {"id": 4.0}),
        ({"name": "chat", "id": 4}, {"id": "4"}),
        ({"name": "chat", "id": 1}, {"id": True}),
        ({"name": "chat", "id": 4}, {"slot": {"id": 4.0}}),
        ({"name": "chat"}, {"id": False}),
    ],
)
def test_reconcile_compares_identity_by_type_as_well_as_value(base: dict, updates: dict) -> None:
    """``4.0 == 4`` and ``True == 1`` in Python; written to disk they would
    make a token (``4.0``, ``True``) that names no unit or Quadlet file."""
    from hal0.slots.config_write import reconcile_slot_updates

    with pytest.raises(Hal0Error) as exc:
        reconcile_slot_updates({**base, "port": 8081}, updates)
    assert exc.value.code == "slot.identity_key_denied"


def test_a_lookup_past_a_planted_link_finds_nothing(tmp_path: Path) -> None:
    """A read-only lookup answers "not found" instead of raising."""
    from hal0.slots.layout import resolve_slot_stem

    base = tmp_path / "slots"
    base.mkdir()
    (base / "planted.toml").symlink_to(tmp_path / "elsewhere.toml")
    assert resolve_slot_stem(base, "planted") is None
    assert resolve_slot_stem(base, "planted") is None


async def test_the_memory_probes_name_an_id_keyed_slot_by_its_id(tmp_hal0_home: str) -> None:
    from unittest.mock import AsyncMock, patch

    from hal0.config import paths
    from hal0.slots import capacity

    paths.slots_config_dir().mkdir(parents=True, exist_ok=True)
    (paths.slots_config_dir() / "4.toml").write_text(
        'id = 4\nname = "chat"\ndevice = "gpu-rocm"\nprofile = "chat"\n', encoding="utf-8"
    )
    props = AsyncMock(return_value={})
    with patch("hal0.slots.capacity.systemd_props", props):
        await capacity._systemd_unit_mem_bytes("chat")
    assert props.await_args.args[0] == "hal0-slot@4.service"
    assert capacity._instance_token("chat") == "4"
    assert capacity._instance_token("no-such-slot") == "no-such-slot"


def test_the_outside_path_log_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Many distinct planted links cannot grow the dedup set or flood the log."""
    from hal0.slots import layout

    monkeypatch.setattr(layout, "_LOGGED_OUTSIDE", set())
    warned: list[str] = []
    monkeypatch.setattr(layout._log, "warning", lambda msg, *a, **k: warned.append(msg))
    base = tmp_path / "slots"
    base.mkdir()
    for i in range(300):
        (base / f"k{i}.toml").symlink_to(tmp_path / "elsewhere.toml")
        assert layout.resolve_slot_stem(base, f"k{i}") is None
    assert len(layout._LOGGED_OUTSIDE) == layout._LOGGED_OUTSIDE_MAX == 256
    assert len(warned) == 256
