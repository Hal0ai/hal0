"""Per-piece degrade and the health report.

Each piece loads on its own. A piece that raises is recorded as degraded and
the rest keep working; Hermes never sees the exception.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from . import _http

log = logging.getLogger("hal0.bundle")

PIECES = ("provider", "memory", "map", "runs", "events", "admin")
HERMES_PLUGIN_API = "0.23.3"

_state: dict[str, str] = {}
#: Whether the operator tools hal0 grants this profile were listed: "listed",
#: "not_listed" (hal0 did not answer; a background retry is running), or "".
_granted_tools = ""


def set_granted_tools(state: str) -> None:
    global _granted_tools
    _granted_tools = state


def load_piece(name: str, loader: Callable[[], object]) -> bool:
    """Run ``loader``; on any exception record ``degraded:<name>`` and go on."""
    try:
        loader()
    except Exception as exc:
        _state[name] = f"degraded:{name}"
        log.warning("hal0 bundle piece %s degraded: %s", name, type(exc).__name__)
        return False
    _state[name] = "loaded"
    return True


def reset() -> None:
    _state.clear()
    set_granted_tools("")


def health() -> dict[str, Any]:
    return {
        "hermes_plugin_api": HERMES_PLUGIN_API,
        "pieces": {name: _state.get(name, "missing") for name in PIECES},
        "granted_tools": _granted_tools,
        "degraded": [s for s in _state.values() if s.startswith("degraded:")],
    }


def report_health(pinned: _http.Pinned | None = None) -> dict[str, Any]:
    """Post the health to hal0 with the profile's key. Never raises.

    ``pinned`` is for a background thread that has no profile scope to read.
    """
    report = health()
    try:
        name = pinned.agent if pinned is not None else _http.agent_name()
    except Exception as exc:
        log.debug("plugin-health name not read: %s", type(exc).__name__)
        return report
    if name:
        try:
            extra = {} if pinned is None else {"pinned": pinned}
            _http.call("POST", f"/api/agents/{_http.quote(name)}/plugin-health", report, **extra)
        except Exception as exc:
            log.debug("plugin-health post failed: %s", type(exc).__name__)
    return report
