"""Per-piece degrade and the health report.

Each piece loads on its own. A piece that raises is recorded as degraded and
the rest keep working; Hermes never sees the exception.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from . import _http

log = logging.getLogger("hal0.bundle")

PIECES = ("provider", "memory", "map", "runs", "events", "admin")
HERMES_PLUGIN_API = "0.23.3"

#: Health per profile (the agent name). A multiplexed gateway loads this plugin
#: once per profile in one process, so module-wide state would be shared and
#: whichever profile wrote last would decide what every profile reports.
_state: dict[str, dict[str, str]] = {}
#: Per profile: whether the operator tools hal0 grants it were listed: "listed",
#: "not_listed" (hal0 did not answer; a background retry is running), or "".
_granted_tools: dict[str, str] = {}
_lock = threading.Lock()


def current_profile() -> str:
    """The profile this thread is loading for (needs the profile scope); "" when unreadable."""
    try:
        return _http.agent_name()
    except Exception:
        return ""


def _key(profile: str | None) -> str:
    return current_profile() if profile is None else profile


def set_granted_tools(state: str, profile: str | None = None) -> None:
    key = _key(profile)
    with _lock:
        _granted_tools[key] = state


def load_piece(name: str, loader: Callable[[], object], profile: str | None = None) -> bool:
    """Run ``loader``; on any exception record ``degraded:<name>`` and go on."""
    key = _key(profile)
    try:
        loader()
    except Exception as exc:
        with _lock:
            _state.setdefault(key, {})[name] = f"degraded:{name}"
        log.warning("hal0 bundle piece %s degraded: %s", name, type(exc).__name__)
        return False
    with _lock:
        _state.setdefault(key, {})[name] = "loaded"
    return True


def reset() -> None:
    with _lock:
        _state.clear()
        _granted_tools.clear()


def health(profile: str | None = None) -> dict[str, Any]:
    key = _key(profile)
    with _lock:
        state = dict(_state.get(key, {}))
        granted = _granted_tools.get(key, "")
    return {
        "hermes_plugin_api": HERMES_PLUGIN_API,
        "pieces": {name: state.get(name, "missing") for name in PIECES},
        "granted_tools": granted,
        "degraded": [s for s in state.values() if s.startswith("degraded:")],
    }


def report_health(pinned: _http.Pinned | None = None) -> dict[str, Any]:
    """Post the health to hal0 with the profile's key. Never raises.

    ``pinned`` is for a background thread that has no profile scope to read.
    """
    try:
        name = pinned.agent if pinned is not None else _http.agent_name()
    except Exception as exc:
        log.debug("plugin-health name not read: %s", type(exc).__name__)
        return health("")
    report = health(name)
    if name:
        try:
            extra = {} if pinned is None else {"pinned": pinned}
            _http.call("POST", f"/api/agents/{_http.quote(name)}/plugin-health", report, **extra)
        except Exception as exc:
            log.debug("plugin-health post failed: %s", type(exc).__name__)
    return report
