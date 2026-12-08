"""Events piece: stream tool activity to hal0.

Hermes has no ``on_tool_start`` hook at the pinned version: ``pre_tool_call``
fires before a tool and ``post_tool_call`` (with ``duration_ms``) after it.
A failed post never reaches Hermes.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from . import _http

log = logging.getLogger("hal0.bundle")

# One short-lived thread per post keeps a slow hal0 off Hermes's tool path.
_BLOCKING = False


def _post(event: dict[str, Any]) -> None:
    def send() -> None:
        try:
            _http.call("POST", "/api/activity/events", event, timeout=3.0)
        except Exception as exc:
            log.debug("activity post failed: %s", type(exc).__name__)

    if _BLOCKING:
        send()
    else:
        threading.Thread(target=send, daemon=True).start()


def _base(kind: str, **fields: Any) -> dict[str, Any]:
    event = {"kind": kind, "agent": _http.agent_name(), **fields}
    if (rid := _http.run_id()) is not None:
        event["run_id"] = rid
    return event


def on_pre_tool_call(
    *, tool_name: str = "", tool_call_id: str = "", session_id: str = "", **_: Any
) -> None:
    _post(_base("tool.started", tool=tool_name, tool_call_id=tool_call_id, session_id=session_id))


def on_post_tool_call(
    *,
    tool_name: str = "",
    tool_call_id: str = "",
    session_id: str = "",
    duration_ms: int | None = None,
    status: str = "",
    **_: Any,
) -> None:
    _post(
        _base(
            "tool.completed",
            tool=tool_name,
            tool_call_id=tool_call_id,
            session_id=session_id,
            duration_ms=duration_ms,
            status=status,
        )
    )


def on_subagent_start(
    *, parent_session_id: str = "", child_session_id: str = "", child_role: str = "", **_: Any
) -> None:
    """A same-slot child of the current run (Hermes delegate)."""
    _post(
        _base(
            "subagent.started",
            parent_session_id=parent_session_id,
            child_session_id=child_session_id,
            child_role=child_role,
            same_slot=True,
        )
    )


def on_subagent_stop(
    *,
    parent_session_id: str = "",
    child_session_id: str = "",
    child_status: str = "",
    duration_ms: int | None = None,
    **_: Any,
) -> None:
    _post(
        _base(
            "subagent.stopped",
            parent_session_id=parent_session_id,
            child_session_id=child_session_id,
            status=child_status,
            duration_ms=duration_ms,
        )
    )


def register(ctx: Any) -> None:
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("post_tool_call", on_post_tool_call)
    ctx.register_hook("subagent_start", on_subagent_start)
    ctx.register_hook("subagent_stop", on_subagent_stop)
