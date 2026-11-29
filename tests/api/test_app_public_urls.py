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

from hal0.api._settings_apply import get_registry
from hal0.services.public_url import (
    declared_public_url,
    declared_public_url_and_source,
    public_url_setting,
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


@pytest.mark.parametrize(
    ("service", "key"),
    [
        ("openwebui", "openwebui_public_url"),
        ("comfyui", "comfyui_public_url"),
        ("hermes", "hermes_public_url"),
    ],
)
def test_reader_returns_the_network_setting(service: str, key: str) -> None:
    _write_config(f'[network]\n{key} = "https://app.example.com/"\n')
    assert declared_public_url(service) == "https://app.example.com"


def test_reader_has_nothing_on_a_stock_install() -> None:
    assert declared_public_url("openwebui") == ""
    _write_config("[security]\nrequire_auth = false\n")
    assert declared_public_url("openwebui") == ""


def test_reader_has_nothing_for_a_service_without_a_setting() -> None:
    """Hindsight has no browser page of its own, and an unknown id is not a service."""
    assert declared_public_url("hindsight") == ""
    assert declared_public_url("no-such-service") == ""


def test_setting_wins_over_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A box that set the variable and later fills in the setting gets the setting."""
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://old-chat.example.com")
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    assert declared_public_url("openwebui") == "https://chat.example.com"


def test_variable_still_answers_while_the_setting_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """An update changes nothing for a box that declared the address in api.env."""
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", " https://chat.example.com/ ")
    assert declared_public_url("openwebui") == "https://chat.example.com"
    _write_config('[network]\ncomfyui_public_url = "https://comfyui.example.com"\n')
    assert declared_public_url("openwebui") == "https://chat.example.com"


def test_a_saved_setting_applies_on_the_next_call() -> None:
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    assert declared_public_url("openwebui") == "https://chat.example.com"
    _write_config('[network]\nopenwebui_public_url = "https://talk.example.com"\n')
    assert declared_public_url("openwebui") == "https://talk.example.com"
    _write_config("[network]\n")
    assert declared_public_url("openwebui") == ""


def test_an_unchanged_file_is_not_parsed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The services routes are polled; they must not re-read hal0.toml on every poll."""
    from hal0.config import loader

    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    assert declared_public_url("openwebui") == "https://chat.example.com"

    def _boom(*_a: object, **_k: object) -> None:
        raise AssertionError("hal0.toml was parsed again with the file unchanged")

    monkeypatch.setattr(loader, "load_hal0_config", _boom)
    assert declared_public_url("openwebui") == "https://chat.example.com"
    assert declared_public_url("comfyui") == ""


def test_an_unreadable_config_falls_back_to_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broken hal0.toml must not take the links away from a box that declared them in api.env."""
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://chat.example.com")
    _write_config("[network\nthis is not toml")
    assert declared_public_url("openwebui") == "https://chat.example.com"
    assert declared_public_url("comfyui") == ""


def test_the_reader_says_where_an_address_came_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting or variable: a page can then explain a link whose Settings field is empty."""
    assert declared_public_url_and_source("openwebui") == ("", "")
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://old-chat.example.com")
    assert declared_public_url_and_source("openwebui") == ("https://old-chat.example.com", "env")
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    assert declared_public_url_and_source("openwebui") == ("https://chat.example.com", "setting")
    assert declared_public_url_and_source("comfyui") == ("", "")
    assert declared_public_url_and_source("no-such-service") == ("", "")


@pytest.mark.parametrize(
    "bad",
    [
        "javascript:alert(1)",
        "ftp://chat.example.com",
        "chat.example.com",
        "https://user:pw@chat.example.com",
        "https://chat.example.com/?next=1",
        "https://chat.example.com/" + "a" * 2000,
    ],
)
def test_a_variable_the_setting_would_refuse_is_not_a_link(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, bad: str
) -> None:
    """The variable is held to the setting's rule, and a dropped value is logged once, not per poll."""
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", bad)
    with caplog.at_level("WARNING", logger="hal0.services.public_url"):
        assert declared_public_url_and_source("openwebui") == ("", "")
        assert declared_public_url("openwebui") == ""
    ignored = [r for r in caplog.records if "public_url_variable_ignored" in r.getMessage()]
    assert len(ignored) == 1
    assert "HAL0_OPENWEBUI_PUBLIC_URL" in ignored[0].getMessage()
    # The refused value never reaches the log: it may hold a user name and password.
    assert bad not in ignored[0].getMessage()
    assert "pw@" not in ignored[0].getMessage() and "alert" not in ignored[0].getMessage()


def test_a_variable_is_normalised_like_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", " HTTPS://ComfyUI.Example.com:443/ ")
    assert declared_public_url("comfyui") == "https://comfyui.example.com"
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "http://192.0.2.10:8188")
    assert declared_public_url("comfyui") == "http://192.0.2.10:8188"


