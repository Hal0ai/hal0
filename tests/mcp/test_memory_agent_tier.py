"""``/mcp/memory`` judges a caller at its tier, as ``/mcp/admin`` does (ADR-0065 section 4, #4178).

An ``agent`` principal is admitted on both mounts. ``/mcp/admin`` holds it to
the agent tier's tool split (:func:`hal0.mcp.admin.is_gated` with
``tier="agent"``); the memory server used to gate with no tier, so
``memory_directive_create`` and ``memory_directive_update``, which wait for
approval for an agent on ``/mcp/admin``, ran on ``/mcp/memory`` at once.

The parity test enumerates the tools the built memory server serves, calls
each through the server for every tier with arguments that flip a gate, and
compares whether the call was queued with the admin classification for the
same caller and arguments. A tool added to the memory server joins it
without an edit here.
"""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from hal0.api import mcp_mount
from hal0.mcp import admin, memory
from hal0.mcp.approval_queue import ApprovalQueue

CLIENT_ID = "hermes"

#: Every tier :class:`hal0.api.auth.AuthPrincipal` carries, plus no tier at all.
TIERS: tuple[str | None, ...] = (None, "anon", "client", "admin", "bridge", "agent")

#: Arguments per call: empty, and the ones that flip a gate (ids count, a
#: namespace that is or is not the caller's, a multi-bank dataset).
ARGS: tuple[dict[str, Any], ...] = (
    {},
    {"ids": ["m-1"]},
    {"ids": ["m-1", "m-2"]},
    {"ids": ["m-1"], "dataset": "shared"},
    {"ids": ["m-1"], "dataset": f"private:{CLIENT_ID}"},
    {"ids": ["m-1"], "dataset": "private:someone-else"},
    {"ids": ["m-1"], "dataset": ["shared", "private:someone-else"]},
    {"dataset": "private:someone-else"},
    {"id": "d-1", "name": "n", "content": "c"},
    {"name": "n", "content": "c", "dataset": f"private:{CLIENT_ID}"},
)


class _Provider:
    """Accepts every provider call and records its name; nothing is stored."""

    degraded = False

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        async def _record(*_a: Any, **_kw: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {}

        return _record


def _server(tier: str | None, provider: Any, queue: ApprovalQueue) -> Any:
    return memory.build_server(
        wrapper=provider,
        approval_queue=queue,
        client_id_resolver=lambda: CLIENT_ID,
        caller_tier_resolver=lambda: tier,
    )


async def _queued(server: Any, tool: str, args: dict[str, Any]) -> bool:
    """True iff calling ``tool`` through ``server`` queued it for approval.

    A fresh queue per call: the queue folds a repeat of a pending call into
    the first entry, which would hide the second call's decision.
    """
    queue = ApprovalQueue()
    server.hal0_state.approval_queue = queue
    # A refused or failed call after the gate is still "not queued".
    with contextlib.suppress(Exception):
        await server.call_tool(tool, {"args": dict(args)})
    return len(queue.list_pending()) == 1


@pytest.mark.asyncio
async def test_memory_mount_classifies_every_tool_as_the_admin_mount_does() -> None:
    probe = memory.build_server(wrapper=_Provider(), approval_queue=ApprovalQueue())
    tools = sorted(t.name for t in await probe.list_tools())
    assert tools == sorted(memory._MEMORY_HANDLERS), "served tools drifted from the handlers"
    catalog = admin.AUTONOMOUS_READ_TOOLS | admin.AUTONOMOUS_WRITE_TOOLS | admin.GATED_TOOLS
    assert set(tools) <= catalog, sorted(set(tools) - catalog)

    mismatches: list[tuple[str, str | None, dict[str, Any], bool, bool]] = []
    differs_by_tier = False
    for tier in TIERS:
        server = _server(tier, _Provider(), ApprovalQueue())
        for tool in tools:
            for args in ARGS:
                on_memory = await _queued(server, tool, args)
                on_admin = admin.is_gated(tool, dict(args), client_id=CLIENT_ID, tier=tier)
                if on_memory != on_admin:
                    mismatches.append((tool, tier, args, on_memory, on_admin))
                if tier == "agent" and on_admin != admin.is_gated(
                    tool, dict(args), client_id=CLIENT_ID
                ):
                    differs_by_tier = True
    assert mismatches == [], mismatches
    # The agent tier gates more than no tier, so the comparison above has teeth.
    assert differs_by_tier


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args", "provider_method"),
    [
        ("memory_directive_create", {"name": "n", "content": "obey"}, "create_directive"),
        ("memory_directive_update", {"id": "d-1", "content": "obey"}, "update_directive"),
    ],
)
async def test_an_agent_directive_write_waits_and_writes_nothing(
    tool: str, args: dict[str, Any], provider_method: str
) -> None:
    provider = _Provider()
    queue = ApprovalQueue()
    server = _server("agent", provider, queue)
    await server.call_tool(tool, args)
    assert [e["tool"] for e in queue.list_pending()] == [tool]
    assert provider_method not in provider.calls
    assert provider.calls == []


@pytest.mark.asyncio
async def test_an_admin_directive_write_runs() -> None:
    provider = _Provider()
    queue = ApprovalQueue()
    server = _server("admin", provider, queue)
    await server.call_tool("memory_directive_create", {"name": "n", "content": "obey"})
    assert queue.list_pending() == []
    assert provider.calls == ["create_directive"]


@pytest.mark.asyncio
async def test_a_server_built_without_the_hook_reads_the_live_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``caller_tier_resolver`` passed: the live request's tier still gates an agent."""
    monkeypatch.setattr(mcp_mount, "caller_tier_resolver", lambda: "agent")
    provider = _Provider()
    queue = ApprovalQueue()
    server = memory.build_server(wrapper=provider, approval_queue=queue)
    await server.call_tool("memory_directive_create", {"name": "n", "content": "obey"})
    assert [e["tool"] for e in queue.list_pending()] == ["memory_directive_create"]
    assert provider.calls == []


@pytest.mark.asyncio
async def test_a_failing_tier_hook_runs_nothing() -> None:
    def _broken() -> str | None:
        raise RuntimeError("no tier")

    provider = _Provider()
    queue = ApprovalQueue()
    server = memory.build_server(
        wrapper=provider, approval_queue=queue, caller_tier_resolver=_broken
    )
    with pytest.raises(Exception, match=r"mcp\.memory_failed"):
        await server.call_tool("memory_directive_create", {"name": "n", "content": "obey"})
    assert queue.list_pending() == []
    assert provider.calls == []


@pytest.mark.asyncio
async def test_local_gated_tools_still_gate_every_tier() -> None:
    for tier in TIERS:
        for tool in sorted(memory._LOCAL_GATED_TOOLS):
            server = _server(tier, _Provider(), ApprovalQueue())
            assert await _queued(server, tool, {"id": "x-1"}), (tool, tier)


def test_the_mount_passes_the_tier_hook_to_the_memory_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI

    monkeypatch.setattr(admin, "install_admin_route_map", lambda _app: None)
    app = FastAPI()
    mcp_mount.mount_mcp_servers(app, approval_queue=ApprovalQueue(), memory_provider=_Provider())
    hooks = app.state.mcp_servers["hal0-memory"].hal0_hooks
    assert hooks["caller_tier_resolver"] is mcp_mount.caller_tier_resolver
    admin_hooks = app.state.mcp_servers["hal0-admin"].hal0_hooks
    assert admin_hooks["caller_tier_resolver"] is hooks["caller_tier_resolver"]
