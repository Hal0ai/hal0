"""The 2.0 memory routes: stamping, grants, session dedup, engine down."""

from __future__ import annotations

import uuid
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
from hal0.memory.write_gate import engage_gate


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
        # As the real engine: a memory unit has its own id, not its document's.
        rows = [{**i, "unit_id": str(uuid.uuid4()), "state": "valid"} for i in items]
        self.banks.setdefault(bank_id, []).extend(rows)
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
            if i["unit_id"] == memory_id:
                return self._unit(i)
        req = httpx.Request("GET", "http://x")
        raise httpx.HTTPStatusError("nf", request=req, response=httpx.Response(404, request=req))

    @staticmethod
    def _unit(i: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": i["unit_id"],
            "document_id": i["document_id"],
            "text": i["content"],
            "tags": i["tags"],
            "state": i["state"],
        }

    async def list_memories(
        self, *, bank_id: str, limit: int = 50, document_id: str | None = None
    ) -> Any:
        rows = [
            self._unit(i)
            for i in self.banks.get(bank_id, [])
            if i["document_id"] == document_id and i["state"] == "valid"
        ]
        return {"items": rows[:limit]}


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


def _private(c: TestClient, h: dict[str, str], text: str = "use uv", **extra: Any) -> str:
    body = {"text": text, "private": True, "project": "hal0", **extra}
    return str(c.post("/api/memory2/save", json=body, headers=h).json()["id"])


def test_promote_by_agent_with_grant_copies_with_provenance(
    app: FastAPI, engine: FakeEngine
) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    mid = _private(c, h, kind="decision", run_id="r7")
    r = c.post(f"/api/memory2/{mid}/promote", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "id": f"promoted:{mid}",
        "bank": "hal0:shared",
        "from": mid,
        "from_bank": "hal0:agent:builder",
        "already_promoted": False,
        "promoted_by": "builder",
    }
    (copy,) = engine.banks["hal0:shared"]
    assert copy["content"] == "use uv" and copy["document_id"] == f"promoted:{mid}"
    assert {
        "project:hal0",
        "agent:builder",
        "install:laptop",
        "decision",
        f"promoted-from:{mid}",
    } <= set(copy["tags"])
    assert "scope:global" not in copy["tags"]
    assert copy["metadata"] == {
        "source": "builder",
        "promoted_from_bank": "hal0:agent:builder",
        "promoted_from_id": mid,
    }
    # The original stays.
    assert [i["document_id"] for i in engine.banks["hal0:agent:builder"]] == [mid]