def test_the_setting_behind_each_variable_is_named() -> None:
    assert public_url_setting("HAL0_OPENWEBUI_PUBLIC_URL") == "network.openwebui_public_url"
    assert public_url_setting("HAL0_COMFYUI_PUBLIC_URL") == "network.comfyui_public_url"
    assert public_url_setting("HAL0_HERMES_PUBLIC_URL") == "network.hermes_public_url"
    assert public_url_setting("HAL0_ADMIN_KEY") is None
    assert public_url_setting("HAL0_OPENWEBUI_PROBE_URL") is None


# ── GET /api/config/urls ──────────────────────────────────────────────────


def test_urls_behind_a_proxy_use_the_network_setting(client: TestClient) -> None:
    """The reported dead end: behind a proxy, the setting alone brings the link back."""
    before = client.get("/api/config/urls", headers=_PROXY).json()
    assert before["openwebui"] == "" and before["openwebui_reason"] == "proxy_needs_public_url"
    assert before["comfyui"] == "" and before["comfyui_reason"] == "proxy_needs_public_url"
    assert before["hermes"] == "" and before["hermes_enabled"] is False

    _write_config(
        "[network]\n"
        'openwebui_public_url = "https://chat.example.com"\n'
        'comfyui_public_url = "https://comfyui.example.com"\n'
        'hermes_public_url = "https://hermes.example.com"\n'
    )
    after = client.get("/api/config/urls", headers=_PROXY).json()
    assert after["openwebui"] == "https://chat.example.com", after
    assert after["openwebui_reason"] == "", after
    assert after["comfyui"] == "https://comfyui.example.com", after
    assert after["comfyui_reason"] == "" and after["comfyui_public"] is True, after
    assert after["hermes"] == "https://hermes.example.com" and after["hermes_enabled"] is True, (
        after
    )


def test_urls_say_whether_an_address_is_the_setting_or_the_variable(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """``<app>_source``: ``""`` with nothing declared, ``"env"`` for the variable, ``"setting"``
    for hal0.toml, per app, on a direct hit and behind a proxy alike."""
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY):
        body = client.get("/api/config/urls", headers=headers).json()
        assert [body[f"{app}_source"] for app in ("openwebui", "comfyui", "hermes")] == ["", "", ""]

    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://old-chat.example.com")
    monkeypatch.setenv("HAL0_HERMES_PUBLIC_URL", "https://hermes.example.com")
    _write_config('[network]\ncomfyui_public_url = "https://comfyui.example.com"\n')
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["openwebui"] == "https://old-chat.example.com", body
        assert body["openwebui_source"] == "env", body
        assert body["comfyui_source"] == "setting", body
        assert body["hermes_source"] == "env", body

    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    body = client.get("/api/config/urls", headers=_PROXY).json()
    assert body["openwebui"] == "https://chat.example.com", body
    assert body["openwebui_source"] == "setting", body
    assert body["comfyui_source"] == "", body


def test_urls_on_a_direct_hit_prefer_the_network_setting(client: TestClient) -> None:
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
    assert body["openwebui"] == "https://chat.example.com", body
    assert body["comfyui"] == "http://hal0-test.lan:8188", body


# ── GET /api/services/health ──────────────────────────────────────────────
#
# GET /api/services is covered beside its probe stubs in test_services_page.py.


