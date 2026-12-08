"""Automatic memory for outside agents: the hook settings that point an
agent's Hindsight coding-agent hooks at hal0's session and recall routes.

The install's token is never written here: the config names the agent's own
MCP credential, whose environment variable the agent already holds.
"""

from __future__ import annotations

from typing import Any

from hal0.identity.records import AGENT_KINDS, AgentKind

TOKEN_ENV = "HAL0_AGENT_KEY"
CONFIG_PATH = "~/.hindsight/coding-agent.json"


def hook_config(kind: AgentKind, base_url: str) -> dict[str, Any]:
    """The coding-agent hook settings for ``kind``, aimed at ``base_url``."""
    if kind not in AGENT_KINDS:
        raise ValueError(f"unknown agent kind: {kind!r}")
    base = base_url.rstrip("/")
    return {
        "harnesses": {
            kind: {
                "serverMode": "self-hosted",
                "apiUrl": base,
                "sessionPath": "/api/memory2/session",
                "recallPath": "/api/memory2/recall",
                "apiTokenEnv": TOKEN_ENV,
            }
        }
    }


def copy_paste_command(kind: AgentKind) -> str:
    """The one line an operator pastes to switch automatic memory on."""
    if kind not in AGENT_KINDS:
        raise ValueError(f"unknown agent kind: {kind!r}")
    return f"hal0 agent memory enable {kind}"


__all__ = ["copy_paste_command", "hook_config"]
