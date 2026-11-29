"""The agent credential tier at the auth layer (ADR-0065 section 4).

An agent key (``hal0ag_<agent>.<token>``) resolves to the ``agent`` tier
through ``Authorization: Bearer`` only. It opens the ``/mcp/admin`` and
``/mcp/memory`` mounts, every CLIENT-class route, and the six ``/api/memory``
requests the bundled memory plugin makes, and nothing else: every other ADMIN
route, the BRIDGE and BOOTSTRAP classes and the approval routes answer 403. It
is judged at every posture, so it never rides the dev-open bypass to more than
its tier.

The middleware tests wrap :class:`AuthEnforcementMiddleware` around a stub
ASGI app that answers 200 on every path, as ``test_auth_bridge_tier.py`` does:
the question here is only what the gate lets through.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from hal0.api import auth as auth_mod
from hal0.api import mcp_mount
from hal0.api.agents import _auth as session_mod
from hal0.api.auth import AuthEnforcementMiddleware, judged_principal, resolve_principal
from hal0.bridge.store import BridgeStore
from hal0.security.exposure import AGENT_MEMORY_ROUTES, AuthClass, classify

ADMIN_KEY = "admin-key-for-agent-tests"
CLIENT_KEY = "client-key-for-agent-tests"

#: The six requests of the bundled memory plugin, as the plugin makes them.
PLUGIN_ROUTES = sorted(AGENT_MEMORY_ROUTES)


# ---------------------------------------------------------------------------
# Fixtures and helpers


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    auth_mod._require_auth_cache = None
    yield
    auth_mod._require_auth_cache = None


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BridgeStore:
    """A tmp bridge store, installed as the one the auth layer reads."""
    s = BridgeStore(tmp_path / "bridge.db")
    s.open()
    monkeypatch.setattr(auth_mod, "bridge_store", lambda: s)
    return s


@pytest.fixture
def key(store: BridgeStore) -> str:
    """The ``hermes`` agent key."""
    _row, plain = store.issue_agent_key("hermes", created_by="t")
    return plain


#: name -> (HAL0_REQUIRE_AUTH, admin key set, bind host)
POSTURES: dict[str, tuple[str, bool, str]] = {
    "auth-on": ("1", True, "127.0.0.1"),
    "auth-off-keyless": ("0", False, "127.0.0.1"),
    "auth-off-lan-bound": ("0", True, "0.0.0.0"),
}
PEERS = {"loopback": "127.0.0.1", "lan": "192.0.2.7"}


def _set_posture(monkeypatch: pytest.MonkeyPatch, posture: str) -> None:
    require, keyed, bind = POSTURES[posture]
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", require)
    monkeypatch.setenv("HAL0_BIND_HOST", bind)
    if keyed:
        monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
        monkeypatch.setenv("HAL0_CLIENT_KEY", CLIENT_KEY)
    else:
        monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
        monkeypatch.delenv("HAL0_CLIENT_KEY", raising=False)


async def _ok_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def _client(peer: str = "127.0.0.1") -> TestClient:
    return TestClient(AuthEnforcementMiddleware(_ok_app), client=(peer, 50000))


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def _scope(
    *,
    headers: dict[str, str] | None = None,
    query: str = "",
    path: str = "/api/slots",
    method: str = "GET",
    peer: str = "127.0.0.1",
) -> dict[str, Any]:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": raw,
        "query_string": query.encode("latin-1"),
        "client": (peer, 50000),
    }


def judged_request(*, headers: dict[str, str], path: str, method: str = "POST") -> Request:
    """The ``Request`` a handler sees after the real middleware judged it."""
    scope = _scope(headers=headers, path=path, method=method)

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(_message: dict[str, Any]) -> None:
        return None

    asyncio.run(AuthEnforcementMiddleware(_ok_app)(scope, _receive, _send))
    return Request(scope)


@contextlib.contextmanager
def _in_mcp_request(request: Request) -> Iterator[None]:
    """Set the MCP SDK's ``request_ctx`` the way the streamable-HTTP transport does."""
    lowlevel = pytest.importorskip("mcp.server.lowlevel.server")
    context = pytest.importorskip("mcp.shared.context")
    ctx = context.RequestContext(
        request_id=1, meta=None, session=None, lifespan_context=None, request=request
    )
    token = lowlevel.request_ctx.set(ctx)
    try:
        yield
    finally:
        lowlevel.request_ctx.reset(token)


