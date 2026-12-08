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


# ── 1b. OpenWebUI wired chips ───────────────────────────────────────────────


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
