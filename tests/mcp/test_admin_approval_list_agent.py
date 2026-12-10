"""``approval_list`` for a caller of the agent tier lists only its own entries (#4178).

For an ``agent`` caller, ``approval_list`` returns the calls that caller
queued, and nothing else: the entries whose recorded requester is its judged
audit label (``agent:<name>``, from :func:`hal0.api.mcp_mount.bearer_resolver`),
never a name the caller sends. The narrowing is one function,
:func:`hal0.mcp.admin.visible_approvals`, with one table,
:data:`hal0.mcp.admin.OWN_APPROVALS_ONLY`.
"""

from __future__ import annotations

from typing import Any

import pytest

from hal0.mcp import admin
from hal0.mcp.approval_queue import ApprovalQueue

AGENT = "agent:hermes"
ADMIN_LABEL = "a1b2c3d4e5f6"


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> ApprovalQueue:
    """A queue the stubbed approvals route lists, as the real route does."""
    q = ApprovalQueue()

    async def _stub(*, method: str, url: str, **_kw: Any) -> dict[str, Any]:
        if method == "GET" and url.endswith("/api/agent/approvals"):
            return {"approvals": q.list_pending()}
        return {"ok": True}

    monkeypatch.setattr(admin, "_call_rest", _stub)
    return q


async def _call(
    queue: ApprovalQueue, tool: str, args: dict[str, Any], *, client_id: str, tier: str | None
) -> dict[str, Any]:
    return await admin.dispatch(
        tool=tool,
        args=args,
        client_id=client_id,
        bearer="service-key",
        base_url="http://127.0.0.1:8080",
        approval_queue=queue,
        caller_tier=tier,
    )


@pytest.mark.asyncio
async def test_an_agent_does_not_list_an_admin_queued_call(queue: ApprovalQueue) -> None:
    queued = await _call(
        queue, "model_pull", {"model_id": "qwen-other"}, client_id=ADMIN_LABEL, tier="admin"
    )
    assert queued["status"] == "pending_approval"

    listed = await _call(queue, "approval_list", {}, client_id=AGENT, tier="agent")
    assert listed["approvals"] == []


@pytest.mark.asyncio
async def test_an_agent_sees_the_entries_it_queued(queue: ApprovalQueue) -> None:
    await _call(
        queue, "slot_edit", {"name": "primary", "ctx": 4096}, client_id=ADMIN_LABEL, tier="admin"
    )
    mine = await _call(queue, "slot_delete", {"name": "spare"}, client_id=AGENT, tier="agent")
    assert mine["status"] == "pending_approval"
    other = await _call(
        queue, "slot_restart", {"name": "primary"}, client_id="agent:pi", tier="agent"
    )
    assert other["status"] == "pending_approval"

    listed = await _call(queue, "approval_list", {}, client_id=AGENT, tier="agent")
    assert [(e["tool"], e["client_id"]) for e in listed["approvals"]] == [("slot_delete", AGENT)]


@pytest.mark.asyncio
async def test_an_agent_label_without_the_prefix_sees_nothing(queue: ApprovalQueue) -> None:
    """A caller of the agent tier with no judged ``agent:`` label gets an empty list."""
    await _call(queue, "slot_delete", {"name": "spare"}, client_id="anonymous", tier="admin")
    listed = await _call(queue, "approval_list", {}, client_id="anonymous", tier="agent")
    assert listed["approvals"] == []


def test_visible_approvals_is_the_one_rule() -> None:
    entries = {
        "approvals": [
            {"tool": "slot_delete", "client_id": AGENT},
            {"tool": "slot_restart", "client_id": ADMIN_LABEL},
        ]
    }
    assert admin.OWN_APPROVALS_ONLY == {"agent": "agent:"}
    own = admin.visible_approvals(entries, requester=AGENT, tier="agent")
    assert [e["tool"] for e in own["approvals"]] == ["slot_delete"]
    assert admin.visible_approvals(entries, requester=ADMIN_LABEL, tier="admin") is entries
    assert admin.visible_approvals(entries, requester=ADMIN_LABEL, tier=None) is entries
    assert admin.visible_approvals({"odd": 1}, requester=AGENT, tier="agent") == {"approvals": []}


@pytest.mark.asyncio
async def test_no_other_listing_surface_reaches_an_agent() -> None:
    """``approval_list`` is not served on ``/mcp/memory``; the REST listing is ADMIN class."""
    from hal0.api.auth import AGENT_MCP_PREFIXES
    from hal0.mcp import memory
    from hal0.security.exposure import AuthClass, agent_memory_route, classify

    served = {
        t.name for t in await memory.build_server(approval_queue=ApprovalQueue()).list_tools()
    }
    assert "approval_list" not in served
    assert classify("GET", "/api/agent/approvals") is AuthClass.ADMIN
    assert not agent_memory_route("GET", "/api/agent/approvals")
    assert not any("/api/agent/approvals".startswith(p) for p in AGENT_MCP_PREFIXES)


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", [None, "admin"])
async def test_an_admin_or_in_process_caller_sees_every_entry(
    queue: ApprovalQueue, tier: str | None
) -> None:
    await _call(queue, "slot_delete", {"name": "spare"}, client_id=AGENT, tier="agent")
    await _call(queue, "slot_restart", {"name": "primary"}, client_id=ADMIN_LABEL, tier="admin")
    listed = await _call(queue, "approval_list", {}, client_id=ADMIN_LABEL, tier=tier)
    assert sorted(e["tool"] for e in listed["approvals"]) == ["slot_delete", "slot_restart"]


def test_a_narrowed_listing_carries_the_list_alone() -> None:
    """Only the narrowed list goes back: no other key of the result, a count included."""
    entries = {
        "approvals": [
            {"tool": "slot_delete", "client_id": AGENT},
            {"tool": "slot_restart", "client_id": ADMIN_LABEL},
        ],
        "count": 2,
        "pending": 2,
    }
    own = admin.visible_approvals(entries, requester=AGENT, tier="agent")
    assert own == {"approvals": [{"tool": "slot_delete", "client_id": AGENT}]}


@pytest.mark.asyncio
async def test_a_gated_call_carries_the_session_it_was_made_in(queue: ApprovalQueue) -> None:
    out = await admin.dispatch(
        tool="model_pull",
        args={"model_id": "qwen-x"},
        client_id=AGENT,
        bearer="service-key",
        base_url="http://127.0.0.1:8080",
        approval_queue=queue,
        caller_tier="admin",
        session_id="sess-9",
    )
    assert out["status"] == "pending_approval"
    assert [e["session_id"] for e in queue.list_pending()] == ["sess-9"]