# ---------------------------------------------------------------------------
# The matrix: what an agent key opens, at every posture, from every peer

#: (method, path, admitted) for a valid agent key.
MATRIX: list[tuple[str, str, bool]] = [
    ("POST", "/mcp/admin/mcp", True),
    ("POST", "/mcp/memory/mcp", True),
    ("POST", "/mcp/agents/mcp", False),
    *[(m, p, True) for m, p in PLUGIN_ROUTES],
    ("GET", "/api/memory/banks", False),
    ("POST", "/api/memory/banks/x/consolidate", False),
    ("GET", "/api/memory/compat/v1/default/banks", False),
    ("PUT", "/api/settings", False),
    ("GET", "/api/settings", False),
    ("POST", "/api/slots/primary/load", False),
    ("POST", "/v1/chat/completions", True),
    ("GET", "/api/slots", True),
    ("POST", "/api/install/run", False),
    ("GET", "/api/bridge/me", False),
    ("POST", "/api/agent/approvals/abc/approve", False),
    ("POST", "/api/agent/approvals/abc/deny", False),
    ("GET", "/api/agent/approvals", False),
    ("GET", "/api/health", True),
]


@pytest.mark.parametrize("peer", sorted(PEERS))
@pytest.mark.parametrize("posture", sorted(POSTURES))
@pytest.mark.parametrize(("method", "path", "admitted"), MATRIX)
def test_agent_key_matrix(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    posture: str,
    peer: str,
    method: str,
    path: str,
    admitted: bool,
) -> None:
    _set_posture(monkeypatch, posture)
    response = _client(PEERS[peer]).request(method, path, headers=bearer(key))
    if admitted:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "auth.forbidden"


def test_matrix_covers_each_class() -> None:
    """The matrix names a route of every class the ADR judges."""
    classes = {classify(m, p) for m, p, _ in MATRIX}
    assert classes == set(AuthClass)


