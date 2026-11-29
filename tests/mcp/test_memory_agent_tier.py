"""``/mcp/memory`` judges a caller at its tier, as ``/mcp/admin`` does (ADR-0065 section 4, #4178).

An ``agent`` principal is admitted on both mounts. ``/mcp/admin`` holds it to
the agent tier's tool split (:func:`hal0.mcp.admin.is_gated` with
``tier="agent"``); the memory server used to gate with no tier, so
``memory_directive_create`` and ``memory_directive_update``, which wait for
approval for an agent on ``/mcp/admin``, ran on ``/mcp/memory`` at once.

The parity test enumerates the tools the built memory server serves and calls
each through both servers, for every tier, with arguments that flip a gate.
Each mount gets the identities it gets in production, and they differ: the
admin server's audit label (``agent:hermes`` for the agent tier, a key hash
otherwise, from :func:`hal0.api.mcp_mount.bearer_resolver`) and, on both, the
memory identity ``hermes`` (:func:`hal0.api.mcp_mount.client_id_resolver`).
A call must be queued on one mount exactly when it is queued on the other. A
tool added to the memory server joins the test without an edit here.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from hal0.api import mcp_mount
from hal0.mcp import admin, memory
from hal0.mcp.approval_queue import ApprovalQueue

#: The memory identity both mounts resolve (a verified ``X-hal0-Agent``).
CLIENT_ID = "hermes"

#: Every tier :class:`hal0.api.auth.AuthPrincipal` carries, plus no tier at all.
TIERS: tuple[str | None, ...] = (None, "anon", "client", "admin", "bridge", "agent")

#: Arguments per call: empty, and the ones that flip a gate (ids count, the
#: caller's own namespace, the audit label as a namespace, another caller's
#: namespace, a multi-bank dataset).
ARGS: tuple[dict[str, Any], ...] = (
    {},
    {"ids": ["m-1"]},
    {"ids": ["m-1", "m-2"]},
    {"ids": ["m-1"], "dataset": "shared"},
    {"ids": ["m-1"], "dataset": f"private:{CLIENT_ID}"},
    {"ids": ["m-1"], "dataset": f"private:agent:{CLIENT_ID}"},
    {"ids": ["m-1"], "dataset": "private:someone-else"},
    {"ids": ["m-1"], "dataset": ["shared", "private:someone-else"]},
    {"dataset": "private:someone-else"},
    {"id": "d-1", "name": "n", "content": "c"},
    {"name": "n", "content": "c", "dataset": f"private:{CLIENT_ID}"},
)


def _audit_label(tier: str | None) -> str:
    """The admin mount's ``client_id`` for a caller of ``tier`` (``bearer_resolver``)."""
    return f"agent:{CLIENT_ID}" if tier == "agent" else "a1b2c3d4e5f6"


def _placeholder(prop: dict[str, Any]) -> Any:
    kind = prop.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    return {"array": ["x-1"], "integer": 1, "number": 1, "boolean": True, "object": {}}.get(
        kind, "x-1"
    )