def test_services_health_reports_the_network_setting() -> None:
    from hal0.api.routes import services_health

    assert services_health._openwebui_url() is None
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    assert services_health._openwebui_url() == "https://chat.example.com"


# ── POST /api/settings/network ────────────────────────────────────────────


@pytest.mark.parametrize("key", ["openwebui_public_url", "comfyui_public_url", "hermes_public_url"])
def test_network_edit_sets_and_clears_an_app_address(client: TestClient, key: str) -> None:
    saved = client.post("/api/settings/network", json={key: "HTTPS://App.Example.com/"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["network"][key] == "https://app.example.com"
    assert [c["path"] for c in saved.json()["_hal0"]["changeset"]["changes"]] == [f"network.{key}"]
    assert declared_public_url(key.removesuffix("_public_url")) == "https://app.example.com"

    cleared = client.post("/api/settings/network", json={key: None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["network"][key] is None
    assert declared_public_url(key.removesuffix("_public_url")) == ""


def test_network_edit_brings_the_link_back_without_a_restart(client: TestClient) -> None:
    """End to end: the hint's own instruction, followed from Settings, Network."""
    assert client.get("/api/config/urls", headers=_PROXY).json()["openwebui"] == ""
    saved = client.post(
        "/api/settings/network", json={"openwebui_public_url": "https://chat.example.com"}
    )
    assert saved.status_code == 200, saved.text
    body = client.get("/api/config/urls", headers=_PROXY).json()
    assert body["openwebui"] == "https://chat.example.com", body
    assert body["openwebui_reason"] == "", body


def test_an_app_address_does_not_join_the_origin_allowlist(client: TestClient) -> None:
    """The address is a link target. It grants the app's origin nothing on hal0's API."""
    from hal0.api.agents import _auth

    saved = client.post(
        "/api/settings/network", json={"openwebui_public_url": "https://chat.example.com"}
    )
    assert saved.status_code == 200, saved.text
    assert "https://chat.example.com" not in _auth.allowed_origins()


@pytest.mark.parametrize(
    "bad",
    [
        "chat.example.com",
        "ftp://chat.example.com",
        "javascript:alert(1)",
        "https://user:pw@chat.example.com",
        "https://chat.example.com/?next=1",
        "https://chat.example.com/#frag",
    ],
)
def test_network_edit_refuses_a_bad_app_address_and_writes_nothing(
    client: TestClient, bad: str
) -> None:
    resp = client.post("/api/settings/network", json={"openwebui_public_url": bad})
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "config.invalid"
    assert "network.openwebui_public_url" in resp.json()["error"]["details"]
    assert declared_public_url("openwebui") == ""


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


def test_app_addresses_apply_without_a_restart_in_the_apply_plan() -> None:
    registry = get_registry()
    for key in ("openwebui_public_url", "comfyui_public_url", "hermes_public_url"):
        assert registry[f"network.{key}"] == {"apply_class": "immediate", "services": []}


# ── the Secrets refusal ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "setting"),
    [
        ("HAL0_OPENWEBUI_PUBLIC_URL", "network.openwebui_public_url"),
        ("HAL0_COMFYUI_PUBLIC_URL", "network.comfyui_public_url"),
        ("HAL0_HERMES_PUBLIC_URL", "network.hermes_public_url"),
    ],
)
def test_secrets_refusal_says_where_an_app_address_goes(
    client: TestClient, name: str, setting: str
) -> None:
    """Still refused (#1450), and the message sends the operator to the setting."""
    resp = client.post(f"/api/secrets/{name}", json={"value": "https://chat.example.com"})
    assert resp.status_code == 403, resp.text
    err = resp.json()["error"]
    assert err["code"] == "secret.protected"
    assert err["details"]["setting"] == setting
    assert "Settings" in err["message"] and "Network" in err["message"]
    assert name not in os.environ


def test_secrets_refusal_for_other_reserved_names_is_unchanged(client: TestClient) -> None:
    resp = client.post("/api/secrets/HAL0_ADMIN_KEY", json={"value": "x"})
    assert resp.status_code == 403, resp.text
    err = resp.json()["error"]
    assert err["code"] == "secret.protected"
    assert "setting" not in err["details"]
    assert "hal0 service configuration" in err["message"]
