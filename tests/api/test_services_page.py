"""Tests for the services management surface (GET/POST /api/services…).

Covers the registry-driven routes in ``hal0.api.routes.services`` plus the
``hal0.services`` package helpers:

  1. GET /api/services — 200, all 4 registry ids, honest shape with every
     probe/systemd source stubbed down.
  2. Registry invariants — comfyui only exposes restart.
  3. POST action — unknown service → 404; missing/disallowed action → 400.
  4. POST action — allowed verb runs through systemd.unit_action.
  5. mDNS — status shape; advertise writes hal0-addon-*.service files into
     HAL0_AVAHI_SERVICES_DIR and withdraw prunes them (installer-owned
     hal0.service is never touched).
  6. systemd helper — verb allow-list enforced at the execution boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes.services import router as services_router
from hal0.services import mdns
from hal0.services import systemd as svc_systemd
from hal0.services.registry import SERVICES, service_by_id
from hal0.system.seam import SeamTimeout, SystemCtlSeam

_ROUTE = "hal0.api.routes.services"
_EXPECTED_IDS = {"openwebui", "comfyui", "hermes", "hindsight"}

_DOWN_STATE = {
    "active_state": "inactive",
    "sub_state": "dead",
    "unit_file_state": "disabled",
    "since": None,
}


@pytest.fixture
def svc_client() -> TestClient:
    """Minimal app with only the services management router mounted."""
    app = FastAPI()
    error_codes.install(app)
    app.include_router(services_router, prefix="/api/services")
    return TestClient(app, raise_server_exceptions=False)


def _stub_all_down() -> list:
    """Patchers pinning every probe/systemd source to a neutral down state."""
    return [
        patch(
            f"{_ROUTE}._probe_comfyui",
            new_callable=AsyncMock,
            return_value=(False, "unreachable", None, None),
        ),
        patch(
            f"{_ROUTE}._probe_hermes",
            new_callable=AsyncMock,
            return_value=(False, "systemd unit inactive or absent"),
        ),
        patch(
            f"{_ROUTE}._probe_openwebui",
            new_callable=AsyncMock,
            return_value=(False, "unreachable (ConnectError)"),
        ),
        patch(
            f"{_ROUTE}.svc_systemd.unit_state",
            new_callable=AsyncMock,
            return_value=dict(_DOWN_STATE),
        ),
        patch(
            f"{_ROUTE}.svc_systemd.unit_is_active",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            f"{_ROUTE}.mdns.status",
            new_callable=AsyncMock,
            return_value={
                "available": False,
                "hostname": "testhost.local",
                "base_advertised": False,
                "advertised": [],
            },
        ),
    ]


def _services_by_id(body: dict) -> dict:
    return {s["id"]: s for s in body["services"]}


# ── 1. list shape ─────────────────────────────────────────────────────────────


def test_list_services_200_all_ids(svc_client: TestClient) -> None:
    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    body = r.json()
    by_id = _services_by_id(body)
    assert set(by_id) == _EXPECTED_IDS
    assert body["mdns"]["hostname"] == "testhost.local"

    for svc in body["services"]:
        for key in (
            "id",
            "name",
            "description",
            "managed",
            "unit",
            "unit_state",
            "up",
            "detail",
            "stat",
            "url",
            "mdns_url",
            "actions",
            "mdns_capable",
            "hints",
        ):
            assert key in svc, f"{svc['id']} missing {key}"
        assert svc["up"] is False  # everything stubbed down → honest false

    # openwebui is fully managed and carries the host:port URL fallback.
    assert by_id["openwebui"]["managed"] is True
    assert by_id["openwebui"]["url"] == "http://testserver:3001"
    # loopback-only services expose no URL without a public-URL env.
    assert by_id["hindsight"]["url"] is None
    # Every entry carries "wired" — non-openwebui rows are honestly null
    # rather than a re-derived guess (one classifier on the server).
    assert "wired" in by_id["openwebui"]
    assert by_id["comfyui"]["wired"] is None
    assert by_id["hermes"]["wired"] is None


def test_list_services_behind_proxy_has_no_dead_host_port_links(
    svc_client: TestClient, monkeypatch
) -> None:
    """Behind a proxy the forwarded host is the proxy, so ``host:3001`` / ``host:8188`` is not
    the service: no link without ``HAL0_<APP>_PUBLIC_URL`` (#3381), the declared URL with it."""
    monkeypatch.delenv("HAL0_OPENWEBUI_PUBLIC_URL", raising=False)
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    proxy = {"x-forwarded-host": "hal0.example.com", "x-forwarded-proto": "https"}

    def listed() -> dict:
        with contextlib.ExitStack() as stack:
            for p in _stub_all_down():
                stack.enter_context(p)
            return _services_by_id(svc_client.get("/api/services", headers=proxy).json())

    by_id = listed()
    assert by_id["openwebui"]["url"] is None
    assert by_id["comfyui"]["url"] is None

    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://chat.example.com/")
    assert listed()["openwebui"]["url"] == "https://chat.example.com"


def test_list_services_behind_proxy_links_the_address_in_network_settings(
    svc_client: TestClient, monkeypatch, tmp_path
) -> None:
    """The declared address is a ``[network]`` setting (#4185): it alone brings the link back,
    and it wins over the variable that used to hold it."""
    monkeypatch.setenv("HAL0_OPENWEBUI_PUBLIC_URL", "https://old-chat.example.com")
    monkeypatch.delenv("HAL0_COMFYUI_PUBLIC_URL", raising=False)
    etc = tmp_path / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text(
        '[network]\nopenwebui_public_url = "https://chat.example.com"\n', encoding="utf-8"
    )
    proxy = {"x-forwarded-host": "hal0.example.com", "x-forwarded-proto": "https"}

    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        by_id = _services_by_id(svc_client.get("/api/services", headers=proxy).json())

    assert by_id["openwebui"]["url"] == "https://chat.example.com"
    assert by_id["comfyui"]["url"] is None


# ── 1b. OpenWebUI wired chips ───────────────────────────────────────────────


def test_openwebui_wired_reflects_the_shared_classifier(svc_client: TestClient) -> None:
    """The services route's "wired" block IS
    hal0.openwebui.wiring.openwebui_wiring_status()'s output — never a
    client-side re-derivation. Patching the resolver changes the route's
    answer directly."""
    status = {
        "chat": True,
        "voice": True,
        "documents": True,
        "images": False,
        "web_search": False,
        "embed_model": "nomic-embed-text-v1.5",
        "image_model": None,
        "agents": ["hermes-agent", "coder"],
    }
    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        stack.enter_context(
            patch("hal0.openwebui.wiring.openwebui_wiring_status", return_value=status)
        )
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    by_id = _services_by_id(r.json())
    assert by_id["openwebui"]["wired"] == status


def test_openwebui_wired_passes_registry_to_classifier(svc_client: TestClient) -> None:
    """The route hands the live upstream registry (and model cache) to the
    classifier so the Agents chip reflects the real Hermes upstreams."""
    registry = object()
    cache = {"hermes-agent": ["hermes-agent"]}
    svc_client.app.state.upstreams = registry  # type: ignore[attr-defined]
    svc_client.app.state.upstream_models = cache  # type: ignore[attr-defined]
    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        mocked = stack.enter_context(
            patch(
                "hal0.openwebui.wiring.openwebui_wiring_status",
                return_value={"chat": True, "agents": []},
            )
        )
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    mocked.assert_called_once()
    assert mocked.call_args.kwargs["upstreams"] is registry
    assert mocked.call_args.kwargs["model_cache"] is cache


def test_openwebui_wired_degrades_to_none_on_resolver_failure(svc_client: TestClient) -> None:
    """A broken wiring resolver must not 500 the whole Services page."""
    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "hal0.openwebui.wiring.openwebui_wiring_status",
                side_effect=RuntimeError("boom"),
            )
        )
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    by_id = _services_by_id(r.json())
    assert by_id["openwebui"]["wired"] is None


