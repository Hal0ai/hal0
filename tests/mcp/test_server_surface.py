from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.identity import Grants, IdentityStore
from hal0.mcp import surface
from hal0.mcp.authorize import router as oauth_router
from hal0.mcp.surface import McpEndpoint

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IdentityStore:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    s = IdentityStore(tmp_path / "hal0.db")
    s.create_agent("mapper", "claude-code", Grants(tools=("hal0-map",)))
    s.create_agent("plain", "codex", Grants())
    return s


@pytest.fixture
def client(store: IdentityStore) -> Iterator[TestClient]:
    endpoint = McpEndpoint()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with endpoint.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)
    error_codes.install(app)
    app.include_router(oauth_router)
    app.state.identity = store
    app.add_route("/mcp", endpoint, methods=["GET", "POST", "DELETE"])
    with TestClient(app) as c:
        yield c


def _rpc(client: TestClient, key: str | None, method: str, params: dict | None = None):
    h = dict(HEADERS)
    if key:
        h["Authorization"] = f"Bearer {key}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers=h, content=json.dumps(body))


def _key(store: IdentityStore, agent: str) -> tuple[str, str]:
    install, key = store.add_install(agent, "laptop")
    return install.id, key


def _tools(client: TestClient, key: str) -> list[str]:
    r = _rpc(client, key, "tools/list")
    assert r.status_code == 200, r.text
    return sorted(t["name"] for t in r.json()["result"]["tools"])


def test_unauthenticated_gets_401_with_discovery_header(client: TestClient) -> None:
    r = _rpc(client, None, "tools/list")
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith('Bearer resource_metadata="http')
    assert r.headers["www-authenticate"].endswith('/.well-known/oauth-protected-resource"')


def test_tool_list_differs_by_grants(client: TestClient, store: IdentityStore) -> None:
    assert _tools(client, _key(store, "mapper")[1]) == ["enable_auto_memory", "hal0-map"]
    assert _tools(client, _key(store, "plain")[1]) == ["enable_auto_memory"]


def test_tool_without_grant_is_refused(client: TestClient, store: IdentityStore) -> None:
    key = _key(store, "plain")[1]
    r = _rpc(client, key, "tools/call", {"name": "hal0-map", "arguments": {"query": "x"}})
    assert r.json()["result"]["isError"] is True


def test_instructions_carry_guidance_and_map_summary(
    client: TestClient, store: IdentityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(surface, "map_summary", lambda caller: "Map: the box has 2 slots.")
    r = _rpc(
        client,
        _key(store, "mapper")[1],
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {},
         "clientInfo": {"name": "t", "version": "1"}},
    )  # fmt: skip
    text = r.json()["result"]["instructions"]
    assert "Recall at task start" in text and "Map: the box has 2 slots." in text


def test_revoked_install_is_401_on_next_call(client: TestClient, store: IdentityStore) -> None:
    install_id, key = _key(store, "mapper")
    assert _rpc(client, key, "tools/list").status_code == 200
    store.revoke_install(install_id)
    assert _rpc(client, key, "tools/list").status_code == 401


def test_token_from_sign_in_works_on_mcp(
    client: TestClient, store: IdentityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import hashlib
    import re
    from urllib.parse import parse_qs, urlparse

    from hal0.api import auth as auth_mod
    from hal0.api.auth import AuthPrincipal

    admin = "admin-key-for-surface-tests"

    def principal(scope, *, verify_bridge=True):
        h = {k.decode(): v.decode() for k, v in scope["headers"]}
        ok = h.get("authorization") == f"Bearer {admin}"
        return AuthPrincipal(tier="admin" if ok else "anon", source="test")

    monkeypatch.setattr(auth_mod, "resolve_principal", principal)
    cid, redirect, verifier = "https://agent.example/c.json", "http://127.0.0.1:7/cb", "v" * 50

    async def fetch(url: str) -> dict:
        return {"client_id": cid, "redirect_uris": [redirect]}

    client.app.state.oauth_fetch_client = fetch  # type: ignore[attr-defined]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    auth = {"Authorization": f"Bearer {admin}"}
    page = client.get(
        "/oauth/authorize",
        params={"response_type": "code", "client_id": cid, "redirect_uri": redirect,
                "code_challenge": challenge.decode(), "code_challenge_method": "S256"},
        headers=auth,
    )  # fmt: skip
    req = re.search(r'name="req" value="([^"]+)"', page.text).group(1)  # type: ignore[union-attr]
    done = client.post(
        "/oauth/consent",
        data={"req": req, "agent": "mapper", "label": "cli", "decision": "allow"},
        headers=auth,
        follow_redirects=False,
    )
    code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
    tok = client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
              "client_id": cid, "redirect_uri": redirect},
    )  # fmt: skip
    assert _tools(client, tok.json()["access_token"]) == ["enable_auto_memory", "hal0-map"]
