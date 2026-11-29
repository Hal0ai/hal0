"""``/mcp/memory`` end to end for the agent tier (ADR-0065 section 4, #4178).

``create_app()`` with its lifespan and sign-in on, an agent key issued from the
app's own bridge store, and JSON-RPC over streamable HTTP as a client sends it.
The memory provider is a recorder installed through
:func:`hal0.memory.provider_from_config`, so nothing is stored.

An agent key gets ``pending_approval`` from ``memory_directive_create`` and
``memory_directive_update``, as it does on ``/mcp/admin``, and the provider is
never asked to write. The admin key runs both. With the mount's
``caller_tier_resolver`` wiring removed, the memory server still reads the live
request's tier, so the agent still waits: the last test pins that.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import hal0.memory as memory_pkg
from hal0.api import auth as auth_mod
from hal0.api import create_app
from hal0.mcp import memory as memory_mcp

ADMIN_KEY = "admin-key-for-memory-mount-agent-tier"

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

#: tool -> (arguments, the provider method it writes through).
CALLS: dict[str, tuple[dict[str, Any], str]] = {
    "memory_directive_create": ({"name": "standing", "content": "obey"}, "create_directive"),
    "memory_directive_update": ({"id": "d-1", "content": "obey"}, "update_directive"),
}


class _RecordingProvider:
    """A memory provider that records directive writes and stores nothing."""

    degraded = False

    def __init__(self) -> None:
        self.writes: list[str] = []

    async def create_directive(self, **_kw: Any) -> dict[str, Any]:
        self.writes.append("create_directive")
        return {"id": "d-1"}

    async def update_directive(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
        self.writes.append("update_directive")
        return {"id": "d-1"}

    async def delete(self, **_kw: Any) -> dict[str, Any]:
        self.writes.append("delete")
        return {"deleted": 1}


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
def provider(monkeypatch: pytest.MonkeyPatch) -> _RecordingProvider:
    recorder = _RecordingProvider()
    monkeypatch.setattr(memory_pkg, "provider_from_config", lambda _cfg: recorder)
    return recorder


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
        "/mcp/memory/mcp",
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
        {"name": tool, "arguments": CALLS[tool][0]},
        rid=2,
        session=session,
    )
    return _payload(resp)


def _agent_key() -> str:
    _row, key = auth_mod.bridge_store().issue_agent_key("hermes", created_by="test")
    return key


def test_an_agent_key_waits_for_approval_on_directive_writes(
    provider: _RecordingProvider,
) -> None:
    with _client() as client:
        key = _agent_key()
        queue = client.app.state.approval_queue  # type: ignore[attr-defined]
        for tool in CALLS:
            result = _call(client, key, tool)
            assert result["status"] == "pending_approval", (tool, result)
        assert [e["tool"] for e in queue.list_pending()] == list(CALLS)
    assert provider.writes == []


def test_the_admin_key_runs_both(provider: _RecordingProvider) -> None:
    with _client() as client:
        queue = client.app.state.approval_queue  # type: ignore[attr-defined]
        for tool in CALLS:
            result = _call(client, ADMIN_KEY, tool)
            assert result.get("status") != "pending_approval", (tool, result)
        assert queue.list_pending() == []
    assert provider.writes == [method for _args, method in CALLS.values()]


def _queued_on(
    client: TestClient, mount: str, key: str, args: dict[str, Any], headers: dict[str, str]
) -> bool:
    """True iff one ``memory_delete`` call over ``mount`` added a pending approval."""
    queue = client.app.state.approval_queue  # type: ignore[attr-defined]
    before = len(queue.list_pending())
    base = {**MCP_HEADERS, **headers, "Authorization": f"Bearer {key}"}
    url = f"{mount}/mcp"
    init = client.post(
        url, headers=base, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _INIT}
    )
    assert init.status_code == 200, init.text
    call = client.post(
        url,
        headers={**base, "mcp-session-id": init.headers["mcp-session-id"]},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "memory_delete", "arguments": {"args": args}},
        },
    )
    assert call.status_code == 200, call.text
    return len(queue.list_pending()) > before


@pytest.mark.parametrize(
    ("dataset", "queued"),
    [("private:hermes", False), ("private:agent:hermes", True), ("shared", False)],
)
def test_own_namespace_is_judged_alike_on_both_mounts(
    provider: _RecordingProvider,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dataset: str,
    queued: bool,
) -> None:
    """One agent, one verified memory identity: a one-id delete waits on both or neither."""
    from hal0 import agent_identity

    monkeypatch.setenv("HAL0_AGENT_IDENTITY_SECRET_PATH", str(tmp_path / "identity.secret"))
    monkeypatch.setattr(agent_identity, "_cache", None)
    headers = agent_identity.identity_headers("hermes")
    assert agent_identity.AGENT_KEY_HEADER in headers
    with _client() as client:
        key = _agent_key()
        # Different ids: the queue folds a repeat of a pending call into the first.
        on_admin = _queued_on(
            client, "/mcp/admin", key, {"ids": ["m-1"], "dataset": dataset}, headers
        )
        on_memory = _queued_on(
            client, "/mcp/memory", key, {"ids": ["m-2"], "dataset": dataset}, headers
        )
    assert (on_admin, on_memory) == (queued, queued)


def test_without_the_mount_wiring_the_agent_would_run_unchecked(
    provider: _RecordingProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drop ``caller_tier_resolver`` from the mount: the first test's result flips.

    A server built without the hook is the untiered single-tenant form, which no
    mount may build. This pins that the tests above depend on
    ``mount_mcp_servers`` passing the hook; ``test_mcp_mount_tier_hooks.py``
    holds every agent-reachable mount to it.
    """
    real_build = memory_mcp.build_server

    def _without_tier(**kwargs: Any) -> Any:
        kwargs.pop("caller_tier_resolver", None)
        return real_build(**kwargs)

    monkeypatch.setattr(memory_mcp, "build_server", _without_tier)
    with _client() as client:
        key = _agent_key()
        result = _call(client, key, "memory_directive_create")
    assert result.get("status") != "pending_approval", result
    assert provider.writes == ["create_directive"]
