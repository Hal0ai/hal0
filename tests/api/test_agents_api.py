from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.agents2 import router
from hal0.identity import Grants, IdentityStore

ADMIN = "admin-key-for-agents-api-tests"


def _principal(scope, *, verify_bridge=True):
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = IdentityStore(tmp_path / "hal0.db")
    audit = AuditStore(tmp_path / "activity.db")
    audit.init_schema()
    app.state.audit = audit
    app.state.identity.create_agent("claude-code", "claude-code", Grants())
    yield app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


OP = {"Authorization": f"Bearer {ADMIN}"}


def _key(client: TestClient, label: str) -> tuple[str, str]:
    r = client.post("/api/identity/agents/claude-code/installs", json={"label": label}, headers=OP)
    assert r.status_code == 201, r.text
    return r.json()["id"], r.json()["key"]


def test_agent_key_cannot_patch_grants(client: TestClient) -> None:
    _, key = _key(client, "macbook")
    r = client.patch(
        "/api/identity/agents/claude-code/grants",
        json={"shared": "write"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 403
    assert client.app.state.identity.get_agent("claude-code").grants.shared == "none"


def test_operator_patches_grants(client: TestClient) -> None:
    r = client.patch(
        "/api/identity/agents/claude-code/grants",
        json={"shared": "read", "tools": ["hal0-memory.add"]},
        headers=OP,
    )
    assert r.status_code == 200
    assert r.json()["grants"]["tools"] == ["hal0-memory.add"]
    bad = client.patch("/api/identity/agents/claude-code/grants", json={"admin": True}, headers=OP)
    assert bad.status_code == 422


def test_revoke_cuts_next_request(client: TestClient) -> None:
    install_id, key = _key(client, "macbook")
    h = {"Authorization": f"Bearer {key}"}
    me = client.get("/api/me", headers=h)
    assert me.status_code == 200 and me.json()["install"] == "macbook"
    assert client.post(f"/api/identity/installs/{install_id}/revoke", headers=OP).status_code == 200
    assert client.get("/api/me", headers=h).status_code == 401


def test_revoke_one_install_keeps_other(client: TestClient) -> None:
    mac_id, mac_key = _key(client, "macbook")
    _, dev_key = _key(client, "devops")
    client.post(f"/api/identity/installs/{mac_id}/revoke", headers=OP)
    assert client.get("/api/me", headers={"Authorization": f"Bearer {mac_key}"}).status_code == 401
    assert client.get("/api/me", headers={"Authorization": f"Bearer {dev_key}"}).status_code == 200


def test_show_key_once_records_activity(client: TestClient, app: FastAPI) -> None:
    r = client.post(
        "/api/identity/agents/claude-code/installs", json={"label": "macbook"}, headers=OP
    )
    assert r.json()["warning"] == "shown once; less safe than sign-in"
    rows = app.state.audit.query(action="install.key_shown")
    assert len(rows) == 1
    assert r.json()["key"] not in str(tuple(rows[0]))
    listing = client.get("/api/identity/agents/claude-code/installs", headers=OP)
    assert "key" not in listing.json()["installs"][0]
    assert r.json()["key"] not in listing.text


def test_rotate_returns_new_key_once(client: TestClient) -> None:
    install_id, old = _key(client, "macbook")
    r = client.post(f"/api/identity/installs/{install_id}/rotate", headers=OP)
    new = r.json()["key"]
    assert client.get("/api/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    assert client.get("/api/me", headers={"Authorization": f"Bearer {new}"}).status_code == 200


def test_duplicate_label_409_unknown_agent_404(client: TestClient) -> None:
    _key(client, "macbook")
    dup = client.post(
        "/api/identity/agents/claude-code/installs", json={"label": "macbook"}, headers=OP
    )
    assert dup.status_code == 409
    missing = client.post("/api/identity/agents/nope/installs", json={"label": "x"}, headers=OP)
    assert missing.status_code == 404


def test_create_agent_validates_name(client: TestClient) -> None:
    ok = client.post("/api/identity/agents", json={"name": "codex", "kind": "codex"}, headers=OP)
    assert ok.status_code == 201
    bad = client.post(
        "/api/identity/agents", json={"name": "Bad Name", "kind": "codex"}, headers=OP
    )
    assert bad.status_code == 400
    assert client.get("/api/identity/agents").status_code == 401


@pytest.mark.parametrize("name", ["admin", "anonymous", "shared", "unresolved", "hal0", "hal0-cli"])
def test_create_agent_refuses_a_reserved_name(client: TestClient, name: str) -> None:
    r = client.post("/api/identity/agents", json={"name": name, "kind": "generic-mcp"}, headers=OP)
    assert r.status_code == 400
    assert "reserved" in r.text
    assert (
        client.get("/api/identity/agents", headers=OP).json()["agents"][0]["name"] == "claude-code"
    )


def test_create_agent_accepts_hermes(client: TestClient) -> None:
    r = client.post(
        "/api/identity/agents", json={"name": "hermes", "kind": "hermes-profile"}, headers=OP
    )
    assert r.status_code == 201
