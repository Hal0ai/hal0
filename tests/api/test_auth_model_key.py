"""A profile's inference key (``h0m_``) at the auth layer and on ``/v1`` (#4551).

With ``require_auth`` on, the fixed placeholder is refused with 401, the
profile's own model key gets 200 on inference and the models listing, every
other route answers 403, and a slot outside the agent's grant is refused with
403 before the request reaches it. No raw key is in a response body or a log.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from hal0.agents import profile_model_key as pmk
from hal0.agents.hermes_provision import DISCOVERY_API_KEY
from hal0.api import auth as auth_mod
from hal0.api.auth import AuthEnforcementMiddleware
from hal0.api.routes import v1
from hal0.errors import Forbidden
from hal0.identity import Grants, IdentityStore

ADMIN_KEY = "admin-key-for-model-key-tests"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.delenv("HAL0_CLIENT_KEY", raising=False)
    auth_mod._require_auth_cache = None
    yield
    auth_mod._require_auth_cache = None


@pytest.fixture
def store(tmp_path: Path) -> IdentityStore:
    return IdentityStore(tmp_path / "identity.db")


def _agent(store: IdentityStore, name: str = "scout", slots: tuple[str, ...] = ("agent",)) -> str:
    store.create_agent(name, "hermes-profile", Grants(slots=slots, default_slot=slots[0]))
    return pmk.mint(store, name)


async def _ok_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def _client(store: IdentityStore) -> TestClient:
    app = AuthEnforcementMiddleware(_ok_app)

    async def with_state(scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope["app"] = SimpleNamespace(state=SimpleNamespace(identity=store))
        await app(scope, receive, send)

    return TestClient(with_state, client=("127.0.0.1", 50000))


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_the_placeholder_is_refused_and_the_profile_key_is_not(store: IdentityStore) -> None:
    key = _agent(store)
    c = _client(store)
    assert c.post("/v1/chat/completions", headers=bearer(DISCOVERY_API_KEY)).status_code == 401
    assert c.get("/api/models", headers=bearer(DISCOVERY_API_KEY)).status_code == 401
    assert c.post("/v1/chat/completions", headers=bearer(key)).status_code == 200
    assert c.get("/v1/models", headers=bearer(key)).status_code == 200
    assert c.get("/api/models", headers=bearer(key)).status_code == 200


def test_the_profile_key_reads_the_discovery_listings(store: IdentityStore) -> None:
    """Hermes provider discovery probes /api/v1/models and /api/tags (#4598)."""
    key = _agent(store)
    c = _client(store)
    assert c.get("/api/v1/models", headers=bearer(key)).status_code == 200
    assert c.get("/api/tags", headers=bearer(key)).status_code == 200
    assert c.post("/api/tags", headers=bearer(key)).status_code in (401, 403)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/slots"),
        ("PUT", "/api/settings"),
        ("GET", "/api/settings"),
        ("POST", "/api/slots/agent/load"),
        ("POST", "/mcp/admin/mcp"),
        ("POST", "/mcp/memory/mcp"),
        ("GET", "/api/memory/banks"),
        ("POST", "/api/models"),
        ("DELETE", "/api/models/x"),
    ],
)
def test_operator_routes_are_refused_for_the_profile_key(
    store: IdentityStore, method: str, path: str
) -> None:
    key = _agent(store)
    resp = _client(store).request(method, path, headers=bearer(key))
    # 403 at the gate, or 401 where the route's own operator check judges it.
    assert resp.status_code in (401, 403), (method, path, resp.status_code)
    assert key not in resp.text


def test_a_revoked_or_deleted_key_stops_at_once(store: IdentityStore) -> None:
    key = _agent(store)
    c = _client(store)
    assert c.post("/v1/chat/completions", headers=bearer(key)).status_code == 200
    pmk.revoke(store, "scout")
    assert c.post("/v1/chat/completions", headers=bearer(key)).status_code == 401
    key2 = pmk.mint(store, "scout")
    assert c.post("/v1/chat/completions", headers=bearer(key2)).status_code == 200
    store.delete_agent("scout")
    assert c.post("/v1/chat/completions", headers=bearer(key2)).status_code == 401


def test_minting_again_ends_the_old_key(store: IdentityStore) -> None:
    old = _agent(store)
    new = pmk.mint(store, "scout")
    assert new != old
    c = _client(store)
    assert c.post("/v1/chat/completions", headers=bearer(old)).status_code == 401
    assert c.post("/v1/chat/completions", headers=bearer(new)).status_code == 200
    assert len(store.list_installs("scout")) == 1


def test_a_guessed_key_gets_nothing(store: IdentityStore) -> None:
    _agent(store)
    c = _client(store)
    assert c.post("/v1/chat/completions", headers=bearer("h0m_" + "x" * 43)).status_code == 401