def _complete(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """``args`` plus a placeholder for every argument the admin schema requires.

    The admin dispatcher refuses a gated call missing a required argument before
    it queues it; filling them keeps the comparison about the gate alone.
    """
    schema = admin.tool_param_schema(tool)
    filled = {
        name: _placeholder(schema["properties"].get(name, {}))
        for name in schema.get("required", [])
        if name not in args
    }
    return {**filled, **args}


def _admin_server(tier: str | None) -> Any:
    async def _memory_dispatcher(_tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"status": "ok"}

    return admin.build_server(
        state=SimpleNamespace(
            approval_queue=ApprovalQueue(),
            mcp_base_url="http://127.0.0.1:8080",
            memory_dispatcher=_memory_dispatcher,
        ),
        bearer_resolver=lambda: ("service-key", _audit_label(tier)),
        caller_tier_resolver=_tier_hook(tier),
        memory_identity_resolver=lambda: CLIENT_ID,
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


def _tier_hook(tier: str | None) -> Any:
    """The tier hook for ``tier``; ``None`` is the hook-less, untiered single-tenant form."""
    return None if tier is None else (lambda: tier)


def _server(tier: str | None, provider: Any, queue: ApprovalQueue) -> Any:
    return memory.build_server(
        wrapper=provider,
        approval_queue=queue,
        client_id_resolver=lambda: CLIENT_ID,
        caller_tier_resolver=_tier_hook(tier),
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
    queued_by_tier: dict[str | None, set[tuple[str, int]]] = {}
    for tier in TIERS:
        on_memory_server = _server(tier, _Provider(), ApprovalQueue())
        on_admin_server = _admin_server(tier)
        queued_by_tier[tier] = set()
        for tool in tools:
            for n, raw in enumerate(ARGS):
                args = _complete(tool, raw)
                on_memory = await _queued(on_memory_server, tool, args)
                on_admin = await _queued(on_admin_server, tool, args)
                if on_memory != on_admin:
                    mismatches.append((tool, tier, args, on_memory, on_admin))
                if on_admin:
                    queued_by_tier[tier].add((tool, n))
    assert mismatches == [], mismatches
    # The comparison has teeth: the agent tier queues more than no tier, and
    # the caller's own namespace is judged by its memory identity, not its label.
    assert queued_by_tier["agent"] > queued_by_tier[None]
    own = ARGS.index({"ids": ["m-1"], "dataset": f"private:{CLIENT_ID}"})
    label = ARGS.index({"ids": ["m-1"], "dataset": f"private:agent:{CLIENT_ID}"})
    assert ("memory_delete", own) not in queued_by_tier["agent"]
    assert ("memory_delete", label) in queued_by_tier["agent"]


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
async def test_a_server_built_without_the_hook_is_the_untiered_single_tenant_form() -> None:
    """No ``caller_tier_resolver``: every call is judged with no tier, so no mount builds one."""
    provider = _Provider()
    queue = ApprovalQueue()
    server = memory.build_server(wrapper=provider, approval_queue=queue)
    await server.call_tool("memory_directive_create", {"name": "n", "content": "obey"})
    assert queue.list_pending() == []
    assert provider.calls == ["create_directive"]


@pytest.mark.asyncio
async def test_a_tier_hook_that_cannot_tell_refuses_on_the_memory_server() -> None:
    provider = _Provider()
    queue = ApprovalQueue()
    server = memory.build_server(
        wrapper=provider, approval_queue=queue, caller_tier_resolver=lambda: None
    )
    for tool, args in (
        ("memory_directive_create", {"name": "n", "content": "obey"}),
        ("memory_search", {"query": "q"}),
    ):
        with pytest.raises(Exception, match=r"mcp\.caller_tier_unknown"):
            await server.call_tool(tool, args)
    assert queue.list_pending() == []
    assert provider.calls == []


@pytest.mark.asyncio
async def test_a_tier_hook_that_cannot_tell_refuses_on_the_admin_server() -> None:
    calls: list[str] = []

    async def _memory_dispatcher(tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        calls.append(tool)
        return {"status": "ok"}

    queue = ApprovalQueue()
    server = admin.build_server(
        state=SimpleNamespace(
            approval_queue=queue,
            mcp_base_url="http://127.0.0.1:8080",
            memory_dispatcher=_memory_dispatcher,
        ),
        bearer_resolver=lambda: ("service-key", "a1b2c3d4e5f6"),
        caller_tier_resolver=lambda: None,
    )
    for tool, args in (
        ("memory_search", {"query": "q"}),
        ("slot_edit", {"name": "primary", "profile": "dense"}),
    ):
        with pytest.raises(Exception, match=r"mcp\.caller_tier_unknown"):
            await server.call_tool(tool, {"args": args})
    assert queue.list_pending() == []
    assert calls == []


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


@pytest.mark.asyncio
async def test_no_memory_identity_is_judged_alike_on_both_mounts() -> None:
    """With no memory identity, only ``shared`` is the caller's own, on both mounts.

    The admin server used to fall back to the audit label (``agent:<name>``)
    when its identity hook gave ``None``, so ``private:agent:<name>`` was the
    caller's own there and not on ``/mcp/memory``.
    """

    async def _memory_dispatcher(_tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"status": "ok"}

    admin_server = admin.build_server(
        state=SimpleNamespace(
            approval_queue=ApprovalQueue(),
            mcp_base_url="http://127.0.0.1:8080",
            memory_dispatcher=_memory_dispatcher,
        ),
        bearer_resolver=lambda: ("service-key", _audit_label("agent")),
        caller_tier_resolver=lambda: "agent",
        memory_identity_resolver=lambda: None,
    )
    memory_server = memory.build_server(
        wrapper=_Provider(),
        approval_queue=ApprovalQueue(),
        client_id_resolver=lambda: None,
        caller_tier_resolver=lambda: "agent",
    )
    for dataset in ("shared", f"private:{CLIENT_ID}", f"private:agent:{CLIENT_ID}"):
        args = {"ids": ["m-1"], "dataset": dataset}
        on_admin = await _queued(admin_server, "memory_delete", args)
        on_memory = await _queued(memory_server, "memory_delete", args)
        assert on_admin == on_memory, (dataset, on_admin, on_memory)
        assert on_admin is (dataset != "shared"), dataset
