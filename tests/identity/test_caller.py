from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.identity import Grants, IdentityStore
from hal0.identity.caller import Caller, require_agent, require_grant, require_operator

ADMIN = "admin-key-for-caller-tests"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IdentityStore:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    s = IdentityStore(tmp_path / "hal0.db")
    s.create_agent("claude-code", "claude-code", Grants(tools=("hal0-memory.add",)))
    return s


@pytest.fixture
def client(store: IdentityStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from hal0.api import auth as auth_mod

    monkeypatch.setattr(auth_mod, "resolve_principal", _fake_principal)
    app = FastAPI()
    error_codes.install(app)
    app.state.identity = store

    @app.get("/op")
    def op(c: Caller = Depends(require_operator)) -> dict:
        return {"kind": c.kind}

    @app.get("/ag")
    def ag(c: Caller = Depends(require_agent)) -> dict:
        return {"kind": c.kind, "label": c.install.label if c.install else None}

    @app.get("/run")
    def run(c: Caller = Depends(require_grant("hal0-agents.run"))) -> dict:
        return {}

    @app.get("/mem")
    def mem(c: Caller = Depends(require_grant("hal0-memory.add"))) -> dict:
        return {}

    yield TestClient(app)


def _fake_principal(scope, *, verify_bridge=True):  # noqa: ANN001, ANN202
    from hal0.api.auth import AuthPrincipal

    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    if headers.get("authorization") == f"Bearer {ADMIN}":
        return AuthPrincipal(tier="admin", source="test")
    return AuthPrincipal(tier="anon", source="none")


def _h(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_operator_session_is_operator(client: TestClient) -> None:
    r = client.get("/op", headers=_h(ADMIN))
    assert r.status_code == 200 and r.json() == {"kind": "operator"}


def test_install_key_is_agent(client: TestClient, store: IdentityStore) -> None:
    _, key = store.add_install("claude-code", "macbook")
    r = client.get("/ag", headers=_h(key))
    assert r.status_code == 200 and r.json()["label"] == "macbook"


def test_unknown_key_401(client: TestClient) -> None:
    assert client.get("/ag", headers=_h("h0k_nope")).status_code == 401
    assert client.get("/op").status_code == 401


def test_revoked_key_401(client: TestClient, store: IdentityStore) -> None:
    install, key = store.add_install("claude-code", "macbook")
    store.revoke_install(install.id)
    assert client.get("/ag", headers=_h(key)).status_code == 401


def test_agent_key_cannot_pass_require_operator(client: TestClient, store: IdentityStore) -> None:
    _, key = store.add_install("claude-code", "macbook")
    assert client.get("/op", headers=_h(key)).status_code == 403


def test_operator_is_not_an_agent(client: TestClient) -> None:
    assert client.get("/ag", headers=_h(ADMIN)).status_code == 403


def test_require_grant_403_names_tool(client: TestClient, store: IdentityStore) -> None:
    _, key = store.add_install("claude-code", "macbook")
    r = client.get("/run", headers=_h(key))
    assert r.status_code == 403
    err = r.json()["error"]
    assert err["code"] == "grant.missing" and err["details"] == {"tool": "hal0-agents.run"}
    assert client.get("/mem", headers=_h(key)).status_code == 200


def test_run_token_resolves_through_resolver(client: TestClient, store: IdentityStore) -> None:
    agent = store.get_agent("claude-code")

    class Resolver:
        def resolve(self, token: str) -> Caller | None:
            if token == "run-tok":
                return Caller(kind="run", agent=agent, run_id="r1", parent_run_id=None)
            return None

    client.app.state.run_tokens = Resolver()
    r = client.get("/ag", headers=_h("run-tok"))
    assert r.status_code == 200 and r.json()["kind"] == "run"
    assert client.get("/ag", headers=_h("other")).status_code == 401


def test_touch_at_most_once_per_interval(client: TestClient, store: IdentityStore) -> None:
    install, key = store.add_install("claude-code", "macbook")
    client.get("/ag", headers=_h(key))
    first = store.get_install(install.id).last_seen
    assert first is not None
    client.get("/ag", headers=_h(key))
    assert store.get_install(install.id).last_seen == first
