from __future__ import annotations

import base64
import hashlib
import re
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.identity import IdentityStore
from hal0.identity.caller import Caller, require_agent
from hal0.mcp import authorize as authorize_mod
from hal0.mcp.authorize import router

ADMIN = "admin-key-for-oauth-tests"
CLIENT = "https://agent.example/client.json"
REDIRECT = "http://127.0.0.1:7777/cb"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
DOC = {"client_id": CLIENT, "client_name": "Agent <b>X</b>", "redirect_uris": [REDIRECT]}


def _principal(scope, *, verify_bridge=True):
    from hal0.api.auth import AuthPrincipal

    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    if headers.get("authorization") == f"Bearer {ADMIN}":
        return AuthPrincipal(tier="admin", source="test")
    return AuthPrincipal(tier="anon", source="none")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IdentityStore:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    return IdentityStore(tmp_path / "hal0.db")


@pytest.fixture
def client(store: IdentityStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from hal0.api import auth as auth_mod

    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.state.identity = store
    fetched: list[str] = []

    async def fetch(url: str) -> dict:
        fetched.append(url)
        return DOC if url == CLIENT else {"client_id": "https://other.example/x"}

    app.state.oauth_fetch_client = fetch
    app.state.fetched = fetched

    @app.get("/whoami")
    def whoami(c: Caller = Depends(require_agent)) -> dict:
        assert c.install and c.agent
        return {"agent": c.agent.name, "label": c.install.label}

    yield TestClient(app, follow_redirects=False)


def _auth(**extra: str) -> dict[str, str]:
    q = {
        "response_type": "code",
        "client_id": CLIENT,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st1",
    }
    q.update(extra)
    return q


def _begin(client: TestClient) -> str:
    r = client.get("/oauth/authorize", params=_auth(), headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200
    return re.search(r'name="req" value="([^"]+)"', r.text).group(1)


def _allow(client: TestClient, req: str, **form: str):
    data = {"req": req, "agent": "claude-code", "kind": "claude-code", "label": "laptop",
            "decision": "allow"}  # fmt: skip
    data.update(form)
    return client.post("/oauth/consent", data=data, headers={"Authorization": f"Bearer {ADMIN}"})


def _code_of(resp) -> str:
    assert resp.status_code == 303
    return parse_qs(urlparse(resp.headers["location"]).query)["code"][0]


def _exchange(client: TestClient, code: str, **over: str):
    data = {"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER,
            "client_id": CLIENT, "redirect_uri": REDIRECT}  # fmt: skip
    data.update(over)
    return client.post("/oauth/token", data=data)


def test_authorize_without_session_redirects_to_signin(client: TestClient) -> None:
    r = client.get("/oauth/authorize", params=_auth())
    assert r.status_code == 303
    assert r.headers["location"].startswith("/#/login?next=")


def test_client_metadata_document_fetched_and_name_shown(client: TestClient) -> None:
    r = client.get("/oauth/authorize", params=_auth(), headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200
    assert "Agent &lt;b&gt;X&lt;/b&gt;" in r.text  # escaped
    assert client.app.state.fetched == [CLIENT]


def test_client_id_must_equal_document_url(client: TestClient) -> None:
    bad = "https://evil.example/other.json"
    r = client.get(
        "/oauth/authorize",
        params=_auth(client_id=bad),
        headers={"Authorization": f"Bearer {ADMIN}"},
    )
    assert r.status_code == 400


def test_redirect_uri_must_be_listed(client: TestClient) -> None:
    r = client.get(
        "/oauth/authorize",
        params=_auth(redirect_uri="https://evil.example/cb"),
        headers={"Authorization": f"Bearer {ADMIN}"},
    )
    assert r.status_code == 400


def test_allow_creates_install_and_token_works(client: TestClient, store: IdentityStore) -> None:
    resp = _allow(client, _begin(client))
    assert parse_qs(urlparse(resp.headers["location"]).query)["state"] == ["st1"]
    tok = _exchange(client, _code_of(resp))
    assert tok.status_code == 200 and tok.json()["token_type"] == "Bearer"
    r = client.get("/whoami", headers={"Authorization": f"Bearer {tok.json()['access_token']}"})
    assert r.json() == {"agent": "claude-code", "label": "laptop"}


def test_deny_creates_nothing(client: TestClient, store: IdentityStore) -> None:
    r = _allow(client, _begin(client), decision="deny")
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["access_denied"]
    assert store.list_agents() == []


def test_code_single_use(client: TestClient) -> None:
    code = _code_of(_allow(client, _begin(client)))
    assert _exchange(client, code).status_code == 200
    assert _exchange(client, code).status_code == 400


def test_code_expires_after_600s(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    code = _code_of(_allow(client, _begin(client)))
    now = time.monotonic()
    monkeypatch.setattr(authorize_mod.time, "monotonic", lambda: now + 601)
    assert _exchange(client, code).json() == {"error": "invalid_grant"}


def test_wrong_verifier_burns_the_code(client: TestClient) -> None:
    code = _code_of(_allow(client, _begin(client)))
    assert _exchange(client, code, code_verifier="x" * 50).status_code == 400
    assert _exchange(client, code).status_code == 400


def test_new_agent_from_consent_gets_kind_defaults(
    client: TestClient, store: IdentityStore
) -> None:
    _allow(client, _begin(client), agent="my-codex", kind="codex")
    g = store.get_agent("my-codex").grants
    assert (g.shared, g.private_read, g.private_write) == ("write", True, True)
    assert g.tools == ("hal0-memory", "hal0-agents.run", "hal0-map") and g.may_run == ()


def test_consent_needs_operator_and_a_live_request(client: TestClient) -> None:
    req = _begin(client)
    assert client.post("/oauth/consent", data={"req": req, "decision": "allow"}).status_code == 400
    assert _allow(client, "nope").status_code == 400
    assert _allow(client, req).status_code == 303
    assert _allow(client, req).status_code == 400  # request id is single use


def test_use_models_shows_model_key_once(client: TestClient, store: IdentityStore) -> None:
    r = _allow(client, _begin(client), use_models="true")
    assert r.status_code == 200 and "h0m_" in r.text
    install = store.list_installs("claude-code")[0]
    assert install.model_key_hash is not None


# -- the client document fetch ---------------------------------------------


@pytest.mark.parametrize(
    "addr,ok",
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("10.0.0.5", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("0.0.0.0", False),
        ("::", False),
        ("224.0.0.1", False),
        ("ff02::1", False),
        ("::ffff:10.0.0.5", False),
        ("::ffff:127.0.0.1", False),
        ("fd00::1", False),
    ],
)
def test_public_address_rules(addr: str, ok: bool) -> None:
    import ipaddress

    assert authorize_mod._public_address(ipaddress.ip_address(addr)) is ok


@pytest.mark.anyio
async def test_fetch_goes_to_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket

    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=DOC)

    async def getaddrinfo(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    doc = await authorize_mod.fetch_client_document(CLIENT, transport=httpx.MockTransport(handler))
    assert doc == DOC
    (req,) = seen
    assert req.url.host == "93.184.216.34" and req.url.path == "/client.json"
    assert req.headers["host"] == "agent.example"
    assert req.extensions["sni_hostname"] == "agent.example"


@pytest.mark.anyio
@pytest.mark.parametrize("bad", ["10.1.2.3", "::ffff:192.168.0.1", "0.0.0.0", "224.0.0.9"])
async def test_fetch_refuses_when_any_address_is_not_public(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    import asyncio
    import socket

    import httpx

    from hal0.errors import BadRequest

    async def getaddrinfo(host, port, **kw):
        fam = socket.AF_INET6 if ":" in bad else socket.AF_INET
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (fam, socket.SOCK_STREAM, 6, "", (bad, port)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not connect")

    with pytest.raises(BadRequest):
        await authorize_mod.fetch_client_document(CLIENT, transport=httpx.MockTransport(never))


# -- an install whose key was never delivered is retired --------------------


def _install(store: IdentityStore):
    (install,) = store.list_installs("claude-code")
    return install


def test_code_exchange_keeps_the_install_active(client: TestClient, store: IdentityStore) -> None:
    assert _exchange(client, _code_of(_allow(client, _begin(client)))).status_code == 200
    assert _install(store).revoked_at is None


def test_unexchanged_code_revokes_its_install_when_it_expires(
    client: TestClient, store: IdentityStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _code_of(_allow(client, _begin(client)))
    assert _install(store).revoked_at is None
    now = time.monotonic()
    monkeypatch.setattr(authorize_mod.time, "monotonic", lambda: now + 601)
    _begin(client)  # any later sign-in traffic sweeps
    assert _install(store).revoked_at is not None


def test_expire_timer_revokes_without_traffic(client: TestClient, store: IdentityStore) -> None:
    code = _code_of(_allow(client, _begin(client)))
    client.app.state.oauth_memory.expire(store, code)  # what the timer calls
    assert _install(store).revoked_at is not None
    assert _exchange(client, code).status_code == 400


@pytest.mark.parametrize(
    "over",
    [
        {"code_verifier": "x" * 50},
        {"client_id": "https://other.example/c"},
        {"redirect_uri": "http://x/"},
    ],
)
def test_failed_verification_revokes_the_install(
    client: TestClient, store: IdentityStore, over: dict[str, str]
) -> None:
    code = _code_of(_allow(client, _begin(client)))
    assert _exchange(client, code, **over).status_code == 400
    assert _install(store).revoked_at is not None
