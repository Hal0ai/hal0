"""Map piece: the map of the box, injected when a session starts.

``map_summary`` and ``map_lookup`` are the entry points; both answer empty, and
nothing is injected while the summary is empty.
"""

from __future__ import annotations

from typing import Any


def map_summary() -> str:
    """A short text map of this box. Answers empty."""
    return ""


def map_lookup(query: str) -> str:
    """One entry of the map. Answers empty."""
    return ""


def make_on_session_start(ctx: Any):  # type: ignore[no-untyped-def]
    def on_session_start(*, session_id: str = "", **_: Any) -> None:
        summary = map_summary()
        if summary and session_id:
            ctx.inject_message(summary, "user", session_key=session_id)

    return on_session_start


def register(ctx: Any) -> None:
    ctx.register_hook("on_session_start", make_on_session_start(ctx))