def test_bootstrap_route_is_refused_on_a_keyless_box_where_it_is_open_to_others(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _set_posture(monkeypatch, "auth-off-keyless")
    client = _client()
    assert client.post("/api/install/run").status_code == 200
    assert client.post("/api/install/run", headers=bearer(key)).status_code == 403


def test_agent_memory_route_match_is_exact(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    """A trailing slash normalizes; another method, a sub-path or a dot segment does not."""
    _set_posture(monkeypatch, "auth-on")
    client = _client()
    assert client.post("/api/memory/add/", headers=bearer(key)).status_code == 200
    assert client.get("/api/memory/add", headers=bearer(key)).status_code == 403
    assert client.post("/api/memory/add/extra", headers=bearer(key)).status_code == 403
    assert client.post("/api/memory/search", headers=bearer(key)).status_code == 200
    assert client.post("/api/memory/list", headers=bearer(key)).status_code == 403
    scope = _scope(headers=bearer(key), path="/mcp/admin/../../api/settings", method="PUT")
    principal = resolve_principal(scope)
    assert auth_mod._verdict(AuthClass.ADMIN, principal, scope["path"], "PUT")[0] is False


def test_mcp_prefix_match_is_boundary_safe(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    _set_posture(monkeypatch, "auth-on")
    assert _client().post("/mcp/adminx/mcp", headers=bearer(key)).status_code == 403


# ---------------------------------------------------------------------------
# Principal resolution and precedence


def test_resolve_principal_agent_key(key: str) -> None:
    p = resolve_principal(_scope(headers=bearer(key)))
    assert (p.tier, p.name, p.source, p.scopes) == ("agent", "hermes", "bearer", frozenset())


def test_agent_key_in_query_string_is_anon(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    assert resolve_principal(_scope(query=f"api_key={key}")).tier == "anon"
    _set_posture(monkeypatch, "auth-on")
    response = _client().post(f"/v1/chat/completions?api_key={key}")
    assert response.status_code == 401


def test_revoked_key_is_anon_and_gets_401(
    monkeypatch: pytest.MonkeyPatch, store: BridgeStore, key: str
) -> None:
    store.revoke_agent_key("hermes")
    assert resolve_principal(_scope(headers=bearer(key))).tier == "anon"
    _set_posture(monkeypatch, "auth-on")
    assert _client().post("/mcp/admin/mcp", headers=bearer(key)).status_code == 401


def test_reissued_key_replaces_the_old_one(store: BridgeStore, key: str) -> None:
    _row, new_key = store.issue_agent_key("hermes", created_by="t")
    assert resolve_principal(_scope(headers=bearer(key))).tier == "anon"
    assert resolve_principal(_scope(headers=bearer(new_key))).tier == "agent"


def test_revoked_key_on_a_dev_open_box_is_treated_as_anonymous(
    monkeypatch: pytest.MonkeyPatch, store: BridgeStore, key: str
) -> None:
    """Mirrors a revoked bridge key: no principal, so the dev-open bypass applies as to anyone."""
    store.revoke_agent_key("hermes")
    _set_posture(monkeypatch, "auth-off-keyless")
    scope = _scope(headers=bearer(key), path="/api/settings", method="PUT")
    assert auth_mod._enforced_principal(AuthClass.ADMIN, scope) is None
    request = judged_request(headers=bearer(key), path="/mcp/admin/mcp")
    assert judged_principal(request).tier == "anon"


def test_session_cookie_outranks_an_agent_bearer(key: str) -> None:
    cookie = f"{session_mod.SESSION_COOKIE_NAME}={session_mod.mint_session_cookie()}"
    p = resolve_principal(_scope(headers={**bearer(key), "cookie": cookie}))
    assert (p.tier, p.source) == ("admin", "cookie")


def test_box_keys_still_resolve_beside_the_agent_tier(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("HAL0_CLIENT_KEY", CLIENT_KEY)
    assert resolve_principal(_scope(headers=bearer(ADMIN_KEY))).tier == "admin"
    assert resolve_principal(_scope(headers=bearer(CLIENT_KEY))).tier == "client"
    assert resolve_principal(_scope(headers=bearer(key))).tier == "agent"


def test_an_agent_key_is_never_read_as_a_bridge_key(store: BridgeStore, key: str) -> None:
    assert store.verify_key(key) is None
    assert resolve_principal(_scope(headers=bearer(key.replace("hal0ag_", "hal0bk_")))).tier == (
        "anon"
    )


def test_verify_bridge_false_skips_the_agent_store(key: str) -> None:
    assert resolve_principal(_scope(headers=bearer(key)), verify_bridge=False).tier == "anon"


def test_store_failure_denies_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken() -> BridgeStore:
        raise OSError("unreadable")

    monkeypatch.setattr(auth_mod, "bridge_store", _broken)
    assert resolve_principal(_scope(headers=bearer("hal0ag_hermes.tok"))).tier == "anon"


def test_bridge_disabled_without_a_file_verifies_nothing_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hal0.config import paths

    monkeypatch.setattr(auth_mod, "_bridge_enabled", False)
    assert not paths.bridge_db().exists()
    assert resolve_principal(_scope(headers=bearer("hal0ag_hermes.tok"))).tier == "anon"
    assert not paths.bridge_db().exists()


def test_bridge_disabled_with_a_file_still_verifies_agent_keys(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from hal0.config import paths

    paths.bridge_db().parent.mkdir(parents=True, exist_ok=True)
    paths.bridge_db().touch()
    monkeypatch.setattr(auth_mod, "_bridge_enabled", False)
    assert resolve_principal(_scope(headers=bearer(key))).tier == "agent"


# ---------------------------------------------------------------------------
# The judged principal and live streams


def test_middleware_stores_the_agent_principal_for_handlers(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _set_posture(monkeypatch, "auth-off-keyless")
    request = judged_request(headers=bearer(key), path="/v1/chat/completions")
    principal = judged_principal(request)
    assert (principal.tier, principal.name) == ("agent", "hermes")


def test_still_admitted_follows_revocation(
    monkeypatch: pytest.MonkeyPatch, store: BridgeStore, key: str
) -> None:
    _set_posture(monkeypatch, "auth-off-keyless")
    scope = judged_request(headers=bearer(key), path="/v1/chat/completions").scope
    assert auth_mod._still_admitted(AuthClass.CLIENT, scope) is True
    store.revoke_agent_key("hermes")
    assert auth_mod._still_admitted(AuthClass.CLIENT, scope) is False
    assert auth_mod.AGENT_PRINCIPAL_SCOPE_KEY not in scope


def test_approval_decision_refuses_an_agent_key(key: str) -> None:
    scope = _scope(headers=bearer(key), path="/api/agent/approvals/x/approve", method="POST")
    assert auth_mod.approval_decision_refusal(scope) == (403, "auth.forbidden")


# ---------------------------------------------------------------------------
# The admin MCP mount: service identity, never the agent's own bearer


def test_bearer_resolver_gives_the_service_key_and_agent_label(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _set_posture(monkeypatch, "auth-on")
    request = judged_request(headers=bearer(key), path="/mcp/admin/mcp")
    with _in_mcp_request(request):
        forwarded, label = mcp_mount.bearer_resolver()
        tier = mcp_mount.caller_tier_resolver()
    assert forwarded == ADMIN_KEY
    assert forwarded != key
    assert label == "agent:hermes"
    assert tier == "agent"


def test_bearer_resolver_never_forwards_an_unjudged_agent_bearer(
    monkeypatch: pytest.MonkeyPatch, store: BridgeStore, key: str
) -> None:
    _set_posture(monkeypatch, "auth-off-keyless")
    store.revoke_agent_key("hermes")
    request = judged_request(headers=bearer(key), path="/mcp/admin/mcp")
    with _in_mcp_request(request):
        assert mcp_mount.bearer_resolver() == (None, "anonymous")
        assert mcp_mount.caller_tier_resolver() == "anon"


def test_caller_tier_is_none_outside_an_mcp_request() -> None:
    assert mcp_mount.caller_tier_resolver() is None


def test_memory_identity_still_comes_from_the_identity_headers(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """The agent key is a credential, not a memory identity (ADR-0062 unchanged)."""
    _set_posture(monkeypatch, "auth-on")
    request = judged_request(headers=bearer(key), path="/mcp/memory/mcp")
    with _in_mcp_request(request):
        assert mcp_mount.client_id_resolver() == "anonymous"


# ---------------------------------------------------------------------------
# AGENT_MEMORY_ROUTES is exactly what the memory plugin calls


def test_agent_memory_routes_are_the_plugins_requests() -> None:
    from hal0.agents.hermes.plugins.memory_hindsight._client import Hal0MemoryClient

    seen: set[tuple[str, str]] = set()

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.add((request.method, request.url.path))
        return httpx.Response(200, json={})

    http = httpx.Client(base_url="http://127.0.0.1:8080", transport=httpx.MockTransport(_handler))
    client = Hal0MemoryClient(base_url="http://127.0.0.1:8080", agent_id="hermes", http_client=http)
    client.add("a fact")
    client.search("q")
    client.recall("q")
    client.reflect("q")
    client.list_items()
    client.delete("id-1")
    http.close()
    assert seen == AGENT_MEMORY_ROUTES


def test_agent_memory_routes_keep_their_admin_class() -> None:
    for method, path in AGENT_MEMORY_ROUTES:
        assert classify(method, path) is AuthClass.ADMIN, (method, path)