def test_openwebui_wired_resolves_off_the_event_loop(svc_client: TestClient) -> None:
    """The classifier may read checkpoint headers from disk (#3041), so the
    route must call it in a worker thread, never on the event loop."""
    on_loop: list[bool] = []

    def _classify(**_: object) -> dict[str, object]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return {"chat": True, "agents": []}

    with contextlib.ExitStack() as stack:
        for p in _stub_all_down():
            stack.enter_context(p)
        stack.enter_context(
            patch("hal0.openwebui.wiring.openwebui_wiring_status", side_effect=_classify)
        )
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    assert on_loop == [False]


# ── 2. registry invariants ────────────────────────────────────────────────────


def test_registry_comfyui_start_and_restart_only() -> None:
    # start is arbiter-delegated (#1590), restart is the raw unit bounce;
    # stop stays arbiter-owned (Image-Gen pane switchover), never a raw verb.
    comfy = service_by_id("comfyui")
    assert comfy is not None
    assert comfy.actions == ("start", "restart")
    assert comfy.unit == "hal0-slot@img.service"


def test_registry_units_are_valid_names() -> None:
    for sdef in SERVICES:
        if sdef.unit is not None:
            assert svc_systemd.valid_unit(sdef.unit), sdef.unit


# ── 3. action validation ──────────────────────────────────────────────────────


