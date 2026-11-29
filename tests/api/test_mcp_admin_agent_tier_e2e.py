"""``/mcp/admin`` end to end for the agent tier (ADR-0065 section 4, #4178).

``create_app()`` with its lifespan and sign-in on, an agent key issued from the
app's own bridge store, and JSON-RPC over streamable HTTP as a client sends it.
The REST calls the admin tools make are recorded by a stub of
:func:`hal0.mcp.admin._call_rest`, so nothing on the box changes.

The agent key gets ``pending_approval`` from ``slot_edit`` and from a
``model_swap`` to a model the slot is not configured with, and runs
``slot_unload``. The admin key runs all three. With the mount's
``caller_tier_resolver`` wiring removed, the agent's calls would run: the last
test pins that this file sees the difference.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api import create_app
from hal0.mcp import admin

ADMIN_KEY = "admin-key-for-admin-mount-agent-tier"
CONFIGURED_MODEL = "qwen-configured"
OTHER_MODEL = "qwen-other"

MCP_HEADERS = {
    "Host": "127.0.0.1:8080",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_INIT = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "probe", "version": "0"},
}

#: (tool, args) the test drives, each through its own MCP session.
CALLS: dict[str, dict[str, Any]] = {
    "slot_edit": {"name": "primary", "profile": "dense"},
    "model_swap": {"name": "primary", "model_id": OTHER_MODEL},
    "slot_unload": {"name": "primary"},
}


def _write_hal0_toml(body: str) -> None:
    etc = Path(os.environ["HAL0_HOME"]) / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text(body)


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    auth_mod._require_auth_cache = None
    yield
    auth_mod._require_auth_cache = None


@pytest.fixture
def rest(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str | None]]:
    """Record every REST call an admin tool makes; answer a slot config read."""
    calls: list[tuple[str, str, str | None]] = []

    async def _stub(
        *,
        base_url: str,
        bearer: str | None,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        **_kw: Any,
    ) -> dict[str, Any]:
        calls.append((method, url, bearer))
        if method == "GET" and url.endswith("/api/slots/primary/config"):
            return {"name": "primary", "model": {"default": CONFIGURED_MODEL}}
        return {"ok": True}

    monkeypatch.setattr(admin, "_call_rest", _stub)
    return calls


def _client() -> TestClient:
    _write_hal0_toml("")
    return TestClient(create_app(), base_url="http://127.0.0.1:8080")


def _rpc(
    client: TestClient,
    key: str,
    method: str,
    params: dict[str, Any],
    rid: int = 1,
    session: str | None = None,
) -> Any:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {key}"}
    if session is not None:
        headers["mcp-session-id"] = session
    return client.post(
        "/mcp/admin/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params},
    )


def _payload(resp: Any) -> dict[str, Any]:
    """The tool's JSON payload from a ``tools/call`` response (JSON or one SSE event)."""
    assert resp.status_code == 200, resp.text
    text = resp.text
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        text = next(line[6:] for line in text.splitlines() if line.startswith("data: "))
    body = json.loads(text)
    assert "error" not in body, body
    result = body["result"]
    assert not result.get("isError"), result
    if isinstance(result.get("structuredContent"), dict):
        return dict(result["structuredContent"])
    return dict(json.loads(result["content"][0]["text"]))


def _call(client: TestClient, key: str, tool: str) -> dict[str, Any]:
    init = _rpc(client, key, "initialize", _INIT)
    assert init.status_code == 200, init.text
    session = init.headers["mcp-session-id"]
    resp = _rpc(
        client,
        key,
        "tools/call",
        {"name": tool, "arguments": {"args": CALLS[tool]}},
        rid=2,
        session=session,
    )
    return _payload(resp)


def _ran(rest: list[tuple[str, str, str | None]], tool: str) -> bool:
    """True iff the tool's own REST call went out (a slot config read does not count)."""
    suffix = {"slot_edit": "/config", "model_swap": "/swap", "slot_unload": "/unload"}[tool]
    return any(url.endswith(suffix) and method != "GET" for method, url, _ in rest)


