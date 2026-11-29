"""Slot artefact naming — the ONE seam the M5 id-flip changes (§11.1 / P3-quadlet).

Every slot has three name-shaped runtime artefacts:

  * the Podman Quadlet source file  — ``hal0-slot@<token>.container`` under
    ``/etc/containers/systemd/`` (P3-quadlet: replaces the hand-rendered
    ``.service`` unit);
  * the systemd service Quadlet generates from it — ``hal0-slot@<token>.service``
    (the name every ``systemctl is-active`` / ``stop`` / ``restart`` call site
    and the ``hal0-systemctl`` seam already targets);
  * the running podman container — ``hal0-slot-<token>`` (what
    :meth:`ContainerProvider.running_image` / ``running_argv`` inspect).

The **instance token** is name-based today (``<token>`` == the slot's mutable
``name``). §11.1 flips slots to a stable opaque ``id`` primary key in the M5
downtime window; that flip is a change to :func:`slot_instance_token` (and,
if the shape changes too, the two format strings below) in THIS module ALONE —
never a renderer rewrite. That is the whole point of routing every artefact
name through one seam: the id-flip is a parameter change, not a scatter of
``f"hal0-slot@{name}..."`` edits across the tree.

Kept deliberately dependency-free so the container provider, the migrator, and
the seam can all import it without an import cycle.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: The slot name rule: lowercase letters and digits, ``-`` and ``_``, at most
#: 32 characters, starting with a letter or digit. A slot name becomes file and
#: directory names and the slot's unit and container names, so it is always
#: matched in full: with ``re.match`` a trailing ``$`` would also pass a final
#: newline.
_SLOT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

#: How the rule reads in an error message.
SLOT_NAME_RULE = (
    "lowercase letters and digits, '-' and '_', at most 32 characters, "
    "starting with a letter or digit"
)


def is_valid_slot_name(name: object) -> bool:
    """True when *name* is a slot name the rule allows, matched in full."""
    return isinstance(name, str) and _SLOT_NAME_RE.fullmatch(name) is not None


def slot_instance_token(slot_cfg: Mapping[str, Any]) -> str:
    """The runtime-artefact instance token for a slot config.

    §11.1's M5 id-flip seam: prefers the stable opaque ``slot_cfg["id"]`` when
    one is set (an id-keyed, post-migration slot) — every artefact then renders
    ``hal0-slot@<id>...``. Falls back to the mutable ``name`` (flat or nested
    ``[slot].name``, the two on-disk shapes) when no id is set, which is
    every slot's behaviour before the operator runs the migration — unchanged
    from pre-M5. A falsy id (``None``/``0``/``""``) is treated as "not set":
    slot ids are SQLite ``AUTOINCREMENT`` and start at 1, so 0 is never a real
    id, and this keeps a stray ``id = 0`` from ever winning over the name.
    """
    slot_id = slot_cfg.get("id")
    if slot_id:
        return str(slot_id)
    token = slot_cfg.get("name")
    if not token:
        nested = slot_cfg.get("slot")
        if isinstance(nested, Mapping):
            token = nested.get("name")
    return str(token or "")


def _checked_token(token: str) -> str:
    """*token* if it is one path component, else refuse it (``slot.invalid_name``).

    The token is :func:`slot_instance_token`'s output: the slot's ``id`` when
    set, else its name. Every artefact name below becomes a file or directory
    name (the Quadlet file, its drop-in directory) or a unit or container name,
    so the token is checked here, where those names are built, whatever wrote
    the slot's config.
    """
    from hal0.config.paths import slot_path_component

    return slot_path_component(token)


def slot_unit_name(token: str) -> str:
    """The systemd **service** name for a slot (what ``systemctl`` verbs target).

    Kept ``hal0-slot@<token>.service`` — the shape every call site + the
    ``hal0-systemctl`` privilege seam already validate. Quadlet generates this
    unit from :func:`slot_quadlet_name` on ``daemon-reload``.
    """
    return f"hal0-slot@{_checked_token(token)}.service"


def slot_quadlet_name(token: str) -> str:
    """The Podman Quadlet ``.container`` source filename for a slot."""
    return f"hal0-slot@{_checked_token(token)}.container"


def slot_container_name(token: str) -> str:
    """The running podman container name (Quadlet ``ContainerName=`` default).

    ``hal0-slot-<token>`` — unchanged from the pre-Quadlet ``--name=`` value, so
    ``running_image`` / ``running_argv`` inspect the same container.
    """
    return f"hal0-slot-{_checked_token(token)}"


async def slot_token_for(manager: Any, name: str) -> str:
    """Instance token for the slot called *name*, read from its on-disk config.

    Duck-typed on ``manager.get_config`` (the SlotManager). Falls back to the
    bare *name* when the config cannot be read (name-keyed box, deleted slot,
    manager without ``get_config``) — the pre-M5 behaviour. The config's ``id``
    (not ``Slot.slot_id``, which the identity store stamps even before the
    migration renames the artefacts) is what decides the token.
    """
    try:
        cfg = await manager.get_config(name)
    except Exception:
        return name
    return slot_instance_token(cfg) or name


__all__ = [
    "slot_container_name",
    "slot_instance_token",
    "slot_quadlet_name",
    "slot_token_for",
    "slot_unit_name",
]
