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
