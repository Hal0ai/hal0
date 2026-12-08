"""Tests for /api/config/urls.

The dashboard reads this endpoint on mount to discover the right
hostnames for the API and the OpenWebUI Chat link, plus a runtime flag
saying whether the OpenWebUI unit is actually up.
"""

from __future__ import annotations

import os
from pathlib import Path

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
