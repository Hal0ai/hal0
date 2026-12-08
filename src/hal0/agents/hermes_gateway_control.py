"""Ask a running Hermes gateway to pick up a new profile, without restarting it.

A gateway that is already running has not discovered a profile created after it
started: the profile is not served yet, and its plugin toolsets are not loaded
(``model_tools.get_tool_definitions`` returns no ``hal0_*`` tools for it). The
pin offers two control-socket verbs for this (``gateway/control_socket.py``
``rescan_gateway_profiles`` and ``reload_gateway_plugins``): ``rescan-profiles``
serves the new profile, then ``reload-plugins`` forces plugin discovery under
that profile's scope (``gateway/run_plugin_rewire.py`` ``reload_plugins_verb``,
which only accepts a served profile home). Neither interrupts a run.

This is best effort and never raises: no socket, a refusal or a timeout leaves the
profile created, and the caller reports that its tools appear at the next
gateway start. It never restarts the gateway.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

import structlog

from hal0.agents import agent_files

log = structlog.get_logger(__name__)

PROTOCOL = 1
SOCKET_NAME = "gateway.sock"
MAX_RESPONSE = 512 * 1024


def _socket_path(home: Path) -> Path | None:
    """The gateway's socket directly in ``home``, or ``None``.

    HERMES_HOME is writable by the agent, so nothing here follows a link: the
    socket must be the entry itself (``agent_files.lexists`` and ``is_link``
    walk the parents without following links). The pin's ``gateway.sock.path``
    pointer (used only when the home path is too long for a unix socket) is
    not honoured: its target would be a path the agent chose. Without a usable
    socket the create still succeeds and the tools appear after a restart.
    """
    direct = home / SOCKET_NAME
    if agent_files.lexists(direct) and not agent_files.is_link(direct):
        return direct
    return None


def query(
    home: Path, verb: str, params: dict[str, Any] | None = None, *, timeout: float = 8.0
) -> dict[str, Any] | None:
    """One control verb; the ``result`` object, or ``None`` on any failure."""
    path = _socket_path(home)
    if path is None:
        return None
    payload: dict[str, Any] = {"verb": verb, "id": 1, "protocol": PROTOCOL}
    if params:
        payload["params"] = params
    deadline = time.monotonic() + timeout
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            chunks: list[bytes] = []
            while time.monotonic() < deadline:
                chunk = sock.recv(65536)
                chunks.append(chunk)
                if not chunk or b"\n" in chunk:
                    break
                if sum(len(c) for c in chunks) > MAX_RESPONSE:
                    return None
        response = json.loads(b"".join(chunks).partition(b"\n")[0].decode("utf-8"))
    except (OSError, ValueError):
        return None
    result = (
        response.get("result")
        if isinstance(response, dict) and response.get("ok") is True
        else None
    )
    return result if isinstance(result, dict) else None


def serve_new_profile(home: Path, profile_home: Path) -> bool:
    """Hot-serve ``profile_home`` and load its plugins in the running gateway.

    ``True`` only when the gateway answered that it reloaded the profile's
    plugins. Never restarts the gateway; never raises.
    """
    try:
        query(home, "rescan-profiles")
        result = query(home, "reload-plugins", {"home": str(profile_home)}, timeout=30.0)
    except Exception as exc:  # best effort by contract
        log.warning("hermes.profile_reload_failed", error=type(exc).__name__)
        return False
    ok = bool(result and result.get("reloaded"))
    if not ok:
        log.info("hermes.profile_reload_skipped", answered=result is not None)
    return ok
