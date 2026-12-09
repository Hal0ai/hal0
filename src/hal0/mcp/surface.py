"""The 2.0 MCP endpoint: one server at ``/mcp``, tools filtered by grants.

Every request is authenticated again (the endpoint is stateless), so a revoked
install gets a 401 on its next call. An unauthenticated request gets a 401
whose ``WWW-Authenticate`` header names the sign-in discovery document.

Tools register through :func:`register_tool`. A tool is listed and callable
only when the agent's grants name it. The memory and run tools register
themselves from their own lanes; this module ships ``hal0-map`` and
``enable_auto_memory``.
"""

from __future__ import annotations

import contextvars
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import mcp.types as mt
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from hal0.identity.caller import Caller, resolve_caller
from hal0.mcp.auth_meta import www_authenticate

GUIDANCE = (
    "Recall at task start: search hal0 memory for what is already known about "
    "the task before you begin. Save what you learn that a later session would "
    "need: decisions, conventions, and fixes, in short plain sentences. "
    "Do not save secrets."
)

ToolHandler = Callable[[Caller, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str  # also the grant that admits it, unless ``grant`` names another
    description: str
    schema: dict[str, Any]
    handler: ToolHandler
    always: bool = False  # offered to every paired agent, no grant needed
    grant: str = ""  # the grant that admits it when that is not the tool's own name


_TOOLS: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> None:
    _TOOLS[spec.name] = spec


def _allowed(caller: Caller, spec: ToolSpec) -> bool:
    if spec.always:
        return True
    return caller.agent is not None and (spec.grant or spec.name) in caller.agent.grants.tools


# -- map registry (owned by the map lane; these stubs hold its seam) ------


def map_summary(caller: Caller) -> str:
    return ""


def map_lookup(caller: Caller, query: str) -> list[dict[str, Any]]:
    return []


async def _map_tool(caller: Caller, args: dict[str, Any]) -> Any:
    return map_lookup(caller, str(args.get("query", "")))


async def _enable_auto_memory(caller: Caller, args: dict[str, Any]) -> Any:
    # The payload is Task E4's; until it lands the tool says so plainly.
    return {"status": "unavailable", "reason": "auto memory setup is not installed yet"}


register_tool(
    ToolSpec(
        "hal0-map",
        "Look up where things are on this box.",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        _map_tool,
    )
)
register_tool(
    ToolSpec(
        "enable_auto_memory",
        "Set this agent up to recall and save memory on its own.",
        {"type": "object", "properties": {}},
        _enable_auto_memory,
        always=True,
    )
)

_caller: contextvars.ContextVar[Caller] = contextvars.ContextVar("hal0_mcp_caller")
_app_state: contextvars.ContextVar[Any] = contextvars.ContextVar("hal0_mcp_app_state")


def current_app_state() -> Any:
    """The app state of the request being served, for a tool that needs the app's queues."""
    return _app_state.get(None)


class _HalServer(Server):
    """A server whose ``initialize`` instructions depend on who is asking."""

    @property
    def instructions(self) -> str | None:
        caller = _caller.get(None)
        if caller is None:
            return GUIDANCE
        summary = map_summary(caller)
        return GUIDANCE + ("\n\n" + summary if summary else "")

    @instructions.setter
    def instructions(self, value: str | None) -> None:  # the base class assigns it
        return None


def build_server() -> Server:
    server = _HalServer("hal0")

    @server.list_tools()  # type: ignore[untyped-decorator,no-untyped-call]
    async def _list() -> list[mt.Tool]:
        caller = _caller.get()
        return [
            mt.Tool(name=s.name, description=s.description, inputSchema=s.schema)
            for s in _TOOLS.values()
            if _allowed(caller, s)
        ]

    @server.call_tool()  # type: ignore[untyped-decorator]
    async def _call(name: str, arguments: dict[str, Any]) -> list[mt.TextContent]:
        import json

        caller = _caller.get()
        spec = _TOOLS.get(name)
        if spec is None or not _allowed(caller, spec):
            raise ValueError(f"unknown tool: {name}")
        result = await spec.handler(caller, arguments or {})
        return [mt.TextContent(type="text", text=json.dumps(result))]

    return server


class McpEndpoint:
    """ASGI app for ``/mcp``. Its session manager must run inside the app lifespan."""

    def __init__(self) -> None:
        self.server = build_server()
        self.session_manager = StreamableHTTPSessionManager(
            app=self.server, stateless=True, json_response=True
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        caller = resolve_caller(request)
        if caller is None or caller.kind == "operator":
            resp = JSONResponse(
                {"error": "unauthorized", "code": "auth.required"},
                status_code=401,
                headers={"WWW-Authenticate": www_authenticate(request)},
            )
            await resp(scope, receive, send)
            return
        token = _caller.set(caller)
        state_token = _app_state.set(getattr(request.app, "state", None))
        try:
            await self.session_manager.handle_request(scope, receive, send)
        finally:
            _app_state.reset(state_token)
            _caller.reset(token)
