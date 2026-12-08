"""Tests for /api/config/urls."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_urls_returns_service_links(client: TestClient) -> None:
    """All three keys land in the response, with the documented types."""
    resp = client.get("/api/config/urls")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body["api"], str) and body["api"].startswith("http://")


def test_urls_use_request_host(client: TestClient) -> None:
    """The API URL echoes the hostname the request came in on (not localhost)."""
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    assert "hal0-test.lan" in body["api"], body


def test_urls_api_port_honours_env(
    monkeypatch,
    client: TestClient,
) -> None:
    """HAL0_PORT configures the API URL port."""
    monkeypatch.setenv("HAL0_PORT", "9090")
    resp = client.get("/api/config/urls")
    body = resp.json()
    assert body["api"].endswith(":9090"), body["api"]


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


def test_urls_hermes_public_url_env_wins(
    monkeypatch,
    client: TestClient,
) -> None:
    """HAL0_HERMES_PUBLIC_URL is the canonical override for the hermes link."""
    monkeypatch.setenv("HAL0_HERMES_PUBLIC_URL", "https://hermes.example.com/")
    resp = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"})
    assert resp.status_code == 200
    body = resp.json()
    # Trailing slash stripped so links concat predictably.
    assert body["hermes"] == "https://hermes.example.com", body
    assert body["hermes_enabled"] is True, body


def test_urls_hermes_advertised_even_behind_proxy(
    monkeypatch,
    client: TestClient,
) -> None:
    """The hermes public URL is honoured on reverse-proxy deploys too."""
    monkeypatch.setenv("HAL0_HERMES_PUBLIC_URL", "https://hermes.example.com")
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


def test_urls_comfyui_public_url_env_wins(
    monkeypatch,
    client: TestClient,
) -> None:
    """HAL0_COMFYUI_PUBLIC_URL is the canonical override.

    This is how a reverse-proxy deploy points the ComfyUI link at a clean
    HTTPS hostname (e.g. ``https://comfyui.example.com``) instead of the
    mixed-content ``http://<host>:8188`` that a browser on an HTTPS
    dashboard would block.
    """
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "https://comfyui.example.com/")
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


def test_urls_comfyui_behind_proxy_without_env_has_no_link(monkeypatch, client: TestClient) -> None:
    """Behind a proxy with no HAL0_COMFYUI_PUBLIC_URL there is no link, and a reason (#3381).

    The forwarded host is the proxy; its :8188 is not ComfyUI.
    """
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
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


def test_urls_reasons_are_empty_on_a_direct_hit_and_with_declared_urls(
    monkeypatch, client: TestClient
) -> None:
    """``*_reason`` is ``""`` whenever the link is set: a direct hit, or a declared URL via a proxy."""
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
    assert body["comfyui_reason"] == ""
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "https://comfyui.example.com")
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["comfyui_reason"] == ""


_PROXY_HEADERS = {"x-forwarded-host": "hal0.example.com", "x-forwarded-proto": "https"}


def test_urls_comfyui_lan_follows_the_listen_knob(monkeypatch, client: TestClient) -> None:
    """``comfyui_lan`` says whether the derived ``http://<host>:8188`` answers off the box.

    ADR-0041: it is true under ``[network].comfyui_listen = "lan"`` (the default) and false under
    ``"loopback"``, in every response shape, and independent of ``comfyui_public``.
    """
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    for mode, expected in (("lan", True), ("loopback", False)):
        monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda m=mode: m)
        for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
            body = client.get("/api/config/urls", headers=headers).json()
            assert body["comfyui_lan"] is expected, (mode, body)
            assert body["comfyui_public"] is False, body
        body = client.get("/api/config/urls", headers={"host": "hal0-test.lan:8080"}).json()
        assert body["comfyui_lan"] is expected, (mode, body)


def test_urls_comfyui_public_false_without_env(monkeypatch, client: TestClient) -> None:
    """``comfyui_public`` is false while the link is only the one derived from the request host.

    Under ``[network].comfyui_listen = "loopback"`` that derived link does not answer from another
    machine. The flag is how the dashboard tells it from a URL the operator declared.
    """

    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui_public"] is False, body


def test_urls_comfyui_public_true_when_env_set(monkeypatch, client: TestClient) -> None:
    """HAL0_COMFYUI_PUBLIC_URL set means the link is the operator's, in every response shape."""
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "https://comfyui.example.com")
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui"] == "https://comfyui.example.com", body
        assert body["comfyui_public"] is True, body

    # The OpenWebUI public-URL branch builds its own payload.
    for headers in ({"host": "hal0-test.lan:8080"}, _PROXY_HEADERS):
        body = client.get("/api/config/urls", headers=headers).json()
        assert body["comfyui_public"] is True, body


def test_urls_comfyui_public_false_for_a_blank_env(monkeypatch, client: TestClient) -> None:
    """A blank value (or a lone slash, which the link trims to nothing) declares no URL."""
    for value in ("", "   ", " / "):
        monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", value)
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
    assert body["comfyui"] == "http://hal0.local:8188", body
    assert body["comfyui_ip"] == "http://192.0.2.10:8188", body


def test_urls_ip_fallback_empty_when_already_on_that_address(
    monkeypatch, client: TestClient
) -> None:
    """Reached by the LAN address itself, the fallback would repeat the primary link."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers={"host": "192.0.2.10:8080"}).json()
    assert body["comfyui_ip"] == "", body


def test_urls_ip_fallback_on_a_loopback_hit(monkeypatch, client: TestClient) -> None:
    """From the box itself the loopback link stays primary and the LAN one is offered."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers={"host": "127.0.0.1:8080"}).json()
    assert body["comfyui_ip"] == "http://192.0.2.10:8188"


def test_urls_ip_fallback_empty_without_a_lan_address(monkeypatch, client: TestClient) -> None:
    _lan(monkeypatch, None)
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["comfyui_ip"] == ""


def test_urls_ip_fallback_empty_behind_a_proxy(monkeypatch, client: TestClient) -> None:
    """The proxy case is ``*_reason``; no IP link there, declared URL or not."""
    _lan(monkeypatch, "192.0.2.10")
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["comfyui_ip"] == ""
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "https://comfyui.example.com")
    body = client.get("/api/config/urls", headers=_PROXY_HEADERS).json()
    assert body["comfyui_ip"] == ""


def test_urls_comfyui_ip_empty_while_comfyui_binds_loopback(
    monkeypatch, client: TestClient
) -> None:
    """A LAN address for ComfyUI would not answer under ``comfyui_listen = "loopback"``."""
    _lan(monkeypatch, "192.0.2.10")
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "loopback")
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["comfyui_ip"] == "", body


def test_urls_ip_fallback_survives_a_declared_public_url(monkeypatch, client: TestClient) -> None:
    """A declared URL stays primary; the direct-LAN link is still offered on a direct hit."""
    _lan(monkeypatch, "192.0.2.10")
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    monkeypatch.setenv("HAL0_COMFYUI_PUBLIC_URL", "https://comfyui.example.com")
    body = client.get("/api/config/urls", headers={"host": "hal0.local:8080"}).json()
    assert body["comfyui"] == "https://comfyui.example.com"
    assert body["comfyui_ip"] == "http://192.0.2.10:8188"
