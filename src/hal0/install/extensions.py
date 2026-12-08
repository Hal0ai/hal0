"""Applications and agents selectable during first-run setup."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Literal

from hal0.install.orchestrate import ExtensionOutcome


@dataclass(frozen=True)
class Extension:
    id: str
    kind: Literal["app", "agent"]
    name: str
    summary: str
    default_enabled: bool


EXTENSIONS: list[Extension] = [
    Extension("comfyui", "app", "ComfyUI", "Image & video generation (iGPU)", True),
    Extension("hermes", "agent", "Hermes", "Conversational agent with memory", True),
]
_BY_ID = {e.id: e for e in EXTENSIONS}

# Extension id -> the bundled-agent id ``hal0 agent install`` actually
# recognises (``hal0.agents.manager.BUNDLED_AGENTS``). Empty today — every
# extension id in :data:`EXTENSIONS` matches its bundled-agent id 1:1 (the
# "pi" -> "pi-coder" divergence was removed with the pi-coder driver, refs
# P1-drivers). Kept as a seam rather than deleted outright so a future
# agent whose setup-screen label diverges from its driver's canonical id
# has somewhere to add the translation without re-threading
# :func:`install_extension`.
_AGENT_ID_ALIASES: dict[str, str] = {}


def list_extensions(kind: str | None = None) -> list[Extension]:
    return [e for e in EXTENSIONS if kind is None or e.kind == kind]


def get_extension(ext_id: str) -> Extension | None:
    return _BY_ID.get(ext_id)


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def install_extension(ext_id: str) -> ExtensionOutcome:
    """Apply the setup selection for one extension.

    Agent installation and wiring go through ``hal0 agent install <id>``.
    ComfyUI starts through its img slot when selected image models are ready.
    """
    ext = get_extension(ext_id)
    if ext is None:
        return ExtensionOutcome(ext_id=ext_id, skipped="unknown_extension")
    try:
        if ext.kind == "agent":
            agent_id = _AGENT_ID_ALIASES.get(ext.id, ext.id)
            _run(["hal0", "agent", "install", agent_id])
        elif ext.id == "comfyui":
            # ComfyUI is owned by the seeded img slot, whose unit is
            # Quadlet-generated: nothing to enable here, and starting it
            # unasked is not wanted (#3037, #3038). Models are installed with
            # `hal0 comfyui models install`.
            pass
        return ExtensionOutcome(ext_id=ext_id, installed=True)
    except Exception as exc:  # best-effort
        return ExtensionOutcome(ext_id=ext_id, error=str(exc))


__all__ = [
    "EXTENSIONS",
    "Extension",
    "get_extension",
    "install_extension",
    "list_extensions",
]
