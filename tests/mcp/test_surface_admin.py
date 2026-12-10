"""Operator tools on the keyed /mcp surface: admitted by grant, checked per call."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api.middleware import error_codes
from hal0.identity import Grants, IdentityStore
from hal0.mcp import admin, surface, surface_admin
from hal0.mcp.approval_queue import ApprovalQueue
from hal0.mcp.authorize import router as oauth_router
from hal0.mcp.surface import McpEndpoint

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
READ_TOOL = "approval_list"  # autonomous
GATED_TOOL = "slot_restart"  # needs the operator's approval


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IdentityStore:
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    s = IdentityStore(tmp_path / "hal0.db")
    s.create_agent("ops", "claude-code", Grants(tools=("hal0-admin",)))
    s.create_agent("mem", "claude-code", Grants(tools=("hal0-memory",)))
    s.create_agent("plain", "claude-code", Grants())
    return s


@pytest.fixture
def queue() -> ApprovalQueue:
    return ApprovalQueue()


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what reaches the tool bodies; the REST layer is not under test."""
    calls: list[dict[str, Any]] = []

    async def execute(*, tool: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls.append({"tool": tool, "args": args, "bearer": kw.get("bearer")})
        return {"status": "ok", "tool": tool}

    monkeypatch.setattr(admin, "_execute_tool", execute)
    return calls


@pytest.fixture
def client(
    store: IdentityStore, queue: ApprovalQueue, monkeypatch: pytest.MonkeyPatch, seen: Any
) -> Iterator[TestClient]:
    monkeypatch.setattr(surface, "_TOOLS", dict(surface._TOOLS))
    surface_admin.register_admin_tools()
    endpoint = McpEndpoint()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with endpoint.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)
    error_codes.install(app)
    app.include_router(oauth_router)
    app.state.identity = store
    app.state.approval_queue = queue
    app.add_route("/mcp", endpoint, methods=["GET", "POST", "DELETE"])
    with TestClient(app) as c:
        yield c


def _rpc(client: TestClient, key: str, method: str, params: dict | None = None):
    h = {**HEADERS, "Authorization": f"Bearer {key}"}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers=h, content=json.dumps(body))


def _key(store: IdentityStore, agent: str) -> str:
    return store.add_install(agent, "laptop")[1]


def _names(client: TestClient, key: str) -> set[str]:
    r = _rpc(client, key, "tools/list")
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]}


def _call(client: TestClient, key: str, tool: str, args: dict | None = None):
    return _rpc(client, key, "tools/call", {"name": tool, "arguments": args or {}})


def test_no_grant_lists_no_operator_tool_and_call_is_refused(
    client: TestClient, store: IdentityStore, seen: list
) -> None:
    key = _key(store, "plain")
    assert not _names(client, key) & set(admin.TOOL_DESCRIPTIONS)
    r = _call(client, key, READ_TOOL)
    assert r.json()["result"]["isError"] is True
    assert seen == []


def test_granted_lists_its_tools_and_runs_them(
    client: TestClient, store: IdentityStore, seen: list
) -> None:
    key = _key(store, "ops")
    names = _names(client, key)
    assert {READ_TOOL, GATED_TOOL} <= names
    memory_tools = {
        t for t in admin.TOOL_DESCRIPTIONS if surface_admin.grant_for(t) == "hal0-memory"
    }
    assert memory_tools and not names & memory_tools
    r = _call(client, key, READ_TOOL)
    assert r.json()["result"].get("isError") is not True, r.text
    assert [c["tool"] for c in seen] == [READ_TOOL]


def test_grants_split_between_admin_and_memory(client: TestClient, store: IdentityStore) -> None:
    mem_names = _names(client, _key(store, "mem"))
    assert mem_names & set(admin.TOOL_DESCRIPTIONS) == {
        t for t in admin.TOOL_DESCRIPTIONS if surface_admin.grant_for(t) == "hal0-memory"
    }


def test_revoked_grant_is_refused_on_the_next_call(
    client: TestClient, store: IdentityStore, seen: list
) -> None:
    key = _key(store, "ops")
    assert READ_TOOL in _names(client, key)
    store.update_grants("ops", Grants())
    r = _call(client, key, READ_TOOL)
    assert r.json()["result"]["isError"] is True
    assert seen == []
    assert READ_TOOL not in _names(client, key)


