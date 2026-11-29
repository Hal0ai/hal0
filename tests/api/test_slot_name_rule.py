"""The slot name rule, wherever a caller supplies a slot name.

A slot name becomes file and directory names under ``/etc/hal0/slots`` and
``/var/lib/hal0/slots`` and the slot's systemd unit name, so it must match
``[a-z0-9][a-z0-9_-]{0,31}`` in full. Create and rename refuse anything else
with 400 ``slot.invalid_name``, and so does every ``/api/slots/{name}`` route
for a name that names no slot. A slot stored under a name that breaks the rule
before it was enforced still lists and still deletes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from tests.api.test_slots_routes import (  # noqa: F401  (fixtures)
    container_stub,
    isolated_app,
    isolated_client,
    slot_root,
)
from tests.fixtures.model_registration import register_model_file

BODY = {"model": "qwen3-4b-q4_k_m", "device": "gpu-vulkan", "profile": "chat"}

#: Names outside the rule: whitespace and control characters, upper case,
#: too long, characters outside the set, and anything that is not a single
#: path component.
BAD_NAMES = [
    "fresh\n",
    "fresh\r\n",
    "fre\nsh",
    "fresh\t",
    "fresh\x00",
    "Not Valid",
    "UPPER",
    "a" * 33,
    "-lead",
    "dot.name",
    "sub/dir",
    ".",
    "..",
    "../outside",
]


def _tree(root: Path) -> set[str]:
    """Every path under *root*, minus SQLite's side files (the activity log
    opens its database on the first request, whatever that request does)."""
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if not p.name.endswith(("-wal", "-shm", "-journal"))
    }


def _url(name: str) -> str:
    """The route URL for *name*, percent-encoded. Dots are encoded too: a client
    would otherwise fold a ``..`` segment away before the request leaves."""
    return "/api/slots/" + quote(name, safe="").replace(".", "%2E")


@pytest.mark.parametrize("name", BAD_NAMES)
def test_create_refuses_a_name_outside_the_rule_and_writes_nothing(
    name: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
    tmp_hal0_home: str,
) -> None:
    home = Path(tmp_hal0_home)
    before = _tree(home)

    r = isolated_client.post("/api/slots", json={**BODY, "name": name})

    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.invalid_name"
    assert _tree(home) == before


@pytest.mark.parametrize("name", ["a", "a" * 32, "0x", "a-b_c", "slot-9"])
def test_create_accepts_a_name_at_the_edge_of_the_rule(
    name: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
    tmp_hal0_home: str,
) -> None:
    register_model_file(isolated_client, tmp_hal0_home, "qwen3-4b-q4_k_m")
    r = isolated_client.post("/api/slots", json={**BODY, "name": name})
    assert r.status_code == 201, r.text
    assert (slot_root / f"{name}.toml").is_file()


@pytest.mark.parametrize(
    "new_name", ["../moved", "sub/dir", "Moved", "mo\nved", "mo ved", "moved\x00"]
)
def test_rename_refuses_a_new_name_outside_the_rule(
    new_name: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
    tmp_hal0_home: str,
) -> None:
    """Rename keeps its existing trim of surrounding white space; the name it
    would store must then match the rule."""
    home = Path(tmp_hal0_home)
    before = _tree(home)

    r = isolated_client.post("/api/slots/chat/rename", json={"new_name": new_name})

    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.invalid_name"
    assert _tree(home) == before


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("get", ""),
        ("get", "/config"),
        ("put", "/config"),
        ("delete", ""),
        ("post", "/load"),
        ("post", "/unload"),
        ("post", "/restart"),
        ("get", "/logs"),
        ("get", "/state"),
        ("post", "/rename"),
    ],
)
@pytest.mark.parametrize("name", ["UPPER", "fresh\n", "dot.name", ".."])
def test_a_route_refuses_a_name_outside_the_rule_that_names_no_slot(
    method: str,
    suffix: str,
    name: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    kwargs: dict[str, Any] = {}
    if method in ("put", "post"):
        kwargs["json"] = {"new_name": "fine"} if suffix == "/rename" else {}
    r = getattr(isolated_client, method)(_url(name) + suffix, **kwargs)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.invalid_name"


@pytest.mark.parametrize("legacy", ["Not Valid", "fresh\n", "dot.name", "UPPER"])
def test_a_slot_stored_under_a_name_outside_the_rule_still_lists_and_deletes(
    legacy: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    """Written as the create path wrote it before the rule was enforced."""
    text = (slot_root / "chat.toml").read_text(encoding="utf-8")
    escaped = legacy.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    (slot_root / f"{legacy}.toml").write_text(
        text.replace('name = "chat"', f'name = "{escaped}"').replace("port = 8081", "port = 8099"),
        encoding="utf-8",
    )

    listed = [s.get("name") for s in isolated_client.get("/api/slots").json()]
    assert legacy in listed

    r = isolated_client.delete(_url(legacy))
    assert r.status_code in (200, 204), r.text
    assert not (slot_root / f"{legacy}.toml").exists()
    assert legacy not in [s.get("name") for s in isolated_client.get("/api/slots").json()]


@pytest.mark.parametrize("legacy", ["Not Valid", "fresh\n", "dot.name", "UPPER"])
def test_a_slot_stored_under_a_bad_name_lists_unloads_and_deletes_end_to_end(
    legacy: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
    tmp_hal0_home: str,
) -> None:
    """Written the way the old create path wrote it: the TOML and the state
    directory. List, unload and delete answer below 500, and nothing outside
    the two slot directories changes."""
    home = Path(tmp_hal0_home)
    data_root = home / "var-lib" / "hal0" / "slots"
    text = (slot_root / "chat.toml").read_text(encoding="utf-8")
    escaped = legacy.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    (slot_root / f"{legacy}.toml").write_text(
        text.replace('name = "chat"', f'name = "{escaped}"').replace("port = 8081", "port = 8099"),
        encoding="utf-8",
    )
    (data_root / legacy).mkdir(parents=True, exist_ok=True)

    def outside() -> set[str]:
        return {
            p for p in _tree(home) if not p.startswith(("etc/hal0/slots", "var-lib/hal0/slots"))
        }

    before = outside()
    listed = isolated_client.get("/api/slots")
    assert listed.status_code == 200, listed.text
    assert legacy in [s.get("name") for s in listed.json()]

    unload = isolated_client.post(_url(legacy) + "/unload")
    assert unload.status_code < 500, unload.text
    delete = isolated_client.delete(_url(legacy))
    assert delete.status_code in (200, 204), delete.text

    assert not (slot_root / f"{legacy}.toml").exists()
    assert outside() == before
