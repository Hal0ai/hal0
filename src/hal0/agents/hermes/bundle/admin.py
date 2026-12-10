"""Operator tools granted to this profile, listed from hal0's keyed ``/mcp``.

Which tools a profile gets is hal0's decision, not the bundle's: it lists the
tools the profile's key is granted and registers exactly those. A profile with
no grant lists none, so it registers none. A call goes back to hal0, which
checks the grant again and applies its approval gates; this piece decides
nothing. If the list fails, no tool is registered and the reason is logged
without the key.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from . import _http

log = logging.getLogger("hal0.bundle")

_ACCEPT = "application/json, text/event-stream"
_TOOLSET = "hal0"

#: Tools the surface offers to every paired agent; the other pieces own them.
_NOT_OURS = frozenset({"enable_auto_memory"})


def _rpc(method: str, params: dict[str, Any], session_id: str = "") -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    # The session the call is made in lets hal0 tell which chat a queued call came from.
    headers = {"X-Hal0-Session": session_id} if session_id else None
    answer = _http.call("POST", "/mcp", body, timeout=15.0, accept=_ACCEPT, headers=headers)
    if not isinstance(answer, dict):
        raise _http.Hal0Error(502, "hal0 answer was not a JSON-RPC reply")
    if "error" in answer:
        raise _http.Hal0Error(502, str((answer["error"] or {}).get("message", "error")))
    return answer.get("result")


def granted_tools() -> list[dict[str, Any]]:
    """The tools hal0 lists for this profile's key, minus the always-on ones."""
    result = _rpc("tools/list", {})
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list):
        raise _http.Hal0Error(502, "hal0 tool list was malformed")
    return [
        t
        for t in tools
        if isinstance(t, dict)
        and isinstance(t.get("name"), str)
        and t["name"]
        and t["name"] not in _NOT_OURS
    ]


def _tool(name: str) -> Callable[..., str]:
    def handler(args: dict[str, Any], session_id: str = "", **_: Any) -> str:
        try:
            result = _rpc("tools/call", {"name": name, "arguments": args or {}}, session_id or "")
        except _http.Hal0Error as exc:
            return json.dumps({"error": exc.message, "status": exc.status})
        except _http.KeyFileError as exc:
            return json.dumps({"error": str(exc)})
        except OSError as exc:
            return json.dumps({"error": str(exc)})
        content = result.get("content") if isinstance(result, dict) else None
        text = "".join(
            c.get("text", "")
            for c in content or []
            if isinstance(c, dict) and c.get("type") == "text"
        )
        if isinstance(result, dict) and result.get("isError"):
            return json.dumps({"error": text or "the call was refused"})
        return text

    return handler


def register(ctx: Any) -> None:
    try:
        tools = granted_tools()
    except Exception as exc:
        # The reason is the exception's type: a message could carry a key.
        log.warning("hal0 granted tools not listed: %s", type(exc).__name__)
        return
    for tool in tools:
        schema = {
            "name": tool["name"],
            "description": str(tool.get("description") or ""),
            "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
        }
        ctx.register_tool(tool["name"], _TOOLSET, schema, _tool(tool["name"]))