def test_gated_tool_queues_an_approval_and_does_not_run(
    client: TestClient, store: IdentityStore, queue: ApprovalQueue, seen: list
) -> None:
    key = _key(store, "ops")
    r = _call(client, key, GATED_TOOL, {"name": "agent"})
    assert r.json()["result"].get("isError") is not True, r.text
    assert "pending_approval" in r.text
    assert seen == []
    pending = queue.list_pending()
    assert [p["tool"] for p in pending] == [GATED_TOOL]
    assert pending[0]["client_id"] == "agent:ops"


def test_a_queued_call_keeps_the_session_the_bundle_named(
    client: TestClient, store: IdentityStore, queue: ApprovalQueue, seen: list
) -> None:
    key = _key(store, "ops")
    h = {**HEADERS, "Authorization": f"Bearer {key}", "X-Hal0-Session": "run_abc123"}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": GATED_TOOL, "arguments": {"name": "agent"}},
    }
    r = client.post("/mcp", headers=h, content=json.dumps(body))
    assert "pending_approval" in r.text, r.text
    assert [p["session_id"] for p in queue.list_pending()] == ["run_abc123"]
    # A call with no header, or one that is not a plain id, carries no session.
    _call(client, key, GATED_TOOL, {"name": "other"})
    bad = {**h, "X-Hal0-Session": "bad id!"}
    client.post(
        "/mcp",
        headers=bad,
        content=json.dumps({**body, "params": {**body["params"], "arguments": {"name": "third"}}}),
    )
    assert [p["session_id"] for p in queue.list_pending()] == ["run_abc123", None, None]


def test_the_agent_key_is_never_sent_to_the_tool_or_echoed(
    client: TestClient,
    store: IdentityStore,
    seen: list,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("hal0.service_identity.service_key", lambda prefer="admin": "box-key")
    key = _key(store, "ops")
    r = _call(client, key, READ_TOOL)
    assert key not in r.text
    assert seen[0]["bearer"] == "box-key"
    assert key not in caplog.text


@pytest.mark.parametrize(
    ("tool", "shared", "allowed"),
    [
        ("memory_search", "none", False),
        ("memory_search", "read", True),
        ("memory_search", "write", True),
        ("memory_add", "none", False),
        ("memory_add", "read", False),
        ("memory_add", "write", True),
        ("memory_delete", "read", False),
        ("memory_curate", "read", False),
        ("memory_directive_create", "read", False),
        ("memory_mental_model_update", "read", False),
        ("memory_bank_consolidate", "read", False),
        ("memory_bank_consolidate", "write", True),
    ],
)
def test_memory_tools_need_the_shared_grant_as_well(
    client: TestClient,
    store: IdentityStore,
    seen: list,
    queue: ApprovalQueue,
    tool: str,
    shared: str,
    allowed: bool,
) -> None:
    store.update_grants("mem", Grants(tools=("hal0-memory",), shared=shared))  # type: ignore[arg-type]
    args = {k: "x" for k in admin.tool_param_schema(tool).get("required", [])}
    r = _call(client, _key(store, "mem"), tool, args)
    refused = r.json()["result"].get("isError") is True and "memory access refused" in r.text
    assert refused is (not allowed), r.text
    if not allowed:
        assert seen == [] and queue.list_pending() == []


GATED_AT_AGENT_TIER = [
    "config_write",
    "provider_credential_write",
    "mcp_server_install",
    "mcp_server_uninstall",
    "mcp_server_config_write",
    "mcp_server_action",
    "service_action",
    "component_converge",
    "slot_delete",
    "model_delete",
    "stack_apply",
    "profile_delete",
]


@pytest.mark.parametrize("tool", GATED_AT_AGENT_TIER)
def test_credential_config_service_and_install_tools_queue_and_do_not_run(
    client: TestClient, store: IdentityStore, queue: ApprovalQueue, seen: list, tool: str
) -> None:
    schema = admin.tool_param_schema(tool)
    args = {k: "x" for k in schema.get("required", [])}
    r = _call(client, _key(store, "ops"), tool, args)
    assert "pending_approval" in r.text, r.text
    assert seen == []
    assert [p["tool"] for p in queue.list_pending()] == [tool]


def test_settings_apply_plan_is_a_read_only_preview_and_runs(
    client: TestClient, store: IdentityStore, seen: list
) -> None:
    assert "settings_apply_plan" in admin.AUTONOMOUS_READ_TOOLS
    r = _call(client, _key(store, "ops"), "settings_apply_plan")
    assert r.json()["result"].get("isError") is not True, r.text
    assert [c["tool"] for c in seen] == ["settings_apply_plan"]