def _agent_key() -> str:
    _row, key = auth_mod.bridge_store().issue_agent_key("hermes", created_by="test")
    return key


def test_an_agent_key_waits_for_approval_on_slot_and_registry_changes(
    rest: list[tuple[str, str, str | None]],
) -> None:
    with _client() as client:
        key = _agent_key()
        queue = client.app.state.approval_queue  # type: ignore[attr-defined]
        for tool in ("slot_edit", "model_swap"):
            result = _call(client, key, tool)
            assert result["status"] == "pending_approval", (tool, result)
            assert not _ran(rest, tool), tool
        pending = [(e["tool"], e["client_id"]) for e in queue.list_pending()]
        assert pending == [("slot_edit", "agent:hermes"), ("model_swap", "agent:hermes")]

        result = _call(client, key, "slot_unload")
        assert result.get("status") != "pending_approval", result
        assert _ran(rest, "slot_unload")
    # Every REST call went out as hal0's service identity, never the agent key.
    assert rest and {bearer for _m, _u, bearer in rest} == {ADMIN_KEY}


def test_the_admin_key_runs_all_three(rest: list[tuple[str, str, str | None]]) -> None:
    with _client() as client:
        queue = client.app.state.approval_queue  # type: ignore[attr-defined]
        for tool in CALLS:
            result = _call(client, ADMIN_KEY, tool)
            assert result.get("status") != "pending_approval", (tool, result)
            assert _ran(rest, tool), tool
        assert queue.list_pending() == []


def _call_tool(client: TestClient, key: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    init = _rpc(client, key, "initialize", _INIT)
    assert init.status_code == 200, init.text
    resp = _rpc(
        client,
        key,
        "tools/call",
        {"name": tool, "arguments": {"args": args}},
        rid=2,
        session=init.headers["mcp-session-id"],
    )
    return _payload(resp)


def test_an_agent_lists_only_the_approvals_it_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """An admin and the agent each queue a call; the agent lists only its own."""
    with _client() as client:
        queue = client.app.state.approval_queue  # type: ignore[attr-defined]

        async def _stub(*, method: str, url: str, **_kw: Any) -> dict[str, Any]:
            if method == "GET" and url.endswith("/api/agent/approvals"):
                return {"approvals": queue.list_pending()}
            return {"ok": True}

        monkeypatch.setattr(admin, "_call_rest", _stub)
        key = _agent_key()
        queued = _call_tool(client, ADMIN_KEY, "model_pull", {"model_id": OTHER_MODEL})
        assert queued["status"] == "pending_approval"
        assert _call_tool(client, key, "slot_edit", CALLS["slot_edit"])["status"] == (
            "pending_approval"
        )

        listed = _call_tool(client, key, "approval_list", {})
        assert [(e["tool"], e["client_id"]) for e in listed["approvals"]] == [
            ("slot_edit", "agent:hermes")
        ]

        everything = _call_tool(client, ADMIN_KEY, "approval_list", {})
        assert sorted(e["tool"] for e in everything["approvals"]) == ["model_pull", "slot_edit"]


def test_without_the_mount_wiring_the_agent_would_run_unchecked(
    rest: list[tuple[str, str, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drop ``caller_tier_resolver`` from the mount: the first test's result flips.

    A server built without the hook is the untiered single-tenant form, which no
    mount may build. This pins that the tests above depend on
    ``mount_mcp_servers`` passing the hook, not on anything a unit test injects;
    ``test_mcp_mount_tier_hooks.py`` holds every agent-reachable mount to it.
    """
    real_build = admin.build_server

    def _without_tier(**kwargs: Any) -> Any:
        kwargs.pop("caller_tier_resolver", None)
        return real_build(**kwargs)

    monkeypatch.setattr(admin, "build_server", _without_tier)
    with _client() as client:
        key = _agent_key()
        result = _call(client, key, "slot_edit")
    assert result.get("status") != "pending_approval", result
    assert _ran(rest, "slot_edit")
