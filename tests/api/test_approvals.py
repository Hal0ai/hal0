"""Integration tests for the ``/api/agent/approvals`` REST surface.

The orchestrator hasn't wired the router into ``create_app()`` yet
(other team's responsibility), so we mount it on a bare FastAPI app
with an in-memory :class:`ApprovalQueue` on ``app.state``. That keeps
the test focused on the route ⇄ queue contract without dragging the
full hal0 lifespan in.

End-to-end flow exercised:

  1. Seed the queue with a gated tool call (executor mocked).
  2. ``GET /api/agent/approvals`` lists the pending entry.
  3. ``POST /api/agent/approvals/{id}/approve`` runs the executor and
     returns ``executed`` state.
  4. ``POST /api/agent/approvals/{id}/deny`` on a fresh entry skips
     the executor and returns ``denied`` state.
  5. Double-resolve returns a typed 409, unknown id returns 404.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.api.routes import approvals as approvals_routes
from hal0.mcp.approval_queue import ApprovalQueue


def _build_app() -> FastAPI:
    app = FastAPI()
    error_codes.install(app)
    app.include_router(approvals_routes.router, prefix="/api/agent/approvals", tags=["approvals"])
    app.state.approval_queue = ApprovalQueue()
    return app


@pytest.fixture
def app() -> FastAPI:
    return _build_app()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture
def queue(app: FastAPI) -> ApprovalQueue:
    return app.state.approval_queue  # type: ignore[no-any-return]


async def _noop_executor(args: dict[str, Any]) -> dict[str, Any]:
    return {"ran": True, "args": args}


def test_list_pending_empty_returns_empty_list(client: TestClient) -> None:
    response = client.get("/api/agent/approvals")
    assert response.status_code == 200
    assert response.json() == {"approvals": []}


def test_list_pending_returns_enqueued_entries(client: TestClient, queue: ApprovalQueue) -> None:
    import asyncio

    aid = asyncio.run(
        queue.enqueue(
            tool="model_pull",
            args={"model_id": "qwen3:0.6b"},
            client_id="pi",
            executor=_noop_executor,
        )
    )
    response = client.get("/api/agent/approvals")
    assert response.status_code == 200
    body = response.json()
    assert len(body["approvals"]) == 1
    assert body["approvals"][0]["id"] == aid
    assert body["approvals"][0]["tool"] == "model_pull"


def test_approve_runs_executor(client: TestClient, queue: ApprovalQueue) -> None:
    import asyncio

    captured: dict[str, Any] = {}

    async def _exec(args: dict[str, Any]) -> dict[str, Any]:
        captured.update(args)
        return {"ok": True}

    aid = asyncio.run(
        queue.enqueue(
            tool="slot_delete",
            args={"name": "scratch"},
            client_id="pi",
            executor=_exec,
        )
    )
    response = client.post(f"/api/agent/approvals/{aid}/approve")
    assert response.status_code == 200
    body = response.json()["approval"]
    assert body["state"] == "executed"
    assert body["result"] == {"ok": True}
    assert captured == {"name": "scratch"}
    # After approval the queue no longer lists it pending.
    assert client.get("/api/agent/approvals").json() == {"approvals": []}


@pytest.mark.parametrize("missing", [True, False])
def test_approved_memory_delete_smoke(
    client: TestClient, queue: ApprovalQueue, missing: bool
) -> None:
    """Admin gating → inbox → approve → memory dispatcher → final result (#4326)."""
    import asyncio
    from unittest.mock import AsyncMock

    from hal0.errors import NotFound
    from hal0.mcp import admin, memory

    wrapper = AsyncMock()
    if missing:
        wrapper.delete_mental_model.side_effect = NotFound(
            "mental model is missing", code="memory.mental_model_not_found"
        )
    else:
        wrapper.delete_mental_model.return_value = {"deleted": True}
    dispatcher = memory.make_dispatcher(wrapper)
    args = {"id": "missing" if missing else "existing"}
    pending = asyncio.run(
        admin.dispatch(
            tool="memory_mental_model_delete",
            args=args,
            client_id="pi",
            bearer=None,
            base_url="http://unused",
            approval_queue=queue,
            memory_dispatcher=dispatcher,
        )
    )
    assert pending["status"] == "pending_approval"
    wrapper.delete_mental_model.assert_not_awaited()
    aid = pending["approval_id"]
    assert client.get("/api/agent/approvals").json()["approvals"][0]["id"] == aid

    response = client.post(f"/api/agent/approvals/{aid}/approve")
    assert response.status_code == 200
    approval = response.json()["approval"]
    assert approval["state"] == ("failed" if missing else "executed")
    if missing:
        assert approval["error"] == "memory.mental_model_not_found"
        assert approval["result"]["error"]["detail"] == "mental model is missing"
    else:
        assert approval["error"] is None
        assert approval["result"] == {"status": "ok", "deleted": True}
    wrapper.delete_mental_model.assert_awaited_once()
    assert client.get("/api/agent/approvals").json() == {"approvals": []}
    assert client.post(f"/api/agent/approvals/{aid}/approve").status_code == 409


def test_deny_does_not_run_executor(client: TestClient, queue: ApprovalQueue) -> None:
    import asyncio

    calls: list[dict[str, Any]] = []

    async def _exec(args: dict[str, Any]) -> dict[str, Any]:
        calls.append(args)
        return {"ok": True}

    aid = asyncio.run(
        queue.enqueue(
            tool="model_delete",
            args={"model_id": "x"},
            client_id="pi",
            executor=_exec,
        )
    )
    response = client.post(f"/api/agent/approvals/{aid}/deny")
    assert response.status_code == 200
    body = response.json()["approval"]
    assert body["state"] == "denied"
    assert calls == []


def test_approve_unknown_id_returns_404(client: TestClient) -> None:
    response = client.post("/api/agent/approvals/nope/approve")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "approvals.not_found"


def test_double_approve_returns_409(client: TestClient, queue: ApprovalQueue) -> None:
    import asyncio

    aid = asyncio.run(
        queue.enqueue(
            tool="slot_restart",
            args={"name": "primary"},
            client_id="pi",
            executor=_noop_executor,
        )
    )
    first = client.post(f"/api/agent/approvals/{aid}/approve")
    assert first.status_code == 200
    second = client.post(f"/api/agent/approvals/{aid}/approve")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "approvals.already_resolved"


def test_unavailable_queue_returns_503() -> None:
    """When app.state.approval_queue is absent, the dependency 503s."""
    app = FastAPI()
    error_codes.install(app)
    app.include_router(approvals_routes.router, prefix="/api/agent/approvals", tags=["approvals"])
    # Deliberately do NOT set app.state.approval_queue.
    with TestClient(app) as client:
        response = client.get("/api/agent/approvals")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "approvals.unavailable"


def test_the_session_a_call_came_from_is_listed(client: TestClient, queue: ApprovalQueue) -> None:
    import asyncio

    aid = asyncio.run(
        queue.enqueue(
            tool="slot_restart",
            args={"name": "primary"},
            client_id="agent:hermes",
            executor=_noop_executor,
            session_id="20261210_abc",
        )
    )
    [row] = client.get("/api/agent/approvals").json()["approvals"]
    assert (row["id"], row["session_id"], row["auto"]) == (aid, "20261210_abc", False)


def test_the_same_call_from_two_sessions_is_two_approvals(queue: ApprovalQueue) -> None:
    import asyncio

    async def go() -> tuple[str, str, str]:
        kw: dict[str, Any] = {
            "tool": "slot_restart",
            "args": {"name": "primary"},
            "client_id": "agent:hermes",
            "executor": _noop_executor,
        }
        a = await queue.enqueue(session_id="s1", **kw)
        b = await queue.enqueue(session_id="s2", **kw)
        again = await queue.enqueue(session_id="s1", **kw)
        return a, b, again

    a, b, again = asyncio.run(go())
    assert a != b
    assert again == a


def test_the_failed_frame_carries_the_error_and_the_auto_mark(queue: ApprovalQueue) -> None:
    import asyncio

    async def boom(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("no such slot")

    async def go() -> list[dict[str, Any]]:
        frames: list[dict[str, Any]] = []
        async with queue.subscribe() as q:
            aid = await queue.enqueue(
                tool="slot_restart", args={"name": "x"}, client_id="agent:hermes", executor=boom
            )
            await queue.approve(aid, auto=True)
            while not q.empty():
                frames.append((await q.get()).entry)
        return frames

    frames = asyncio.run(go())
    assert [f["state"] for f in frames] == ["pending", "approved", "failed"]
    assert frames[-1]["error"] == "RuntimeError: no such slot"
    assert frames[1]["auto"] is True


def test_recent_failures_are_listed_for_a_new_subscriber_but_not_a_withdrawn_call(
    queue: ApprovalQueue,
) -> None:
    import asyncio

    async def boom(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("no such slot")

    async def go() -> list[dict[str, Any]]:
        bad = await queue.enqueue(
            tool="slot_restart", args={"name": "x"}, client_id="agent:hermes", executor=boom
        )
        await queue.approve(bad)
        gone = await queue.enqueue(
            tool="agent_run_approval",
            args={"run_id": "r"},
            client_id="agent:hermes",
            executor=_noop_executor,
        )
        await queue.withdraw(gone, "answered in Hermes")
        return queue.list_recent_failed(3600.0)

    [row] = asyncio.run(go())
    assert (row["tool"], row["error"], row["withdrawn"]) == (
        "slot_restart",
        "RuntimeError: no such slot",
        False,
    )


def test_the_event_stream_replays_only_recent_approved_failures_on_connect(
    app: FastAPI, queue: ApprovalQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json
    import time

    monkeypatch.setattr(approvals_routes, "_KEEPALIVE_S", 0.05)

    class _Req:
        def __init__(self) -> None:
            self.app = app

        async def is_disconnected(self) -> bool:
            return False

    async def boom(_args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("no such slot")

    async def fail(name: str) -> str:
        aid = await queue.enqueue(
            tool="slot_restart", args={"name": name}, client_id="agent:hermes", executor=boom
        )
        await queue.approve(aid)
        return aid

    async def go() -> list[dict[str, Any]]:
        fresh = await fail("fresh")
        old = await fail("old")
        queue.get(old).decided_at = time.time() - 2 * 3600  # type: ignore[union-attr]
        gone = await queue.enqueue(
            tool="agent_run_approval",
            args={"run_id": "r"},
            client_id="agent:hermes",
            executor=_noop_executor,
        )
        await queue.withdraw(gone, "answered in Hermes")
        response = await approvals_routes.approval_events(_Req())  # type: ignore[arg-type]
        frames: list[dict[str, Any]] = []
        async for chunk in response.body_iterator:
            text = chunk if isinstance(chunk, str) else bytes(chunk).decode()
            if text.startswith(": keepalive"):
                break
            frames.append(json.loads(text.removeprefix("data: ")))
        assert fresh
        return frames

    frames = asyncio.run(go())
    assert [
        (f["kind"], f["entry"]["args"]["name"]) for f in frames if "name" in f["entry"]["args"]
    ] == [("snapshot", "fresh")]
    assert all(f["entry"]["tool"] != "agent_run_approval" for f in frames)
