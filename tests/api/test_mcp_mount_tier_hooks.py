"""Every MCP mount an agent caller reaches judges its tier (ADR-0065 section 4, #4178).

``mount_mcp_servers`` records each mount path and the server behind it on
``app.state.mcp_mounts``. A server on a mount under
:data:`hal0.api.auth.AGENT_MCP_PREFIXES` must carry the live
``caller_tier_resolver``; any other mount sits on a surface the agent tier is
not admitted to. A new mount cannot be added without deciding which it is.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import Mount

from hal0.api import create_app, mcp_mount
from hal0.api.auth import AGENT_MCP_PREFIXES, AuthPrincipal, agent_admits
from hal0.security.exposure import classify


class _Provider:
    degraded = False


@pytest.fixture(autouse=True)
def _memory_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory provider, so ``/mcp/memory`` is mounted."""
    import hal0.memory as memory_pkg

    monkeypatch.setattr(memory_pkg, "provider_from_config", lambda _cfg: _Provider())


def _app() -> Any:
    etc = Path(os.environ["HAL0_HOME"]) / "etc" / "hal0"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "hal0.toml").write_text("")
    return create_app()


def _under_agent_prefix(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in AGENT_MCP_PREFIXES)


def test_every_mcp_mount_is_recorded() -> None:
    app = _app()
    mounted = {r.path for r in app.routes if isinstance(r, Mount) and r.path.startswith("/mcp")}
    assert mounted, "no MCP mount at all"
    assert mounted == set(app.state.mcp_mounts)


def test_a_mount_the_agent_tier_reaches_carries_the_tier_hook() -> None:
    app = _app()
    agent = AuthPrincipal(tier="agent", source="bearer", name="hermes")
    for path, server in app.state.mcp_mounts.items():
        reachable = agent_admits(classify("POST", f"{path}/mcp"), "POST", f"{path}/mcp", agent)
        assert reachable == _under_agent_prefix(path), path
        if reachable:
            assert server.hal0_hooks.get("caller_tier_resolver") is (
                mcp_mount.caller_tier_resolver
            ), path


def test_every_agent_prefix_is_mounted() -> None:
    app = _app()
    for prefix in AGENT_MCP_PREFIXES:
        assert prefix in app.state.mcp_mounts, prefix


def test_the_admin_mount_reads_the_session_header(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    admin_hooks = app.state.mcp_mounts["/mcp/admin"].hal0_hooks
    assert admin_hooks.get("session_resolver") is mcp_mount.session_resolver

    class _Req:
        def __init__(self, value: str) -> None:
            self.headers = {"x-hal0-session": value}

    for value, want in [("20261210_abc", "20261210_abc"), ("bad value\n", None), ("", None)]:
        monkeypatch.setattr(mcp_mount, "_current_mcp_request", lambda v=value: _Req(v))
        assert mcp_mount.session_resolver() == want
    monkeypatch.setattr(mcp_mount, "_current_mcp_request", lambda: None)
    assert mcp_mount.session_resolver() is None
