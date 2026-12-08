"""``/api/chat/sessions``: Hermes's own sessions, listed, read, renamed and deleted (#4501)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api.middleware import error_codes
from hal0.api.routes.chat_sessions import router
from hal0.api.routes.runs import router as runs_router
from hal0.bridge.errors import BridgeError
from hal0.bridge.hermes_client import HermesRefused, HermesUnavailable
from hal0.identity import Grants, IdentityStore
from hal0.projects import ProjectStore
from hal0.runs import RunStore, RunTokens
from hal0.runs.approvals import Approvals
from hal0.runs.scheduler import AlwaysFits, Scheduler
from hal0.runs.service import RunService
from tests.runs.test_service import FakeLauncher

ADMIN = "admin-key-for-chat-sessions-tests"
OP = {"Authorization": f"Bearer {ADMIN}"}


class FakeGateway:
    """Stands in for HermesGateway: per-profile session stores held in memory."""

    def __init__(self) -> None:
        self.stores: dict[str, dict[str, dict[str, Any]]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.down: set[str] = set()
        self.calls: list[tuple[str, str]] = []

    def _store(self, profile: str) -> dict[str, dict[str, Any]]:
        if profile in self.down:
            raise HermesUnavailable("down")
        return self.stores.setdefault(profile, {})

    async def list_sessions(
        self, profile: str, *, limit: int = 50, offset: int = 0, source: str | None = None
    ):  # type: ignore[no-untyped-def]
        self.calls.append(("list", profile))
        return list(self._store(profile).values())

    async def get_session(self, profile: str, sid: str):  # type: ignore[no-untyped-def]
        row = self._store(profile).get(sid)
        if row is None:
            raise HermesRefused(404, "session_not_found", "no such session")
        return row

    async def session_messages(self, profile: str, sid: str):  # type: ignore[no-untyped-def]
        return self.messages.get(sid, [])

    async def rename_session(self, profile: str, sid: str, title: str):  # type: ignore[no-untyped-def]
        row = await self.get_session(profile, sid)
        row["title"] = title
        return row

    async def delete_session(self, profile: str, sid: str):  # type: ignore[no-untyped-def]
        self.calls.append(("delete", profile))
        await self.get_session(profile, sid)
        del self._store(profile)[sid]
        return True

    async def get_run(self, profile: str, run_id: str):  # type: ignore[no-untyped-def]
        if run_id not in self.runs:
            raise HermesRefused(404, "run_not_found", "no such run")
        return self.runs[run_id]


def _principal(scope, *, verify_bridge=True):  # type: ignore[no-untyped-def]
    headers = {k.decode(): v.decode() for k, v in scope["headers"]}
    tier = "admin" if headers.get("authorization") == f"Bearer {ADMIN}" else "anon"
    return auth_mod.AuthPrincipal(tier=tier, source="test")


@pytest.fixture
def gw() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gw: FakeGateway
) -> Iterator[TestClient]:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setattr(auth_mod, "resolve_principal", _principal)
    db = tmp_path / "hal0.db"
    app = FastAPI()
    error_codes.install(app)
    app.include_router(router)
    app.include_router(runs_router)
    ids = IdentityStore(db)
    ids.create_agent("worker", "hermes-profile", Grants(may_run=("worker",)))
    ids.create_agent("lead", "claude-code", Grants(may_run=("worker",)))
    app.state.identity = ids
    app.state.run_tokens = RunTokens.at(db)
    runs = RunStore(db)
    app.state.run_service = RunService(
        runs, ids, ProjectStore(db), Scheduler(AlwaysFits()), FakeLauncher()
    )
    app.state.run_approvals = Approvals(runs, _noop)
    app.state.chat_gateway = gw
    yield TestClient(app)


async def _noop(*_a: Any) -> None:
    return None


def _row(
    sid: str, title: str | None = None, last: float = 100.0, preview: str = ""
) -> dict[str, Any]:
    return {"id": sid, "title": title, "last_active": last, "started_at": last, "preview": preview}


def test_the_operator_only(client: TestClient) -> None:
    assert client.get("/api/chat/sessions").status_code == 401
    assert client.patch("/api/chat/sessions/hermes:a", json={"title": "x"}).status_code == 401
    assert client.delete("/api/chat/sessions/hermes:a").status_code == 401


def test_the_list_joins_every_hermes_profile_newest_first(
    client: TestClient, gw: FakeGateway
) -> None:
    gw.stores["default"] = {"a": _row("a", "Old one", last=10)}
    gw.stores["worker"] = {"b": _row("b", None, last=50, preview="  how do   I rebase\n today ")}
    out = client.get("/api/chat/sessions", headers=OP).json()["sessions"]
    assert [s["id"] for s in out] == ["worker:b", "hermes:a"]
    assert out[0]["title"] == "how do I rebase today"
    assert out[0]["agent"] == "worker"
    assert out[1]["title"] == "Old one"
    assert {"id", "title", "agent", "project", "updated_at"} <= set(out[0])


def test_a_profile_that_is_down_does_not_hide_the_others(
    client: TestClient, gw: FakeGateway
) -> None:
    gw.stores["default"] = {"a": _row("a", "kept")}
    gw.down.add("worker")
    out = client.get("/api/chat/sessions", headers=OP).json()["sessions"]
    assert [s["id"] for s in out] == ["hermes:a"]


def test_a_session_comes_with_its_turns(client: TestClient, gw: FakeGateway) -> None:
    gw.stores["worker"] = {"b": _row("b", "T")}
    gw.messages["b"] = [
        {"id": 1, "role": "user", "content": "hello"},
        {"id": 2, "role": "tool", "content": "{}"},
        {
            "id": 3,
            "role": "assistant",
            "content": [{"type": "text", "text": "hi "}, {"type": "text", "text": "there"}],
        },
        {"id": 4, "role": "assistant", "content": "", "tool_calls": [{}]},
        {"id": 5, "role": "user", "content": "secret", "display_kind": "hidden"},
    ]
    body = client.get("/api/chat/sessions/worker:b", headers=OP).json()
    assert body["session"]["id"] == "worker:b"
    assert body["turns"] == [
        {"id": "1", "role": "user", "text": "hello"},
        {"id": "3", "role": "agent", "text": "hi there", "agent": "worker"},
    ]


def test_a_run_names_its_conversation(client: TestClient, gw: FakeGateway) -> None:
    gw.stores["worker"] = {"sess-9": _row("sess-9", "From a run")}
    gw.runs["h-1"] = {"run_id": "h-1", "session_id": "sess-9"}
    started = client.post("/api/runs", json={"agent": "worker", "task": "t"}, headers=OP).json()
    svc = client.app.state.run_service  # type: ignore[attr-defined]
    svc.runs.attach(started["id"], hermes_run_id="h-1")
    body = client.get(f"/api/chat/sessions/run:{started['id']}", headers=OP).json()
    assert body["session"]["id"] == "worker:sess-9"
    assert client.get("/api/chat/sessions/run:nope", headers=OP).status_code == 404


def test_rename_and_delete_go_to_hermes(client: TestClient, gw: FakeGateway) -> None:
    gw.stores["default"] = {"a": _row("a", "Before")}
    renamed = client.patch("/api/chat/sessions/hermes:a", json={"title": "  After "}, headers=OP)
    assert renamed.status_code == 200 and renamed.json()["title"] == "After"
    assert gw.stores["default"]["a"]["title"] == "After"
    assert client.patch(
        "/api/chat/sessions/hermes:a", json={"title": "  "}, headers=OP
    ).status_code in (400, 422)
    assert client.delete("/api/chat/sessions/hermes:a", headers=OP).json() == {
        "id": "hermes:a",
        "deleted": True,
    }
    assert gw.stores["default"] == {}
    assert client.get("/api/chat/sessions/hermes:a", headers=OP).status_code == 404


def test_ids_that_name_no_agent_are_refused(client: TestClient) -> None:
    assert client.get("/api/chat/sessions/plain", headers=OP).status_code == 404
    assert client.get("/api/chat/sessions/ghost:a", headers=OP).status_code == 404
    # A claude-code agent has no Hermes sessions.
    assert client.delete("/api/chat/sessions/lead:a", headers=OP).status_code == 404


def test_a_hermes_outage_is_a_502(client: TestClient, gw: FakeGateway) -> None:
    gw.down.add("worker")
    assert client.get("/api/chat/sessions/worker:b", headers=OP).status_code == 502


def test_bridge_error_type_is_what_the_list_swallows() -> None:
    assert issubclass(HermesUnavailable, BridgeError) and issubclass(HermesRefused, BridgeError)
