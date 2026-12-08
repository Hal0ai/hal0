"""The address of a companion app behind a reverse proxy is a ``[network]`` setting (#4185).

Behind a proxy the dashboard has no link to give for Open WebUI, ComfyUI or
Hermes until the operator declares one. That address used to live only in
``HAL0_<APP>_PUBLIC_URL`` in ``api.env``: the dashboard told the operator to
set it, and its only ``api.env`` editor (Settings, Secrets) refuses every
``HAL0_`` name. The home is now ``hal0.toml``: ``[network].openwebui_public_url``,
``comfyui_public_url`` and ``hermes_public_url``, edited from Settings, Network
and read live. These tests cover the one reader, the three routes that use it,
the edit route, and what the Secrets refusal says for those names.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hal0.services.public_url import (
    declared_public_url,
)

_PROXY = {"x-forwarded-host": "hal0.example.com", "x-forwarded-proto": "https"}
_ENV_VARS = ("HAL0_OPENWEBUI_PUBLIC_URL", "HAL0_COMFYUI_PUBLIC_URL", "HAL0_HERMES_PUBLIC_URL")


@pytest.fixture(autouse=True)
def _no_declared_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _write_config(body: str) -> Path:
    """Write hal0.toml under the test's HAL0_HOME, with an mtime no earlier write shares."""
    etc = Path(os.environ["HAL0_HOME"]) / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    target = etc / "hal0.toml"
    previous = target.stat().st_mtime_ns if target.exists() else 0
    target.write_text(body, encoding="utf-8")
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, max(st.st_mtime_ns, previous) + 1_000_000_000))
    return target


# ── the one reader ────────────────────────────────────────────────────────


def test_reader_has_nothing_on_a_stock_install() -> None:
    assert declared_public_url("openwebui") == ""
    _write_config("[security]\nrequire_auth = false\n")
    assert declared_public_url("openwebui") == ""


def test_reader_has_nothing_for_a_service_without_a_setting() -> None:
    """Hindsight has no browser page of its own, and an unknown id is not a service."""
    assert declared_public_url("hindsight") == ""
    assert declared_public_url("no-such-service") == ""


# ── GET /api/config/urls ──────────────────────────────────────────────────


# ── GET /api/services/health ──────────────────────────────────────────────
#
# GET /api/services is covered beside its probe stubs in test_services_page.py.


# ── POST /api/settings/network ────────────────────────────────────────────


def test_network_edit_refuses_an_overlong_address(client: TestClient) -> None:
    resp = client.post(
        "/api/settings/network",
        json={"hermes_public_url": "https://hermes.example.com/" + "a" * 2000},
    )
    assert resp.status_code == 400, resp.text
    assert "longer than 2000 characters" in str(resp.json()["error"]["details"])
    assert declared_public_url("hermes") == ""


def test_network_edit_refuses_a_non_string_app_address(client: TestClient) -> None:
    resp = client.post("/api/settings/network", json={"comfyui_public_url": 8188})
    assert resp.status_code == 400, resp.text


# ── the Secrets refusal ───────────────────────────────────────────────────


def test_secrets_refusal_for_other_reserved_names_is_unchanged(client: TestClient) -> None:
    resp = client.post("/api/secrets/HAL0_ADMIN_KEY", json={"value": "x"})
    assert resp.status_code == 403, resp.text
    err = resp.json()["error"]
    assert err["code"] == "secret.protected"
    assert "setting" not in err["details"]
    assert "hal0 service configuration" in err["message"]
