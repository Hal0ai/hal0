from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.plugin_telemetry import router
from hal0.identity import Grants, IdentityStore
from hal0.security.exposure import AuthClass, classify

HEALTH = {"hermes_plugin_api": "0.23.3", "pieces": {"runs": "loaded"}, "degraded": []}
EVENT = {"kind": "tool.completed", "tool": "read_file", "duration_ms": 7, "status": "success"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(
        auth_mod,
        "resolve_principal",
        lambda scope, **_: auth_mod.AuthPrincipal(tier="anon", source="t"),
    )
    db = tmp_path / "hal0.db"
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    ids = IdentityStore(db)
    ids.create_agent("worker", "hermes-profile", Grants())
    ids.create_agent("other", "hermes-profile", Grants())
    app.state.identity = ids
    app.state.audit = AuditStore(tmp_path / "audit.db")
    app.state.audit.init_schema()
    yield TestClient(app)


def _key(client: TestClient, agent: str) -> dict[str, str]:
    _, key = client.app.state.identity.add_install(agent, "box")  # type: ignore[attr-defined]
    return {"Authorization": f"Bearer {key}"}


def test_routes_are_open_to_the_gate_but_need_an_agent(client: TestClient) -> None:
    assert classify("POST", "/api/agents/worker/plugin-health") is AuthClass.OPEN
    assert classify("POST", "/api/activity/events") is AuthClass.OPEN
    assert classify("GET", "/api/activity/events") is AuthClass.ADMIN
    assert client.post("/api/agents/worker/plugin-health", json=HEALTH).status_code == 401
    assert client.post("/api/activity/events", json=EVENT).status_code == 401


def test_an_agent_reports_only_for_itself(client: TestClient) -> None:
    headers = _key(client, "worker")
    assert (
        client.post("/api/agents/worker/plugin-health", json=HEALTH, headers=headers).status_code
        == 200
    )
    assert (
        client.post("/api/agents/other/plugin-health", json=HEALTH, headers=headers).status_code
        == 403
    )
    assert client.app.state.plugin_health["worker"]["pieces"] == {"runs": "loaded"}  # type: ignore[attr-defined]


def test_the_granted_tools_state_is_kept_and_bounded(client: TestClient) -> None:
    headers = _key(client, "worker")
    url = "/api/agents/worker/plugin-health"
    ok = client.post(url, json={**HEALTH, "granted_tools": "not_listed"}, headers=headers)
    assert ok.status_code == 200
    assert client.app.state.plugin_health["worker"]["granted_tools"] == "not_listed"  # type: ignore[attr-defined]
    bad = client.post(url, json={**HEALTH, "granted_tools": "whatever"}, headers=headers)
    assert bad.status_code == 422


def test_health_body_is_bounded(client: TestClient) -> None:
    headers = _key(client, "worker")
    big = {**HEALTH, "pieces": {f"p{i}": "x" for i in range(40)}}
    assert (
        client.post("/api/agents/worker/plugin-health", json=big, headers=headers).status_code
        == 422
    )


def test_event_lands_in_the_activity_trail(client: TestClient) -> None:
    resp = client.post("/api/activity/events", json=EVENT, headers=_key(client, "worker"))
    assert resp.status_code == 202
    rows = client.app.state.audit.query()  # type: ignore[attr-defined]
    row = rows[0]
    assert (
        row["action"] == "tool.completed" and row["actor"] == "worker" and row["duration_ms"] == 7
    )


def test_event_body_is_bounded(client: TestClient) -> None:
    headers = _key(client, "worker")
    assert (
        client.post(
            "/api/activity/events", json={**EVENT, "tool": "x" * 500}, headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/activity/events", json={**EVENT, "kind": "nope"}, headers=headers
        ).status_code
        == 422
    )


def test_events_are_rate_bounded_per_agent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.api.routes import plugin_telemetry as pt

    monkeypatch.setattr(pt.time, "monotonic", lambda: 1000.0)
    headers = _key(client, "worker")
    codes = [
        client.post("/api/activity/events", json=EVENT, headers=headers).status_code
        for _ in range(pt.EVENT_BURST + 5)
    ]
    assert codes[: pt.EVENT_BURST] == [202] * pt.EVENT_BURST
    assert codes[-1] == 429
    body = client.post("/api/activity/events", json=EVENT, headers=headers).json()
    assert "slow down" in body["error"]["message"]
    # another agent has its own bucket
    assert (
        client.post("/api/activity/events", json=EVENT, headers=_key(client, "other")).status_code
        == 202
    )


def test_health_map_is_capped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.api.routes import plugin_telemetry as pt

    monkeypatch.setattr(pt, "MAX_HEALTH_AGENTS", 1)
    for name in ("worker", "other"):
        headers = _key(client, name)
        assert (
            client.post(
                f"/api/agents/{name}/plugin-health", json=HEALTH, headers=headers
            ).status_code
            == 200
        )
    assert list(client.app.state.plugin_health) == ["other"]  # type: ignore[attr-defined]


def test_operator_reads_what_the_plugin_reported(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert classify("GET", "/api/agents/worker/plugin-health") is AuthClass.ADMIN
    monkeypatch.setattr(
        auth_mod,
        "resolve_principal",
        lambda scope, **_: auth_mod.AuthPrincipal(tier="admin", source="t"),
    )
    assert client.get("/api/agents/worker/plugin-health").status_code == 404
    client.app.state.plugin_health = {  # type: ignore[attr-defined]
        "worker": {"pieces": {"runs": "loaded", "memory": "degraded: no key"}, "degraded": []}
    }
    r = client.get("/api/agents/worker/plugin-health")
    assert r.status_code == 200
    assert r.json() == {"agent": "worker", "pieces": {"runs": "ok", "memory": "degraded"}}
    client.app.state.plugin_health["worker"]["granted_tools"] = "not_listed"  # type: ignore[attr-defined]
    r = client.get("/api/agents/worker/plugin-health")
    assert r.json()["granted_tools"] == "not_listed"


def test_an_agent_key_cannot_read_plugin_health(client: TestClient) -> None:
    assert (
        client.get("/api/agents/worker/plugin-health", headers=_key(client, "worker")).status_code
        == 403
    )


def _as_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth_mod,
        "resolve_principal",
        lambda scope, **_: auth_mod.AuthPrincipal(tier="admin", source="t"),
    )


def test_plugin_health_survives_an_api_restart(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4639: the last report is kept on disk and read back by a fresh app."""
    headers = _key(client, "worker")
    body = {**HEALTH, "granted_tools": "listed"}
    url = "/api/agents/worker/plugin-health"
    assert client.post(url, json=body, headers=headers).status_code == 200
    _as_admin(monkeypatch)

    from hal0.config.paths import plugin_health_path

    stored = plugin_health_path().read_text(encoding="utf-8")
    assert (
        "runs" in stored and "Bearer" not in stored and headers["Authorization"][7:] not in stored
    )

    # A new app is a restart: no app.state.plugin_health yet.
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = client.app.state.identity  # type: ignore[attr-defined]
    fresh = TestClient(app)
    assert not hasattr(app.state, "plugin_health")
    r = fresh.get(url)
    assert r.status_code == 200, r.text
    assert r.json() == {"agent": "worker", "pieces": {"runs": "ok"}, "granted_tools": "listed"}
    # An agent that never reported is still 404, and a damaged file reads as empty.
    assert fresh.get("/api/agents/other/plugin-health").status_code == 404


def test_a_damaged_health_file_reads_as_empty(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as_admin(monkeypatch)
    from hal0.config.paths import plugin_health_path

    plugin_health_path().parent.mkdir(parents=True, exist_ok=True)
    plugin_health_path().write_text("{not json", encoding="utf-8")
    assert client.get("/api/agents/worker/plugin-health").status_code == 404