def test_promote_agent_without_shared_write_is_refused(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    mid = _private(c, _h(app, "other"))
    r = c.post(f"/api/memory2/{mid}/promote", headers=_h(app, "other", "o2"))
    assert r.status_code == 403 and "grant.memory.shared" in r.text
    assert "hal0:shared" not in engine.banks


def test_promote_twice_writes_once(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    mid = _private(c, h)
    assert c.post(f"/api/memory2/{mid}/promote", headers=h).json()["already_promoted"] is False
    again = c.post(f"/api/memory2/{mid}/promote", headers=h)
    assert again.status_code == 200 and again.json()["already_promoted"] is True
    assert len(engine.banks["hal0:shared"]) == 1


def test_promote_foreign_bank_source_is_refused(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    mid = _private(c, _h(app, "other"))
    mine = _h(app, "builder")
    assert c.post(f"/api/memory2/{mid}/promote", headers=mine).status_code == 404
    named = c.post(f"/api/memory2/{mid}/promote", json={"bank": "hal0:agent:other"}, headers=mine)
    assert named.status_code == 403 and "memory.bank_unreadable" in named.text
    assert "hal0:shared" not in engine.banks


def test_promote_shared_source_and_session_are_refused(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    shared = c.post("/api/memory2/save", json={"text": "all"}, headers=h).json()["id"]
    assert c.post(f"/api/memory2/{shared}/promote", headers=h).status_code == 404
    named = c.post(f"/api/memory2/{shared}/promote", json={"bank": "hal0:shared"}, headers=h)
    assert named.status_code == 409 and "memory.already_shared" in named.text
    c.post("/api/memory2/session", json={"session_id": "s", "transcript": ["a"]}, headers=h)
    r = c.post("/api/memory2/s:0/promote", headers=h)
    assert r.status_code == 400 and "memory.not_promotable" in r.text


def test_promote_by_operator_is_audited(
    app: FastAPI, engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.api import _audit

    seen: list[dict[str, Any]] = []
    real = _audit.record_action

    def spy(request: Any, **kw: Any) -> Any:
        seen.append(kw)
        return real(request, **kw)

    monkeypatch.setattr("hal0.api.routes.memory2.record_action", spy)
    c = TestClient(app)
    mid = _private(c, _h(app, "other"), kind="plan")
    op = _operator(monkeypatch)
    r = c.post(f"/api/memory2/{mid}/promote", json={"bank": "hal0:agent:other"}, headers=op)
    assert r.status_code == 200, r.text
    assert r.json()["promoted_by"] == "operator"
    (copy,) = engine.banks["hal0:shared"]
    assert {"agent:other", "plan", f"promoted-from:{mid}", "project:hal0"} <= set(copy["tags"])
    assert not any(t.startswith("install:") for t in copy["tags"])
    assert seen and seen[0]["category"] == "memory" and seen[0]["target"] == mid
    assert c.post(f"/api/memory2/{mid}/promote", headers=op).json()["already_promoted"] is True
    assert c.post("/api/memory2/nope/promote", headers=op).status_code == 404
    assert c.post(f"/api/memory2/{mid}/promote").status_code == 401


def test_promote_takes_the_unit_id_the_dashboard_lists(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    _private(c, h)
    unit = engine.banks["hal0:agent:builder"][0]["unit_id"]
    assert c.post(f"/api/memory2/{unit}/promote", headers=h).status_code == 200
    assert engine.banks["hal0:shared"][0]["document_id"] == f"promoted:{unit}"


def test_promote_takes_the_id_a_recall_answers(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    _private(c, h)
    found = c.post("/api/memory2/recall", json={"query": "uv"}, headers=h).json()["items"][0]
    assert c.post(f"/api/memory2/{found['id']}/promote", headers=h).status_code == 200
    assert engine.banks["hal0:shared"][0]["content"] == "use uv"


def test_promote_never_shares_a_memory_marked_wrong(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    doc = _private(c, h)
    row = engine.banks["hal0:agent:builder"][0]
    row["state"] = "invalidated"
    by_unit = c.post(f"/api/memory2/{row['unit_id']}/promote", headers=h)
    assert by_unit.status_code == 409 and "memory.marked_wrong" in by_unit.text
    assert c.post(f"/api/memory2/{doc}/promote", headers=h).status_code == 404
    # A document with one wrong part shares only the rest.
    engine.banks["hal0:agent:builder"].append(
        {**row, "unit_id": str(uuid.uuid4()), "content": "use uv sync", "state": "valid"}
    )
    assert c.post(f"/api/memory2/{doc}/promote", headers=h).status_code == 200
    assert [i["content"] for i in engine.banks["hal0:shared"]] == ["use uv sync"]


def test_paused_writes_stop_every_memory2_write(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    doc = _private(c, h)
    engage_gate()
    before = engine.retains
    for path, body in (
        (f"/api/memory2/{doc}/promote", {}),
        ("/api/memory2/save", {"text": "x"}),
        ("/api/memory2/session", {"transcript": ["hi"], "session_id": "s"}),
    ):
        r = c.post(path, json=body, headers=h)
        assert r.status_code == 503 and "memory.writes_paused" in r.text, path
    assert engine.retains == before
    assert app.state.memory2.promoted_ids() == set()
    assert c.post("/api/memory2/recall", json={"query": "uv"}, headers=h).status_code == 200


@pytest.mark.parametrize("first", ["document", "unit"])
def test_promote_by_either_id_shares_one_copy(app: FastAPI, engine: FakeEngine, first: str) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    ids = {"document": _private(c, h)}
    ids["unit"] = engine.banks["hal0:agent:builder"][0]["unit_id"]
    second = "unit" if first == "document" else "document"
    one = c.post(f"/api/memory2/{ids[first]}/promote", headers=h).json()
    two = c.post(f"/api/memory2/{ids[second]}/promote", headers=h).json()
    assert one["already_promoted"] is False and two["already_promoted"] is True
    assert two["id"] == one["id"]
    assert len(engine.banks["hal0:shared"]) == 1


def test_promote_a_document_skips_the_parts_already_shared(
    app: FastAPI, engine: FakeEngine
) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    doc = _private(c, h)
    row = engine.banks["hal0:agent:builder"][0]
    engine.banks["hal0:agent:builder"].append(
        {**row, "unit_id": str(uuid.uuid4()), "content": "pin python"}
    )
    c.post(f"/api/memory2/{row['unit_id']}/promote", headers=h)
    r = c.post(f"/api/memory2/{doc}/promote", headers=h)
    assert r.json()["already_promoted"] is False
    assert [i["content"] for i in engine.banks["hal0:shared"]] == ["use uv", "pin python"]


def test_a_restored_part_joins_the_shared_copy(app: FastAPI, engine: FakeEngine) -> None:
    c = TestClient(app)
    h = _h(app, "builder")
    doc = _private(c, h)
    row = engine.banks["hal0:agent:builder"][0]
    wrong = {**row, "unit_id": str(uuid.uuid4()), "content": "pin python", "state": "invalidated"}
    engine.banks["hal0:agent:builder"].append(wrong)
    c.post(f"/api/memory2/{doc}/promote", headers=h)
    wrong["state"] = "valid"
    r = c.post(f"/api/memory2/{doc}/promote", headers=h)
    assert r.json()["already_promoted"] is False
    # The engine replaces a document written under the same id, so the copy must be whole.
    last = engine.banks["hal0:shared"][-1]
    assert last["document_id"] == f"promoted:{doc}"
    assert last["content"] == "use uv\npin python"
    assert c.post(f"/api/memory2/{doc}/promote", headers=h).json()["already_promoted"] is True