def test_action_unknown_service_404(svc_client: TestClient) -> None:
    r = svc_client.post("/api/services/nope/action", json={"action": "restart"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "services.unknown"


def test_action_missing_action_400(svc_client: TestClient) -> None:
    r = svc_client.post("/api/services/openwebui/action", json={})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "services.action_required"


def test_action_disallowed_verb_400(svc_client: TestClient) -> None:
    # ComfyUI: stop is arbiter-owned, registry allows only start + restart.
    r = svc_client.post("/api/services/comfyui/action", json={"action": "stop"})
    assert r.status_code == 400
    body = r.json()["error"]
    assert body["code"] == "services.action_not_allowed"
    assert body["details"]["allowed"] == ["start", "restart"]


def test_action_disallowed_action_400(svc_client: TestClient) -> None:
    # comfyui exposes start/restart; any other verb → action_not_allowed.
    r = svc_client.post("/api/services/comfyui/action", json={"action": "disable"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "services.action_not_allowed"


def test_action_comfyui_start_delegates_to_switchover_not_systemctl(
    svc_client: TestClient,
) -> None:
    # #1590: comfyui "start" must never run `systemctl start` — it drives the
    # GPU-arbiter switchover. With no arbiter wired on the test app the
    # switchover answers 503 arbiter_unavailable, which the services route
    # reports as an honest ok=False — and unit_action is never called.
    with patch(
        f"{_ROUTE}.svc_systemd.unit_action",
        new_callable=AsyncMock,
    ) as action_mock:
        r = svc_client.post("/api/services/comfyui/action", json={"action": "start"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "arbiter" in body["message"]
    action_mock.assert_not_awaited()


# ── 4. action happy path ──────────────────────────────────────────────────────


def test_action_restart_runs_unit_action(svc_client: TestClient) -> None:
    with (
        patch(
            f"{_ROUTE}.svc_systemd.unit_action",
            new_callable=AsyncMock,
            return_value={"ok": True, "message": "restart hal0-openwebui.service: ok"},
        ) as action_mock,
        patch(
            f"{_ROUTE}.svc_systemd.unit_is_active",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        r = svc_client.post("/api/services/openwebui/action", json={"action": "restart"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "id": "openwebui",
        "unit": "hal0-openwebui.service",
        "action": "restart",
        "ok": True,
        "active": True,
        "message": "restart hal0-openwebui.service: ok",
    }
    action_mock.assert_awaited_once_with("hal0-openwebui.service", "restart")


def test_action_failure_reported_honestly(svc_client: TestClient) -> None:
    with (
        patch(
            f"{_ROUTE}.svc_systemd.unit_action",
            new_callable=AsyncMock,
            return_value={"ok": False, "message": "start hindsight-api.service failed: boom"},
        ),
        patch(
            f"{_ROUTE}.svc_systemd.unit_is_active",
            new_callable=AsyncMock,
            return_value=False,
        ),
    ):
        r = svc_client.post("/api/services/hindsight/action", json={"action": "start"})

    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["active"] is False


# ── 5. mDNS ───────────────────────────────────────────────────────────────────


def test_mdns_advertise_and_withdraw(svc_client: TestClient, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HAL0_AVAHI_SERVICES_DIR", str(tmp_path))
    # Installer-owned base file must survive advertise/withdraw untouched.
    base = tmp_path / "hal0.service"
    base.write_text("<!-- installer-owned -->", encoding="utf-8")

    with patch(
        "hal0.services.mdns.systemd.unit_is_active",
        new_callable=AsyncMock,
        return_value=True,
    ):
        r = svc_client.post("/api/services/mdns", json={"advertise": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        # Both LAN-published addons by default: Open WebUI and ComfyUI's editor (ADR-0041).
        assert sorted(body["advertised"]) == ["comfyui", "openwebui"]

        owui = (tmp_path / "hal0-addon-openwebui.service").read_text(encoding="utf-8")
        assert "<port>3001</port>" in owui
        assert "OpenWebUI on %h" in owui

        status = svc_client.get("/api/services/mdns").json()
        assert status["available"] is True
        assert status["base_advertised"] is True
        assert sorted(status["advertised"]) == ["comfyui", "openwebui"]
        assert {a["id"] for a in status["advertisable"]} == {"comfyui", "openwebui"}

        r = svc_client.post("/api/services/mdns", json={"advertise": False})
        assert r.status_code == 200
        assert r.json()["advertised"] == []

    assert base.read_text(encoding="utf-8") == "<!-- installer-owned -->"
    assert list(tmp_path.glob("hal0-addon-*.service")) == []


def test_comfyui_is_advertised_over_mdns_while_it_binds_the_lan(
    svc_client: TestClient, tmp_path, monkeypatch
) -> None:
    """``[network].comfyui_listen = "lan"`` (the default): Announce advertises ComfyUI's ``:8188``.

    ADR-0041. The editor binds the LAN, so another machine that resolves ``<host>.local`` and
    follows the announced port reaches it. Announce writes the file, the discovery card lists the
    service, and its row carries the ``.local`` URL like Open WebUI's.
    """
    monkeypatch.setenv("HAL0_AVAHI_SERVICES_DIR", str(tmp_path))
    comfy = service_by_id("comfyui")
    assert comfy is not None
    assert comfy.mdns is True

    with (
        patch("hal0.comfyui.reach.comfyui_listen", return_value="lan"),
        patch(
            "hal0.services.mdns.systemd.unit_is_active",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        advertised = svc_client.post("/api/services/mdns", json={"advertise": True}).json()
        listing = svc_client.get("/api/services").json()
        status = svc_client.get("/api/services/mdns").json()

    assert set(advertised["advertised"]) == {"comfyui", "openwebui"}
    comfy_file = (tmp_path / "hal0-addon-comfyui.service").read_text(encoding="utf-8")
    assert "<port>8188</port>" in comfy_file
    assert "ComfyUI on %h" in comfy_file
    assert {a["id"] for a in status["advertisable"]} == {"comfyui", "openwebui"}
    row = next(s for s in listing["services"] if s["id"] == "comfyui")
    assert row["mdns_capable"] is True
    assert row["mdns_url"] == f"http://{status['hostname']}:8188"


def test_comfyui_is_not_advertised_over_mdns_while_fenced_to_loopback(
    svc_client: TestClient, tmp_path, monkeypatch
) -> None:
    """``[network].comfyui_listen = "loopback"``: an announcement of ``:8188`` would lead nowhere.

    The host-net fence keeps the editor on 127.0.0.1, so Announce writes no file for it, the
    discovery card does not list it, and its row carries no ``.local`` URL. A file an earlier
    Announce wrote while it was on the LAN goes at the next Announce or Withdraw.
    """
    monkeypatch.setenv("HAL0_AVAHI_SERVICES_DIR", str(tmp_path))
    stale = tmp_path / "hal0-addon-comfyui.service"
    stale.write_text("<port>8188</port>", encoding="utf-8")

    with (
        patch("hal0.comfyui.reach.comfyui_listen", return_value="loopback"),
        patch(
            "hal0.services.mdns.systemd.unit_is_active",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        advertised = svc_client.post("/api/services/mdns", json={"advertise": True}).json()
        assert not stale.exists()
        listing = svc_client.get("/api/services").json()
        status = svc_client.get("/api/services/mdns").json()

        stale.write_text("<port>8188</port>", encoding="utf-8")
        svc_client.post("/api/services/mdns", json={"advertise": False})
        assert not stale.exists()

    assert advertised["advertised"] == ["openwebui"]
    assert {a["id"] for a in status["advertisable"]} == {"openwebui"}
    row = next(s for s in listing["services"] if s["id"] == "comfyui")
    assert row["mdns_capable"] is False
    assert row["mdns_url"] is None


def test_a_leftover_comfyui_announcement_never_reaches_the_row_while_fenced(
    svc_client: TestClient, monkeypatch
) -> None:
    """An advert left from LAN mode must not give a fenced ComfyUI row a dead ``:8188`` URL.

    ``mdns.status()`` lists what is on disk, so a leftover ``hal0-addon-comfyui.service`` shows
    ``comfyui`` as advertised until the next Announce or Withdraw removes it. Under ``loopback``
    the service is not mDNS-capable, so its row has no ``.local`` URL whatever is advertised; the
    services that are capable keep theirs.
    """
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "loopback")
    stubs = _stub_all_down()

    # Replace the "nothing advertised" status the stubs pin with one that lists the leftover.
    stubs[-1] = patch(
        f"{_ROUTE}.mdns.status",
        new_callable=AsyncMock,
        return_value={
            "available": True,
            "hostname": "testhost.local",
            "base_advertised": True,
            "advertised": ["comfyui", "openwebui"],
        },
    )
    with contextlib.ExitStack() as stack:
        for p in stubs:
            stack.enter_context(p)
        r = svc_client.get("/api/services")

    assert r.status_code == 200, r.text
    by_id = _services_by_id(r.json())
    assert by_id["comfyui"]["mdns_url"] is None
    assert by_id["openwebui"]["mdns_url"] == "http://testhost.local:3001"


def test_mdns_url_needs_an_mdns_capable_service(monkeypatch) -> None:
    """``_mdns_url`` is None for a service that is not mDNS-capable right now, advertised or not."""
    from hal0.api.routes.services import _mdns_url

    comfy = service_by_id("comfyui")
    owui = service_by_id("openwebui")
    hermes = service_by_id("hermes")
    assert comfy is not None and owui is not None and hermes is not None
    assert comfy.port is not None and comfy.mdns is True

    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "lan")
    assert _mdns_url(comfy, "testhost.local", ["comfyui"]) == "http://testhost.local:8188"
    assert _mdns_url(comfy, "testhost.local", ["openwebui"]) is None
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "loopback")
    assert _mdns_url(comfy, "testhost.local", ["comfyui"]) is None

    assert _mdns_url(owui, "testhost.local", ["comfyui"]) is None
    assert _mdns_url(owui, "testhost.local", ["openwebui"]) == "http://testhost.local:3001"
    assert _mdns_url(hermes, "testhost.local", ["hermes"]) is None


def test_is_mdns_capable_follows_the_comfyui_listen_knob(monkeypatch) -> None:
    """``is_mdns_capable`` is the registry's live answer; only ComfyUI's depends on config."""
    from hal0.services.registry import is_mdns_capable, mdns_services

    comfy = service_by_id("comfyui")
    owui = service_by_id("openwebui")
    hermes = service_by_id("hermes")
    assert comfy is not None and owui is not None and hermes is not None

    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "lan")
    assert is_mdns_capable(comfy) is True
    assert [s.id for s in mdns_services()] == ["openwebui", "comfyui"]
    monkeypatch.setattr("hal0.comfyui.reach.comfyui_listen", lambda: "loopback")
    assert is_mdns_capable(comfy) is False
    assert [s.id for s in mdns_services()] == ["openwebui"]
    # Unchanged either way.
    assert is_mdns_capable(owui) is True
    assert is_mdns_capable(hermes) is False  # no port, loopback-only


def test_comfyui_registry_text_says_lan_by_default() -> None:
    """The ComfyUI row's description says what is true by default: the editor is on the LAN."""
    comfy = service_by_id("comfyui")
    assert comfy is not None
    assert "LAN" in comfy.description
    assert "loopback" not in comfy.description


def test_mdns_apply_requires_boolean(svc_client: TestClient) -> None:
    r = svc_client.post("/api/services/mdns", json={"advertise": "yes"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "services.advertise_required"


def test_mdns_hostname_env_override(monkeypatch) -> None:
    monkeypatch.setenv("HAL0_HOSTNAME", "mybox.local")
    assert mdns.mdns_hostname() == "mybox.local"
    monkeypatch.setenv("HAL0_HOSTNAME", "mybox")
    assert mdns.mdns_hostname() == "mybox.local"


# ── 6. systemd helper allow-list ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unit_action_rejects_unknown_verb() -> None:
    with pytest.raises(ValueError):
        await svc_systemd.unit_action("hal0-openwebui.service", "mask")


@pytest.mark.asyncio
async def test_unit_action_rejects_bad_unit_name() -> None:
    with pytest.raises(ValueError):
        await svc_systemd.unit_action("evil; rm -rf /", "restart")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(["systemctl", "restart", "hal0-openwebui.service"], 90.0),
        SeamTimeout(["systemctl", "restart", "hal0-openwebui.service"], 90.0, None),
    ],
    ids=["subprocess-timeout", "seam-timeout"],
)
async def test_unit_action_flags_a_timed_out_verb(
    exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verb that outlives its budget is reported as ``timed_out`` (outcome
    unknown), never raised. Through the real seam the timeout is a
    ``SeamTimeout``, not a bare ``TimeoutExpired``."""

    def _raise(*_a: object, **_kw: object) -> None:
        raise exc

    monkeypatch.setattr(svc_systemd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_systemd._SEAM, "systemctl", _raise)

    result = await svc_systemd.unit_action("hal0-openwebui.service", "restart")

    assert result["ok"] is False
    assert result["timed_out"] is True
    assert "restart hal0-openwebui.service failed" in str(result["message"])


@pytest.mark.asyncio
async def test_unit_action_real_seam_timeout_is_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through ``SystemCtlSeam`` + ``bounded_call``: the child
    raising ``TimeoutExpired`` surfaces from the seam as ``SeamTimeout`` and
    ``unit_action`` still reports ``timed_out``."""

    def _run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 90.0)

    monkeypatch.setattr(svc_systemd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_systemd, "_SEAM", SystemCtlSeam(run=_run, is_hal0_user=lambda: True))

    result = await svc_systemd.unit_action("hal0-openwebui.service", "restart")

    assert result["ok"] is False
    assert result["timed_out"] is True


@pytest.mark.asyncio
async def test_unit_action_hard_failure_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Connection timed out")

    monkeypatch.setattr(svc_systemd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_systemd, "_SEAM", SystemCtlSeam(run=_run, is_hal0_user=lambda: True))

    result = await svc_systemd.unit_action("hal0-openwebui.service", "restart")

    assert result["ok"] is False
    assert result["timed_out"] is False


@pytest.mark.asyncio
async def test_unit_action_success_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(svc_systemd.shutil, "which", lambda _name: "/usr/bin/systemctl")
    monkeypatch.setattr(svc_systemd, "_SEAM", SystemCtlSeam(run=_run, is_hal0_user=lambda: True))

    result = await svc_systemd.unit_action("hal0-openwebui.service", "restart")

    assert result == {
        "ok": True,
        "timed_out": False,
        "message": "restart hal0-openwebui.service: ok",
    }


@pytest.mark.asyncio
async def test_unit_state_fail_soft_without_systemd() -> None:
    with patch("hal0.services.systemd.shutil.which", return_value=None):
        state = await svc_systemd.unit_state("hal0-openwebui.service")
    assert state["active_state"] == "unknown"
    assert state["since"] is None
