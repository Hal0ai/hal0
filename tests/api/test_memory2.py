"""The 2.0 memory routes: stamping, grants, session dedup, engine down."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes.memory2 import router
from hal0.identity import Grants, IdentityStore
from hal0.memory.store2 import Memory2Store


class FakeEngine:
    """Banks of retained items; recall returns an item holding all the tags."""

    def __init__(self) -> None:
        self.banks: dict[str, list[dict[str, Any]]] = {}
        self.down = False
        self.retains = 0
        self.get_status: int | None = None

    async def retain_batch(self, *, bank_id: str, items: list[dict[str, Any]], **_: Any) -> Any:
        if self.down:
            raise httpx.ConnectError("down")
        self.retains += 1
        self.banks.setdefault(bank_id, []).extend(items)
        return {"success": True}

    async def recall(self, *, bank_id: str, query: str, tags: list[str] | None = None, **_: Any):
        if self.down:
            raise httpx.ConnectError("down")
        rows = [
            {
                "document_id": i["document_id"],
                "text": i["content"],
                "tags": i["tags"],
                "scores": {"final": 1.0},
            }
            for i in self.banks.get(bank_id, [])
            if set(tags or []) <= set(i["tags"])
        ]
        return {"results": rows}

    async def get_memory(self, *, bank_id: str, memory_id: str) -> Any:
        if self.get_status is not None:
            req = httpx.Request("GET", "http://x")
            resp = httpx.Response(self.get_status, request=req)
            raise httpx.HTTPStatusError("refused", request=req, response=resp)
        for i in self.banks.get(bank_id, []):
            if i["document_id"] == memory_id:
                return {"document_id": memory_id, "text": i["content"], "tags": i["tags"]}
        req = httpx.Request("GET", "http://x")
        raise httpx.HTTPStatusError("nf", request=req, response=httpx.Response(404, request=req))


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: FakeEngine) -> Iterator[FastAPI]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    store = IdentityStore(tmp_path / "hal0.db")
    store.create_agent(
        "builder", "claude-code", Grants(shared="write", private_read=True, private_write=True)
    )
    store.create_agent(
        "other", "claude-code", Grants(shared="read", private_read=True, private_write=True)
    )
    store.create_agent("blind", "claude-code", Grants())
    app.state.identity = store
    app.state.memory2 = Memory2Store(tmp_path / "hal0.db")
    app.state.memory_provider = SimpleNamespace(hindsight_client=engine)
    yield app


def _h(app: FastAPI, agent: str, label: str = "laptop") -> dict[str, str]:
    _, raw = app.state.identity.add_install(agent, label)
    return {"Authorization": f"Bearer {raw}"}


def test_stamping_visible_on_recall(app: FastAPI) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    r = c.post("/api/memory2/save", json={"text": "use uv", "project": "Hal0"}, headers=h)
    assert r.status_code == 200, r.text
    got = c.post("/api/memory2/recall", json={"query": "uv", "project": "Hal0"}, headers=h)
    item = got.json()["items"][0]
    assert item["agent"] == "builder" and item["install"] == "laptop" and item["run"] is None
    assert c.get(f"/api/memory2/{r.json()['id']}", headers=h).json()["text"] == "use uv"


def test_private_is_not_read_by_another_agent(app: FastAPI) -> None:
    c = TestClient(app)
    c.post(
        "/api/memory2/save",
        json={"text": "secret note", "private": True},
        headers=_h(app, "builder"),
    )
    mine = c.post("/api/memory2/recall", json={"query": "note"}, headers=_h(app, "builder", "b2"))
    other = c.post("/api/memory2/recall", json={"query": "note"}, headers=_h(app, "other"))
    assert [i["text"] for i in mine.json()["items"]] == ["secret note"]
    assert other.json()["items"] == []


def test_grants_refuse(app: FastAPI) -> None:
    c = TestClient(app)
    assert (
        c.post("/api/memory2/save", json={"text": "x"}, headers=_h(app, "other")).status_code == 403
    )
    assert (
        c.post("/api/memory2/recall", json={"query": "x"}, headers=_h(app, "blind")).status_code
        == 403
    )
    assert c.post("/api/memory2/recall", json={"query": "x"}).status_code in (401, 403)


def test_plan_lands_in_shared_project_with_run_tag(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    r = c.post(
        "/api/memory2/save",
        json={"text": "the plan", "project": "hal0", "kind": "plan", "run_id": "r1"},
        headers=_h(app, "builder"),
    )
    assert r.json()["bank"] == "hal0:shared"
    tags = engine.banks["hal0:shared"][0]["tags"]
    assert {"plan", "run:r1", "project:hal0", "agent:builder"} <= set(tags)


def test_session_twice_writes_once(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    body = {"session_id": "s1", "transcript": ["a", "b"]}
    assert c.post("/api/memory2/session", json=body, headers=h).json()["saved"] == 2
    again = c.post("/api/memory2/session", json={**body, "transcript": ["a", "b", "c"]}, headers=h)
    assert again.json() == {"saved": 1, "skipped": 2}
    assert c.post("/api/memory2/session", json=body, headers=h).json()["saved"] == 0
    assert engine.retains == 2
    assert all(i["tags"].count("agent:builder") == 1 for i in engine.banks["hal0:agent:builder"])


def test_engine_down_is_503_and_writes_nothing(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    engine.down = True
    h = _h(app, "builder")
    r = c.post("/api/memory2/session", json={"session_id": "s2", "transcript": ["a"]}, headers=h)
    assert r.status_code == 503
    assert "memory.unavailable" in r.text
    assert app.state.memory2.seen_turns("builder", "s2") == set()
    assert engine.banks == {}


def test_imported_one_x_stamp_recalls_and_creates_no_agent(
    app: FastAPI, engine: FakeEngine
) -> None:
    engine.banks["hal0:shared"] = [
        {"document_id": "imp1", "content": "old lore", "tags": ["agent:pi", "scope:global"]}
    ]
    before = {a.name for a in app.state.identity.list_agents()}
    got = TestClient(app).post(
        "/api/memory2/recall", json={"query": "lore"}, headers=_h(app, "builder")
    )
    assert [i["text"] for i in got.json()["items"]] == ["old lore"]
    assert {a.name for a in app.state.identity.list_agents()} == before


def test_session_ledger_is_per_agent(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    a, b = _h(app, "builder"), _h(app, "other")
    body = {"session_id": "same", "transcript": ["a", "b"]}
    assert c.post("/api/memory2/session", json=body, headers=b).json()["saved"] == 2
    # B having saved "same" must not suppress A's turns ...
    assert c.post("/api/memory2/session", json=body, headers=a).json()["saved"] == 2
    # ... and A's later turns are still new for A, not suppressed by B.
    more = {**body, "transcript": ["a", "b", "c"]}
    assert c.post("/api/memory2/session", json=more, headers=a).json() == {"saved": 1, "skipped": 2}
    assert c.post("/api/memory2/session", json=more, headers=b).json() == {"saved": 1, "skipped": 2}


def _operator(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from hal0.api import auth as auth_mod
    from hal0.api.auth import AuthPrincipal

    def fake(scope: Any, *, verify_bridge: bool = True) -> AuthPrincipal:
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        ok = headers.get("authorization") == "Bearer op-key"
        return AuthPrincipal(tier="admin" if ok else "anon", source="test")

    monkeypatch.setattr(auth_mod, "resolve_principal", fake)
    return {"Authorization": "Bearer op-key"}


def test_get_by_id_operator_reads_any_bank(
    app: FastAPI, engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = TestClient(app)
    builder = _h(app, "builder")
    saved = c.post(
        "/api/memory2/save", json={"text": "mine", "private": True}, headers=builder
    ).json()
    shared = c.post("/api/memory2/save", json={"text": "all"}, headers=builder).json()
    op = _operator(monkeypatch)
    assert c.get(f"/api/memory2/{saved['id']}", headers=op).json()["text"] == "mine"
    assert c.get(f"/api/memory2/{shared['id']}", headers=op).json()["text"] == "all"
    assert c.get("/api/memory2/nope", headers=op).status_code == 404


@pytest.mark.parametrize(("status", "answer"), [(400, 404), (422, 404), (500, 503), (502, 503)])
def test_get_by_id_an_id_the_engine_rejects_is_not_found(
    app: FastAPI,
    engine: FakeEngine,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    answer: int,
) -> None:
    """#4599: a 4xx for a bad id is not found; only a 5xx or a dead engine is 503."""
    c = TestClient(app)
    op = _operator(monkeypatch)
    engine.get_status = status
    r = c.get("/api/memory2/not-a-uuid", headers=op)
    assert r.status_code == answer, r.text


def test_get_by_id_agent_only_within_its_grants(app: FastAPI) -> None:
    c = TestClient(app)
    saved = c.post(
        "/api/memory2/save", json={"text": "mine", "private": True}, headers=_h(app, "builder")
    ).json()
    assert c.get(f"/api/memory2/{saved['id']}", headers=_h(app, "builder", "b2")).status_code == 200
    # Another agent with grants does not reach builder's private bank.
    assert c.get(f"/api/memory2/{saved['id']}", headers=_h(app, "other")).status_code == 404
    # An agent with no read grant is refused.
    assert c.get(f"/api/memory2/{saved['id']}", headers=_h(app, "blind")).status_code == 403


def test_get_by_id_without_a_key_is_401(app: FastAPI) -> None:
    assert TestClient(app).get("/api/memory2/anything").status_code == 401
