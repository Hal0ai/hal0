"""A slot's name and id cannot be changed through a config write.

The name and the id decide the slot's file names and its unit and container
names (the id wins when set). A rename goes through the rename route, which
holds the new name to the slot name rule; the id is hal0's. A config write or
a create body that would change either is refused with 400
``slot.identity_key_denied``. Sending the value the slot already has, as a
client that writes back a whole config does, is allowed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.api.test_slots_routes import (  # noqa: F401  (fixtures)
    container_stub,
    isolated_app,
    isolated_client,
    slot_root,
)
from tests.fixtures.model_registration import register_model_file


@pytest.mark.parametrize(
    "body",
    [
        {"name": "other"},
        {"name": "../outside"},
        {"id": "../outside"},
        {"id": "x"},
        {"id": 7},
        {"slot": {"name": "other"}},
        {"slot": {"id": "x"}},
        {"device": "gpu-vulkan", "name": "other"},
    ],
)
def test_put_config_refuses_to_change_name_or_id_and_keeps_the_file(
    body: dict[str, Any],
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    before = (slot_root / "chat.toml").read_bytes()
    r = isolated_client.put("/api/slots/chat/config", json=body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.identity_key_denied"
    assert (slot_root / "chat.toml").read_bytes() == before


@pytest.mark.parametrize("body", [{"name": "chat"}, {"name": "chat", "device": "gpu-vulkan"}])
def test_put_config_accepts_the_name_the_slot_already_has(
    body: dict[str, Any],
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    r = isolated_client.put("/api/slots/chat/config", json=body)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("extra", [{"id": "x"}, {"id": 7}, {"slot": {"name": "other"}}])
def test_create_refuses_an_id_or_a_second_name_in_the_body(
    extra: dict[str, Any],
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
    tmp_hal0_home: str,
) -> None:
    register_model_file(isolated_client, tmp_hal0_home, "qwen3-4b-q4_k_m")
    body = {
        "name": "fresh",
        "model": "qwen3-4b-q4_k_m",
        "device": "gpu-vulkan",
        "profile": "chat",
        **extra,
    }
    r = isolated_client.post("/api/slots", json=body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.identity_key_denied"
    assert not (slot_root / "fresh.toml").exists()


@pytest.mark.parametrize(
    ("alias", "canonical"), [("qwen3:4b", "flm"), ("qwen3-4b", "flm"), ("embed-rerank", "rerank")]
)
def test_a_slot_alias_resolves_to_its_canonical_slot(
    alias: str,
    canonical: str,
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    """An alias (hal0.slots.routing.SLOT_ALIASES) passes the name rule and
    reaches the slot it stands for."""
    text = (slot_root / "chat.toml").read_text(encoding="utf-8")
    (slot_root / f"{canonical}.toml").write_text(
        text.replace('name = "chat"', f'name = "{canonical}"').replace(
            "port = 8081", "port = 8097"
        ),
        encoding="utf-8",
    )
    r = isolated_client.get("/api/slots/" + alias)
    assert r.status_code == 200, r.text
    assert r.json()["name"] == canonical
