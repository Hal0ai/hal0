"""Resolve live agent roles onto stable slot identities."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict

log = structlog.get_logger(__name__)

ROLE_ORDER: tuple[str, ...] = (
    "main",
    "compression",
    "vision",
    "approval",
    "session_search",
    "memory_flush",
    "skills_hub",
    "mcp",
)
_UTILITY_ROLES = frozenset(
    {"compression", "approval", "session_search", "memory_flush", "skills_hub", "mcp"}
)


class RoleSlotCandidate(BaseModel):
    """Small slot read model used by role policy, independent of the dashboard.

    ``role_hint`` is the platform's stable semantic role binding. A mutable
    label may initially match a role, but it is never treated as identity.
    """

    model_config = ConfigDict(frozen=True)

    slot_id: str | None
    label: str | None
    model: str | None = None
    ready: bool
    capabilities: tuple[str, ...] = ()
    device_class: str | None = None
    role_hint: str | None = None
    #: The slot's routable NAME. ``hal0/<name>`` resolves by slot name
    #: (normalize.resolver._slot_matches_name), so a lane id built from
    #: ``label`` can name a slot that does not exist. ``label`` is a
    #: mutable display label and may differ.
    name: str | None = None


class RoleSlotEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: str
    slot_id: str | None
    label: str | None
    model: str | None
    ready: bool
    capabilities: tuple[str, ...]
    basis: str
    #: The slot's routable NAME (see RoleSlotCandidate.name). None when
    #: the role has no slot behind it.
    name: str | None = None


class RoleSlotMap(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent_id: str
    generation: str
    entries: tuple[RoleSlotEntry, ...]


_READY_STATES = frozenset({"ready", "running", "loaded", "ok", "online"})


def _string(value: Any) -> str | None:
    return str(value) if value is not None and str(value) else None


def _capability_values(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value.lower(),) if value else ()
    if isinstance(value, Sequence):
        return tuple(str(item).lower() for item in value if item is not None and str(item))
    return ()


def candidate_from_slot_mapping(slot: Mapping[str, Any]) -> RoleSlotCandidate:
    """Parse the current slot wire mapping without manufacturing identity."""
    raw_id = slot.get("slot_id") if "slot_id" in slot else slot.get("id")
    device_class = _string(slot.get("device_class") or slot.get("device"))
    raw_ready = slot.get("ready")
    if isinstance(raw_ready, bool):
        ready = raw_ready
    else:
        ready = str(slot.get("state") or slot.get("status") or "").lower() in _READY_STATES

    capabilities = {
        *_capability_values(slot.get("type")),
        *_capability_values(slot.get("capabilities")),
        *_capability_values(slot.get("labels")),
    }
    return RoleSlotCandidate(
        slot_id=_string(raw_id),
        label=_string(
            slot.get("label") or slot.get("name") or slot.get("alias") or slot.get("slug")
        ),
        name=_string(
            slot.get("name") or slot.get("label") or slot.get("alias") or slot.get("slug")
        ),
        model=_string(
            slot.get("model_default")
            if "model_default" in slot
            else slot.get("model_id") or slot.get("model") or slot.get("default_model")
        ),
        ready=ready,
        capabilities=tuple(sorted(capabilities)),
        device_class=device_class.lower() if device_class else None,
        role_hint=_string(slot.get("role_hint") or slot.get("role")),
    )


def _matches(candidate: RoleSlotCandidate, role: str) -> bool:
    return candidate.role_hint == role or candidate.label == role


def _llm_capable(candidate: RoleSlotCandidate) -> bool:
    return bool({"llm", "chat"}.intersection(candidate.capabilities))


def _main_candidate(slots: Sequence[RoleSlotCandidate]) -> RoleSlotCandidate | None:
    # ADR-0023: `agent` is the only canonical main slot; `chat`/`primary` are
    # retired and are ordinary slots here. Without `agent`, fall back to the
    # first ready llm slot in pool order — the same order and rule
    # hermes_provision._resolve_primary_slot uses, so both agree (#2635).
    eligible = tuple(slot for slot in slots if _llm_capable(slot))
    if agent := next((slot for slot in eligible if _matches(slot, "agent")), None):
        return agent
    fallback = next((slot for slot in eligible if slot.ready), None)
    if fallback is not None:
        log.warning(
            "role_slots.main_fallback",
            chosen=fallback.label,
            candidates=[slot.label for slot in eligible],
        )
    return fallback


def _entry(
    role: str,
    candidate: RoleSlotCandidate | None,
    *,
    basis: str,
    model: str | None = None,
) -> RoleSlotEntry:
    if candidate is None:
        return RoleSlotEntry(
            role=role,
            slot_id=None,
            label=None,
            model=None,
            ready=False,
            capabilities=(),
            basis=basis,
            name=None,
        )
    return RoleSlotEntry(
        role=role,
        slot_id=candidate.slot_id,
        label=candidate.label,
        model=candidate.model if model is None else model,
        ready=candidate.ready,
        capabilities=candidate.capabilities,
        basis=basis,
        name=candidate.name,
    )


def resolve_role_slots(
    agent_id: str,
    slots: Sequence[RoleSlotCandidate],
    *,
    auxiliary_slot: str | None = "utility",
    npu_fallback: bool = True,
) -> RoleSlotMap:
    """Return the complete deterministic role map for an agent."""
    normalized = tuple(slots)
    main = _main_candidate(normalized)
    auxiliary = next(
        (
            slot
            for slot in normalized
            if auxiliary_slot is not None
            and _matches(slot, auxiliary_slot)
            and slot.model
            and _llm_capable(slot)
        ),
        None,
    )
    npu = next(
        (
            slot
            for slot in normalized
            if slot.device_class == "npu" and slot.ready and slot.model and _llm_capable(slot)
        ),
        None,
    )

    entries: list[RoleSlotEntry] = []
    for role in ROLE_ORDER:
        if role in {"main", "vision"}:
            entries.append(_entry(role, main, basis="main"))
        elif role in _UTILITY_ROLES and auxiliary is not None:
            entries.append(_entry(role, auxiliary, basis=auxiliary_slot or "main"))
        elif role in _UTILITY_ROLES and npu_fallback and npu is not None:
            entries.append(_entry(role, npu, basis="npu_virtual", model="hal0/npu"))
        else:
            entries.append(_entry(role, main, basis="main_fallback"))

    frozen_entries = tuple(entries)
    payload = {
        "agent_id": agent_id,
        "entries": [entry.model_dump(mode="json") for entry in frozen_entries],
    }
    generation = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return RoleSlotMap(agent_id=agent_id, generation=generation, entries=frozen_entries)


#: ``[agents].helper_slot`` value that turns model-run helper calls off.
HELPER_SLOT_OFF = "off"


def resolve_helper_slot(
    setting: str | None, slots: Sequence[RoleSlotCandidate]
) -> RoleSlotCandidate | None:
    """The slot an agent's helper calls (titles, compression, MCP) go to, or ``None`` (#4535).

    One authority for ``[agents].helper_slot``: ``off`` never; a slot name
    uses that slot when it is a model-bound text slot, else none; empty
    (automatic) uses a second model-bound text slot that is not the agent's
    own, preferring the one labelled ``utility``. With ``None`` the agent's
    model title step is off: on a one-slot box a helper call would wait in
    the same queue as the person's message and discard its prompt cache.
    """
    choice = (setting or "").strip()
    if choice.lower() == HELPER_SLOT_OFF:
        return None
    usable = [slot for slot in slots if _llm_capable(slot) and slot.model]
    if choice:
        return next((slot for slot in usable if slot.name == choice), None)
    main = _main_candidate(tuple(slots))
    # ADR-0053: a model-less ``agent`` slot is served by the first model-bound one.
    own = main if main is not None and main.model else next(iter(usable), None)
    others = [
        slot
        for slot in usable
        if own is None or (slot.slot_id, slot.name) != (own.slot_id, own.name)
    ]
    return next((slot for slot in others if _matches(slot, "utility")), None) or (
        others[0] if others else None
    )


@dataclass(frozen=True)
class ExtractionSlot:
    """Which slot serves the memory engine's extraction calls, and why (#4535).

    ``slot`` is the name to put in ``hal0/<slot>``; ``serving`` is the slot a
    person would expect to see in a status line (``waiting`` when ``slot`` is a
    model-less ``memory`` with no helper to stand in). ``upstream`` is
    set when ``[memory.graph].extraction_model`` routes the calls off the box.
    """

    slot: str
    serving: str
    reason: str
    upstream: str | None = None


def resolve_extraction_slot(
    *,
    extraction_model: str | None,
    extraction_slot: str,
    helper_setting: str | None,
    slots: Sequence[Mapping[str, Any]],
    min_context: int,
) -> ExtractionSlot:
    """The one answer to "which slot serves extraction" (#4535).

    ``slots`` are the model-bound text slots (``name``, ``model_id``,
    ``context_length``), the rows ``/v1`` already reads in process. Order:
    an upstream model; an explicit slot other than ``memory``; the ``memory``
    slot when it has a model; the helper slot (:func:`resolve_helper_slot`)
    when it can hold the extraction prompt; else ``waiting``: the work stays
    pending until a model is bound (#4591), it is never handed to the agent. A helper that is off or absent
    changes nothing from before. Pure: no I/O, never raises on odd rows.
    """
    if extraction_model:
        return ExtractionSlot(extraction_slot, extraction_model, "upstream model", extraction_model)
    if extraction_slot != "memory":
        return ExtractionSlot(extraction_slot, extraction_slot, "explicit slot")
    bound = [dict(row) for row in slots if row.get("name") and row.get("model_id")]
    if any(row["name"] == "memory" for row in bound):
        return ExtractionSlot("memory", "memory", "memory slot")
    candidates = [candidate_from_slot_mapping({**row, "type": "llm"}) for row in bound]
    helper = resolve_helper_slot(helper_setting, candidates)
    if helper is not None and helper.name:
        raw = next((r.get("context_length") for r in bound if r["name"] == helper.name), None)
        window = _window_tokens(raw)
        if window is None:
            # Unknown window: keep the helper (the slot's own limits apply) but say so.
            log.debug("role_slots.extraction_helper_window_unknown", slot=helper.name)
        elif window < min_context:
            return ExtractionSlot(
                "memory",
                "waiting",
                f"waiting for a memory model, helper slot {helper.name} window too small",
            )
        return ExtractionSlot(helper.name, helper.name, "helper slot")
    return ExtractionSlot("memory", "waiting", "waiting for a memory model")


def _window_tokens(raw: Any) -> int | None:
    """A context window as a positive int, or ``None`` when absent, zero or not a number."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None