def _judged(store: IdentityStore, key: str) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"authorization", f"Bearer {key}".encode())],
        "query_string": b"",
        "client": ("127.0.0.1", 50000),
        "app": SimpleNamespace(state=SimpleNamespace(identity=store)),
    }

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(_m: dict[str, Any]) -> None:
        return None

    asyncio.run(AuthEnforcementMiddleware(_ok_app)(scope, _receive, _send))
    return Request(scope)


def test_a_slot_outside_the_grant_is_refused(store: IdentityStore) -> None:
    key = _agent(store, slots=("agent",))
    request = _judged(store, key)
    v1._refuse_ungranted_slot(request, SimpleNamespace(slot_name="agent", container_slot_name=""))
    with pytest.raises(Forbidden) as err:
        v1._refuse_ungranted_slot(
            request, SimpleNamespace(slot_name="primary", container_slot_name="")
        )
    assert err.value.code == "auth.slot_not_granted"
    with pytest.raises(Forbidden):  # a remote upstream is no granted slot
        v1._refuse_ungranted_slot(request, SimpleNamespace(slot_name="", container_slot_name=""))


def test_other_callers_are_not_slot_limited(store: IdentityStore) -> None:
    request = _judged(store, ADMIN_KEY)
    v1._refuse_ungranted_slot(request, SimpleNamespace(slot_name="primary", container_slot_name=""))


def test_the_profile_key_is_not_an_operator_on_identity_routes(store: IdentityStore) -> None:
    from hal0.errors import Unauthorized
    from hal0.identity.caller import require_operator

    key = _agent(store)
    request = _judged(store, key)
    with pytest.raises((Unauthorized, Forbidden)):
        require_operator(request)


# --- nothing loads, wakes or swaps for a refused key -----------------------------


class _Slots:
    async def iter_configs(self) -> list[dict[str, Any]]:
        return [
            {"name": "agent", "type": "llm", "model_default": "qwen-agent"},
            {"name": "primary", "type": "llm", "model_default": "big-model"},
            {"name": "img", "type": "image", "model_default": "sdxl"},
        ]


def _gated_app(
    monkeypatch: pytest.MonkeyPatch, allowed: frozenset[str] | None
) -> tuple[Any, dict[str, int]]:
    from fastapi import FastAPI

    calls = {"load": 0, "wake": 0, "ensure_img": 0, "forward": 0}

    async def _load(*_a: Any, **_k: Any) -> None:
        calls["load"] += 1

    async def _wake(*_a: Any, **_k: Any) -> None:
        calls["wake"] += 1

    async def _forward(*_a: Any, **_k: Any) -> Any:
        calls["forward"] += 1
        from fastapi.responses import JSONResponse

        return JSONResponse({})

    class _Arbiter:
        async def ensure_img(self) -> None:
            calls["ensure_img"] += 1

        def image_job(self) -> Any:
            import contextlib

            return contextlib.nullcontext()

    monkeypatch.setattr(v1, "_ensure_backend_for_model", _load)
    monkeypatch.setattr(v1, "_wake_capability_slot", _wake)
    monkeypatch.setattr(v1, "_dispatch_and_forward", _forward)
    monkeypatch.setattr(v1, "_model_key_slots", lambda _r: allowed)
    app = FastAPI()
    app.include_router(v1.router, prefix="/v1")
    app.state.slot_manager = _Slots()
    from hal0.api.deps import get_dispatcher

    app.dependency_overrides[get_dispatcher] = lambda: object()
    app.state.arbiter = _Arbiter()
    return app, calls


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"model": "primary", "messages": []}),
        ("/v1/chat/completions", {"model": "big-model", "messages": []}),
        ("/v1/chat/completions", {"model": "some-remote-model", "messages": []}),
        ("/v1/chat/completions", {"messages": []}),
        ("/v1/images/generations", {"model": "sdxl", "prompt": "x"}),
        ("/v1/embeddings", {"model": "primary", "input": "x"}),
    ],
)
def test_a_refused_key_loads_wakes_and_swaps_nothing(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, Any]
) -> None:
    app, calls = _gated_app(monkeypatch, frozenset({"agent"}))
    with pytest.raises(Forbidden) as err:
        TestClient(app).post(path, json=body)
    assert err.value.code == "auth.slot_not_granted"
    assert calls == {"load": 0, "wake": 0, "ensure_img": 0, "forward": 0}


def test_a_granted_slot_passes_the_pregate_by_name_alias_or_model_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, calls = _gated_app(monkeypatch, frozenset({"agent"}))
    c = TestClient(app)
    for model in ("agent", "hal0/agent", "qwen-agent"):
        assert c.post("/v1/embeddings", json={"model": model, "input": "x"}).status_code == 200
    assert calls["forward"] == 3


def test_the_pregate_ignores_other_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    app, calls = _gated_app(monkeypatch, None)
    assert TestClient(app).post("/v1/embeddings", json={"model": "primary"}).status_code == 200
    assert calls["forward"] == 1
