"""Operator tools granted to this profile, listed from hal0's keyed ``/mcp``.

Which tools a profile gets is hal0's decision, not the bundle's: it lists the
tools the profile's key is granted and registers exactly those. A profile with
no grant lists none, so it registers none. A call goes back to hal0, which
checks the grant again and applies its approval gates; this piece decides
nothing. If the list fails, no tool is registered and the reason is logged
without the key. The listing is then retried in the background, with a growing
wait, until hal0 answers: after a reboot the gateway can load before hal0-api
does. Hermes's tool registry takes a registration at any time, so the tools
appear for the sessions that start after a retry succeeds. The plugin health
says ``granted_tools`` is ``not_listed`` until then.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from . import _http, health

log = logging.getLogger("hal0.bundle")

_ACCEPT = "application/json, text/event-stream"
_TOOLSET = "hal0"

#: Tools the surface offers to every paired agent; the other pieces own them.
_NOT_OURS = frozenset({"enable_auto_memory"})

#: Seconds before the first retry, doubled each time up to the cap.
RETRY_FIRST_S = 2.0
RETRY_MAX_S = 60.0

_retry_lock = threading.Lock()
_retrying: set[object] = set()


def _rpc(
    method: str,
    params: dict[str, Any],
    session_id: str = "",
    pinned: _http.Pinned | None = None,
) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    # The session the call is made in lets hal0 tell which chat a queued call came from.
    headers = {"X-Hal0-Session": session_id} if session_id else None
    extra = {} if pinned is None else {"pinned": pinned}
    answer = _http.call(
        "POST", "/mcp", body, timeout=15.0, accept=_ACCEPT, headers=headers, **extra
    )
    if not isinstance(answer, dict):
        raise _http.Hal0Error(502, "hal0 answer was not a JSON-RPC reply")
    if "error" in answer:
        raise _http.Hal0Error(502, str((answer["error"] or {}).get("message", "error")))
    return answer.get("result")


def granted_tools(pinned: _http.Pinned | None = None) -> list[dict[str, Any]]:
    """The tools hal0 lists for this profile's key, minus the always-on ones."""
    result = _rpc("tools/list", {}, pinned=pinned)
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


def _register_all(ctx: Any, tools: list[dict[str, Any]]) -> None:
    for tool in tools:
        schema = {
            "name": tool["name"],
            "description": str(tool.get("description") or ""),
            "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
        }
        ctx.register_tool(tool["name"], _TOOLSET, schema, _tool(tool["name"]))


def _retry_key(ctx: Any, pinned: _http.Pinned | None) -> object:
    """One retry per profile: a multiplexed gateway loads this plugin once per profile."""
    return (pinned.agent, pinned.base, pinned.key_path) if pinned is not None else id(ctx)


def _retry(ctx: Any, pinned: _http.Pinned | None = None) -> None:
    """List again, waiting longer each time, until it works; then register and report."""
    wait = RETRY_FIRST_S
    last: tuple[str, int] | None = None
    try:
        while True:
            time.sleep(wait)
            wait = min(wait * 2, RETRY_MAX_S)
            try:
                tools = granted_tools(pinned)
            except Exception as exc:
                # The reason is the type (and hal0's status): a message could carry a key.
                reason = (type(exc).__name__, int(getattr(exc, "status", 0) or 0))
                text = reason[0] + (f" (status {reason[1]})" if reason[1] else "")
                if reason != last:
                    log.warning("hal0 granted tools still not listed after a retry: %s", text)
                else:
                    log.debug("hal0 granted tools still not listed: %s", text)
                last = reason
                continue
            _register_all(ctx, tools)
            health.set_granted_tools("listed", pinned.agent if pinned else None)
            health.report_health(pinned)
            log.info("hal0 granted tools listed after a retry: %d", len(tools))
            return
    finally:
        with _retry_lock:
            _retrying.discard(_retry_key(ctx, pinned))


def _start_retry(ctx: Any, pinned: _http.Pinned | None = None) -> None:
    key = _retry_key(ctx, pinned)
    with _retry_lock:
        if key in _retrying:
            return
        _retrying.add(key)
    # The thread reads no profile setting: Hermes binds the profile's secret
    # scope per turn and at load, and a later read with none bound raises on a
    # multiplexed gateway (a copy of the load-time context does not help). It
    # gets the address, key file path and name that register read in a thread
    # that had the scope.
    threading.Thread(
        target=_retry, args=(ctx, pinned), daemon=True, name="hal0-granted-tools"
    ).start()


def register(ctx: Any) -> None:
    pinned: _http.Pinned | None = None
    profile = health.current_profile()  # read here, where the profile scope is bound
    try:
        pinned = _http.pin()
        tools = granted_tools(pinned)
    except Exception as exc:
        # The reason is the exception's type: a message could carry a key.
        log.warning("hal0 granted tools not listed: %s", type(exc).__name__)
        health.set_granted_tools("not_listed", profile)
        _start_retry(ctx, pinned)
        return
    health.set_granted_tools("listed", profile)
    _register_all(ctx, tools)
