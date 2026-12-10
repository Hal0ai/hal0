"""Operator tools on the keyed ``/mcp`` surface, admitted by grant.

The ``hal0-admin`` grant admits the admin catalog (slots, models, config, ...)
and the ``hal0-memory`` grant admits the memory tools. A caller whose grants do
not name the grant neither lists nor calls the tools: :mod:`hal0.mcp.surface`
checks the grant when it lists and again on every call, and each request
resolves the caller afresh, so a revoked grant stops working on the next call.

The tools are not reimplemented. Each call runs :func:`hal0.mcp.admin.dispatch`
as an ``agent``-tier caller, so the approval gates and the agent tier's tool
split (:func:`hal0.mcp.admin.is_gated`) decide it exactly as they decide a call
on ``/mcp/admin``. A gated call queues an approval and returns its card.
"""

from __future__ import annotations

import json
from typing import Any

from hal0.identity.caller import Caller
from hal0.mcp import admin
from hal0.mcp.memory import _ANNOTATIONS as _MEMORY_TOOLS
from hal0.mcp.surface import ToolSpec, current_app_state, register_tool

ADMIN_GRANT = "hal0-admin"
MEMORY_GRANT = "hal0-memory"

_DEFAULT_BASE_URL = "http://127.0.0.1:8080"


def grant_for(tool: str) -> str:
    """The grant that admits ``tool``: memory tools to ``hal0-memory``, the rest to ``hal0-admin``."""
    return MEMORY_GRANT if tool in _MEMORY_TOOLS else ADMIN_GRANT


def shared_level_needed(tool: str) -> str:
    """The shared-memory grant a memory tool needs: ``read`` for a read-only
    tool, ``write`` for every other (a tool with no read-only hint fails closed)."""
    hint = _MEMORY_TOOLS.get(tool)
    return "read" if hint is not None and hint.readOnlyHint else "write"


def _shared_allows(shared: str, needed: str) -> bool:
    return shared == "write" or (shared == "read" and needed == "read")


def _handler(tool: str, grant: str) -> Any:
    async def run(caller: Caller, args: dict[str, Any]) -> Any:
        agent = caller.agent
        if agent is None or grant not in agent.grants.tools:
            raise ValueError(f"unknown tool: {tool}")
        if grant == MEMORY_GRANT and not _shared_allows(
            agent.grants.shared, shared_level_needed(tool)
        ):
            # The tool grant opens the tool; the memory grant decides what it
            # may touch. These calls run on the shared bank (no memory identity).
            raise ValueError(
                f"memory access refused: {tool} needs shared {shared_level_needed(tool)}"
            )
        state = current_app_state()
        if state is None or getattr(state, "approval_queue", None) is None:
            raise RuntimeError("the approval queue is not available")
        # The agent key opens no REST route the tools call, so the box's own
        # key carries them, as ``/mcp/admin`` does for an agent principal
        # (``hal0.api.mcp_mount.bearer_resolver``). ``memory_identity`` stays
        # unset: only the shared namespace is the caller's own.
        from hal0.api.mcp_mount import session_resolver
        from hal0.service_identity import service_key

        result = await admin.dispatch(
            tool=tool,
            args=args,
            client_id=f"agent:{agent.name}",
            bearer=service_key(prefer="admin"),
            base_url=getattr(state, "mcp_base_url", None) or _DEFAULT_BASE_URL,
            approval_queue=state.approval_queue,
            memory_dispatcher=getattr(state, "memory_dispatcher", None),
            caller_tier="agent",
            memory_identity=None,
            memory_private=False,
            # Which chat the call came from: the label the approvals list and the chat's
            # auto-approve switch match on. Nothing is authorised by it.
            session_id=session_resolver(),
        )
        if admin._is_failure_envelope(result):
            raise ValueError(json.dumps(result["error"]))
        return result

    return run


def register_admin_tools() -> None:
    """Register every admin catalog tool under its grant."""
    for tool in admin.TOOL_DESCRIPTIONS:
        grant = grant_for(tool)
        register_tool(
            ToolSpec(
                name=tool,
                description=admin.TOOL_DESCRIPTIONS[tool],
                schema=admin.tool_param_schema(tool),
                handler=_handler(tool, grant),
                grant=grant,
            )
        )
