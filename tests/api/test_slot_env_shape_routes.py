"""The slot routes refuse a ``[server].env`` that is not plain assignments."""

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


@pytest.mark.parametrize("env", [{"FOO\n": "x"}, {"FOO BAR": "x"}, {"FOO": "a\nb"}])
def test_put_config_refuses_it_and_keeps_the_file(
    env: dict[str, str],
    slot_root: Path,  # noqa: F811
    container_stub: dict[str, Any],  # noqa: F811
    isolated_client: TestClient,  # noqa: F811
) -> None:
    before = (slot_root / "chat.toml").read_bytes()
    r = isolated_client.put("/api/slots/chat/config", json={"server": {"env": env}})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.env_invalid"
    assert (slot_root / "chat.toml").read_bytes() == before


def test_create_refuses_it(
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
        "server": {"env": {"FOO\n": "x"}},
    }
    r = isolated_client.post("/api/slots", json=body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "slot.env_invalid"
    assert not (slot_root / "fresh.toml").exists()
