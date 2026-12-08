"""Tests for /api/config/urls.

The dashboard reads this endpoint on mount to discover the right
hostnames for the API and the OpenWebUI Chat link, plus a runtime flag
saying whether the OpenWebUI unit is actually up.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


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


def test_urls_returns_three_required_keys(client: TestClient) -> None:
    """All three keys land in the response, with the documented types."""
    resp = client.get("/api/config/urls")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) >= {"api", "openwebui", "openwebui_enabled"}
    assert isinstance(body["api"], str) and body["api"].startswith("http://")
    assert isinstance(body["openwebui"], str) and body["openwebui"].startswith("http://")
    assert isinstance(body["openwebui_enabled"], bool)


def test_urls_use_request_host(client: TestClient) -> None:
    """Both URLs echo the hostname the request came in on (not localhost)."""
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    assert "hal0-test.lan" in body["api"], body
    assert "hal0-test.lan" in body["openwebui"], body
    # LAN-direct fallback: port :3001 for the chat link.
    assert body["openwebui"].endswith(":3001")


def test_urls_api_port_honours_env(
    monkeypatch,
    client: TestClient,
) -> None:
    """HAL0_PORT shifts the api URL port but not the openwebui port."""
    monkeypatch.setenv("HAL0_PORT", "9090")
    resp = client.get("/api/config/urls")
    body = resp.json()
    assert body["api"].endswith(":9090"), body["api"]
    assert body["openwebui"].endswith(":3001"), body["openwebui"]


def test_urls_openwebui_enabled_false_when_systemctl_missing(
    monkeypatch,
    client: TestClient,
) -> None:
    """If systemctl can't be exec'd, openwebui_enabled is False (not an error)."""
    # Point PATH at an empty dir so systemctl isn't found.
    monkeypatch.setenv("PATH", "/nonexistent-path-for-tests")
    resp = client.get("/api/config/urls")
    assert resp.status_code == 200
    assert resp.json()["openwebui_enabled"] is False


def test_urls_behind_proxy_without_public_url_has_no_openwebui_link(
    monkeypatch,
    client: TestClient,
) -> None:
    """Behind a proxy the forwarded host is the proxy, so :3001 there is not Open WebUI (#3381)."""
    # `openwebui_enabled` shells out to the *real* systemctl on whatever host
    # runs this test — on a dev box with hal0-openwebui.service genuinely
    # active it would come back True regardless of test config, leaking host
    # state into an assertion that only cares about URL shape. Stub it so
    # the test is hermetic across hosts.
    with patch(
        "hal0.api.routes.config._openwebui_is_active",
        new_callable=AsyncMock,
        return_value=False,
    ):
        resp = client.get(
            "/api/config/urls",
            headers={
                "x-forwarded-host": "ai-dev.example.com",
                "x-forwarded-proto": "https",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["openwebui"] == "", body
    assert body["openwebui_reason"] == "proxy_needs_public_url", body
    assert body["openwebui_enabled"] is False, body
    assert body["api"] == "https://ai-dev.example.com", body


def test_urls_public_url_setting_wins_behind_proxy(
    client: TestClient,
) -> None:
    """[network].openwebui_public_url is the canonical override for proxy deploys."""
    _write_config('[network]\nopenwebui_public_url = "https://hal0-chat.example.com/"\n')
    resp = client.get(
        "/api/config/urls",
        headers={
            "x-forwarded-host": "hal0.example.com",
            "x-forwarded-proto": "https",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    # Trailing slash stripped so links concat predictably.
    assert body["openwebui"] == "https://hal0-chat.example.com", body
    assert body["openwebui_reason"] == "", body
    assert body["api"] == "https://hal0.example.com", body


def test_urls_public_url_setting_overrides_lan_direct(
    client: TestClient,
) -> None:
    """The setting also overrides the LAN-direct host:3001 default."""
    _write_config('[network]\nopenwebui_public_url = "http://chat.lan:7000"\n')
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    body = resp.json()
    assert body["openwebui"] == "http://chat.lan:7000", body


def test_urls_hermes_keys_present_and_hidden_by_default(client: TestClient) -> None:
    """Hermes keys are always present; hidden (loopback) without the env var.

    Hermes' dashboard binds 127.0.0.1:9119 so there's no browser-reachable
    host:port fallback — a stock install advertises no hermes link.
    """
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) >= {"hermes", "hermes_enabled"}
    assert body["hermes"] == "", body
    assert body["hermes_enabled"] is False, body


def test_urls_hermes_public_url_setting_wins(
    client: TestClient,
) -> None:
    """[network].hermes_public_url is the canonical override for the hermes link."""
    _write_config('[network]\nhermes_public_url = "https://hermes.example.com/"\n')
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    # Trailing slash stripped so links concat predictably.
    assert body["hermes"] == "https://hermes.example.com", body
    assert body["hermes_enabled"] is True, body


def test_urls_hermes_advertised_even_behind_proxy(
    client: TestClient,
) -> None:
    """The hermes public URL is honoured on reverse-proxy deploys too."""
    _write_config('[network]\nhermes_public_url = "https://hermes.example.com"\n')
    resp = client.get(
        "/api/config/urls",
        headers={
            "x-forwarded-host": "hal0.example.com",
            "x-forwarded-proto": "https",
        },
    )
    body = resp.json()
    assert body["hermes"] == "https://hermes.example.com", body
    assert body["hermes_enabled"] is True, body


def test_urls_comfyui_lan_direct_default_port_8188(client: TestClient) -> None:
    """ComfyUI's own web UI is advertised at the request host on :8188.

    The dashboard is served from :8080; ComfyUI's frontend lives on the
    runtime host's :8188, so a LAN-direct hit derives ``http://<host>:8188``.
    """
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["comfyui"] == "http://hal0-test.lan:8188", body


def test_urls_comfyui_public_url_setting_wins(
    client: TestClient,
) -> None:
    """[network].comfyui_public_url is the canonical override.

    This is how a reverse-proxy deploy points the ComfyUI link at a clean
    HTTPS hostname (e.g. ``https://comfyui.example.com``) instead of the
    mixed-content ``http://<host>:8188`` that a browser on an HTTPS
    dashboard would block.
    """
    _write_config('[network]\ncomfyui_public_url = "https://comfyui.example.com/"\n')
    resp = client.get(
        "/api/config/urls",
        headers={
            "x-forwarded-host": "hal0.example.com",
            "x-forwarded-proto": "https",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    # Trailing slash stripped so links concat predictably.
    assert body["comfyui"] == "https://comfyui.example.com", body


def test_urls_comfyui_behind_proxy_without_a_setting_has_no_link(client: TestClient) -> None:
    """Behind a proxy with no declared ComfyUI URL there is no link, and a reason (#3381).

    The forwarded host is the proxy; its :8188 is not ComfyUI.
    """
    resp = client.get(
        "/api/config/urls",
        headers={
            "x-forwarded-host": "hal0.example.com",
            "x-forwarded-proto": "https",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["comfyui"] == "", body
    assert body["comfyui_reason"] == "proxy_needs_public_url", body
    assert body["comfyui_public"] is False, body


def test_urls_reasons_are_empty_on_a_direct_hit_and_with_declared_urls(client: TestClient) -> None:
    """``*_reason`` is ``""`` whenever the link is set: a direct hit, or a declared URL via a proxy."""
    body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
    assert body["openwebui_reason"] == "" and body["comfyui_reason"] == "", body
    _write_config(
        "[network]\n"
        'comfyui_public_url = "https://comfyui.example.com"\n'
        'openwebui_public_url = "https://chat.example.com"\n'
    )
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["openwebui_reason"] == "" and body["comfyui_reason"] == "", body


def test_urls_proxy_reasons_are_per_app(client: TestClient) -> None:
    """Declaring one app's URL does not hide the other's reason."""
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["openwebui"] == "https://chat.example.com", body
    assert body["openwebui_reason"] == "", body
    assert body["comfyui"] == "" and body["comfyui_reason"] == "proxy_needs_public_url", body


_PROXY_HEADERS = {"x-forwarded-host": "hal0.example.com", "x-forwarded-proto": "https"}


def test_urls_comfyui_lan_follows_the_listen_knob(monkeypatch, client: TestClient) -> None:
    """``comfyui_lan`` says whether the derived ``http://<host>:8188`` answers off the box.

    ADR-0041: it is true under ``[network].comfyui_listen = "lan"`` (the default) and false under
    ``"loopback"``, in every response shape, and independent of ``comfyui_public``.
    """
    for mode, expected in (("lan", True), ("loopback", False)):
        monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda m=mode: m)
        for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
            body = client.get("/api/config/urls", headers=headers).json()
            assert body["comfyui_lan"] is expected, (mode, body)
            assert body["comfyui_public"] is False, body
        _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
        body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
        assert body["comfyui_lan"] is expected, (mode, body)


def test_urls_comfyui_public_false_without_a_setting(client: TestClient) -> None:
    """``comfyui_public`` is false while the link is only the one derived from the request host.

    Under ``[network].comfyui_listen = "loopback"`` that derived link does not answer from another
    machine. The flag is how the dashboard tells it from a URL the operator declared.
    """
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui_public"] is False, body


def test_urls_comfyui_public_true_when_the_setting_is_set(client: TestClient) -> None:
    """A declared ComfyUI URL means the link is the operator's, in every response shape."""
    _write_config('[network]\ncomfyui_public_url = "https://comfyui.example.com"\n')
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui"] == "https://comfyui.example.com", body
        assert body["comfyui_public"] is True, body

    # The OpenWebUI public-URL branch builds its own payload.
    _write_config(
        "[network]\n"
        'comfyui_public_url = "https://comfyui.example.com"\n'
        'openwebui_public_url = "https://chat.example.com"\n'
    )
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui_public"] is True, body


def test_urls_comfyui_public_false_for_a_blank_setting(client: TestClient) -> None:
    """A blank value declares no URL."""
    for value in ('""', '"   "'):
        _write_config(f"[network]\ncomfyui_public_url = {value}\n")
        body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
        assert body["comfyui"] == "http://hal0-test.lan:8188", body
        assert body["comfyui_public"] is False, body


# ── LAN-IP fallback links (#3382) ────────────────────────────────────────────


def _lan(monkeypatch, ip: str | None) -> None:
    monkeypatch.setattr("hal0.config.network.primary_lan_ip", lambda: ip)


def test_urls_ip_fallback_next_to_a_name_based_link(monkeypatch, client: TestClient) -> None:
    """A ``.local`` hit also gets the same apps on the box's LAN address."""
    _lan(monkeypatch, "192.0.2.10")
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "lan")
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["openwebui"] == "http://hal0.local:3001", body
    assert body["openwebui_ip"] == "http://192.0.2.10:3001", body
    assert body["comfyui"] == "http://hal0.local:8188", body
    assert body["comfyui_ip"] == "http://192.0.2.10:8188", body


def test_urls_ip_fallback_empty_when_already_on_that_address(
    monkeypatch, client: TestClient
) -> None:
    """Reached by the LAN address itself, the fallback would repeat the primary link."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers={"host": "192.0.2.10:8080"}).json()
    assert body["openwebui"] == "http://192.0.2.10:3001", body
    assert body["openwebui_ip"] == "", body
    assert body["comfyui_ip"] == "", body


def test_urls_ip_fallback_on_a_loopback_hit(monkeypatch, client: TestClient) -> None:
    """From the box itself the loopback link stays primary and the LAN one is offered."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers={"host": "127.0.0.1:8080"}).json()
    assert body["openwebui_ip"] == "http://192.0.2.10:3001", body


def test_urls_ip_fallback_empty_without_a_lan_address(monkeypatch, client: TestClient) -> None:
    _lan(monkeypatch, None)
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["openwebui_ip"] == "" and body["comfyui_ip"] == "", body


def test_urls_ip_fallback_empty_behind_a_proxy(monkeypatch, client: TestClient) -> None:
    """The proxy case is ``*_reason``; no IP link there, declared URL or not."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["openwebui_ip"] == "" and body["comfyui_ip"] == "", body
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["openwebui_ip"] == "", body


def test_urls_comfyui_ip_empty_while_comfyui_binds_loopback(
    monkeypatch, client: TestClient
) -> None:
    """A LAN address for ComfyUI would not answer under ``comfyui_listen = "loopback"``."""
    _lan(monkeypatch, "192.0.2.10")
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "loopback")
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["comfyui_ip"] == "", body
    assert body["openwebui_ip"] == "http://192.0.2.10:3001", body


def test_urls_ip_fallback_survives_a_declared_public_url(monkeypatch, client: TestClient) -> None:
    """A declared URL stays primary; the direct-LAN link is still offered on a direct hit."""
    _lan(monkeypatch, "192.0.2.10")
    _write_config('[network]\nopenwebui_public_url = "https://chat.example.com"\n')
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["openwebui"] == "https://chat.example.com", body
    assert body["openwebui_ip"] == "http://192.0.2.10:3001", body
