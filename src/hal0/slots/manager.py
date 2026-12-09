"""Slot lifecycle manager (container runtime).

SlotManager owns every aspect of slot lifecycle: load, unload, swap,
status, restart, create, delete. Every state-changing call dispatches
through :class:`ContainerProvider` — each slot runs as a podman
container under its ``hal0-slot@<name>.service`` systemd unit.

State transitions are persisted atomically to
``/var/lib/hal0/slots/<name>/state.json`` (see :mod:`hal0.slots.state`).

Architectural boundaries (ARCHITECTURE.md "Key boundaries"):
  - All public methods return :class:`Slot` snapshots, never dicts.
    Errors raise typed Hal0Error subclasses.
  - This module does NOT import from :mod:`hal0.dispatcher`.

The v0.1.x public surface (``load`` / ``unload`` / ``swap`` /
``status`` / ``create`` / ``update_config`` / …) is preserved
verbatim so api/routes, dispatcher, and orchestrator callers do not
need to migrate in PR-10.

New in PR-10: :data:`SEEDED_SLOTS`, :data:`NPU_SEEDED_SLOTS`, plus
routing helpers (:meth:`SlotManager.default_slot_for`,
:meth:`SlotManager.route_for_request`,
:meth:`SlotManager.add_slot`, :meth:`SlotManager.remove_slot`).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hal0.config import paths
from hal0.errors import Conflict, Hal0Error
from hal0.registry import fallback as _registry_fallback
from hal0.registry.model_store import (
    StoreHold,
    deferred_store_hold,
    flm_store_inside_model_store,
    flm_store_moved_away,
    moving_store_for_flm_mount,
    refuse_during_store_change,
    store_change_events,
)
from hal0.slot_config import (
    reject_identity_change,
    slot_write_lock,
    write_slot_toml,
)
from hal0.slot_lifecycle_budget import HEALTH_TIMEOUT_S, TERMINATE_TIMEOUT_S
from hal0.slots import npu_conflict as _npu_conflict
from hal0.slots._cfg_helpers import (
    _cfg_port,
    _cfg_provider,
    _cfg_to_dict,
    _model_default,
    flm_slot_by_config,
    heal_missing_llm_type,
    image_editor_by_config,
    is_flm_slot_cfg,
    is_image_editor_cfg,
)
from hal0.slots.abandon import abandon_probe, is_abandoned, wait_for_load
from hal0.slots.activation import autoload_enabled, is_xdna_slot
from hal0.slots.config_write import (
    _cfg_effective_backend,
    _cfg_effective_provider,
    _iter_peer_configs,
    _reconcile_device_profile,
    check_default_uniqueness,
    check_npu_autoload_conflict,
    check_npu_exclusivity,
    check_runner_family,
    guard_and_normalize_tune,
    guard_and_normalize_xdna,
    guard_slot_write_payload,
    guard_xdna_slot_shape,
    reconcile_and_guard_slot_config,
    reconcile_slot_updates,
    registry_model_path,
)
from hal0.slots.drift import _CONFIG_DRIFT_KEYS, _argv_values
from hal0.slots.drift import compute_config_drift as _compute_config_drift
from hal0.slots.drift import load_would_restart as _load_would_restart
from hal0.slots.layout import is_id_stem, resolve_slot_stem, shadowed_slot_files
from hal0.slots.naming import SLOT_NAME_RULE, is_valid_slot_name
from hal0.slots.npu.trio import is_npu_trio_shadow
from hal0.slots.npu.trio import reconcile_trio_slots as _npu_reconcile_trio_slots
from hal0.slots.preload_evict import (
    _DEFAULT_HEADROOM_MB,
    ADMISSION_REFUSED,
    PreloadEvictionFailed,
)
from hal0.slots.preload_evict import admit as _preload_admit
from hal0.slots.preload_evict import plan_admission as _plan_admission
from hal0.slots.profile_adopt import type_implied_profile
from hal0.slots.reaper import _EVICT_AFTER_S, _IDLE_AFTER_S, _IDLE_MONITOR_INTERVAL_S, SlotReaper
from hal0.slots.reaper import is_pinned as _reaper_is_pinned
from hal0.slots.reaper import probe_host_free_mb as _reaper_probe_host_free_mb
from hal0.slots.reaper import probe_host_total_mb as _reaper_probe_host_total_mb
from hal0.slots.routing import (
    _VALID_SLOT_TYPES,
    NPU_SEEDED_SLOTS,
    SEEDED_SLOTS,
    SLOT_ALIASES,
    LoadedSlot,
    loaded_slot_from_config,
)
from hal0.slots.routing import add_slot as _routing_add_slot
from hal0.slots.routing import default_slot_for as _routing_default_slot_for
from hal0.slots.routing import loaded_slot as _routing_loaded_slot
from hal0.slots.routing import remove_slot as _routing_remove_slot
from hal0.slots.routing import resolve_for_request as _routing_resolve_for_request
from hal0.slots.routing import route_for_request as _routing_route_for_request
from hal0.slots.routing import seeded_slots as _routing_seeded_slots
from hal0.slots.state import (
    DISPATCHABLE_STATES,
    LIVE_COUNTERPART_STATES,
    IllegalSlotTransition,
    SlotConfigError,
    SlotCrashLooping,
    SlotFabricClockHazard,
    SlotNotFound,
    SlotNotReady,
    SlotNpuConflict,
    SlotOutputSanityFailed,
    SlotPinned,
    SlotSpawnFailed,
    SlotStallCeiling,
    SlotState,
    SlotStateRecord,
    SlotTerminateTimeout,
    XdnaInFlmPortGroup,
    is_transition_legal,
    provider_registry_miss_is_expected,
    provider_requires_model,
    read_state,
    write_state_atomic,
)
from hal0.slots.watchdog import (
    _ADOPTED_WARMING_KEY,
    _FAIL_WATCH_INTERVAL_S,
    _FAIL_WATCH_LIVE_STATES,
    _HEALTH_FAIL_STRIKES,
    _REWARM_MESSAGE,
    _WARMING_INACTIVE_STRIKES,
    _WARMING_STALE_AFTER_S,
    SlotWatchdog,
)

if TYPE_CHECKING:
    from hal0.config.schema import SlotConfig
    from hal0.slots.arbiter import GpuArbiter
    from hal0.slots.interface import SlotInterface
    from hal0.slots.npu_conflict import NpuConflict, NpuPeer, NpuRole, XdnaPath

#: States in which a slot is already loaded: ``load`` has nothing to start.
_READY_STATES = (SlotState.READY, SlotState.SERVING, SlotState.IDLE)

#: Cadence of the systemd terminal-state check while a load waits for
#: readiness (#2717). Slower than the 2 s health poll because each check
#: shells out to ``systemctl show``; a parked unit is noticed within one tick.
_UNIT_WATCH_INTERVAL_S = 5.0

log = logging.getLogger(__name__)

#: The FLM trio's coresident port group (identity rows + port claims).
_FLM_TRIO_GROUP = "npu-flm-trio"


def _snapshot_model_id(
    cfg: SlotConfig | dict[str, Any] | None,
    provider: str | None,
    observed: SlotState,
    model_id: str | None,
) -> str | None:
    """Project the model id a snapshot reports for a slot.

    One owner for the rule (ADR-0029): the slot binding owns which model the
    slot *should* run, the state record owns which model it *is* running.

    The chain, in order:

    - a self-managed provider keeps its own id, and a serving slot
      (``ready``, ``serving``, ``idle``) reports the model it is serving;
    - a non-serving slot whose ``[model].default`` binding is empty reports
      ``null``, so a stale id from an earlier load is not exposed
      (#3412, #3453);
    - a cold slot (``offline``, ``error``) reports its configured binding
      rather than the id its state record retained (#3439);
    - a loading slot (``pulling``, ``starting``, ``warming``) reports the
      in-flight id its state record carries — the model being pulled or
      warmed — not the binding, which is only persisted after the readiness
      wait (#3439, r4480727490).
    """
    if not cfg or not provider_requires_model(provider):
        return model_id
    if observed in _READY_STATES:
        return model_id
    binding = _model_default(cfg)
    if not binding:
        return None
    if observed in (SlotState.OFFLINE, SlotState.ERROR):
        return binding
    return model_id


@dataclass(frozen=True)
class _StoreUse:
    """How a slot's start touches the model store (#3987, #4174).

    ``kind`` is ``"editor"`` (the image editor), ``"flm"`` (an NPU slot over
    the FLM store) or ``None``. For an NPU slot, ``in_store`` says whether its
    FLM store lies below the model store, so that a move would carry it,
    ``mounted`` is the FLM store it mounts (its own ``[_paths].flm_models``
    first), and ``moved_away`` holds the facts when a change that never
    switched the setting moved that store (:func:`flm_store_moved_away`).
    ``events`` is :func:`~hal0.registry.model_store.store_change_events` as it
    stood when the facts were read: once it moves, a store change began or
    ended since, and the facts may miss how it ended (#4296).
    """

    kind: str | None
    in_store: bool = False
    moved_away: dict[str, str] | None = None
    mounted: str | None = None
    events: int = 0


#: How many times a load reads the FLM store facts before it gives up on a
#: read that no store change began or ended during (#4296).
_FLM_FACTS_READS = 3


def _flm_store_facts(cfg: Any) -> tuple[bool, dict[str, str] | None, str]:
    """``(in_store, moved_away, mounted)`` for :class:`_StoreUse`; reads files, so off the loop."""
    from hal0.providers.flm import slot_flm_store

    mounted = slot_flm_store(_cfg_to_dict(cfg))
    return flm_store_inside_model_store(mounted), flm_store_moved_away(mounted), mounted


class RegistryUnavailableError(Hal0Error):
    """The model registry could not be consulted (outage, not a miss).

    Raised by the model-cache check when the registry lookup fails for a
    reason other than "model not registered" — e.g. an unreadable registry
    directory.  Distinct from ``model.not_found`` (404): the model may well
    exist, we just cannot know right now, so 503 is the honest answer.
    Surfaced instead of silently treating the model as cached (which
    skipped PULLING and crash-looped the container on a missing file).
    """

    code = "model.registry_unavailable"
    status = 503


# ── Seeded slot catalogue + routing (P3-slots §1i: moved to slots/routing.py)
#
# SEEDED_SLOTS / NPU_SEEDED_SLOTS / SLOT_ALIASES / LoadedSlot now live in
# hal0.slots.routing (imported at module top); re-exported below so every
# existing ``from hal0.slots.manager import X`` caller keeps working
# unchanged (dispatcher._capability_resolve, api/__init__, omni_router,
# stacks/apply, tests/slots/test_loaded_slot.py, tests/omni_router/conftest.py).


# ── Tunables ─────────────────────────────────────────────────────────────────

# NOTE: fail-watch tunables (_FAIL_WATCH_INTERVAL_S, _FAIL_WATCH_LIVE_STATES,
# _HEALTH_FAIL_STRIKES, _WARMING_INACTIVE_STRIKES, _WARMING_STALE_AFTER_S)
# moved to hal0.slots.watchdog (P3-slots §1b-watchdog) — imported + re-exported below.
#
# NOTE: idle-monitor tunables (_IDLE_AFTER_S, _IDLE_MONITOR_INTERVAL_S,
# _EVICT_AFTER_S) and _PINNED_BY_DEFAULT moved to hal0.slots.reaper
# (P3-slots §1b) — imported + re-exported below.

# Crash-loop breaker (issue i4): a load() from ERROR is throttled with
# exponential backoff — min(base * 2**(failures-1), max) — and after
# _CRASH_LOOP_PARK_AFTER consecutive failures the slot is parked. A parked
# breaker HALF-OPENS once its cool-down elapses: one trial load rides the
# normal path (which clears systemd's start-limit latch before the start),
# success closes the breaker, failure re-parks it with a doubled cool-down
# up to _CRASH_LOOP_PARK_MAX_S. Operator actions (reset_load_failures)
# still short-circuit all of it.
_CRASH_LOOP_BASE_S = 5.0
_CRASH_LOOP_MAX_S = 300.0
_CRASH_LOOP_PARK_AFTER = 5
_CRASH_LOOP_PARK_MAX_S = 3600.0


def _is_comfyui_cfg(cfg: SlotConfig | dict[str, Any]) -> bool:
    """True for a ComfyUI slot, whose model is a catalog image model and not a registry entry."""
    return _cfg_provider(cfg) == "comfyui"


def _crash_loop_remaining_s(failures: int, last_failure: float) -> float:
    """Seconds until the breaker permits the next spawn attempt (0 = now).

    Below the park threshold: the i4 backoff curve. At or past it: the
    half-open cool-down, doubling per failed trial and capped at
    ``_CRASH_LOOP_PARK_MAX_S``.
    """
    if failures <= 0:
        return 0.0
    interval: float
    if failures >= _CRASH_LOOP_PARK_AFTER:
        interval = min(
            _CRASH_LOOP_MAX_S * (2 ** (failures - _CRASH_LOOP_PARK_AFTER)),
            _CRASH_LOOP_PARK_MAX_S,
        )
    else:
        interval = min(_CRASH_LOOP_BASE_S * (2 ** (failures - 1)), _CRASH_LOOP_MAX_S)
    return max(0.0, last_failure + interval - time.monotonic())


# slot.state event coalescing window: identical ERROR-edged transition
# pairs (error→starting / starting→error) within this window fold into
# one emitted event carrying the repeat count, so a flap can't flood the
# EventBus ring + durable activity journal.
_FLAP_COALESCE_WINDOW_S = 60.0

# #2442: a slot ADOPTED into WARMING (its unit was live but /health said
# "still loading" when adoption probed it) has no load in flight to carry it
# to READY, and the fail-watcher never probes /health during WARMING. A
# background poll probes /health this often and promotes the slot the moment
# its model server answers. It gives up after the WARMING staleness bound, at
# which point the fail-watcher's stale-WARMING reload is the backstop.
_ADOPTED_WARMING_POLL_INTERVAL_S: float = 5.0
_ADOPTED_WARMING_POLL_MAX_S: float = _WARMING_STALE_AFTER_S
# #4082: stamped on the record of a slot put into WARMING while its unit runs
# and only /health has not answered yet: an adoption, an engine systemd
# restarted (#4104), or a load whose readiness wait timed out (#3985).
# ``load()`` reads it to tell that slot from the residue of a load that never
# converged. The value lives in the watchdog, which stamps it too.
# What a caller is told to wait before retrying a load refused for such a slot:
# one beat of the promotion poll.
_ADOPTED_WARMING_RETRY_AFTER_S: int = int(_ADOPTED_WARMING_POLL_INTERVAL_S)
# How long load() may hold the slot lock asking such a slot's /health. The
# llama probe answers or fails inside 3 s and FLM's and ComfyUI's inside 5 s,
# but Halogen's liveness read waits up to 35 s; a hung engine must not make
# every request queue behind that. No answer in time is "not ready yet".
_ADOPTED_WARMING_PROBE_MAX_S: float = 5.0
#: #3985: stamped on the WARMING record of a load whose readiness wait gave up
#: before the engine answered, so before the readiness gates (the FLM inference
#: check, the halogen sentinel, the output-sanity probe) could run. ``/health``
#: alone is never enough to make such a slot READY: the adopted-WARMING poll and
#: ``load()`` run the gates first (:meth:`SlotManager._finish_timed_out_load`),
#: and adoption after an api restart keeps them owed. Like
#: ``_ADOPTED_WARMING_KEY``, any transition that does not set it again drops it.
_READY_WAIT_TIMED_OUT_KEY = "ready_wait_timed_out"


#: #4086: the identity of the unit start whose readiness gates passed, as
#: ``[InvocationID, ExecMainStartTimestampMonotonic]``. Stamped only where a
#: load's gates ran and passed in this process (:meth:`SlotManager._ready_gates`),
#: never by an adoption. An ERROR record is put back to READY on ``/health``
#: alone only while the unit's current start is that one.
_GATED_INVOCATION_KEY = "gated_invocation"
#: The record message of a timed-out load whose readiness gates could not run
#: because the slot's configuration could not be read (#3985).
_READY_WAIT_CONFIG_UNREADABLE_MESSAGE = (
    "model server answered, but the slot's configuration could not be read, so its "
    "readiness check did not run; the next load restarts the slot, and so does the "
    f"fail-watcher {_WARMING_STALE_AFTER_S:.0f} s from now if nothing asks"
)


def _ready_wait_timed_out_message(wait_s: float) -> str:
    """The record message of a load whose readiness wait of ``wait_s`` timed out (#3985).

    It names the one bound on that state: the fail-watcher restarts a slot that
    has been WARMING for ``_WARMING_STALE_AFTER_S`` without answering.
    """
    return (
        f"model server still loading after {wait_s:.0f} s; it was left running and the "
        "slot becomes ready once it answers and passes its readiness check. A server that "
        f"has not answered {_WARMING_STALE_AFTER_S:.0f} s from now is restarted, so a model "
        "that loads more slowly than that never comes up: move it to faster storage or use "
        "a smaller file"
    )


def _event(name: str, **fields: Any) -> str:
    """``name key=value ...`` for a log message that must name its slot.

    hal0-api's console handler prints the message and drops ``extra=``, so a
    line like ``slot.error`` reached the journal with no slot and no reason
    (#4082). The lifecycle lines that explain why an engine was stopped or
    left alone carry their fields in the message as well as in ``extra``.
    """
    return " ".join([name, *(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))])


# ── Hook protocols ───────────────────────────────────────────────────────────
#
# Slot loading optionally fans out to a model-pull step when the model file
# isn't on disk yet.  The pull engine itself lives in ``hal0.registry.pull``;
# the SlotManager only sees an injectable callable so it stays out of HF /
# I/O concerns.  ``PullRunner`` must raise on failure so ``load()`` can flip
# the slot to ERROR with a meaningful message.

PullRunner = Callable[[str], Awaitable[None]]
"""Async hook invoked while the slot is in PULLING.

Receives the resolved model id; must ``await`` until the model is on disk
and resolvable through :class:`hal0.registry.store.ModelRegistry`, or raise
on hard failure."""

ModelCacheCheck = Callable[[str], bool]
"""Sync predicate: True when ``model_id`` is already on disk + registered.

The default check consults :class:`ModelRegistry`; tests inject stubs to
force-trigger or skip the PULLING transition deterministically."""


def _spec_provider_or_none(cfg: Any) -> Any | None:
    """The slot's runtime provider (``None`` for the llama-server default).

    A provider that cannot be resolved is left to ``ContainerProvider.load_sync``,
    whose own error path reports it; advisory callers just see no provider.
    """
    from hal0.providers.container import _spec_provider_for

    try:
        return _spec_provider_for(_cfg_to_dict(cfg))
    except Exception:
        return None


def _launch_cfg(slot_cfg: Any, model_id: str | None) -> dict[str, Any]:
    """The slot config a load launches: ``model_id``, when set, overrides ``model.default``."""
    cfg = _cfg_to_dict(slot_cfg)
    if model_id:
        existing_model = cfg.get("model")
        base_model = existing_model if isinstance(existing_model, dict) else {}
        cfg = {**cfg, "model": {**base_model, "default": model_id}}
    return cfg


# ── Slot snapshot ────────────────────────────────────────────────────────────


class Slot:
    """Runtime handle for a single inference slot.

    Carries the slot name, current state, and any live metadata returned
    by the last health probe.  Immutable snapshot — SlotManager is the
    authoritative mutable source.
    """

    def __init__(
        self,
        name: str,
        state: SlotState = SlotState.OFFLINE,
        port: int = 0,
        model_id: str | None = None,
        backend: str | None = None,
        metadata: dict[str, Any] | None = None,
        last_used_at: float | None = None,
        slot_id: int | None = None,
    ) -> None:
        self.name = name
        # Stable opaque slot identity (rework §11.1). ``None`` until the
        # identity store (hal0.slots.identity.SlotIdentityStore) has assigned
        # one; surfaced additively in ``as_dict`` so the dashboard can key on
        # id (and treat rename as a pure relabel) while pre-§11.1 snapshots
        # still render unchanged.
        self.slot_id: int | None = slot_id
        self.state = state
        self.port = port
        self.model_id = model_id
        self.backend = backend
        self.metadata: dict[str, Any] = metadata or {}
        # Wall-clock epoch (seconds) of the most recent request served by
        # this slot. ``None`` when the slot hasn't served since hal0-api
        # started — surfaces on /api/slots so the dashboard can render the
        # "recently live within 1h" indicator (see ui/src/dash/slots.jsx
        # ``slotIndicator``). Persistence is intentionally process-local:
        # on restart the dashboard renders the slot as "loaded but stale"
        # (yellow) until the first request lands, which matches operator
        # intuition — we don't actually know if it was hit during downtime.
        self.last_used_at: float | None = last_used_at

    def as_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-safe dict for API responses."""
        out: dict[str, Any] = {
            "name": self.name,
            "state": self.state.value,
            "port": self.port,
            "model_id": self.model_id,
            "backend": self.backend,
            "metadata": self.metadata,
            "last_used_at": self.last_used_at,
        }
        # Additive: only present once an id has been assigned, so existing
        # consumers and exact-shape tests over the pre-§11.1 keys are
        # unaffected.
        if self.slot_id is not None:
            out["id"] = self.slot_id
        return out


# ── Manager ──────────────────────────────────────────────────────────────────


_SLOW_STOP_CONVERGED_MESSAGE = "stop took longer than the terminate budget; converged to offline (auto-reloads on next request)"


# Pause before the single re-probe of a halogen sentinel that hit a transport
# error or 5xx. Module-level so tests can zero it.
_HALOGEN_REPROBE_PAUSE_S = 3.0


def _meant_to_be_up(name: str, cfg: dict[str, Any]) -> bool:
    """True for a slot that should be up without a request (ADR-0063).

    The type's default slot (``default = true``, the anchor), a pinned slot
    (:func:`hal0.slots.reaper.is_pinned`, which covers the default-pinned
    anchor names) and a slot that boot-starts
    (:func:`hal0.slots.activation.autoload_enabled`). Only these are
    re-admitted in the background after an admission refusal.
    """
    return cfg.get("default") is True or _reaper_is_pinned(name, cfg) or autoload_enabled(cfg)


class _ReadmitWithdrawn(Exception):
    """A re-admission found the slot no longer wants one (#3502, ADR-0063).

    Raised inside ``SlotManager._load(readmit=True)`` before anything starts
    or is stamped, so the slot's state and breaker are left exactly as the
    operator or the last transition left them.
    """


_LAST_ERROR_MAX_CHARS = 300
"""Cap on the crash line carried in a ``slot.crash_looping`` envelope."""


class SlotManager:
    """Manages the lifecycle of all hal0 inference slots.

    Each public method corresponds to a CLI subcommand and an API route.
    All methods are async so they can be awaited from FastAPI route handlers
    and from the Typer CLI via asyncio.run().

    The state machine (hal0.slots.state) replaces the ad-hoc status strings
    in haloai's original.  Every state transition is:
      1. Validated against ``LEGAL_TRANSITIONS`` (illegal → IllegalSlotTransition).
      2. Persisted atomically to /var/lib/hal0/slots/<name>/state.json.
      3. Pushed onto in-memory async queues for any state_stream() subscribers.
    """

    # Class-level alias for module-level :data:`SEEDED_SLOTS`. Kept
    # spelt the same as v0.1.x so caller code (and the test
    # ``BUILTIN_SLOTS in SlotManager`` check) keeps working.
    # ``seeded_slots()`` is the source of truth — it composes
    # SEEDED_SLOTS with NPU_SEEDED_SLOTS when an FLM runtime is
    # present.
    BUILTIN_SLOTS: tuple[str, ...] = SEEDED_SLOTS

    #: Wall-clock bound on a container stop (#1224). ``systemctl stop`` against
    #: an already-``failed`` unit can block forever; past this we abandon the
    #: wait so the caller can converge instead of hanging. Class-level so a
    #: deployment (or a test) can retune it without touching every call site.
    #: The value lives in :mod:`hal0.slot_lifecycle_budget` so the clients of
    #: the blocking lifecycle endpoints derive their read timeout from the same
    #: number (#1832). Retune it THERE, not by overriding this attribute at
    #: runtime: the CLI and the MCP bridge are separate processes that read the
    #: module constant, so an instance-level override widens the server's wait
    #: without widening theirs and re-opens the timeout drift.
    _terminate_timeout_s: float = TERMINATE_TIMEOUT_S

    def __init__(
        self,
        *,
        pull_runner: PullRunner | None = None,
        model_cache_check: ModelCacheCheck | None = None,
        idle_after_s: float = _IDLE_AFTER_S,
        evict_after_s: float = _EVICT_AFTER_S,
        evict_pressure_mb: float = 8192.0,
        evict_pressure_pct: float | None = None,
        preload_evict_enabled: bool = True,
        preload_evict_headroom_mb: float = _DEFAULT_HEADROOM_MB,
        idle_monitor_interval_s: float = _IDLE_MONITOR_INTERVAL_S,
        event_bus: Any | None = None,
        upstreams_registry: Any | None = None,
        identity_store: Any | None = None,
        port_authority: Any | None = None,
        fabric_clock_guard: str = "refuse",
        port_dnat_auto_repair: bool = True,
    ) -> None:
        # Stable-id identity bridge + single port allocator (rework §11.1/§11.2).
        # Both are OPT-IN (default None): a bare ``SlotManager()`` — every unit
        # test — keeps the existing name-keyed, TOML-port behaviour untouched.
        # The API lifespan injects live stores (:class:`hal0.slots.identity.
        # SlotIdentityStore` + :class:`hal0.ports.authority.PortAuthority`) so
        # slots gain an opaque ``id``, ports flow through one authority, and
        # rename becomes a pure relabel. Every use below is guarded + best-
        # effort so an identity/DB hiccup can never break slot lifecycle.
        self._identity: Any | None = identity_store
        self._port_authority: Any | None = port_authority
        # Optional EventBus for footer/dashboard observability. Not part
        # of the slot state machine — purely a side-channel so the
        # dashboard footer can render transitions without polling. None
        # in CLI / unit-test contexts; wired by the FastAPI lifespan.
        self._event_bus = event_bus
        # Live UpstreamRegistry injected by the API lifespan so ContainerProvider
        # slots can auto-register/deregister kind="remote" entries at load/unload
        # time.  None in test contexts (container upstream wiring is skipped).
        self._upstreams_registry = upstreams_registry
        # ── internal id-keying (rework §11.1) ────────────────────────────
        # Every in-memory per-slot dict below is keyed by the slot's STABLE
        # integer handle, not its (mutable) name — so a rename is a pure
        # relabel that never re-keys a single cache. The handle is the durable
        # identity ``slot_id`` (the ``slot`` table's AUTOINCREMENT PK, always
        # >= 1) when an identity store is wired; otherwise a process-local
        # surrogate. Surrogates are NEGATIVE so they can never alias a real
        # slot_id: if a name is touched before its identity row exists (e.g.
        # ``reconcile_unconfigured_slots`` runs before ``fold_identity`` at
        # boot), the surrogate binds first and is transparently rebound to the
        # durable id — migrating every cache entry — the moment the row
        # appears (see :meth:`_bind_key`). ``_key`` is the single chokepoint;
        # ``_name_for_key`` is its reverse. Both maps live only in memory.
        self._name_to_key: dict[str, int] = {}
        self._key_to_name: dict[int, str] = {}
        self._local_key_seq: int = -1
        # Per-slot locks to prevent concurrent load/unload/restart races.
        self._locks: dict[int, asyncio.Lock] = {}
        # Parsed slot-TOML cache: canonical slot name → (mtime_ns, size,
        # parsed dict).  ``resolve_for_request`` calls ``iter_configs``
        # twice per routed request, which used to re-read + re-parse every
        # slot TOML from disk each time.  The cache is keyed on the file's
        # (st_mtime_ns, st_size) so external edits are picked up on the
        # next call (we still stat per read — the win is skipping the
        # parse, not the stat).  Same-process writers additionally
        # invalidate eagerly via :meth:`_invalidate_cfg_cache` so even a
        # coarse-mtime filesystem can't serve a stale parse after our own
        # write.  Callers receive deep copies — the cached dict is never
        # handed out for mutation.
        self._cfg_cache: dict[int, tuple[int, int, dict[str, Any]]] = {}
        self._cfg_inventory_complete = False
        # #2631: shadowed duplicate slot TOMLs already warned about.
        self._warned_duplicate_tomls: set[Path] = set()
        # In-memory copy of the latest state per slot (mirrors state.json).
        self._states: dict[int, SlotStateRecord] = {}
        # Crash-loop breaker (issue i4): consecutive load-failure count +
        # last-failure monotonic timestamp per slot. Incremented in load()'s
        # except branch, cleared on a healthy transition (READY/IDLE) and by
        # explicit operator actions (reset_load_failures).
        self._load_failures: dict[int, tuple[int, float]] = {}
        # slot.state flap coalescing: (slot key, "from→to") → (last emit
        # monotonic ts, suppressed count). Tuple-keyed, so deliberately NOT
        # in _KEY_DICTS_ATTR — a rename orphaning a coalesce record only
        # costs one extra emitted event.
        self._flap_emits: dict[tuple[int, str], tuple[float, int]] = {}
        # SSE subscribers: list of queues; one per active state_stream().
        self._subscribers: list[asyncio.Queue[SlotStateRecord]] = []
        # Idle-tracking — last request timestamp per slot.
        self._last_used: dict[int, float] = {}
        # Per-slot background tasks that poll the container unit's
        # is-active state and push a transition when it drops out from
        # underneath us. Keyed by slot name; only present while the
        # slot is in a live state. Owned here (not by SlotWatchdog) since
        # `_transition` needs to check/mutate it synchronously.
        self._fail_watchers: dict[int, asyncio.Task[None]] = {}
        # #2442: per-slot /health poll for slots ADOPTED into WARMING, and for
        # an engine systemd restarted (#4104) or a load whose readiness wait
        # timed out (#3985). Any later transition cancels it.
        self._adopt_promoters: dict[int, asyncio.Task[None]] = {}
        # #3985: the slots whose last ``_await_ready`` gave up waiting for
        # /health, with how long that wait was. Set and read inside one load,
        # under the slot lock.
        self._ready_wait_timeouts: dict[str, float] = {}
        # #3502 / ADR-0063: one in-flight re-admission per slot. The reaper
        # tick only schedules these, so a slow load never stalls its sweeps.
        self._readmit_tasks: dict[int, asyncio.Task[bool]] = {}
        # #4605 — the one background pass that brings meant-to-be-up slots back
        # after an api restart (:meth:`schedule_boot_restore`).
        self._boot_restore_task: asyncio.Task[tuple[str, ...]] | None = None
        # #2738 — background finishers for stops that outlived the budget.
        self._slow_stop_tasks: set[asyncio.Task[None]] = set()
        # Push-driven failure detector (P3-slots §1b-watchdog) — see watchdog.py.
        self._watchdog: SlotWatchdog = SlotWatchdog(self)
        # PULLING — optional model-pull hook + cache predicate.  When
        # ``pull_runner`` is unset, load() never enters PULLING (the model
        # is treated as already present, matching the legacy
        # offline→starting path).  See task #10 in PLAN.md.
        self._pull_runner: PullRunner | None = pull_runner
        self._model_cache_check: ModelCacheCheck = (
            model_cache_check or self._default_model_cache_check
        )
        # SERVING — per-slot in-flight request counter.  ``serving()`` is
        # an async context manager that flips READY/IDLE → SERVING on the
        # first concurrent entry and back to READY on the last exit.  A
        # single asyncio.Lock guards the counter to prevent toggle storms
        # when N concurrent requests arrive in the same tick.
        self._serving_count: dict[int, int] = {}
        self._serving_lock: asyncio.Lock = asyncio.Lock()
        # DR-2 — per-slot committed-dispatch tickets.  ``Dispatcher.forward``
        # takes a ticket synchronously right after the image-mode guard and
        # BEFORE its first await, closing the window where a request has
        # passed the guard but not yet entered ``serving()``.  ``in_flight_count``
        # sums tickets + serving so the GpuArbiter drain never unloads a slot
        # out from under a request that is already committed to dispatch.
        self._dispatch_tickets: dict[int, int] = {}
        # IDLE — background sweeper task that demotes READY→IDLE after
        # ``idle_after_s`` seconds of inactivity.  Started explicitly via
        # ``start_idle_monitor()`` (the API lifespan owns the lifecycle so
        # tests can inject shorter intervals).
        self._idle_after_s: float = idle_after_s
        # Hard-eviction TTL default (#902): a slot idle past its resolved
        # idle_timeout_s is unloaded, not just relabeled.  Per-slot TOML
        # idle_timeout_s overrides this global default.
        self._evict_after_s: float = evict_after_s
        # Pressure-eviction floor (#903): when host MemAvailable drops below
        # this value (MiB), every non-pinned resident slot is evicted in
        # priority order (lowest `priority` first, LRU within a tier — spec
        # 2026-08-02) until free RAM recovers.  0 disables pressure eviction.
        self._evict_pressure_mb: float = float(evict_pressure_mb)
        # §21.10 threshold_pct: when set, the pressure floor is instead
        # ``evict_pressure_pct`` percent of total GTT-aware capacity,
        # re-derived every sweep (total capacity can shift as the amdgpu
        # GTT pool grows/shrinks). None (default) keeps the absolute
        # ``evict_pressure_mb`` floor above — purely additive.
        self._evict_pressure_pct: float | None = evict_pressure_pct
        # Pre-load eviction (synchronous, at admission time — see
        # hal0.slots.preload_evict): before a load starts, free idle,
        # non-pinned resident slots (lowest `priority` first, LRU within a
        # tier) until the incoming model's estimated footprint + headroom
        # fits in projected free memory, instead of
        # waiting for the next pressure-sweep tick. `_preload_evict_enabled
        # = False` disables the gate entirely (reactive TTL/pressure
        # eviction still applies). `_admission_lock` serializes the
        # fit-decision across concurrently loading slots; each admitted-
        # but-not-yet-resident load reserves its estimated footprint in
        # `_preload_reserved_mb` (keyed by slot name) so a second
        # concurrent admission doesn't also conclude it fits against the
        # same stale free-memory snapshot.
        self._preload_evict_enabled: bool = preload_evict_enabled
        self._preload_evict_headroom_mb: float = float(preload_evict_headroom_mb)
        self._preload_reserved_mb: dict[str, float] = {}
        # Fabric-clock hazard policy (NPU + GPU together on Strix Halo; see
        # hal0.slots.fabric_clock_guard and [slots].fabric_clock_guard).
        # HAL0_FABRIC_CLOCK_GUARD overrides the configured policy per-process,
        # matching the env-override convention used across hal0 (e.g.
        # HAL0_CONTAINER_RUNTIME, HAL0_BIND_HOST).
        policy = (
            (os.environ.get("HAL0_FABRIC_CLOCK_GUARD") or fabric_clock_guard or "refuse")
            .strip()
            .lower()
        )
        self._fabric_clock_guard: str = policy if policy in ("refuse", "warn", "off") else "refuse"
        # [slots].port_dnat_auto_repair (#3724): may the watchdog and the
        # post-recreate recheck run a rate-limited `podman network reload --all`
        # for a missing DNAT rule? See hal0.slots.port_dnat.
        self._port_dnat_auto_repair: bool = bool(port_dnat_auto_repair)
        # Strong refs to in-flight post-recreate DNAT rechecks (fire-and-forget).
        self._dnat_rechecks: set[asyncio.Task[Any]] = set()
        # Cross-slot admission lock for the fabric-clock guard (review P1):
        # a slot's _guard_fabric_clock check and its publication as a live
        # counterpart (STARTING) are not atomic — without this lock, two
        # concurrent cold loads (one NPU, one GPU) can each see "no
        # counterpart yet" and both proceed. `_fabric_pending` holds slots
        # that passed the guard but have not yet reached a state visible to
        # `list()` (i.e. between the check and the STARTING transition);
        # `_guard_fabric_clock` treats pending entries as live counterparts
        # too, and callers must pop their own entry once the slot either
        # fails or becomes visible via `_transition(..., STARTING, ...)`.
        self._fabric_admission_lock: asyncio.Lock = asyncio.Lock()
        self._fabric_pending: dict[str, str] = {}
        # NPU per-op exclusion (#3666), the same shape as the fabric pair: an
        # FLM anchor and a per-op xdna slot each need the whole NPU. A slot
        # that passed ``_admit_npu`` but has not published STARTING yet sits
        # in ``_npu_pending`` under its role, so a concurrent opposite load
        # sees it (as ``pending``) instead of an OFFLINE slot. Released by
        # ``_release_npu_pending`` wherever ``_release_fabric_pending`` is.
        # Reservations are per call (``_npu_holds`` keeps each load's token):
        # two loads of one slot are both admitted, and the one that leaves
        # first must not drop the reservation the other still relies on.
        self._npu_admission_lock: asyncio.Lock = asyncio.Lock()
        self._npu_pending: dict[str, NpuRole] = {}
        self._npu_holds: dict[str, set[object]] = {}
        self._admission_lock: asyncio.Lock = asyncio.Lock()
        self._idle_monitor_interval_s: float = idle_monitor_interval_s
        # Idle/eviction background loop (P3-slots §1b) — SlotReaper owns its
        # own task handle; see reaper.py.
        self._reaper: SlotReaper = SlotReaper(self)
        # GpuArbiter (Phase D, spec §7) — constructed lazily on first
        # ``.arbiter`` access so CLI/test contexts that never touch image
        # mode pay nothing. See the ``arbiter`` property below.
        self._arbiter: GpuArbiter | None = None
        # Deep intent interface (REWORK.md §E) — the narrow inspect/apply/
        # delete/subscribe surface, constructed lazily on first ``.interface``
        # access. Additive: delegates to the wide surface above, never replaces
        # it. See the ``interface`` property below and hal0.slots.interface.
        self._interface: SlotInterface | None = None

    # ── helpers ──────────────────────────────────────────────────────────────

    def _register_container_upstream(self, slot_name: str, port: int) -> None:
        """Add a kind="slot" upstream for a container slot's loopback port.

        Idempotent via upsert — if the slot was already registered (e.g. a
        restart), the entry is refreshed with the current port.
        """
        if self._upstreams_registry is None:
            log.debug(
                "container.upstream_registry_unavailable",
                extra={"slot": slot_name},
            )
            return
        from hal0.upstreams.registry import Upstream

        upstream = Upstream(
            name=slot_name,
            kind="slot",
            url=f"http://127.0.0.1:{port}/v1",
            auth_style="none",
            warmup_strategy="none",
            advertise_models=True,
            slot_name=slot_name,  # marks this remote as container-backed (for dispatcher preflight)
        )
        self._upstreams_registry.upsert(upstream)
        log.info(
            "container.upstream_registered",
            extra={"slot": slot_name, "url": upstream.url},
        )

    def _deregister_container_upstream(self, slot_name: str) -> None:
        """Remove the kind="slot" upstream for a container slot."""
        if self._upstreams_registry is None:
            return
        removed = self._upstreams_registry.remove(slot_name)
        if removed:
            log.info("container.upstream_deregistered", extra={"slot": slot_name})

    async def reconcile_container_upstreams(self) -> list[str]:
        """Re-register upstreams for containers that outlived the process (#732).

        Per-slot ``kind="slot"`` upstreams exist only in the in-memory
        registry and die with the api process, while the podman containers
        (and their loaded models) survive a ``systemctl restart hal0-api``.
        Pre-fix, every restart left "ready" slots returning
        ``dispatch.no_route`` until an operator unload+load sweep.

        Called once from the api lifespan after startup. A slot is restored
        when its persisted state is dispatchable AND its unit is live
        (``is_active`` probe) — a stale state.json must never register a
        dead upstream. Trio shadows are skipped (no container of their own;
        the npu anchor serves them). Returns the restored slot names.
        """
        restored: list[str] = []
        if self._upstreams_registry is None:
            return restored
        try:
            cfgs = await self.iter_configs()
        except Exception as exc:
            log.warning("container.upstream_reconcile_failed", extra={"error": str(exc)})
            return restored
        from hal0.providers.container import container_provider

        for cfg in cfgs:
            name = str(cfg.get("name", ""))
            if not name or is_npu_trio_shadow(cfg):
                continue
            port = _cfg_port(cfg)
            if not port:
                continue
            try:
                # Probe by CONFIG, not name: the unit is keyed by the slot's
                # instance token (the durable id post-migration, #1417).
                active = await asyncio.get_event_loop().run_in_executor(
                    None, container_provider().is_active, cfg
                )
            except Exception:
                continue
            # A stale state.json must never register a dead upstream.
            if not active:
                continue
            state = self._current_state(name)
            if state in (SlotState.READY, SlotState.SERVING, SlotState.IDLE):
                # Already dispatchable — just restore the in-memory route.
                pass
            elif state in (SlotState.OFFLINE, SlotState.ERROR):
                # Inverse drift: the container survived the api restart (or
                # was started out-of-band) but state.json reads OFFLINE.
                # Pre-fix this slot was skipped, so it stayed unrouted AND
                # the dashboard reported it "offline" over a live, serving
                # container until a later /api/slots poll happened to adopt
                # it. Adopt it here so reconciliation is the single point
                # that heals the drift at startup.
                adopted = await self._maybe_adopt_running_slot(name, cfg)
                if adopted is None or adopted.state not in DISPATCHABLE_STATES:
                    # Nothing to adopt (e.g. no model configured) — leave it.
                    # Adopted into WARMING (#2442): not routable yet; the
                    # promotion poll registers the upstream once /health
                    # answers.
                    continue
            elif state is SlotState.WARMING and not self._lock(name).locked():
                # #2442: WARMING read back from state.json at startup. It was
                # loaded from disk by ``_current_state`` without a
                # ``_transition``, so no fail-watcher is armed and no load in
                # this process owns it (every load holds the slot lock for its
                # whole run) — nothing would ever move it again. Adopt it: a
                # ready server goes straight to READY, a still-loading one
                # re-enters WARMING with a watcher and the promotion poll.
                adopted = await self._maybe_adopt_running_slot(name, cfg)
                if adopted is None or adopted.state not in DISPATCHABLE_STATES:
                    continue
            else:
                # Transitional (pulling/starting/warming/unloading): a load
                # is already in flight and will register on completion.
                continue
            self._register_container_upstream(name, port)
            restored.append(name)
        if restored:
            log.info("container.upstreams_reconciled", extra={"slots": restored})
        return restored

    def _lock(self, name: str) -> asyncio.Lock:
        key = self._key(name)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    @staticmethod
    def _resolve_alias(name: str) -> str:
        """Map a back-compat alias to its canonical slot name.

        Aliases (``embed-rerank`` → ``rerank``) are
        accepted by every public method but never stored on disk and never
        returned by :meth:`list` or :meth:`iter_configs`.  Callers that
        want to know whether the name was remapped can compare
        ``_resolve_alias(name) != name``.

        A literal on-disk slot still named like an alias takes precedence
        over the alias redirect — e.g. a box upgraded from before the
        ``embed-rerank`` → ``rerank`` rename may still carry an orphaned
        ``embed-rerank.toml``. Applying the alias unconditionally would make
        every public method (including ``delete``) silently retarget that
        name onto ``rerank``, so a caller trying to clean up the orphan would
        instead delete the canonical slot (see the same policy documented at
        :func:`hal0.api.hal0_chat_slot_alias_map`). Checked via
        :func:`hal0.slots.layout.resolve_slot_stem`, the same cheap
        stem-first existence probe every other bilingual reader uses — it
        covers both the name-keyed (``<name>.toml``) and id-keyed
        (``<id>.toml`` with an embedded display name) on-disk layouts.
        """
        if name in SLOT_ALIASES and resolve_slot_stem(paths.slots_config_dir(), name) is not None:
            return name
        return SLOT_ALIASES.get(name, name)

    def _state_file(self, name: str) -> Path:
        return paths.slot_state_file(name)

    def _config_file(self, name: str) -> Path:
        return paths.slot_config_file(name)

    # ── bilingual (name-or-id) on-disk key resolution (P3-runtime-db) ─────────
    #
    # HARD INVARIANT: a name-keyed box resolves EXACTLY the name paths it does
    # today. Id-keying is purely additive — a slot is id-keyed only once its
    # identity row exists AND its ``<id>.toml`` is physically on disk (the M5
    # migration moved it). Until then every ``_for`` resolver falls straight
    # back to the name-keyed primitive above.

    def _slot_id_if_id_keyed(self, name: str) -> int | None:
        """The durable id IFF *name* is stored id-keyed (``<id>.toml`` exists).

        Non-minting (uses :meth:`_peek_key`, never fabricates a surrogate) and
        cache-first, so this is cheap on the hot state path. Returns None for a
        name-keyed slot — no identity store, no row, a negative surrogate, or a
        row whose ``<id>.toml`` has not been migrated onto disk yet — so the
        callers degrade to today's name paths with byte-identical behaviour.
        """
        sid = self._peek_key(self._resolve_alias(name))
        if sid is None or sid < 1:
            return None
        if paths.slot_config_file(str(sid)).exists():
            return sid
        return None

    def _config_file_for(self, name: str) -> Path:
        """Bilingual config path: ``<id>.toml`` when id-keyed, else ``<name>.toml``."""
        sid = self._slot_id_if_id_keyed(name)
        if sid is not None:
            return paths.slot_config_file(str(sid))
        return self._config_file(self._resolve_alias(name))

    def _state_file_for(self, name: str) -> Path:
        """Bilingual state path with a half-migrated fallback.

        Id-keyed (``<id>.toml`` present) → ``<id>/state.json`` when it exists;
        else the name-keyed ``<name>/state.json`` if THAT exists (the M5 window
        where the TOML moved but state.json did not — §3.3 roll-forward);
        else the id path as the durable write target. Name-keyed → ``<name>/
        state.json`` exactly as today.
        """
        canonical = self._resolve_alias(name)
        sid = self._slot_id_if_id_keyed(canonical)
        if sid is None:
            return self._state_file(canonical)
        id_state = paths.slot_state_file(sid)
        if id_state.exists():
            return id_state
        name_state = self._state_file(canonical)
        if name_state.exists():
            return name_state  # half-migrated: TOML id-keyed, state still name-keyed
        return id_state

    def _slot_name_from_id_toml(self, path: Path, slot_id: int) -> str | None:
        """Recover the display name embedded in an id-keyed TOML (never a digit).

        Reads ``[slot].name`` / top-level ``name``; falls back to the identity
        store's row for *slot_id*. Returns None (caller skips + logs) when no
        NON-digit name can be recovered — the guard that stops the whole bug:
        a digit filename must never masquerade as a slot name.
        """
        import tomllib as _tomllib

        raw: dict[str, Any] = {}
        try:
            with open(path, "rb") as f:
                raw = _tomllib.load(f)
        except (OSError, _tomllib.TOMLDecodeError) as exc:
            log.warning("slot.id_toml_unreadable", extra={"path": str(path), "error": str(exc)})
        name: Any = None
        slot_tbl = raw.get("slot")
        if isinstance(slot_tbl, dict):
            name = slot_tbl.get("name")
        if not name:
            name = raw.get("name")
        if not name and self._identity is not None:
            with contextlib.suppress(Exception):
                name = self._identity.get(slot_id).name
        if name and not str(name).isdigit():
            return str(name)
        return None

    def _iter_configured_slots(
        self, *, dropped: list[str] | None = None
    ) -> list[tuple[int | None, str, Path]]:
        """Enumerate configured slots as ``(slot_id | None, name, toml_path)``.

        Pass ``dropped`` to collect the stems of files this enumeration
        threw away before the caller ever saw them (an id-keyed TOML whose
        name can't be recovered). Callers that REPLACE derived state need
        that: an omission here is indistinguishable from a deletion, and
        :meth:`iter_configs_detailed` folds it into its skip report.

        THE single bilingual chokepoint that replaced the three glob-stem-as-
        name sites (``list_slots`` / ``_all_configured_slot_names`` /
        ``reconcile_unconfigured_slots``). A digit stem (``143.toml``) is an
        id-keyed slot: the id comes from the stem, the NAME is recovered from
        the file's embedded ``name`` (or the identity row) — NEVER the digit. A
        name stem (``brain.toml``) is name-keyed: the name is the stem and the
        id is a best-effort identity lookup (None until folded).

        GUARD: the returned ``name`` is asserted non-digit — that assertion is
        the whole bug's tripwire. A digit-stemmed file whose name cannot be
        recovered is skipped (logged), never surfaced under a bogus name.
        """
        cfg_dir = paths.slots_config_dir()
        if not cfg_dir.exists():
            return []
        out: list[tuple[int | None, str, Path]] = []
        # #2542: two files claiming one name are one slot with two configs.
        # Keep the winning file, warn about the rest, skip them.
        shadowed = shadowed_slot_files(cfg_dir)
        for p in sorted(cfg_dir.glob("*.toml")):
            if p.name.startswith("."):
                continue
            stem = p.stem
            if p in shadowed:
                # #2631: the winning file was read in full, so this is not a
                # lost slot and must NOT go in ``dropped`` (that would mark
                # every /v1/models fetch partial). Warn once per path per
                # process; enumeration runs on every /api/slots poll.
                if p not in self._warned_duplicate_tomls:
                    self._warned_duplicate_tomls.add(p)
                    log.warning(
                        "slot.duplicate_toml",
                        extra={"skipped": str(p), "kept": str(shadowed[p])},
                    )
                continue
            if is_id_stem(stem):
                sid = int(stem)
                name = self._slot_name_from_id_toml(p, sid)
                if name is None:
                    log.warning("slot.id_toml_no_name", extra={"path": str(p), "id": sid})
                    if dropped is not None:
                        dropped.append(stem)
                    continue
                assert not name.isdigit(), f"enumerator leaked a digit name for {p}"
                out.append((sid, name, p))
            else:
                name = stem
                peeked = self._peek_key(name)
                sid_opt = peeked if (peeked is not None and peeked >= 1) else None
                assert not name.isdigit(), f"enumerator leaked a digit name for {p}"
                out.append((sid_opt, name, p))
        return out

    def _all_configured_slot_names(self) -> list[str]:
        """Enumerate configured slot NAMES (bilingual, digit-stems resolved).

        Delegates to :meth:`_iter_configured_slots` so an id-keyed ``143.toml``
        surfaces as its embedded display name (``"flm"``), never the digit —
        the fix for the reconcile/fold split-brain. On a name-keyed box this is
        the same sorted list of stems as before.
        """
        return [name for (_sid, name, _path) in self._iter_configured_slots()]

    # ── internal id-keying chokepoint (rework §11.1) ─────────────────────────
    #
    # Every per-slot in-memory dict (_states/_locks/_last_used/_cfg_cache/
    # _fail_watchers/_serving_count/_dispatch_tickets) is keyed by the integer
    # handle these return, NOT by name. ``_key`` is cache-first (a pure dict
    # lookup on the hot dispatch path — no DB round-trip); the durable identity
    # ``slot_id`` is resolved only on the cold first-touch of a name. See the
    # __init__ note on why surrogates are negative.

    _KEY_DICTS_ATTR = (
        "_states",
        "_locks",
        "_last_used",
        "_cfg_cache",
        "_fail_watchers",
        "_adopt_promoters",
        "_readmit_tasks",
        "_serving_count",
        "_dispatch_tickets",
        "_load_failures",
    )

    def _bind_key(self, name: str, key: int) -> None:
        """Bind *name* → *key*, rebinding every cache when the key changes.

        Called from the identity-fold / create / rename paths with the durable
        ``slot_id``. If *name* was previously bound to a (negative) surrogate,
        every in-memory dict entry is migrated surrogate → durable id so
        nothing touched before the identity row existed is orphaned.
        """
        canonical = self._resolve_alias(name)
        prev = self._name_to_key.get(canonical)
        if prev is not None and prev != key:
            for attr in self._KEY_DICTS_ATTR:
                d = getattr(self, attr)
                if prev in d:
                    d[key] = d.pop(prev)
            self._key_to_name.pop(prev, None)
        self._name_to_key[canonical] = key
        self._key_to_name[key] = canonical

    def _key(self, name: str) -> int:
        """Resolve a slot name to its stable integer cache handle.

        Cache-first (hot path is a single dict lookup). On the first touch of a
        name we resolve the durable ``slot_id`` from the identity store when one
        is wired, else mint a process-local negative surrogate. The binding is
        memoised for the process lifetime; :meth:`rename` moves it, and
        :meth:`_bind_key` rebinds a surrogate to the durable id once the row
        appears.
        """
        canonical = self._resolve_alias(name)
        cached = self._name_to_key.get(canonical)
        if cached is not None:
            return cached
        if self._identity is not None:
            row = self._identity_row(canonical)
            if row is not None:
                self._name_to_key[canonical] = int(row.id)
                self._key_to_name[int(row.id)] = canonical
                return int(row.id)
        surrogate = self._local_key_seq
        self._local_key_seq -= 1
        self._name_to_key[canonical] = surrogate
        self._key_to_name[surrogate] = canonical
        return surrogate

    def _peek_key(self, name: str) -> int | None:
        """Non-minting key lookup: the current handle for *name*, or ``None``.

        Used by existence checks / cache invalidation that must not fabricate a
        surrogate for a slot that may not exist.
        """
        canonical = self._resolve_alias(name)
        cached = self._name_to_key.get(canonical)
        if cached is not None:
            return cached
        if self._identity is not None:
            row = self._identity_row(canonical)
            if row is not None:
                return int(row.id)
        return None

    def _name_for_key(self, key: int) -> str:
        """Reverse of :meth:`_key`: the current canonical name for a handle."""
        return self._key_to_name.get(key, "")

    def _forget_key(self, name: str) -> None:
        """Drop the name↔handle binding (delete path)."""
        canonical = self._resolve_alias(name)
        key = self._name_to_key.pop(canonical, None)
        if key is not None:
            self._key_to_name.pop(key, None)

    # ── slot-id identity + port authority bridge (rework §11.1/§11.2) ────────
    #
    # All best-effort + guarded: when no store is injected (unit tests) these
    # are no-ops and the existing name-keyed/TOML-port paths run unchanged.

    def _derive_identity_fields(
        self, name: str, cfg: dict[str, Any]
    ) -> tuple[str, str, str | None, bool]:
        """(slot_type, device, coresident_group, is_seed) from a slot cfg."""
        slot_type = str(cfg.get("type") or "llm")
        device = str(cfg.get("device") or "")
        # device=npu slots co-reside in one FLM process and share its port —
        # same derivation as the harvester's coresident marker (hal0.ports).
        # An xdna slot runs its own llama-server on its own port (ADR-0057).
        coresident_group = _FLM_TRIO_GROUP if device == "npu" and not is_xdna_slot(cfg) else None
        try:
            is_seed = name in self.seeded_slots()
        except Exception:
            is_seed = False
        return slot_type, device, coresident_group, is_seed

    def _identity_row(self, name: str) -> Any | None:
        """Best-effort identity row for *name*, or None (no store / miss)."""
        if self._identity is None:
            return None
        try:
            return self._identity.get_by_name(self._resolve_alias(name))
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("slot.identity_lookup_failed", extra={"slot": name, "error": str(exc)})
            return None

    def _ensure_identity(self, name: str, cfg: dict[str, Any]) -> Any | None:
        """Get-or-create the identity row for *name* (the on-demand fold).

        On success, binds the name to its durable ``slot_id`` (rebinding any
        surrogate the caches were keyed under before the row existed).
        """
        if self._identity is None:
            return None
        canonical = self._resolve_alias(name)
        row: Any | None = None
        try:
            row = self._identity.get_by_name(canonical)
            if row is None:
                st, dev, grp, seed = self._derive_identity_fields(canonical, cfg)
                row = self._identity.create(
                    name=canonical,
                    slot_type=st,
                    device=dev,
                    coresident_group=grp,
                    is_seed=seed,
                )
        except Exception as exc:
            # A UNIQUE(name) race resolves to the existing row; anything else
            # is logged and degrades to "no id" (slot_id stays None).
            row = None
            with contextlib.suppress(Exception):
                row = self._identity.get_by_name(canonical)
            if row is None:
                log.warning(
                    "slot.identity_ensure_failed",
                    extra={"slot": canonical, "error": str(exc)},
                )
        if row is not None:
            self._bind_key(canonical, int(row.id))
        return row

    def _xdna_in_flm_port_group(self, name: str, cfg: Any) -> bool:
        """True when ``cfg`` is an xdna slot whose stored identity row is in FLM's group.

        Only a slot made xdna before ADR-0057's launch fix can be here: its row
        was stamped ``npu-flm-trio``, so the port authority shares FLM's port
        with it. hal0 does not migrate that claim; the write and the load
        refuse (:meth:`_refuse_xdna_in_flm_port_group`) and the fix is to delete
        and recreate the slot. Never raises; no identity store reads as False.
        """
        if self._identity is None or not is_xdna_slot(_cfg_to_dict(cfg)):
            return False
        try:
            row = self._identity.get_by_name(self._resolve_alias(name))
        except Exception:
            return False
        return row is not None and getattr(row, "coresident_group", None) == _FLM_TRIO_GROUP

    def _refuse_xdna_in_flm_port_group(self, name: str, cfg: Any) -> None:
        """Raise :class:`XdnaInFlmPortGroup` for :meth:`_xdna_in_flm_port_group`."""
        if self._xdna_in_flm_port_group(name, cfg):
            raise XdnaInFlmPortGroup(
                f"slot {name!r} is registered in the FLM trio's shared port group, "
                "so as an xdna slot it would launch on FLM's port; delete the slot "
                "and create a new xdna slot, which gets a port of its own",
                details={"slot": name, "coresident_group": _FLM_TRIO_GROUP},
            )

    def _stamp_id(self, slot: Slot) -> Slot:
        """Populate ``slot.slot_id`` from the identity store, best-effort."""
        if self._identity is not None and slot.slot_id is None:
            row = self._identity_row(slot.name)
            if row is not None:
                slot.slot_id = row.id
                # Keep the in-memory handle bound to the durable id (rebinds a
                # pre-fold surrogate) — the get_by_name read already happened.
                self._bind_key(slot.name, int(row.id))
        return slot

    def identity_names(self) -> set[str]:
        """Every display name the identity store currently knows (empty if none).

        The seed guard's "already known" signal (P3-runtime-db inc3): a slot
        migrated to id-keying has NO ``<name>.toml`` on disk, so the static
        seeder can no longer rely on the file's presence to skip re-copying it.
        Threading these names in lets ``seed_static_slots`` skip a slot the
        identity store already tracks — closing the seed split-brain (a fresh
        ``brain.toml`` re-materialising beside the migrated ``143.toml``). No
        store wired (bare manager / tests) or a read hiccup → empty set, so the
        seeder falls back to its pre-existing file-existence check unchanged.
        """
        if self._identity is None:
            return set()
        try:
            return {r.name for r in self._identity.list_all()}
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("slot.identity_names_failed", extra={"error": str(exc)})
            return set()

    def slot_id_to_name(self, slot_id: int) -> str:
        """Resolve an opaque slot id to its current name (raises SlotNotFound)."""
        if self._identity is None:
            raise SlotNotFound(
                "slot id lookup unavailable (no identity store)",
                details={"id": slot_id},
            )
        try:
            return self._identity.get(slot_id).name
        except Exception as exc:
            raise SlotNotFound(
                f"no slot with id={slot_id}",
                details={"id": slot_id},
            ) from exc

    async def fold_identity(self) -> int:
        """One-shot boot fold: ensure an identity row + a seeded port_claim for
        every configured slot (rework §3.1/§3.2, non-destructive variant).

        Idempotent + additive: it populates the ``slot`` table and stamps the
        ``port_claim`` authority from each slot's current TOML ``port`` without
        renaming any on-disk artefact or systemd unit (the destructive file/
        unit id-migration is deferred — see the handback). A TOML port already
        live-claimed by another slot (the documented duplicate-8081 bug) is
        logged and left for the operator, never auto-reassigned.

        Returns the number of identity rows present after the fold.
        """
        if self._identity is None:
            return 0
        count = 0
        configured_names = {name for _sid, name, _path in self._iter_configured_slots()}
        for row in self._identity.list_all():
            if row.name not in configured_names and self._port_authority is not None:
                self._port_authority.release(row.id)
        # Iterate (slot_id, name) pairs via the bilingual enumerator. An
        # id-keyed slot already owns an identity row, so ``_ensure_identity``
        # get-or-creates by its REAL name and no-ops — the digit stem never
        # reaches the store, so a bogus digit-named identity row can never be
        # minted (the split-brain this lane closes).
        for _sid, name, _path in self._iter_configured_slots():
            try:
                cfg = await self._load_slot_config(name)
            except SlotConfigError:
                continue
            row = self._ensure_identity(name, cfg)
            if row is None:
                continue
            count += 1
            if self._xdna_in_flm_port_group(name, cfg):
                # Changes nothing (no claim, TOML or group): the load refuses
                # with the same error, and the operator recreates the slot.
                log.error(
                    "slot.xdna_in_flm_port_group",
                    extra={
                        "slot": name,
                        "hint": "delete this slot and create a new xdna slot",
                    },
                )
                continue
            if self._port_authority is None:
                continue
            port = _cfg_port(cfg)
            if not port:
                continue
            try:
                if self._port_authority.held_by(row.id) is not None:
                    continue
                _, _, grp, _ = self._derive_identity_fields(name, cfg)
                # include_listeners=False: the slot's own server socket must
                # not block seeding its own claim.
                # A coresident trio may share a port only with the claim that
                # already carries its group; a different group still conflicts.
                holder = next(
                    (claim for claim in self._port_authority.claims() if claim.port == port),
                    None,
                )
                holder_group = holder.coresident_group if holder is not None else None
                if not self._port_authority.is_free(port, include_listeners=False) and not (
                    grp is not None and holder_group == grp
                ):
                    log.warning(
                        "slot.port_seed_conflict",
                        extra={"slot": name, "port": port},
                    )
                    continue
                self._port_authority.acquire(
                    row.id,
                    preferred=port,
                    coresident_group=grp,
                    owner_label=f"slot:{name}",
                    include_listeners=False,
                )
            except Exception as exc:
                log.warning(
                    "slot.port_seed_failed",
                    extra={"slot": name, "port": port, "error": str(exc)},
                )
        log.info("slot.identity_folded", extra={"rows": count})
        return count

    async def rename(self, slot_name: str, new_name: str) -> Slot:
        """Rename a slot's display label (rework §11.1).

        The identity ``id`` is stable, so the label change itself is a pure
        ``UPDATE`` — but until the destructive id-keyed file/unit migration
        lands, the on-disk TOML + state.json are still name-keyed, so this
        also moves those two artefacts and re-keys the in-memory caches. To
        avoid orphaning a live ``hal0-slot@<oldname>`` unit, rename is refused
        unless the slot is OFFLINE.

        If ``slot_name`` is a static seed (:data:`hal0.install.static_seeds.
        STATIC_SEED_SLOTS`), the vacated name is tombstoned so the boot-time
        seeding pass does not resurrect a duplicate under the old label
        (#1651); renaming into a tombstoned ``new_name`` clears it, mirroring
        :meth:`create`.
        """
        if self._identity is None:
            raise SlotConfigError(
                "rename requires the identity store (not wired in this context)",
                details={"slot": slot_name},
            )
        if not isinstance(new_name, str) or not new_name.strip():
            raise SlotConfigError("new name must be a non-empty string")
        new_name = new_name.strip()
        if not is_valid_slot_name(new_name):
            raise SlotConfigError(
                f"slot name {new_name!r} is not allowed: use {SLOT_NAME_RULE}",
                details={"slot": new_name},
                code="slot.invalid_name",
            )
        canonical = self._resolve_alias(slot_name)
        self._ensure_known(canonical)
        if canonical == new_name:
            return await self.status(canonical)
        if self._current_state(canonical) != SlotState.OFFLINE:
            raise SlotConfigError(
                f"slot {canonical!r} must be offline to rename "
                "(unload it first — the systemd unit is still name-keyed)",
                details={"slot": canonical, "state": self._current_state(canonical).value},
            )
        cfg = await self._maybe_load_config(canonical)
        row = self._ensure_identity(canonical, cfg or {"name": canonical})
        if row is None:
            raise SlotConfigError(
                f"could not resolve identity for slot {canonical!r}",
                details={"slot": canonical},
            )
        async with self._lock(canonical):
            with slot_write_lock():
                # 1. The label move (raises SlotAlreadyExists on a name clash).
                from hal0.slots.identity import SlotAlreadyExists

                try:
                    self._identity.rename(row.id, new_name)
                except SlotAlreadyExists as exc:
                    raise SlotConfigError(
                        f"slot name {new_name!r} already exists",
                        details={"slot": new_name},
                    ) from exc
                key = int(row.id)
                # Bilingual: an id-keyed slot's TOML + state.json are addressed
                # by the STABLE id, so a rename never moves a file — it only
                # rewrites the embedded display ``name`` in place. A name-keyed
                # slot still moves <oldname>.* → <newname>.* as before.
                id_toml = paths.slot_config_file(str(row.id))
                id_keyed = id_toml.exists()
                # 2. TOML: rewrite the name field (in place for id-keyed, moved
                #    for name-keyed).
                if id_keyed:
                    cfg_dict = _cfg_to_dict(cfg) if cfg else {"name": new_name, "id": key}
                    cfg_dict["name"] = new_name
                    cfg_dict["id"] = key
                    write_slot_toml(id_toml, cfg_dict)
                else:
                    old_cfg_path = self._config_file(canonical)
                    new_cfg_path = self._config_file(new_name)
                    if old_cfg_path.exists():
                        cfg_dict = _cfg_to_dict(cfg) if cfg else {"name": new_name}
                        cfg_dict["name"] = new_name
                        write_slot_toml(new_cfg_path, cfg_dict)
                        if new_cfg_path != old_cfg_path:
                            with contextlib.suppress(FileNotFoundError):
                                old_cfg_path.unlink()
                # 3. State: rewrite the persisted name. The in-memory caches are
                #    keyed by the stable id (``row.id``), so only the record's
                #    display ``name`` moves — the dict entry stays under the
                #    same handle. Id-keyed → rewrite <id>/state.json in place;
                #    name-keyed → move <oldname>/state.json → <newname>/.
                if id_keyed:
                    old_state = new_state = paths.slot_state_file(row.id)
                else:
                    old_state = self._state_file(canonical)
                    new_state = self._state_file(new_name)
                rec = self._states.get(key) or read_state(old_state)
                if rec is not None:
                    moved = SlotStateRecord(
                        name=new_name,
                        state=rec.state,
                        model_id=rec.model_id,
                        port=rec.port,
                        updated_at=time.time(),
                        message=rec.message,
                        extra=dict(rec.extra),
                    )
                    write_state_atomic(new_state, moved)
                    self._states[key] = moved
                    if new_state != old_state:
                        with contextlib.suppress(FileNotFoundError):
                            old_state.unlink()
                # 4. Repoint the name↔handle map at the new label. The id-keyed
                #    caches (_states/_last_used/_cfg_cache/…) need NO re-keying —
                #    the whole point of id-keying is that rename is a relabel.
                self._name_to_key.pop(canonical, None)
                self._bind_key(new_name, key)
                self._cfg_cache.pop(key, None)
                # 5. Seed-tombstone bookkeeping (#1651). Renaming a static seed
                #    vacates `canonical` — without a tombstone the boot-time
                #    seeding pass (hal0.install.static_seeds.seed_static_slots)
                #    sees that name as neither known (identity now carries
                #    `new_name`) nor on disk (id-keyed slots carry no
                #    <name>.toml) and re-materialises a fresh seed under the
                #    OLD name, duplicating the slot. Mirror delete()'s
                #    tombstone write. Renaming INTO a tombstoned name must
                #    also clear it — mirrors create() — or the stale
                #    tombstone blocks that name from ever being seeded again
                #    even though a live slot now legitimately owns it.
                from hal0.install.static_seeds import (
                    STATIC_SEED_SLOTS,
                    add_seed_tombstone,
                    clear_seed_tombstone,
                )

                if canonical in STATIC_SEED_SLOTS:
                    add_seed_tombstone(canonical)
                clear_seed_tombstone(new_name)
        return await self.status(new_name)

    def _ensure_known(self, name: str) -> None:
        """Raise SlotNotFound if no config and no state for this slot."""
        peeked = self._peek_key(name)
        if peeked is not None and peeked in self._states:
            return
        if self._config_file_for(name).exists():
            return
        # Check state.json as a final fallback (slot may have been create()'d
        # in-memory only during tests).
        if self._state_file_for(name).exists():
            return
        raise SlotNotFound(
            f"slot {name!r} is not configured",
            details={"slot": name},
        )

    # ── public readiness interface (issue #696) ─────────────────────────────

    #: States in which a slot is safe to dispatch inference requests to.
    #: Single source of truth per #696 / DR-8 — aliases the one canonical set
    #: in ``hal0.slots.state`` so this class never re-declares the literal.
    #: Sync read so call sites in the hot dispatch path pay zero await overhead.
    _DISPATCHABLE_STATES: frozenset[SlotState] = DISPATCHABLE_STATES

    def state(self, name: str) -> SlotState:
        """Return the current :class:`SlotState` for *name*.

        Locked public interface (issue #696):
          - Cache-first: returns the in-memory record when present.
          - State.json fallback: reads ``/var/lib/hal0/slots/<name>/state.json``
            on a cache miss and populates the cache.
          - OFFLINE default: unknown slot → ``SlotState.OFFLINE``, never raises.

        Synchronous by design — the dispatch hot path (router.py) reads
        state without awaiting; async callers can call it directly.

        Resolves back-compat aliases transparently (e.g. ``primary`` →
        ``chat``) so callers never need to pre-resolve.
        """
        return self._current_state(self._resolve_alias(name))

    def loaded_model_id(self, name: str) -> str:
        """The registry id of the model *name* has loaded, or ``""``.

        Read from the slot's own state record, so it is what the slot serves
        and not what a request asked for. Empty for an unknown slot, a slot
        outside the dispatchable ready-set, or a record with no model. Never
        raises; synchronous like :meth:`state`.
        """
        key = self._resolve_alias(name)
        if self._current_state(key) not in DISPATCHABLE_STATES:
            return ""
        rec = self._states.get(self._key(key))
        return (rec.model_id or "").strip() if rec is not None else ""

    def is_ready_for_dispatch(self, name: str) -> bool:
        """Return ``True`` when *name* is in the dispatchable ready-set.

        Ready set (issue #696): ``READY | SERVING | IDLE``.

        This is the single authoritative implementation — all three
        previously-duplicated inline checks in ``dispatcher/router.py``
        and ``dispatcher/flm_trio.py`` delegate here.  A future state
        addition that is NOT dispatchable will be caught automatically
        by the ``test_is_ready_for_dispatch_parametrized`` test.
        """
        return self.state(name) in self._DISPATCHABLE_STATES

    def error_detail(self, name: str) -> dict[str, Any] | None:
        """The ERROR record's evidence for *name*, or ``None`` when it is not in ERROR.

        Synchronous, for the dispatch path (#3502): a request that capability
        routing lands on a slot with no upstream says WHY when the slot is
        broken — ``state``, ``load_error`` (the record's message) and, when
        the failure carried one, ``error_reason``.
        """
        resolved = self._resolve_alias(name)
        if self._current_state(resolved) != SlotState.ERROR:
            return None
        rec = self._states.get(self._key(resolved))
        detail: dict[str, Any] = {
            "state": SlotState.ERROR.value,
            "load_error": rec.message if rec is not None else "",
        }
        reason = rec.extra.get("error_reason") if rec is not None else None
        if reason:
            detail["error_reason"] = reason
        return detail

    def is_busy(self, name: str) -> bool:
        """Return ``True`` while a load, unload, restart or swap holds *name*'s lock.

        Each of those holds the slot's lock for its whole run, so a slot in
        PULLING, STARTING or WARMING that is not busy is the residue of a load
        that ended without converging (#1791), not a load still in progress. The
        GPU arbiter waits for a busy slot's load before it unloads it (#3056).
        Never creates a lock.
        """
        lock = self._locks.get(self._key(self._resolve_alias(name)))
        return lock is not None and lock.locked()

    # ── state machine ────────────────────────────────────────────────────────

    def _current_state(self, name: str) -> SlotState:
        key = self._key(name)
        rec = self._states.get(key)
        if rec is None:
            # Try disk (bilingual: <id>/state.json when id-keyed, else name).
            rec = read_state(self._state_file_for(name))
            if rec is None:
                return SlotState.OFFLINE
            self._states[key] = rec
        return rec.state

    async def _transition(
        self,
        name: str,
        to_state: SlotState,
        *,
        model_id: str | None = None,
        port: int = 0,
        message: str = "",
        extra: dict[str, Any] | None = None,
        force: bool = False,
    ) -> SlotStateRecord:
        """Move a slot from its current state to ``to_state``.

        Raises IllegalSlotTransition if the transition is not in
        LEGAL_TRANSITIONS (unless ``force=True``, reserved for error
        recovery paths that need to drop straight to OFFLINE).
        """
        current = self._current_state(name)
        if current == to_state:
            # Idempotent — refresh metadata only.
            pass
        elif not force and not is_transition_legal(current, to_state):
            raise IllegalSlotTransition(
                f"slot {name!r}: illegal transition {current} → {to_state}",
                details={"slot": name, "from": current.value, "to": to_state.value},
            )

        key = self._key(name)
        prior = self._states.get(key)
        # Carry prior extras forward (backend / provider stamped at create
        # time should survive starting→warming→ready transitions). Caller-
        # supplied keys override, missing keys inherit.
        carried_extra: dict[str, Any] = dict(prior.extra) if prior else {}
        if extra:
            carried_extra.update(extra)
        if not (extra and extra.get(_ADOPTED_WARMING_KEY)):
            # #4082: the mark belongs to the one WARMING that adoption stamped.
            # ``adopted`` itself is carried for the life of the record, so it
            # cannot tell an adopted WARMING from a later load that timed out.
            carried_extra.pop(_ADOPTED_WARMING_KEY, None)
        if not (extra and extra.get(_READY_WAIT_TIMED_OUT_KEY)):
            # #3985: same lifetime. An unload, a failed load, a promotion or a
            # new load's own transitions all drop it, so it can never outlive
            # the WARMING of the load that timed out.
            carried_extra.pop(_READY_WAIT_TIMED_OUT_KEY, None)
        if not (extra and extra.get("stall_ceiling")):
            # #3282: the stall-ceiling mark belongs to the one ERROR that
            # stamped it; any other transition (leaving ERROR, or a different
            # ERROR) retires it.
            carried_extra.pop("stall_ceiling", None)
        if not (extra and extra.get("error_reason")):
            # #3724: a port_dnat_* reason belongs to the one ERROR that stamped
            # it, like stall_ceiling above.
            carried_extra.pop("error_reason", None)
            carried_extra.pop("dnat_port", None)
        if not (extra and extra.get("slow_stop")):
            # #2738: the slow-stop mark belongs to the one ERROR that stamped
            # it; any other transition (including a different ERROR) retires it.
            carried_extra.pop("slow_stop", None)
        if to_state in (SlotState.OFFLINE, SlotState.PULLING, SlotState.STARTING) and not (
            extra and extra.get(_GATED_INVOCATION_KEY)
        ):
            # #4086: the identity belongs to the start whose gates passed; the
            # unit going down or a new load's start retires it.
            carried_extra.pop(_GATED_INVOCATION_KEY, None)
        if not carried_extra.get("gtt_leak_warning") or to_state == SlotState.OFFLINE:
            # The GTT-leak suspicion belongs to one load attempt: an empty value
            # (this load found none) or the slot going down retires it.
            carried_extra.pop("gtt_leak_warning", None)
        if not carried_extra.get("fabric_clock_warning") or to_state == SlotState.OFFLINE:
            # Same lifetime as gtt_leak_warning: one load attempt's warning.
            carried_extra.pop("fabric_clock_warning", None)
        if to_state == SlotState.OFFLINE:
            # #3666: the drift-converge NPU refusal describes the unit that kept
            # serving; once it is down the next load re-runs admission.
            carried_extra.pop("npu_conflict_warning", None)
        if to_state in (SlotState.READY, SlotState.IDLE):
            # Converged healthy — clear the crash-loop breaker and its
            # carried extras. Covers load() success AND out-of-band
            # recovery (adoption), so a healthy slot can never stay
            # refused as "parked".
            self._load_failures.pop(key, None)
            carried_extra.pop("parked", None)
            carried_extra.pop("load_failures", None)
            # …and the GTT-leak suspicion: it explains a load that might hang,
            # and this one came up.
            carried_extra.pop("gtt_leak_warning", None)
            # …and the fabric-clock warning, for the same reason.
            carried_extra.pop("fabric_clock_warning", None)
            # …and the crash-line evidence: it explains the failures the
            # breaker counted, so it retires with them.
            carried_extra.pop("last_crash_line", None)
            carried_extra.pop("last_crash_line_at", None)
            # …and the output-sanity verdict (#1922). Reaching READY/IDLE means
            # a load ran the gate and the model answered (or the operator
            # switched the gate off for this slot) — the one piece of evidence
            # that retires a FAIL. Adoption can never clear it by accident: a
            # slot carrying the mark is refused before it gets this far.
            from hal0.slots.output_sanity import SANITY_EXTRA_KEYS

            for sanity_key in SANITY_EXTRA_KEYS:
                carried_extra.pop(sanity_key, None)
        effective_model_id = (
            model_id if model_id is not None else (prior.model_id if prior else None)
        )
        # Belt-and-suspenders: never persist READY/SERVING with no model
        # when the provider needs one.  The state.json files on hal0-test
        # showed exactly this shape — state=ready, model_id="" — when
        # adoption + force-restart paths bypassed the normal lifecycle.
        if to_state in (SlotState.READY, SlotState.SERVING) and not effective_model_id:
            provider_hint = (
                carried_extra.get("provider")
                or (extra or {}).get("provider")
                or (prior.extra.get("provider") if prior else None)
            )
            if provider_hint and provider_requires_model(str(provider_hint)):
                log.warning(
                    "slot.modelless_ready_blocked",
                    extra={
                        "slot": name,
                        "from": current.value,
                        "requested": to_state.value,
                        "provider": provider_hint,
                    },
                    stack_info=False,
                )
                to_state = SlotState.IDLE
                carried_extra["modelless_ready_blocked"] = True
        record = SlotStateRecord(
            name=name,
            state=to_state,
            model_id=effective_model_id,
            port=port or (prior.port if prior else 0),
            updated_at=time.time(),
            message=message,
            extra=carried_extra,
        )
        # Persist atomically before broadcasting — readers via state_stream
        # observe state.json on disk after they read the queue (Tier 3).
        # Bilingual write target: <id>/state.json for an id-keyed slot so the
        # id-keyed read path (and a re-boot) hydrate the same file.
        write_state_atomic(self._state_file_for(name), record)
        self._states[key] = record
        log.info(
            _event("slot.transition", slot=name, **{"from": current.value}, to=to_state.value),
            extra={"slot": name, "from": current.value, "to": to_state.value},
        )
        # Structured ERROR audit trail (separate from the info-level
        # transition log) so operators can `journalctl -u hal0-api |
        # grep slot.error` to see every red-dot transition with its
        # cause. Pairs with the event_bus emit below; the bus is
        # transient SSE, this is durable journald.
        if to_state == SlotState.ERROR and current != to_state:
            # NOTE: ``extra=`` MUST NOT use "message" as a key — that's
            # a reserved LogRecord attribute and stdlib logging raises
            # KeyError when it collides. Use ``reason`` instead.
            log.error(
                _event(
                    "slot.error",
                    slot=name,
                    **{"from": current.value},
                    reason=repr(message or "(no message)"),
                ),
                extra={
                    "slot": name,
                    "from": current.value,
                    "reason": message or "(no message)",
                    "model_id": record.model_id or "",
                },
            )
        await self._broadcast(record)
        # Footer event bus — best-effort emit. Skip when current == to_state
        # (idempotent refresh, no real transition) so the footer doesn't
        # show redundant rows.
        if self._event_bus is not None and current != to_state:
            severity = "error" if to_state == SlotState.ERROR else "info"
            payload: dict[str, Any] = {
                "slot": name,
                "from": current.value,
                "to": to_state.value,
            }
            if record.model_id:
                payload["model_id"] = record.model_id
            if message:
                payload["error" if severity == "error" else "message"] = message
            # Flap coalescing (issue i4, defense in depth): fold repeats of
            # an identical ERROR-edged pair within the window into one event
            # per window, ``repeats`` carrying the fold count so operators
            # retain evidence. Non-error pairs are never coalesced.
            emit = True
            if SlotState.ERROR in (current, to_state):
                pair = (key, f"{current.value}→{to_state.value}")
                now = time.monotonic()
                last_emit, folded = self._flap_emits.get(pair, (0.0, 0))
                if now - last_emit < _FLAP_COALESCE_WINDOW_S:
                    self._flap_emits[pair] = (last_emit, folded + 1)
                    emit = False
                else:
                    if folded:
                        payload["repeats"] = folded
                    self._flap_emits[pair] = (now, 0)
            if emit:
                with contextlib.suppress(Exception):
                    await self._event_bus.emit(
                        "slot.state",
                        severity,
                        f"slot:{name}",
                        f"{name}: {current.value} → {to_state.value}",
                        data=payload,
                    )
        # TIER1: spawn/cancel the push-driven fail-watcher to match the new
        # state.  Done after broadcast so the SSE frame for the transition
        # itself lands before any watcher-induced follow-up frame.
        self._watchdog.update(name, to_state)
        if (
            to_state is SlotState.READY
            and current in (SlotState.STARTING, SlotState.WARMING)
            and self._port_dnat_auto_repair
        ):
            self._schedule_dnat_recheck(name)
        # #2442: any transition ends an adopted-WARMING promotion poll — a
        # load, unload or watchdog verdict now owns the slot. The poll's own
        # WARMING → READY lands here too and is left to return on its own.
        self._cancel_adopt_promoter(name)
        return record

    def _schedule_dnat_recheck(self, name: str) -> None:
        """Re-check every running container's DNAT rules after a slot came up (#3724).

        A container recreate is the observed trigger for OTHER containers'
        rules vanishing on netavark's iptables backend, so once a slot reaches
        READY from a start, audit the whole box in the background and run one
        rate-limited ``podman network reload --all`` if anything is missing.
        Fire-and-forget; never blocks or fails the transition.
        """
        from hal0.slots import port_dnat

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(
                    None, port_dnat.recheck_after_recreate, f"slot {name} started"
                )
            except Exception as exc:
                log.info("slot.port_dnat_recheck_failed", extra={"slot": name, "error": str(exc)})

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return
        self._dnat_rechecks.add(task)
        task.add_done_callback(self._dnat_rechecks.discard)

    async def _broadcast(self, record: SlotStateRecord) -> None:
        """Push a record onto every active SSE subscriber queue."""
        dead: list[asyncio.Queue[SlotStateRecord]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(record)
            except asyncio.QueueFull:
                # Subscriber is too slow — drop it; SSE client will
                # reconnect.  Never block the state machine on a stuck
                # consumer.  TIER1: no swallowed errors elsewhere, but
                # this drop is intentional and logged.
                log.warning("slot.subscriber_dropped", extra={"slot": record.name})
                dead.append(q)
        for q in dead:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(q)

    async def model_id_for_record(self, rec: SlotStateRecord) -> str | None:
        """Apply the current binding correction to a historical state record."""
        cfg = await self._maybe_load_config(rec.name)
        provider = _cfg_effective_provider(cfg) if cfg else None
        return _snapshot_model_id(cfg, provider, rec.state, rec.model_id)

    async def state_stream(self) -> AsyncIterator[SlotStateRecord]:
        """Async generator yielding every slot state transition as it happens.

        Used by the SSE endpoint that powers the dashboard's real-time
        slot card updates (PLAN.md §6).  Each subscriber gets its own
        queue; transitions are fan-out broadcast.

        TIER3: Replaces haloai's polling-based status refresh.
        """
        # Buffer size 64 — comfortably larger than the number of expected
        # in-flight transitions across all slots.
        queue: asyncio.Queue[SlotStateRecord] = asyncio.Queue(maxsize=64)
        self._subscribers.append(queue)
        try:
            while True:
                rec = await queue.get()
                yield rec
        finally:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(queue)

    # ── fail-watcher (push-driven failure detector) ──────────────────────────
    #
    # P3-slots §1b-watchdog: logic lives in hal0.slots.watchdog.SlotWatchdog
    # (self._watchdog, constructed in __init__). Every method below is a
    # thin delegator; `_transition`'s tail calls `self._watchdog.update`
    # directly (see above) rather than through `_update_fail_watcher`.

    def _update_fail_watcher(self, name: str, new_state: SlotState) -> None:
        """See :meth:`hal0.slots.watchdog.SlotWatchdog.update`."""
        self._watchdog.update(name, new_state)

    async def _fail_watch_loop(self, slot_name: str) -> None:
        """See :meth:`hal0.slots.watchdog.SlotWatchdog._fail_watch_loop`."""
        await self._watchdog._fail_watch_loop(slot_name)

    async def _is_active(self, slot_name: str) -> bool:
        """See :meth:`hal0.slots.watchdog.SlotWatchdog.is_active`."""
        return await self._watchdog.is_active(slot_name)

    async def unit_is_active(self, slot_name: str) -> bool:
        """Whether the slot's unit runs, whatever its recorded state says; raises when unsure.

        A start-up adoption that finds nothing to adopt (no model configured, a
        failed output check) leaves a slot ``offline`` over a live unit; the
        model store's move asks this for the image editor (#3987). Unlike the
        status probe, a config that cannot be read or a probe that cannot
        answer raises instead of reading as "not running", which for the move
        is the unsafe answer. Only ``inactive`` (a unit systemd has not loaded
        reads so too) and ``failed`` count as not running. ``unknown`` raises:
        no systemd hal0 runs on prints it (systemd 249's states are active,
        reloading, inactive, failed, activating, deactivating and maintenance,
        and it prints nothing when it cannot reach the manager), so whatever
        prints it is not one to read as stopped.
        """
        cfg = await self._maybe_load_config(slot_name)
        if not cfg:
            raise RuntimeError(f"slot {slot_name!r}: config could not be read")
        from hal0.providers.container import container_provider

        state = await asyncio.get_running_loop().run_in_executor(
            None, container_provider().unit_active_state, cfg
        )
        if state == "unknown":
            raise RuntimeError(f"slot {slot_name!r}: systemd reports its unit state as unknown")
        return state not in ("inactive", "failed")

    async def _probe_health(self, slot_name: str, *, strict: bool = False) -> bool:
        """See :meth:`hal0.slots.watchdog.SlotWatchdog.probe_health`."""
        return await self._watchdog.probe_health(slot_name, strict=strict)

    async def container_readiness_check(self, slot_name: str) -> tuple[bool, str]:
        """See :meth:`hal0.slots.watchdog.SlotWatchdog.readiness_check`."""
        return await self._watchdog.readiness_check(slot_name)

    async def unit_failure_reason(self, slot_name: str) -> str:
        """Why systemd has given up on this slot's unit, or ``""`` (#1791).

        Thin async wrapper over
        :meth:`hal0.providers.container.ContainerProvider.unit_failure_reason`
        (a blocking ``systemctl show``, so it runs in the executor). Everything
        inconclusive — no config, an NPU trio shadow (no unit of its own), a
        provider double without the probe, a probe that raises — returns ``""``:
        the callers use a non-empty string as *proof* the slot is dead, so
        absence of evidence must never manufacture an ERROR.

        CONTRACT (see the provider docstring): ask only about a slot whose
        recorded state claims the unit should be running. A never-loaded slot
        reads ``LoadState=not-found`` too.
        """
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None or is_npu_trio_shadow(cfg):
            return ""

        from hal0.providers.container import container_provider

        probe = getattr(container_provider(), "unit_failure_reason", None)
        if probe is None:
            return ""
        try:
            reason = await asyncio.get_event_loop().run_in_executor(None, probe, _cfg_to_dict(cfg))
        except Exception as exc:
            log.warning(
                "slot.unit_failure_probe_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return ""
        # Deliberately NOT ``str(reason)``: a provider double (or a future
        # provider) that doesn't really implement the probe hands back some
        # truthy non-string — a bare ``MagicMock`` auto-creates the attribute —
        # and stringifying it would forge a systemd verdict out of nothing,
        # stamping a healthy slot ERROR with "<MagicMock ...>" as the operator-
        # facing message. Only a real ``str`` is evidence.
        return reason if isinstance(reason, str) else ""

    async def _unit_stopped_cleanly(self, slot_name: str) -> bool:
        """POSITIVE evidence the slot's unit was stopped on purpose (#2130).

        Thin async wrapper over
        :meth:`hal0.providers.container.ContainerProvider.unit_stopped_cleanly`
        (a blocking ``systemctl show``, so it runs in the executor). The same
        strictness rules as :meth:`unit_failure_reason`, inverted: callers use
        ``True`` as proof a cached ERROR may be retired, so everything
        inconclusive — no config, an NPU trio shadow, a provider double
        without the probe, a probe that raises, a non-bool answer (a bare
        ``MagicMock`` auto-creates the attribute) — must answer ``False``.
        Absence of evidence never clears an ERROR.
        """
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None or is_npu_trio_shadow(cfg):
            return False

        from hal0.providers.container import container_provider

        probe = getattr(container_provider(), "unit_stopped_cleanly", None)
        if probe is None:
            return False
        try:
            verdict = await asyncio.get_event_loop().run_in_executor(None, probe, _cfg_to_dict(cfg))
        except Exception as exc:
            log.warning(
                "slot.unit_stopped_cleanly_probe_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return False
        return verdict is True

    async def _unit_removed_cleanly(self, slot_name: str) -> bool:
        """POSITIVE evidence a teardown ran to completion (#2738).

        Same strictness as :meth:`_unit_stopped_cleanly`: anything
        inconclusive answers ``False``.
        """
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None or is_npu_trio_shadow(cfg):
            return False

        from hal0.providers.container import container_provider

        probe = getattr(container_provider(), "unit_removed_cleanly", None)
        if probe is None:
            return False
        try:
            verdict = await asyncio.get_event_loop().run_in_executor(None, probe, _cfg_to_dict(cfg))
        except Exception as exc:
            log.warning(
                "slot.unit_removed_cleanly_probe_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return False
        return verdict is True

    async def _read_last_crash_line(self, slot_name: str, cfg: Any) -> str | None:
        """Decisive crash line from the slot unit's journal, or ``None``.

        Called on the load-failure path so the WHY (``llama_model_load: error
        loading model: …``, ``unable to allocate ROCm0 buffer``, or the
        hal0-runner death summary) reaches the dashboard instead of living
        only in ``journalctl -u hal0-slot@<name>``. Best-effort by contract:
        any problem reading or parsing the journal answers ``None`` — a
        diagnostic capture must never make the failure it is diagnosing worse.
        The unit name goes through the naming seam (#1417), so id-keyed boxes
        tail the journal of the unit that actually ran.
        """
        try:
            cfg_dict = _cfg_to_dict(cfg) if cfg else {"name": slot_name}
            if is_npu_trio_shadow(cfg_dict):
                return None  # no unit (and so no journal) of its own
            from hal0.slots import logs as slot_logs
            from hal0.slots.naming import slot_instance_token, slot_unit_name

            unit = slot_unit_name(slot_instance_token(cfg_dict))
            return await slot_logs.read_crash_line(unit)
        except Exception as exc:
            log.debug(
                "slot.crash_line_capture_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return None

    # ── crash-loop breaker (issue i4) ────────────────────────────────────────

    def _check_crash_loop_gate(self, slot_name: str) -> None:
        """Raise :class:`SlotCrashLooping` when an ERROR slot must not respawn yet.

        Called from :meth:`load` (inside the slot lock, before any transition)
        so a throttled retry costs nothing: no STARTING event, no journal row,
        no systemctl call. ``details.retry_after_s`` rides the same error-
        middleware promotion to a ``Retry-After`` header as ``SlotLoading``.
        """
        failures, last_failure = self._load_failures.get(self._key(slot_name), (0, 0.0))
        if failures <= 0:
            return
        remaining = _crash_loop_remaining_s(failures, last_failure)
        last_error = self._last_error_detail(slot_name)
        if remaining <= 0:
            # Half-open: the cool-down has elapsed, so this ONE attempt is
            # permitted through the normal path (which clears systemd's
            # start-limit latch before starting the unit). The slot lock
            # serialises it; a concurrent caller lands after either the
            # healthy convergence (breaker cleared) or the failure stamp
            # (fresh timestamp → gate refuses again). Without this, a
            # parked slot stayed down until a human noticed: the breaker
            # returned 503s forever while systemd held the unit ``failed``.
            return
        if failures >= _CRASH_LOOP_PARK_AFTER:
            raise SlotCrashLooping(
                f"slot {slot_name!r} is parked after {failures} consecutive load "
                f"failures — next automatic trial in {remaining:.0f}s "
                "(or fix the cause and load/restart it manually)",
                details={
                    "slot": slot_name,
                    "failures": failures,
                    "parked": True,
                    "retry_after_s": max(1, int(remaining) + 1),
                    **last_error,
                },
            )
        raise SlotCrashLooping(
            f"slot {slot_name!r} failed {failures} consecutive load(s) — "
            f"backing off {remaining:.0f}s before the next spawn attempt",
            details={
                "slot": slot_name,
                "failures": failures,
                "retry_after_s": max(1, int(remaining) + 1),
                **last_error,
            },
        )

    def _last_error_detail(self, slot_name: str) -> dict[str, str]:
        """``{"last_error": <line>}`` from the crash line the failed load stamped.

        Reads the in-memory state record only (the journal was already tailed,
        bounded and redacted when the load failed, see
        :meth:`_read_last_crash_line`), so it cannot block or raise on the
        request path. Empty when no line was captured.
        """
        try:
            rec = self._states.get(self._key(slot_name))
            line = rec.extra.get("last_crash_line") if rec is not None else None
        except Exception:
            return {}
        if not isinstance(line, str) or not line.strip():
            return {}
        line = line.strip()
        if len(line) > _LAST_ERROR_MAX_CHARS:
            line = line[: _LAST_ERROR_MAX_CHARS - 1] + "…"
        return {"last_error": line}

    def check_crash_loop_gate(self, slot_name: str) -> None:
        """Raise :class:`SlotCrashLooping` when :meth:`load` would refuse *slot_name* now.

        Read-only, for a caller that pays for a load before it starts one: the
        GPU arbiter asks this before a switch unloads the LLM set (#3299). It
        answers for the states ``load`` gates. A slot whose lock is held is not
        answered for: ``load`` would wait for that lifecycle operation first.
        """
        name = self._resolve_alias(slot_name)
        if self.is_busy(name):
            return
        if self._current_state(name) in (
            SlotState.ERROR,
            SlotState.PULLING,
            SlotState.STARTING,
            SlotState.WARMING,
        ):
            self._check_crash_loop_gate(name)

    def reset_load_failures(self, slot_name: str) -> None:
        """Clear the crash-loop breaker for *slot_name* (operator intent).

        Called by the manual API surfaces (POST /{name}/load, /restart) and
        :meth:`update_config` — the operator presumably fixed the cause, so
        the next load must run unthrottled. Dispatcher/v1 lazy-load callers
        never reset; they go through the throttled path unchanged.
        """
        key = self._peek_key(self._resolve_alias(slot_name))
        if key is not None:
            self._load_failures.pop(key, None)

    def _breaker_snapshot(self, slot_name: str) -> dict[str, Any] | None:
        """Live breaker view for status surfaces, or ``None`` when closed.

        The breaker used to be invisible: it refused dispatch with 503s
        while the slot card showed a bare ERROR/OFFLINE, and nothing short
        of ``systemctl`` told the operator why — which is how a parked slot
        survived four hours unnoticed. ``status()`` stamps this into slot
        metadata so the inventory carries the state and the wait.
        """
        failures, last_failure = self._load_failures.get(self._key(slot_name), (0, 0.0))
        if failures <= 0:
            return None
        remaining = _crash_loop_remaining_s(failures, last_failure)
        if remaining <= 0:
            state = "half-open"
        elif failures >= _CRASH_LOOP_PARK_AFTER:
            state = "parked"
        else:
            state = "backoff"
        return {
            "state": state,
            "failures": failures,
            "retry_after_s": 0 if remaining <= 0 else max(1, int(remaining) + 1),
        }

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def load(
        self,
        slot_name: str,
        model_id: str | None = None,
        *,
        unload_npu_holder: bool = False,
    ) -> Slot:
        """Load a model into a slot.  Transitions: offline → starting → warming → ready.

        If model_id is None, uses the model assigned in the slot's TOML config.

        A load that would put an FLM anchor and a per-op xdna slot on the NPU
        together raises :class:`SlotNpuConflict` (409) before anything starts.
        ``unload_npu_holder=True`` is the operator's opt-in to unload the
        holder(s) first, pinned or not; it never overrides a holder whose own
        load is still in flight. Traffic callers never pass it (#3666).

        A caller that published an abandon probe (:mod:`hal0.slots.abandon`, set
        by the ``/v1`` routes) stops waiting once its client has gone and gets the
        slot's current status back; the load itself runs on to completion (#2944).
        """
        probe = abandon_probe.get()
        if probe is None:
            return await self._load(slot_name, model_id, unload_npu_holder=unload_npu_holder)
        task = asyncio.ensure_future(
            self._load(slot_name, model_id, unload_npu_holder=unload_npu_holder)
        )
        finished, slot = await wait_for_load(task, probe)
        if finished:
            assert slot is not None
            return slot
        log.info("slot.load_wait_abandoned", extra={"slot": slot_name})
        return await self.status(self._resolve_alias(slot_name))

    @staticmethod
    def _hold_store_for_slot(use: _StoreUse, slot_name: str, hold: StoreHold) -> None:
        """For a start of a slot that mounts the store: refuse during a change, else hold it.

        The image editor writes under ``<store>/comfyui`` and mounts folders
        from it; a store change moves that tree, and only starts while the
        editor is stopped (#3987). An NPU slot mounts the FLM store, which a
        change carries when it lies below the store (#4174). Checked under the
        slot's lock, after a change could have claimed the store while this
        load queued. Until the slot reports ``starting`` it still reads
        ``offline``, which is all the move's own check sees, so the load holds
        the store in between (409 ``models.store_busy`` for a change that would
        start meanwhile).

        An NPU slot also refuses when a change that never switched the setting
        moved the FLM store ``[models].flm_store`` still names
        (:func:`~hal0.registry.model_store.flm_store_moved_away`): a start would
        re-create an empty folder there and mount it.
        """
        if use.kind == "editor":
            refuse_during_store_change("start the image editor")
            hold.take(f"image editor load {slot_name}")
            return
        if use.kind != "flm":
            return
        moving = moving_store_for_flm_mount(use.mounted)
        if moving:
            raise Conflict(
                f"the NPU slot {slot_name!r} cannot start while the model store change "
                f"moves its FLM store {moving}; retry once the change has finished",
                code="models.store_migration_running",
                details={"slot": slot_name, "flm_store": moving},
            )
        if use.moved_away is not None:
            # Every fact in the message is one the check found true just now.
            facts = use.moved_away
            raise Conflict(
                f"the NPU slot {slot_name!r} cannot start: hal0.toml names the FLM store "
                f"{facts['from']}, which a model store change from {facts['source']} to "
                f"{facts['target']} moved to {facts['to']} before it could switch the "
                f"setting. Run the same move again (`hal0 model store {facts['target']} "
                f"--migrate`) to finish it, or move {facts['to']} back to {facts['from']}",
                code="models.flm_store_moved_away",
                details={"slot": slot_name, **facts},
            )
        if use.in_store:
            hold.take(f"NPU slot load {slot_name}")

    async def _load(
        self,
        slot_name: str,
        model_id: str | None = None,
        *,
        unload_npu_holder: bool = False,
        readmit: bool = False,
    ) -> Slot:
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        if readmit:
            # Cheap early exit; the check under the lock below is the one
            # that counts.
            self._check_readmit_still_wanted(slot_name)
        # NPU admission (#3666) runs BEFORE this slot's lock: the opt-in unloads
        # the holder(s) through ``unload()``, which takes THEIR locks, and must
        # do so holding neither the admission lock nor this one. A loaded slot
        # skips it (the per-request hot path; it already holds what it holds).
        npu_token = object()
        npu_admitted = False
        if self._current_state(slot_name) not in _READY_STATES:
            await self._admit_npu_for_load(
                slot_name, model_id, unload_holder=unload_npu_holder, token=npu_token
            )
            npu_admitted = True
        async with (
            self._npu_reservation(slot_name, npu_token),
            self._lock(slot_name),
            deferred_store_hold() as store_hold,
        ):
            if not npu_admitted and self._current_state(slot_name) not in _READY_STATES:
                # The slot was loaded at the check above and went down while
                # this call queued for the lock. Check now, under the lock, but
                # never unload from here: that would nest a holder's lock
                # inside this one.
                await self._admit_npu_locked(slot_name, model_id, token=npu_token)
            # The client that asked for this load may have gone while it queued
            # for the lock (behind another load, usually). Start nothing on its
            # behalf: not a cold load, not the stale-WARMING recovery below,
            # which would tear down and respawn a unit nobody is waiting for
            # (#2944). A loaded slot skips the probe: nothing to start, and the
            # probe costs a moment on the hot path.
            if self._current_state(slot_name) not in _READY_STATES and await is_abandoned():
                log.info("slot.load_skipped_client_gone", extra={"slot": slot_name})
                return await self.status(slot_name)
            if readmit:
                # #3502 / ADR-0063: the re-admission sweep decided on a snapshot
                # taken several awaits ago. Under the lock, nothing can move the
                # slot any more, so re-check that it is still the refused slot
                # the sweep meant to retry. An operator unload in between left
                # it OFFLINE without the mark, and load() accepts OFFLINE, so
                # without this the sweep would start a slot someone took down.
                self._check_readmit_still_wanted(slot_name)
            cfg = await self._load_slot_config(slot_name)
            resolved_model = model_id or _model_default(cfg)
            use_known: _StoreUse | None = None

            async def flm_store_use() -> _StoreUse:
                # The FLM facts, from a read that no store change began or ended
                # during. A change hides its own record while it runs, so facts
                # read then cannot see that it failed after moving the FLM
                # folder; read again once it has started or ended (#4296).
                for _attempt in range(_FLM_FACTS_READS):
                    events = store_change_events()
                    in_store, moved_away, mounted = await asyncio.to_thread(_flm_store_facts, cfg)
                    if events == store_change_events():
                        return _StoreUse(
                            "flm",
                            in_store=in_store,
                            moved_away=moved_away,
                            mounted=mounted,
                            events=events,
                        )
                raise Conflict(
                    f"the NPU slot {slot_name!r} cannot start while model store changes keep "
                    "starting and ending; retry once they have finished",
                    code="models.store_migration_running",
                    details={"slot": slot_name},
                )

            async def store_use() -> _StoreUse:
                # How this slot's start touches the model store, resolved once;
                # the provider lookup reads the profile catalog and the FLM
                # facts read hal0.toml and the change record, so off the loop.
                # FLM facts a store change has overtaken since are read again.
                nonlocal use_known
                if (
                    use_known is not None
                    and use_known.kind == "flm"
                    and use_known.events != store_change_events()
                ):
                    use_known = None
                if use_known is None:
                    if image_editor_by_config(cfg) or await asyncio.to_thread(
                        is_image_editor_cfg, cfg
                    ):
                        use_known = _StoreUse("editor")
                    elif flm_slot_by_config(cfg) or await asyncio.to_thread(is_flm_slot_cfg, cfg):
                        use_known = await flm_store_use()
                    else:
                        use_known = _StoreUse(None)
                return use_known

            current = self._current_state(slot_name)
            if current not in (SlotState.READY, SlotState.SERVING, SlotState.IDLE):
                # A start of a slot that mounts the store (the image editor, an
                # NPU slot over an FLM store below it): refused while the model
                # store is being changed, and holding the store from here until
                # the slot reports STARTING, where the move's own check sees it
                # (#3987, #4174).
                self._hold_store_for_slot(await store_use(), slot_name, store_hold)
            if current in (SlotState.READY, SlotState.SERVING, SlotState.IDLE):
                # Already loaded — return snapshot without restarting.
                # Re-register the upstream first (#732): the registry is
                # in-memory and dies with the api process while the
                # container survives, so post-restart a "ready" slot is
                # unroutable. Loading a ready slot must restore the
                # route, not silently no-op. Idempotent via upsert.
                if not is_npu_trio_shadow(cfg):
                    port = _cfg_port(cfg)
                    if port:
                        self._register_container_upstream(slot_name, port)
                # ...but a bare snapshot is wrong when the TOML has moved
                # under the running unit (#1224). The unit file claims to be
                # "regenerated on every slot load"; short-circuiting broke
                # that promise, so `PUT /config {"port": N}` → `slot load`
                # returned the stale snapshot with the container still on the
                # old port, and the next implicit reload cycled
                # warming → error with nothing listening on either port.
                # Recovery needed `systemctl reset-failed` + a second load
                # from the error state — the only path that regenerated.
                #
                # Reuse the drift comparator rather than a dirty flag: it
                # already knows how to compare the live argv against what a
                # restart would render, it cannot be lost across an api
                # restart, and it self-heals a unit that drifted by any route
                # (direct TOML edit, stacks apply, capabilities).
                if not await self._should_converge(slot_name, cfg):
                    self._stamp_npu_converge_warning(slot_name, None)
                    return await self.status(slot_name)
                # #3666: the edited TOML may turn this slot into one the NPU
                # cannot hold beside its peers (a fused model swapped for a
                # per-op one beside FLM). Judge the NEW config before tearing
                # the running unit down; never unload from here (slot lock
                # held). A conflict keeps the old unit serving and says why.
                try:
                    await self._admit_npu_locked(slot_name, model_id, token=npu_token)
                except SlotNpuConflict as exc:
                    log.warning(
                        "slot.load_converge_refused_npu_conflict",
                        extra={"slot": slot_name, "holders": exc.details.get("holders")},
                    )
                    self._stamp_npu_converge_warning(
                        slot_name,
                        f"edited config not applied: {exc.details.get('reason')}. "
                        f"Still serving the running model; stop "
                        f"{', '.join(exc.details.get('holders') or [])} and restart "
                        f"{slot_name} to apply it.",
                    )
                    return await self.status(slot_name)
                self._stamp_npu_converge_warning(slot_name, None)
                log.info("slot.load_converging_drifted_config", extra={"slot": slot_name})
                # Tear down in place — we hold the slot lock, so we cannot go
                # through unload() (it takes the same lock). Best-effort: a
                # stop that fails or wedges must not block the re-spawn, which
                # is the whole point of the operation. terminate() is bounded
                # (#1224) so this cannot hang.
                with contextlib.suppress(Exception):
                    await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
                # Offline now and going on to a start: hold the store for the
                # image editor from here too (#3987; idempotent).
                self._hold_store_for_slot(await store_use(), slot_name, store_hold)
                # Fall through into the normal load below, which re-renders
                # the unit from the current TOML.
            elif current == SlotState.ERROR:
                # #3282: the stall ceiling's ERROR is a live unit with a silent
                # engine. terminate() here would SIGTERM/SIGKILL it (the exact
                # teardown that leaks the driver's memory), at request cadence.
                # Refuse without touching the unit; ``restart`` goes through
                # OFFLINE first and is unaffected. Only while the unit is alive:
                # once it has died there is no engine left to protect, so the
                # normal ERROR path below reloads it.
                stalled_rec = self._states.get(self._key(slot_name))
                if (
                    stalled_rec is not None
                    and stalled_rec.extra.get("stall_ceiling")
                    and await self._is_active(slot_name)
                ):
                    raise SlotStallCeiling(
                        f"slot {slot_name!r} hit the stall ceiling: its model server "
                        f"stopped answering /health. The engine was left running; "
                        f"run `hal0 slot restart {slot_name}` to recycle it",
                        details={"slot": slot_name, "restart": f"hal0 slot restart {slot_name}"},
                    )
                # Crash-loop breaker (issue i4): an ERROR slot is freely
                # re-loadable per LEGAL_TRANSITIONS, but per-request lazy-
                # load callers (dispatcher, v1 routes) must not respawn it
                # at request cadence. Raises SlotCrashLooping (503 +
                # Retry-After) with NO transition while the backoff window
                # is open or the slot is parked.
                self._check_crash_loop_gate(slot_name)
                # #4086: an ERROR from the fail-watcher's health strikes can be
                # two refused probes on an engine that is serving requests. A
                # slot whose unit is active and whose /health answers now has
                # recovered: adopt it instead of terminating it under its
                # requests. Not for a swap to another model, nor for a slot
                # whose TOML moved under the unit (the teardown below
                # re-renders it); a dead unit or a silent engine is torn down
                # as before.
                recovered = await self._adopt_recovered_error_slot(slot_name, cfg, model_id)
                if recovered is not None:
                    return recovered
                # Allowed retry — best-effort terminate + OFFLINE first
                # (mirrors restart()'s ERROR branch) so the systemd
                # start-limit state from the previous crash loop is
                # actually cleared; otherwise backoff just spaces out
                # guaranteed start-limit failures.
                with contextlib.suppress(Exception):
                    await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
                # Offline now and going on to a start: hold the store for the
                # image editor from here too (#3987; idempotent).
                self._hold_store_for_slot(await store_use(), slot_name, store_hold)
            elif current in (SlotState.PULLING, SlotState.STARTING, SlotState.WARMING):
                # STALE mid-lifecycle state (#1791). We hold the slot lock and
                # every load/restart/unload holds it for its whole run, so no
                # load is actually in flight: this is the residue of a PREVIOUS
                # load that ended without converging — most often ``_await_ready``
                # timing out, which parks the slot in WARMING and returns
                # "success". Falling through to the STARTING transition below
                # raised ``IllegalSlotTransition: warming → starting`` and left
                # the slot lying in WARMING forever while its unit crash-looped.
                # Treat it exactly like the ERROR branch: tear the unit down and
                # re-enter the lifecycle from OFFLINE.
                # #4082: except a slot ADOPTION put into WARMING. Its unit is
                # running (it may be serving requests) and only /health has not
                # answered yet; nothing here failed, so nothing is torn down.
                # Ask /health once: an answer promotes it, as its poll would
                # have within a beat; otherwise refuse, retryably, and leave
                # the engine and the poll alone. A slot that stays that way is
                # the fail-watcher's stale-WARMING recovery (unload, load).
                # #3985: a load whose readiness wait timed out carries the same
                # mark, plus one that makes an answer run its readiness gates
                # before it is promoted.
                inflight_rec = self._states.get(self._key(slot_name))
                if (
                    current is SlotState.WARMING
                    and inflight_rec is not None
                    and inflight_rec.extra.get(_ADOPTED_WARMING_KEY)
                    # A load that names another model is a swap the caller
                    # asked for, not a wake of what is running.
                    and (not model_id or model_id == inflight_rec.model_id)
                    and await self._is_active(slot_name)
                ):
                    try:
                        answered = await asyncio.wait_for(
                            self._probe_health(slot_name, strict=True),
                            timeout=_ADOPTED_WARMING_PROBE_MAX_S,
                        )
                    except TimeoutError:
                        answered = False
                    if answered and inflight_rec.extra.get(_READY_WAIT_TIMED_OUT_KEY):
                        # #3985: a load whose readiness wait timed out never ran
                        # its readiness gates. Run them now, before anything is
                        # published; a gate failure raises after recording it.
                        log.info(
                            _event("slot.load_finishing_timed_out_load", slot=slot_name),
                            extra={"slot": slot_name},
                        )
                        await self._finish_timed_out_load(slot_name, cfg)
                        return await self.status(slot_name)
                    if answered:
                        log.info(
                            _event("slot.load_promoted_adopted_warming", slot=slot_name),
                            extra={"slot": slot_name},
                        )
                        await self._promote_adopted_slot(slot_name)
                        return await self.status(slot_name)
                    log.info(
                        _event(
                            "slot.load_left_adopted_warming",
                            slot=slot_name,
                            reason="unit_active_health_not_ok",
                        ),
                        extra={"slot": slot_name, "reason": "unit_active_health_not_ok"},
                    )
                    raise SlotNotReady(
                        f"slot {slot_name!r} is running but its model server has not "
                        f"answered /health yet; it was left as it is. Retry shortly, or "
                        f"run `hal0 slot restart {slot_name}` to recycle it",
                        details={
                            "slot": slot_name,
                            "state": current.value,
                            "retry_after_s": _ADOPTED_WARMING_RETRY_AFTER_S,
                            "restart": f"hal0 slot restart {slot_name}",
                        },
                    )
                log.info(
                    _event(
                        "slot.load_from_stale_inflight_state",
                        slot=slot_name,
                        **{"from": current.value},
                        reason="load_never_converged",
                    ),
                    extra={"slot": slot_name, "from": current.value},
                )
                # A slot parked in WARMING by a failed load carries the same
                # crash-loop bookkeeping an ERROR one does, so it gets the same
                # breaker — otherwise a wedged slot respawns at request cadence
                # simply because its last load timed out instead of raising.
                self._check_crash_loop_gate(slot_name)
                with contextlib.suppress(Exception):
                    await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
                # Offline now and going on to a start: hold the store for the
                # image editor from here too (#3987; idempotent).
                self._hold_store_for_slot(await store_use(), slot_name, store_hold)

            # Configuration check: a slot with no resolvable model is
            # NOT an ERROR (which would render red and flag for operator
            # investigation). It's an unconfigured slot — render grey
            # with a CTA. Bail before dispatching the load, whose
            # ValueError would otherwise stamp the slot ERROR every
            # tick the reconciler runs. The user fixes it by picking a
            # model in the dashboard dropdown; Fix #1 persists the
            # choice to TOML so the slot never re-enters this branch.
            if not resolved_model:
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    port=_cfg_port(cfg),
                    message="no default model — pick one from the dropdown",
                    force=True,
                )
                return await self.status(slot_name)

            # Seed/default may pin a model id that never landed locally under
            # that exact id (e.g. a catalog id like ``gemma-4-12b-it`` while the
            # scanned gguf registered as ``gemma-4-12b-it-ud-q4-k-xl``). Rather
            # than crash-loop on a non-servable id, fall back to a locally
            # registered model matching the slot's capability. No-op for FLM/NPU
            # (tag-served), already-local ids, and pullable catalog ids.
            resolved_model = self._resolve_servable_model(resolved_model, cfg)

            # NPU FLM trio shadow (stt/embed, device=npu): the chat anchor's
            # single FLM process serves these via the anchor's [npu] toggles.
            # They are NOT independently loadable on the busy single-tenant
            # NPU. Treat as a read-only
            # shadow of the anchor: skip both the spawn and the readiness probe
            # (which targets this slot's own — non-existent — child port) and
            # mark READY. The /api/slots enrichment derives the live shadow
            # state from the anchor; trio inference requests are routed to the
            # anchor's FLM process by the dispatcher, not to this slot's port.
            if is_npu_trio_shadow(cfg):
                await self._transition(
                    slot_name,
                    SlotState.READY,
                    model_id=resolved_model,
                    port=_cfg_port(cfg),
                    message="served by NPU FLM anchor (trio shadow)",
                    force=True,
                )
                return await self.status(slot_name)

            try:
                # PULLING — gate the model download behind an explicit
                # state so dashboards can show "downloading model"
                # separately from "container starting".  If the model is
                # already on disk (or no pull hook is wired), skip
                # straight to STARTING — both edges are legal. A ComfyUI
                # slot never pulls: its model is a catalog image model the
                # LLM registry does not know, installed through
                # ``POST /api/comfyui/models/<id>/install``.
                if resolved_model and not _is_comfyui_cfg(cfg) and self._needs_pull(resolved_model):
                    await self._transition(
                        slot_name,
                        SlotState.PULLING,
                        model_id=resolved_model,
                        port=_cfg_port(cfg),
                    )
                    assert self._pull_runner is not None  # _needs_pull guards
                    await self._pull_runner(resolved_model)
                # Resolved once and threaded through both the pre-load
                # eviction estimate and _spawn_locked below so a load never
                # hits the model registry twice for the same model_id.
                model_info = await self._resolve_model_info(
                    resolved_model, provider=_cfg_effective_provider(cfg)
                )
                # A load the runtime is going to refuse (wrong host, a missing
                # file, a model or runner of the wrong runtime) stops here: before the
                # memory warnings, which would be about a load that never starts,
                # and before pre-load eviction, which would cost the box its idle
                # slots for nothing. Runs on the executor because it reads sysfs
                # and stats files. ``load_sync`` asks again for direct callers.
                await self._check_load(cfg, resolved_model, model_info)
                # Advisory GTT feasibility signal (host-truth sysfs vs the
                # lying container meminfo) — warns, never blocks. See
                # _warn_gtt_feasibility.
                await self._warn_gtt_feasibility(slot_name, resolved_model, model_info)
                # GTT-leak suspicion (a provider that asks for it): sampled here,
                # BEFORE pre-load eviction below, so memory still being released
                # by a slot evicted to make room cannot read as a leak. Advisory
                # only — it never refuses; the text rides the STARTING record.
                leak_warning = await self._guard_gtt_leak(slot_name, _spec_provider_or_none(cfg))
                # Fabric-clock hazard (NPU + GPU together on Strix Halo,
                # ROCm/TheRock#8709): refuses by default (raises
                # SlotFabricClockHazard, caught by the except below which
                # stamps ERROR and re-raises), or stores a warning like the
                # GTT-leak check when [slots].fabric_clock_guard = "warn", or
                # is skipped entirely when "off". See
                # hal0.slots.fabric_clock_guard and _guard_fabric_clock.
                fabric_clock_warning = await self._guard_fabric_clock(slot_name, cfg)
                # Pre-load eviction (O26): estimate resolved_model's
                # footprint and, if projected free memory is short, evict
                # idle, non-pinned resident slots (lowest `priority` first,
                # LRU within a tier) until it fits — BEFORE
                # starting the container, not after the box is already
                # tight. Raises PreloadEvictionFailed (caught by the
                # except below, which stamps ERROR and re-raises) when it
                # still won't fit after evicting everything eligible; the
                # reservation this holds is released on any exit from the
                # `async with`, success or failure. See
                # hal0.slots.preload_evict for the policy.
                async with _preload_admit(
                    self, slot_name=slot_name, model_id=resolved_model, model_info=model_info
                ):
                    await self._transition(
                        slot_name,
                        SlotState.STARTING,
                        model_id=resolved_model,
                        port=_cfg_port(cfg),
                        extra={
                            "gtt_leak_warning": leak_warning,
                            "fabric_clock_warning": fabric_clock_warning,
                        },
                    )
                    # The slot is no longer offline, so a store move's check
                    # refuses on its state from here on (#3987).
                    store_hold.release()
                    # STARTING is now visible to `list()` on its own (every
                    # other caller of `_guard_fabric_clock` sees this slot as
                    # a live counterpart via its state, not via the pending
                    # reservation) — drop the reservation so it cannot wedge
                    # the opposite device class if this slot later errors out
                    # further down and is retried.
                    self._release_fabric_pending(slot_name)
                    self._release_npu_pending(slot_name, npu_token)
                    await self._spawn_locked(slot_name, cfg, resolved_model, model_info=model_info)
                    await self._transition(
                        slot_name,
                        SlotState.WARMING,
                        model_id=resolved_model,
                        port=_cfg_port(cfg),
                    )
                    # _await_ready returns READY when the upstream has a
                    # model loaded and serves inference, or IDLE when the
                    # process is up but ``/v1/models`` is empty (issue #31:
                    # llama-server --model "" lands here). Either is a
                    # successful load — callers downstream pick READY slots
                    # for routing and IDLE slots for "ready to accept a
                    # model" UX.
                    resolved_state = await self._await_ready(
                        slot_name, _cfg_port(cfg), model_id=resolved_model
                    )
                    timed_out_after_s = self._ready_wait_timeouts.pop(slot_name, None)
                    if resolved_state is SlotState.WARMING:
                        # The readiness wait gave up. That is ambiguous on its
                        # own — a huge model can legitimately still be loading —
                        # so ask systemd which it is (#1791). A unit parked in
                        # ``failed`` (crash loop / start-limit-hit) or gone
                        # entirely is NOT "still warming": raising here routes
                        # it through the except branch below, which stamps ERROR
                        # with the systemd reason and counts a load failure,
                        # instead of returning a lying "loaded, warming" that
                        # nothing ever reconciles.
                        reason = await self.unit_failure_reason(slot_name)
                        if reason:
                            raise SlotSpawnFailed(
                                reason,
                                details={"slot": slot_name, "model_id": resolved_model},
                            )
                    if resolved_state is SlotState.WARMING and timed_out_after_s is not None:
                        # #3985: the unit is up and the model server has not
                        # answered yet; a large model on a slow disk or a CPU
                        # box legitimately takes longer than the wait. Leave
                        # the engine running: the adopted-WARMING mark makes
                        # the next load ask /health instead of tearing it
                        # down, the poll promotes it once it answers, and the
                        # timed-out mark makes both run the readiness gates
                        # first (``_finish_timed_out_load``).
                        await self._transition(
                            slot_name,
                            SlotState.WARMING,
                            model_id=resolved_model,
                            port=_cfg_port(cfg),
                            message=_ready_wait_timed_out_message(timed_out_after_s),
                            extra={
                                "health_ok": False,
                                _ADOPTED_WARMING_KEY: True,
                                _READY_WAIT_TIMED_OUT_KEY: True,
                            },
                        )
                        self._start_adopt_promoter(slot_name)
                    else:
                        await self._transition(
                            slot_name,
                            resolved_state,
                            model_id=resolved_model,
                            port=_cfg_port(cfg),
                        )
                # Persist explicit model_id to TOML so reconciliation
                # after an api restart doesn't drift back to "no
                # model.default" ERROR. Only fires when caller passed
                # model_id (i.e. swap() / explicit /load body), not on
                # plain reload of the existing default. Best-effort:
                # a write failure is logged but doesn't fail the load —
                # the slot is already running with the right model.
                if model_id and model_id != _model_default(cfg):
                    try:
                        await self._persist_model_default(slot_name, model_id)
                    except Exception as exc:
                        log.warning(
                            "slot.persist_model_default_failed",
                            extra={
                                "slot": slot_name,
                                "model_id": model_id,
                                "error": str(exc),
                            },
                        )
            except SlotFabricClockHazard:
                # review P2-3: a refusal is not a load failure — the slot
                # never started. By the time this try block runs, the
                # pre-attempt branches above have already driven any
                # READY/ERROR/stale-inflight slot to OFFLINE (the only state
                # a cold load proceeds from), so OFFLINE is always the
                # correct state to restore — not ERROR, and not a load
                # failure count that would trip crash-loop backoff/park for
                # what is a refused pairing, not a broken slot. The existing
                # generic-exception → 409 ``slot.config_error`` mapping still
                # applies: this re-raise is unchanged, only the state side
                # effects are.
                self._release_fabric_pending(slot_name)
                self._release_npu_pending(slot_name, npu_token)
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    port=_cfg_port(cfg),
                    force=True,
                )
                raise
            except Exception as exc:
                self._release_fabric_pending(slot_name)
                self._release_npu_pending(slot_name, npu_token)
                await self._record_failed_load(slot_name, cfg, resolved_model, exc)
                raise
            return await self.status(slot_name)

    async def _record_failed_load(
        self,
        slot_name: str,
        cfg: dict[str, Any],
        model_id: str | None,
        exc: Exception,
    ) -> None:
        """Stamp ERROR for a load that raised: the failure path every load shares.

        ``load``'s except branch has always done this, and a timed-out load whose
        readiness gates fail later (#3985, :meth:`_finish_timed_out_load`) goes
        through the same steps: an output-sanity failure stops the unit and
        stamps its verdict, the crash-loop breaker counts the failure, the
        decisive crash line is read from the journal, and the slot goes ERROR.
        The caller re-raises.
        """
        error_message = str(exc)
        gate_extra: dict[str, Any] = {}
        if isinstance(exc, SlotOutputSanityFailed):
            # The gate failed on a unit that is ACTIVE and healthy — it
            # just talks nonsense. Stamping ERROR is not enough on its
            # own: the inverse-drift branch in ``status()`` (and the
            # boot-time upstream reconcile) adopt any ERROR/OFFLINE slot
            # whose unit is active straight back to READY, so the very
            # next /api/slots poll would undo the gate and re-publish
            # the garbage slot as dispatchable.
            #
            # Two independent remedies, because they fail differently:
            #
            #  1. Stop the unit — right on its own merits (a slot that
            #     cannot produce language should not hold VRAM), and it
            #     removes the "active" half adoption keys on. But
            #     ``terminate`` is best-effort by construction: it
            #     raises SlotTerminateTimeout when ``systemctl stop``
            #     does not return (#1224), which is exactly what a
            #     wedged container does. Suppressed, that silently
            #     handed the slot back to the adopter.
            #  2. Stamp the verdict on the state record. THIS is what
            #     the gate's durability rests on: adoption refuses a
            #     slot carrying it (see ``_maybe_adopt_running_slot``)
            #     whether or not the unit is still up, and the record is
            #     on disk, so an api restart cannot forget it either.
            #
            # A later load that PASSES the gate clears the mark
            # (``_transition``), so recovery needs no manual step and is
            # never silent.
            from hal0.slots import output_sanity

            unit_stopped = True
            try:
                await self.terminate(slot_name)
            except Exception as stop_exc:
                unit_stopped = False
                log.error(
                    "slot.output_sanity_teardown_failed",
                    extra={"slot": slot_name, "error": str(stop_exc)},
                )
                # terminate() only deregisters the upstream when the
                # stop returned; do it here so nothing can route to a
                # slot we have just judged unfit to answer.
                with contextlib.suppress(Exception):
                    self._deregister_container_upstream(slot_name)
                error_message += output_sanity.teardown_failure_note(slot_name, str(stop_exc))
            details = getattr(exc, "details", None) or {}
            gate_extra = output_sanity.failure_extra(
                str(details.get("probe_status") or ""),
                unit_stopped=unit_stopped,
            )
        # Crash-loop bookkeeping: consecutive failures drive the
        # backoff/park gate above. ``parked`` rides ``extra`` (not a
        # new enum value — wire/state-machine compatible) so the UI
        # can render "parked — manual restart required".
        if isinstance(exc, PreloadEvictionFailed):
            # #3502 / ADR-0063: the admission gate refused the load
            # before anything started. Mark it so the reaper's
            # re-admission sweep retries it once capacity frees;
            # nothing else would: the slot never reached WARMING, so
            # no fail-watcher owns it.
            gate_extra["error_reason"] = ADMISSION_REFUSED
        key = self._key(slot_name)
        failures = self._load_failures.get(key, (0, 0.0))[0] + 1
        self._load_failures[key] = (failures, time.monotonic())
        err_extra: dict[str, Any] = {"load_failures": failures, **gate_extra}
        if failures >= _CRASH_LOOP_PARK_AFTER:
            err_extra["parked"] = True
        # Surface the decisive crash line: the reason a container died
        # during model load (unknown architecture, buffer alloc, …)
        # lives only in the unit's journal, so tail it now and stamp
        # the one line that names the fault onto the state extra —
        # metadata carries it to /api/slots and the breaker chip.
        # Best-effort: an unreadable journal answers None and the
        # failure path proceeds exactly as before.
        crash_line = await self._read_last_crash_line(slot_name, cfg)
        if crash_line:
            err_extra["last_crash_line"] = crash_line
            err_extra["last_crash_line_at"] = time.time()
        # TIER1: never swallow — record ERROR with details, re-raise.
        await self._transition(
            slot_name,
            SlotState.ERROR,
            model_id=model_id,
            port=_cfg_port(cfg),
            message=error_message,
            extra=err_extra,
            force=True,
        )

    async def _should_converge(self, slot_name: str, cfg: dict[str, Any]) -> bool:
        """True when a live slot's running unit no longer matches its TOML.

        Drives the re-converge branch in :meth:`load` (#1224). Deliberately
        conservative in both failure directions:

        * an NPU trio shadow has no unit of its own to converge — skip;
        * a comparator that returns ``None`` (provider can't read the running
          or the rendered argv) is *unknown*, not drifted — absence of
          evidence must not bounce a healthy container on every load;
        * a comparator that raises is likewise treated as "no drift". A
          convergence check that cannot run is not grounds for a restart.
        * a slot that cannot re-render (``render_error``, #2660) is never
          converged: the re-spawn would fail to render and take it down;
        * unit-only drift (#3130) is reported but does not converge here.
        """
        if is_npu_trio_shadow(cfg):
            return False
        try:
            drift = await self.compute_config_drift(slot_name, cfg=cfg, active=True)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning(
                "slot.converge_check_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return False
        return _load_would_restart(drift)

    async def unload(self, slot_name: str) -> Slot:
        """Gracefully unload a slot.  Transitions: → unloading → offline."""
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        async with self._lock(slot_name):
            current = self._current_state(slot_name)
            if current == SlotState.OFFLINE:
                return await self.status(slot_name)
            try:
                await self._transition(slot_name, SlotState.UNLOADING, force=True)
                await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
            except Exception as exc:
                pending = getattr(exc, "pending", None)
                slow = isinstance(exc, SlotTerminateTimeout) and pending is not None
                token = uuid.uuid4().hex
                await self._transition(
                    slot_name,
                    SlotState.ERROR,
                    message=str(exc),
                    # #2738: the stop outlived the budget but is still running.
                    # The ERROR is provisional — mark it so the teardown's
                    # completion (below, or ``status()`` after an api restart)
                    # can retire it instead of leaving it sticky.
                    extra={"slow_stop": token} if slow else None,
                    force=True,
                )
                if slow:
                    self._watch_slow_stop(slot_name, pending, token)
                raise
            self._last_used.pop(self._key(slot_name), None)
            return await self.status(slot_name)

    def _watch_slow_stop(self, slot_name: str, pending: Any, token: str) -> None:
        """Retire a provisional ``slow_stop`` ERROR once the teardown lands (#2738).

        ``terminate()`` abandoned its wait on the executor stop, but the stop
        itself kept going. When it finishes cleanly the slot is simply
        OFFLINE; stamping the budget error as final left it sticky (the
        quadlet is gone, so the #2130 convergence could never fire) and, after
        an api restart, made ``_wake_capability_slot`` skip it. The breadcrumb
        keeps the slow stop visible once. A stop that fails leaves the ERROR.
        """

        async def _finish() -> None:
            try:
                await asyncio.shield(pending)
            except Exception:
                return
            async with self._lock(slot_name):
                rec = self._states.get(self._key(slot_name))
                if (
                    rec is None
                    or rec.state != SlotState.ERROR
                    or rec.extra.get("slow_stop") != token
                ):
                    return
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    message=_SLOW_STOP_CONVERGED_MESSAGE,
                    extra={"slow_stop": False},
                    force=True,
                )

        task = asyncio.get_event_loop().create_task(_finish())
        self._slow_stop_tasks.add(task)
        task.add_done_callback(self._slow_stop_tasks.discard)

    async def restart(self, slot_name: str, *, unload_npu_holder: bool = False) -> Slot:
        """Restart a slot without changing its model assignment.

        ``unload_npu_holder`` is :meth:`load`'s NPU opt-in (#3666); without it
        a conflicting restart raises :class:`SlotNpuConflict` before the slot
        is unloaded.

        A slot wedged in ERROR must NOT go through the graceful ``unload()``
        drain: its systemd unit may be ``failed``, where the stop path can
        hang and leave the CLI ReadTimeout'ing with the unit never relaunched
        (#1224). For an errored slot, force a best-effort terminate (which now
        also ``reset-failed``s the unit) and drop straight to OFFLINE, then run
        the full load — never short-circuiting on an "already loaded" state,
        which ERROR is not.
        """
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        # NPU conflict (#3666) before anything is torn down: a refused restart
        # leaves the slot exactly as it was. No reservation and no unload here;
        # with the opt-in, the load below unloads the holder.
        await self._check_npu(slot_name, None, unload_holder=unload_npu_holder)
        # Restart is operator intent — clear the crash-loop breaker so the
        # reload below is never refused as SlotCrashLooping.
        self.reset_load_failures(slot_name)
        if self._current_state(slot_name) == SlotState.ERROR:
            async with self._lock(slot_name):
                # Best-effort cleanup of the wedged unit; never let a stuck
                # stop wedge the restart itself. ``terminate`` resets the
                # failed unit so the subsequent ``load`` isn't blocked by
                # systemd's StartLimit.
                with contextlib.suppress(Exception):
                    await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
            return await self.load(slot_name, unload_npu_holder=unload_npu_holder)
        await self.unload(slot_name)
        return await self.load(slot_name, unload_npu_holder=unload_npu_holder)

    async def start(self, slot_name: str, *, unload_npu_holder: bool = False) -> Slot:
        """Idempotent start.  Equivalent to load() when slot is offline.

        Mirrors haloai's slots.start() (lib/slots.py:644) so callers like
        the dispatcher wake-on-request path can share the contract.
        """
        slot_name = self._resolve_alias(slot_name)
        current = self._current_state(slot_name)
        if current in (SlotState.READY, SlotState.SERVING, SlotState.IDLE):
            self.bump_last_used(slot_name)
            return await self.status(slot_name)
        return await self.load(slot_name, unload_npu_holder=unload_npu_holder)

    async def swap(
        self, slot_name: str, new_model_id: str, *, unload_npu_holder: bool = False
    ) -> Slot:
        """Hot-swap a slot's model: unload current, load new (container restart)."""
        if not new_model_id:
            raise SlotConfigError("swap requires a non-empty model id")
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        # A swap the runtime is going to refuse stops here, while the slot still
        # runs its old model and the old model is still the stored default.
        await self._check_swap(slot_name, new_model_id)
        # The new model decides fused vs per-op, so the NPU check (#3666) runs
        # against it, before the default is persisted or anything torn down.
        await self._check_npu(slot_name, new_model_id, unload_holder=unload_npu_holder)
        # ADR-0029: a swap keeps the slot's profile; the model no longer picks
        # one, and the runner stays the slot's own ``binary``.
        # SWAP ATOMICITY (#1791): make the requested model DURABLE before any
        # teardown, instead of only after a successful load.
        #
        # ``swap`` is unload-then-load, and the two take the slot lock
        # separately — there is a real gap between them. On a healthy slot that
        # gap is empty and nothing notices. On a CRASH-LOOPING slot it is not:
        # the fail watcher, the reconciler and per-request lazy-load are all
        # firing at the failure cadence, so one of them wins the lock in the gap
        # and runs a full load of its own. It has no idea a swap is in flight,
        # so it renders the quadlet from ``model.default`` — the OLD, crashing
        # model — and restarts the unit. By the time swap's own ``load`` gets
        # the lock the slot is parked in WARMING again, and (before the stale-
        # state branch in ``load``) that raised ``IllegalSlotTransition:
        # warming → starting``, so swap ERRORed without ever writing the new
        # model. Net effect as filed: the swap "ran" (stop → remove-quadlet →
        # write-quadlet → restart) yet the quadlet still pointed at the old
        # model and the loop continued.
        #
        # Writing the default up-front closes the gap by construction rather
        # than by timing: whoever renders the quadlet next — swap's own load or
        # an interloper — reads the REQUESTED model. Combined with the stale-
        # state branch in ``load``, the quadlet can no longer be written with
        # the old model regardless of unit health or who wins the race.
        #
        # Soft-fail, like the other pre-swap hooks: an unwritable TOML must not
        # block the swap, which still passes ``model_id`` explicitly and so
        # loads the right model — it just loses the race protection.
        try:
            await self._persist_model_default(slot_name, new_model_id)
        except Exception as exc:
            log.warning(
                "slot.persist_model_default_swap_failed",
                extra={"slot": slot_name, "model_id": new_model_id, "error": str(exc)},
            )
        # ...and do not funnel a WEDGED slot through the graceful ``unload()``
        # drain — the second, simpler way the filed swap kept the old model.
        # ``unload`` re-raises when ``terminate`` fails (a ``failed`` unit's stop
        # can time out, SlotTerminateTimeout), stamping ERROR on the way out, so
        # ``swap`` aborted BEFORE its ``load`` ever ran: the quadlet was never
        # rewritten and the crash loop continued with the old model. That is
        # exactly the trap ``restart()`` learned in #1224; swap takes the same
        # escape. A slot that is not cleanly live gets a best-effort terminate +
        # forced OFFLINE instead, which is also what clears systemd's failed
        # sub-state so the reload isn't refused by the start limit.
        current = self._current_state(slot_name)
        if current in (
            SlotState.ERROR,
            SlotState.PULLING,
            SlotState.STARTING,
            SlotState.WARMING,
        ):
            # Operator intent: never refuse this reload as SlotCrashLooping.
            self.reset_load_failures(slot_name)
            async with self._lock(slot_name):
                with contextlib.suppress(Exception):
                    await self.terminate(slot_name)
                await self._transition(slot_name, SlotState.OFFLINE, force=True)
        else:
            await self.unload(slot_name)
        slot = await self.load(
            slot_name, model_id=new_model_id, unload_npu_holder=unload_npu_holder
        )
        # Refresh Hermes's live-context files so a model swap is visible to
        # the agent on its next session (detached; never blocks the swap).
        from hal0.agents.hermes_refresh import spawn_context_refresh

        spawn_context_refresh()
        return slot

    # ── queries ──────────────────────────────────────────────────────────────

    async def status(self, slot_name: str, *, include_config_drift: bool = False) -> Slot:
        """Return a snapshot of the current slot state.

        Combines the persisted state.json with a live "is the container
        unit active?" probe. Reconciliation runs in both directions:

          - state.json says READY/SERVING/IDLE but the unit is inactive
            → transition to OFFLINE so the dashboard reflects reality.
          - state.json says OFFLINE / ERROR (or is missing) but the
            unit is active → adopt the running slot into READY. Covers
            the case where another process started the unit
            out-of-band.
          - state.json says ERROR but the unit's own properties show it
            was deliberately stopped (clean SIGTERM stop, ``systemctl
            reset-failed``) → converge to OFFLINE (#2130). Positive
            evidence only — a crashed/crash-looping unit keeps the ERROR.
        """
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        rec = self._states.get(self._key(slot_name)) or read_state(self._state_file_for(slot_name))
        active = await self._is_active(slot_name)
        if rec is None:
            # No state.json yet — but the TOML may exist (configured slot
            # that hasn't been loaded). Synthesize an OFFLINE snapshot
            # carrying the on-disk backend/provider so the dashboard chips
            # render correctly before the first load.
            cfg = await self._maybe_load_config(slot_name)
            # ISSUE #30: if the TOML exists AND the unit is somehow
            # already running, run an adoption probe before returning
            # OFFLINE.  Without this, a slot started by an external
            # orchestrator never surfaces as ready in /api/slots.
            if active and cfg:
                adopted = await self._maybe_adopt_running_slot(slot_name, cfg)
                if adopted is not None:
                    return adopted
            # W3: surface the EFFECTIVE backend (derived from ``device``),
            # not the stale legacy ``backend`` TOML field — see
            # ``_cfg_effective_backend``.
            eff_backend = _cfg_effective_backend(cfg) if cfg else None
            return self._stamp_id(
                Slot(
                    name=slot_name,
                    state=SlotState.OFFLINE,
                    port=int(cfg.get("port") or 0) if cfg else 0,
                    backend=eff_backend,
                    metadata={
                        "provider": _cfg_effective_provider(cfg),
                        "backend": eff_backend,
                    }
                    if cfg
                    else {},
                )
            )
        # Reconcile with unit reality.
        observed = rec.state
        if observed in (SlotState.READY, SlotState.SERVING, SlotState.IDLE) and not active:
            # The unit is inactive; record reflects ready. This is drift
            # but NOT a slot-config error — units stop legitimately (GPU
            # arbiter handoff, systemd stop, idle policies) and the
            # dispatcher lazy-loads on the next request. Surface as
            # OFFLINE so the card chip shows the neutral "not loaded"
            # state rather than red ERROR.
            # ...but "inactive" covers two very different things, and #1791
            # facet 2 is the one this branch used to mislabel. A slot whose
            # unit systemd GAVE UP on — crash-looped past StartLimitBurst, or
            # whose generated unit is gone entirely — is not "stopped, reloads
            # on next request": nothing reloads it, the next request just fails
            # again, and the operator saw a bare ``offline`` with no hint that a
            # previously-loaded slot had been lost. Ask systemd which case this
            # is; a non-empty reason is proof of the terminal one and earns a
            # red ERROR carrying the systemd result and the recovery command.
            # Everything else — a legitimate stop (GPU arbiter handoff, idle
            # policy, `systemctl stop`), an inconclusive probe — keeps the
            # neutral OFFLINE exactly as before.
            failure_reason = await self.unit_failure_reason(slot_name)
            if failure_reason:
                await self._transition(
                    slot_name,
                    SlotState.ERROR,
                    message=failure_reason,
                    force=True,
                )
                observed = SlotState.ERROR
            else:
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    message="container stopped (auto-reloads on next request)",
                    force=True,
                )
                observed = SlotState.OFFLINE
            # ``rec`` was read BEFORE that transition, and ``meta["message"]``
            # below is built from ``rec.message`` — so the reason we just
            # stamped was dropped on the floor and every caller saw an empty
            # message (#1791). Re-read the record so ``hal0 status`` and
            # ``/api/slots`` actually carry it.
            rec = self._states.get(self._key(slot_name)) or rec
        elif observed == SlotState.ERROR and not active:
            # #2130 second half: a cached ERROR must converge once the unit's
            # own properties show a deliberate, non-crash end — a clean
            # SIGTERM stop (a bare
            # `systemctl stop`) or an operator's `systemctl reset-failed`.
            # Without this the display stayed red until a full `slot load`,
            # telling an operator mid-upgrade that the obvious systemd
            # remediation had not worked. Gated on POSITIVE evidence only
            # (see the provider probe): a crash-looping unit (`activating` /
            # `failed`/start-limit-hit), a usage-exit (64), a removed unit
            # (the output-sanity teardown), or an inconclusive probe all keep
            # the ERROR — so genuine crash verdicts, the breaker bookkeeping,
            # and `last_crash_line` evidence are never retired by drift.
            slow_stop = bool(rec.extra.get("slow_stop"))
            if await self._unit_stopped_cleanly(slot_name):
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    message=_SLOW_STOP_CONVERGED_MESSAGE
                    if slow_stop
                    else "container stopped (auto-reloads on next request)",
                    extra={"slow_stop": False} if slow_stop else None,
                    force=True,
                )
                observed = SlotState.OFFLINE
                rec = self._states.get(self._key(slot_name)) or rec
            elif slow_stop and await self._unit_removed_cleanly(slot_name):
                # #2738: our own stop-budget ERROR, and the teardown it
                # abandoned has since finished (unit file removed, Result=
                # success). Only an ERROR carrying the ``slow_stop`` mark may
                # converge on a removed unit — the output-sanity teardown
                # leaves the same unit shape but a real verdict to keep.
                await self._transition(
                    slot_name,
                    SlotState.OFFLINE,
                    message=_SLOW_STOP_CONVERGED_MESSAGE,
                    extra={"slow_stop": False},
                    force=True,
                )
                self._deregister_container_upstream(slot_name)
                observed = SlotState.OFFLINE
                rec = self._states.get(self._key(slot_name)) or rec
            elif rec.extra.get("stall_ceiling"):
                # #3311: the mark says "the engine was left running", which is
                # no longer true once the unit is dead. Keep the ERROR, its
                # message and port, but retire the mark so the GTT-leak checks
                # stop counting this slot as a memory holder.
                await self._transition(
                    slot_name,
                    SlotState.ERROR,
                    model_id=rec.model_id,
                    port=rec.port,
                    message=rec.message,
                    force=True,
                )
                rec = self._states.get(self._key(slot_name)) or rec
        elif observed in (SlotState.OFFLINE, SlotState.ERROR) and active:
            # Inverse drift — state.json says we're not running, but
            # the unit is active. Adoption picks the slot up.
            cfg = await self._maybe_load_config(slot_name)
            if cfg:
                adopted = await self._maybe_adopt_running_slot(slot_name, cfg)
                if adopted is not None:
                    return adopted
        # W3 truth fix: the displayed ``backend`` must equal the EFFECTIVE
        # backend that will actually run — i.e. the token derived from the
        # slot's authoritative ``device`` field. We deliberately
        # do NOT trust ``rec.extra.get("backend")`` here: that mirror is
        # seeded at create-time and drifts the instant a user flips backend
        # via POST /api/slots/{name}/backend (which rewrites ``device`` only)
        # or whenever it predates the device migration. Deriving from the
        # live TOML ``device`` means declared-vs-actual can never silently
        # thrash to a stale seeded default. Fall back to the carried extra
        # only when the TOML is unreadable, so the chip degrades gracefully
        # rather than showing 'unknown'.
        cfg = await self._maybe_load_config(slot_name)
        backend = _cfg_effective_backend(cfg) if cfg else None
        if backend is None:
            backend = rec.extra.get("backend")
        # Surface the truthful value in both the top-level field and the
        # metadata mirror; override any stale ``extra.backend`` so the
        # dashboard never reads the seeded token out of metadata.
        meta = {
            "updated_at": rec.updated_at,
            "message": rec.message,
            **rec.extra,
        }
        if backend:
            meta["backend"] = backend
        # Same truth rule for the provider: re-derive it from the TOML's
        # profile (the launch dispatch) on every read, so a state record
        # seeded with a stale provider (``llama-server`` on a Kokoro slot)
        # never reaches the dashboard or the model-required checks.
        provider = _cfg_effective_provider(cfg) if cfg else None
        if provider:
            meta["provider"] = provider
        # #2694: a slot still serving a model whose binding was emptied (the
        # ADR-0028 runner-system conversion unassigns a fork-only quant, or a
        # hand edit) used to read idle with the old model_id and no message —
        # nothing said the binding was gone until the next restart failed.
        if (
            cfg
            and rec.model_id
            and not meta.get("message")
            and not _model_default(cfg)
            and provider_requires_model(provider)
        ):
            from hal0.slot_config import no_model_assigned_message, unassigned_model_remedy

            if observed in (SlotState.READY, SlotState.SERVING, SlotState.IDLE):
                meta["message"] = (
                    f"no model assigned ([model].default is empty); still serving "
                    f"{rec.model_id!r} until the next restart. "
                    f"{unassigned_model_remedy(slot_name)}"
                )
            else:
                # #2715: an offline slot keeps a stale ``model_id`` from its
                # last load; it is not serving anything, so don't claim it is.
                meta["message"] = no_model_assigned_message(slot_name)
        # The state record intentionally retains the last loaded model across
        # transitions. Keep exposing that id while the container is serving,
        # but clear it from non-serving snapshots when no model is configured.
        model_id = _snapshot_model_id(cfg, provider, observed, rec.model_id)
        # The GTT-leak suspicion is the load's own message while the slot is
        # still coming up (the case it explains: a start that hangs reserving
        # the KV pool); any message already set — an error, a missing model —
        # wins, and the raw text stays in metadata either way.
        leak_warning = rec.extra.get("gtt_leak_warning")
        if (
            leak_warning
            and not meta.get("message")
            and observed in (SlotState.STARTING, SlotState.WARMING)
        ):
            meta["message"] = leak_warning
        fabric_clock_warning = rec.extra.get("fabric_clock_warning")
        if (
            fabric_clock_warning
            and not meta.get("message")
            and observed in (SlotState.STARTING, SlotState.WARMING)
        ):
            meta["message"] = fabric_clock_warning
        npu_conflict_warning = rec.extra.get("npu_conflict_warning")
        if (
            npu_conflict_warning
            and not meta.get("message")
            and observed in (SlotState.READY, SlotState.SERVING, SlotState.IDLE)
        ):
            meta["message"] = npu_conflict_warning
        breaker = self._breaker_snapshot(slot_name)
        if breaker:
            meta["breaker"] = breaker
        if include_config_drift:
            config_drift = await self.compute_config_drift(slot_name, cfg=cfg, active=active)
            if config_drift is not None:
                meta["config_drift"] = config_drift
        return self._stamp_id(
            Slot(
                name=slot_name,
                state=observed,
                port=rec.port,
                model_id=model_id,
                backend=backend,
                metadata=meta,
                last_used_at=self._last_used.get(self._key(slot_name)),
            )
        )

    async def compute_config_drift(
        self,
        slot_name: str,
        *,
        cfg: dict[str, Any] | None = None,
        active: bool | None = None,
    ) -> dict[str, Any] | None:
        """See :func:`hal0.slots.drift.compute_config_drift`.

        Kept (not deleted) — P3-slots §6 investigation found a live drift
        source (see slots/drift.py module docstring): a slot can run stale
        argv after a TOML edit without a restart, which
        ``test_real_drift_still_detected_across_spellings`` exercises.
        """
        return await _compute_config_drift(self, slot_name, cfg=cfg, active=active)

    async def _maybe_load_config(self, slot_name: str) -> dict[str, Any] | None:
        """Read the slot's TOML if it exists, swallowing parse errors.

        Used by ``status()`` to re-hydrate the top-level ``backend`` field
        on snapshots whose state.json predates the extras-carry change.
        Returns ``None`` when the TOML is missing or invalid — callers
        treat that as "no override available" rather than a hard failure.
        """
        path = self._config_file_for(slot_name)
        if not path.exists():
            return None
        try:
            return await self._load_slot_config(slot_name)
        except SlotConfigError:
            # Don't let a malformed slot TOML take out the status snapshot —
            # /api/slots is supposed to be best-effort. The error will
            # surface elsewhere (load/start/restart paths re-raise).
            return None

    async def list(self, *, exclude: str | None = None) -> list[Slot]:
        """Return snapshots for all configured slots, concurrently.

        ``exclude`` names one slot to leave unread, for a caller mid-load on it.
        """
        names = self._all_configured_slot_names()
        # Slots that only exist in memory (test injection) also show up.
        # ``_states`` is id-keyed now — resolve each handle back to its name.
        for key in self._states:
            n = self._name_for_key(key)
            if n and n not in names:
                names.append(n)
        names = [n for n in names if n != exclude]
        if not names:
            return []

        async def _status_or_error(n: str) -> Slot:
            # One unreadable slot (e.g. a root-owned state.json left behind
            # by an old install — halo150 O1) must not fail the whole
            # collection: surface THAT slot as ERROR with the reason and let
            # the rest enumerate. Real per-slot reads still raise on the
            # single-slot endpoints, so the typed envelope is not lost.
            try:
                return await self.status(n)
            except SlotConfigError as exc:
                log.warning(
                    "slot.status_degraded",
                    extra={"slot": n, "error": str(exc)},
                )
                return Slot(
                    name=n,
                    state=SlotState.ERROR,
                    metadata={"config_error": str(exc)},
                )

        return list(await asyncio.gather(*(_status_or_error(n) for n in names)))

    async def iter_configs(self) -> list[dict[str, Any]]:
        """Return raw slot config dicts for every configured slot.

        Lightweight — reads TOML only, no live probes. Intended
        for startup hooks (e.g. ``lifespan`` auto-registering slots as
        upstreams) that need slot metadata before any real lifecycle
        interaction.  Also the routing hot path
        (:meth:`resolve_for_request` calls this twice per request):
        parses are served from the per-file mtime cache in
        :meth:`_load_slot_config`, and the directory glob per call keeps
        added/removed slot TOMLs visible immediately.

        Returns:
            One dict per slot, in stable order. Each dict carries at
            least ``name`` and ``port``; the rest of the SlotConfig
            shape (``backend``, ``provider``, …) round-trips verbatim.
        """
        cfgs, _skipped = await self.iter_configs_detailed()
        return cfgs

    async def iter_configs_detailed(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Like :meth:`iter_configs`, but also report the slots it skipped.

        A slot whose TOML is momentarily unreadable or unparseable is
        skipped with a warning and omitted from the returned list — so a
        bare ``iter_configs()`` result is indistinguishable from "that
        slot no longer exists". Callers that REPLACE derived state from
        this enumeration (the ``/v1/models`` composite catalogue, #1837)
        must be able to tell a genuinely shorter catalogue from a partial
        read, or one unparseable TOML silently un-advertises a healthy
        slot's model until the next refresh.

        Both omission points are reported: a config that fails to parse
        here, AND a file the bilingual enumerator itself dropped (an
        id-keyed ``143.toml`` whose name can't be recovered never reaches
        this loop at all).

        Returns:
            ``(configs, skipped)`` — the config dicts in stable order, and
            the names (or bare file stems, for a pre-enumeration drop) of
            the slots this read did not see.
        """
        self._cfg_inventory_complete = False
        out: list[dict[str, Any]] = []
        skipped: list[str] = []
        entries = self._iter_configured_slots(dropped=skipped)
        for _sid, name, _path in entries:
            try:
                cfg = await self._load_slot_config(name)
            except SlotConfigError as exc:
                log.warning(
                    "slot.config_skipped",
                    extra={"slot": name, "error": str(exc)},
                )
                skipped.append(name)
                continue
            out.append(cfg)
        self._cfg_inventory_complete = not skipped
        return out, skipped

    # ── PR-10: seeded slot catalogue + routing helpers ──────────────────────
    #
    # P3-slots §1i: the actual logic lives in hal0.slots.routing (pure
    # config-query, no state-machine coupling). Every method below is a
    # thin delegator so the public surface (and every existing caller /
    # test) is unchanged.

    @staticmethod
    def seeded_slots(*, include_npu: bool | None = None) -> tuple[str, ...]:
        """See :func:`hal0.slots.routing.seeded_slots`."""
        return _routing_seeded_slots(include_npu=include_npu)

    async def default_slot_for(self, slot_type: str) -> str | None:
        """See :func:`hal0.slots.routing.default_slot_for`."""
        return await _routing_default_slot_for(self, slot_type)

    def _loaded_slot_from_config(self, cfg: dict[str, Any]) -> LoadedSlot | None:
        """See :func:`hal0.slots.routing.loaded_slot_from_config`."""
        return loaded_slot_from_config(cfg)

    async def loaded_slot(self, name: str) -> LoadedSlot | None:
        """See :func:`hal0.slots.routing.loaded_slot`."""
        return await _routing_loaded_slot(self, name)

    async def resolve_for_request(
        self,
        slot_type: str,
        *,
        required_labels: tuple[str, ...] = (),
    ) -> LoadedSlot | None:
        """See :func:`hal0.slots.routing.resolve_for_request`."""
        return await _routing_resolve_for_request(self, slot_type, required_labels=required_labels)

    async def route_for_request(
        self,
        slot_type: str,
        *,
        required_labels: tuple[str, ...] = (),
    ) -> str | None:
        """See :func:`hal0.slots.routing.route_for_request`."""
        return await _routing_route_for_request(self, slot_type, required_labels=required_labels)

    async def add_slot(
        self,
        name: str,
        *,
        type: str,
        model: str,
        device: str = "gpu-rocm",
        port: int = 8081,
    ) -> Slot:
        """See :func:`hal0.slots.routing.add_slot`."""
        return await _routing_add_slot(self, name, type=type, model=model, device=device, port=port)

    async def remove_slot(self, name: str) -> None:
        """See :func:`hal0.slots.routing.remove_slot`."""
        await _routing_remove_slot(self, name)

    # ── low-level lifecycle ──────────────────────────────────────────────────

    async def spawn(self, slot_name: str, slot_cfg: SlotConfig | dict[str, Any]) -> Slot:
        """Low-level: render + start this slot's container unit.

        Called by load() after the model is confirmed present in the
        registry. Public for tests + the installer's first-run path.
        Acquires the per-slot lock; ``load()``'s callers can use
        ``_spawn_locked`` directly.
        """
        async with self._lock(slot_name):
            await self._spawn_locked(slot_name, slot_cfg, _model_default(slot_cfg))
        return await self.status(slot_name)

    async def _spawn_locked(
        self,
        slot_name: str,
        slot_cfg: SlotConfig | dict[str, Any],
        model_id: str | None,
        *,
        model_info: dict[str, Any] | None = None,
    ) -> None:
        """Spawn body — caller already holds the per-slot lock.

        Dispatches through :class:`ContainerProvider`: writes the
        ``hal0-slot@<name>`` unit and starts it.

        ``model_id`` (when set) overrides the slot config's
        ``model.default`` for swap semantics.

        ``model_info``: pass the already-resolved registry lookup (see
        :meth:`_resolve_model_info`) when the caller (``load()``) has one,
        so a single load doesn't hit the model registry twice — once for
        the pre-load eviction footprint estimate, once here. ``None``
        (the default, used by every other caller) resolves it fresh.

        Any exception is let through as-is; the calling ``load()``
        ``except Exception -> ERROR`` branch records a stable error envelope.
        """
        if model_info is None:
            model_info = await self._resolve_model_info(
                model_id, provider=_cfg_effective_provider(slot_cfg)
            )

        self._refuse_xdna_in_flm_port_group(slot_name, slot_cfg)
        cfg = _launch_cfg(slot_cfg, model_id)

        # Container path: write + start the podman systemd unit.
        from hal0.providers.container import container_provider

        port = int(cfg.get("port", 0))
        await asyncio.get_event_loop().run_in_executor(
            None, container_provider().load_sync, cfg, model_info
        )
        # Register loopback upstream so the dispatcher can route to this slot.
        self._register_container_upstream(slot_name, port)

    async def _check_load(
        self,
        slot_cfg: SlotConfig | dict[str, Any],
        model_id: str | None,
        model_info: dict[str, Any],
    ) -> None:
        """Run the container seam's refusals on the config ``_spawn_locked`` will launch."""
        from hal0.providers.container import container_provider

        self._refuse_xdna_in_flm_port_group(str(_cfg_to_dict(slot_cfg).get("name") or ""), slot_cfg)

        check = getattr(container_provider(), "check_load", None)
        if check is None:
            return
        await asyncio.get_running_loop().run_in_executor(
            None, check, _launch_cfg(slot_cfg, model_id), model_info
        )

    async def _check_swap(self, slot_name: str, model_id: str) -> None:
        """Run the container seam's refusals for a swap, with nothing touched yet.

        Judges the model the operator named, not the stand-in :meth:`load` would
        fall back to: a swap to a checkpoint that is gone is the operator's to hear
        about, not something to heal by restarting the slot on another model. A
        model still to be pulled has no file to judge, so ``load`` checks it after
        the pull. An NPU trio shadow spawns nothing.
        """
        cfg = await self._load_slot_config(slot_name)
        if is_npu_trio_shadow(cfg) or self._needs_pull(model_id):
            return
        await self._check_load(
            cfg,
            model_id,
            await self._resolve_model_info(model_id, provider=_cfg_effective_provider(cfg)),
        )

    async def _guard_gtt_leak(self, slot_name: str, provider: Any | None) -> str | None:
        """Warn when this host holds GPU memory nothing on this box accounts for.

        Only for a provider that asks (``gtt_leak_guard = True``); returns the
        warning text from :func:`hal0.slots.gtt_guard.gtt_leak_message`, else
        ``None``, and logs it at WARNING as ``slot.gtt_leak_suspected``. It never
        raises and never blocks a load: the GTT and KFD counters are host-wide
        while this list is one guest's, so on a host whose LXC guests share the
        GPU a sibling's Vulkan slot is indistinguishable from a leaked engine. The
        caller stores the text on the slot's state for the dashboard.

        Called from :meth:`load` BEFORE pre-load eviction, so memory still being
        released by a slot evicted to make room is not read as a leak. A restart
        or swap that stops this slot's own engine first can still see its memory
        lag; with a warning as the outcome no re-sample wait is needed, and the
        text names the other explanation.

        The inputs are the amdgpu GTT counter, the KFD process count and this
        box's GPU holders: every other slot that is loading, up, unloading, or in
        ``error`` with its process possibly alive (``slow_stop``, or an active
        unit). The slot under load is left out and not even read (it holds nothing
        yet and must not vouch for itself, and ``status`` could run adoption on it
        mid-load), as are NPU and CPU slots. Any holder explains the memory, so no
        slot is ever sized: with one the answer is ``None``, and without one the
        whole counter is unexplained. Any reader that fails, or a figure the host
        does not expose, ends in ``None``.
        """
        if not getattr(provider, "gtt_leak_guard", False):
            return None
        try:
            from hal0.hardware import gpu_view
            from hal0.providers._gpu import kfd_proc_count
            from hal0.slots.gtt_guard import (
                GTT_LEAK_THRESHOLD_MB,
                gtt_leak_message,
                slot_may_hold_gpu_memory,
            )

            gpu = await asyncio.to_thread(gpu_view.sample)
            gtt_used_mb = gpu.gtt_used_mb
            # Cheap exits before the expensive slot sweep: below the threshold
            # nothing can be a leak, and any KFD process explains the memory.
            if gtt_used_mb is None or gtt_used_mb <= GTT_LEAK_THRESHOLD_MB:
                return None
            kfd_procs = await asyncio.to_thread(kfd_proc_count)
            if kfd_procs != 0:
                return None
            holders = []
            for s in await self.list(exclude=slot_name):
                # An ERROR slot's unit may still be up (the probe is only
                # worth making for the one state that depends on it).
                unit_active = s.state == SlotState.ERROR and await self._is_active(s.name)
                if slot_may_hold_gpu_memory(s, unit_active=unit_active):
                    holders.append(s)
            if holders:
                return None
            message = gtt_leak_message(
                gtt_used_mb=gtt_used_mb,
                resident_gpu_mb=0.0,
                resident_gpu_slots=0,
                kfd_procs=kfd_procs,
            )
        except Exception as exc:
            log.warning(
                "slot.gtt_guard_unreadable: %s: %s", slot_name, exc, extra={"slot": slot_name}
            )
            return None
        if message is not None:
            log.warning(
                "slot.gtt_leak_suspected: %s: %s",
                slot_name,
                message,
                extra={
                    "slot": slot_name,
                    "unexplained_gib": round(gtt_used_mb / 1024.0, 1),
                },
            )
        return message

    async def _guard_fabric_clock(
        self, slot_name: str, cfg: Mapping[str, Any] | None
    ) -> str | None:
        """Guard the Strix Halo NPU+GPU fabric-clock hazard (ROCm/TheRock#8709).

        Reads the fabric-clock state (:mod:`hal0.slots.fabric_clock_guard`) only
        when ``slot_name`` uses the NPU and some other slot uses the GPU (or
        vice versa) and that other slot is up, loading, or unloading. ``off``
        skips the check entirely; an unreadable state always warns, never
        raises (hal0's own container cannot write the sysfs files, only read
        them, so unreadable is the ordinary in-container case). Returns the
        warning text to store on the slot's state when the policy is ``warn``
        (or the state was unreadable), else ``None``; raises
        :class:`SlotFabricClockHazard` when the policy is ``refuse`` and the
        clock is readable and not held.

        Runs under ``_fabric_admission_lock`` end-to-end (review P1): the
        counterpart scan, the sysfs read, and — on success — reserving this
        slot in ``_fabric_pending`` all happen atomically, so a second
        concurrent cold load of the opposite device class cannot slip through
        the window between "no counterpart yet" and this slot's own STARTING
        transition becoming visible via :meth:`list`. The caller MUST pop its
        reservation (:meth:`_release_fabric_pending`) once the slot either
        fails to load or reaches a state `list()` reports on its own.
        """
        if self._fabric_clock_guard == "off":
            return None
        from hal0.slots.fabric_clock_guard import (
            fabric_clock_message,
            read_fabric_clock,
            slot_uses_gpu,
            slot_uses_npu,
        )

        device = (cfg or {}).get("device") if isinstance(cfg, Mapping) else None
        this_is_npu = device == "npu"
        eff_backend = _cfg_effective_backend(cfg) if cfg else None
        # review P2-4: CUDA targets a discrete NVIDIA GPU, not the gfx1151
        # iGPU this guard protects — never classify it as the "gpu" side.
        this_is_gpu = not this_is_npu and device not in (None, "cpu") and eff_backend != "cuda"
        if not this_is_npu and not this_is_gpu:
            return None
        async with self._fabric_admission_lock:
            try:
                others = await self.list(exclude=slot_name)
            except Exception as exc:  # pragma: no cover - defensive
                log.warning(
                    "slot.fabric_clock_guard_unreadable: %s: %s",
                    slot_name,
                    exc,
                    extra={"slot": slot_name},
                )
                return None
            counterpart_predicate = slot_uses_gpu if this_is_npu else slot_uses_npu
            # A live-but-unhealthy counterpart (ERROR with its unit/container
            # still running) is still occupying the GPU/NPU (review P1-2):
            # state.py's ERROR explicitly covers "process alive, engine
            # silent". Only a confirmed-dead ERROR slot is treated as
            # offline. Checked via the same liveness probe `load()` already
            # uses for its own ERROR branch (`_is_active`).
            counterparts: list[str] = []
            for s in others:
                if not counterpart_predicate(s):
                    continue
                if s.state in LIVE_COUNTERPART_STATES:
                    counterparts.append(s.name)
                elif s.state is SlotState.ERROR:
                    try:
                        live = await self._is_active(s.name)
                    except Exception:  # pragma: no cover - defensive
                        live = False
                    if live:
                        counterparts.append(s.name)
            # Pending reservations (review P1-1): a concurrent cold load that
            # already passed this guard but hasn't published STARTING yet.
            for pending_name, pending_class in self._fabric_pending.items():
                if pending_name == slot_name:
                    continue
                wants_gpu_counterpart = this_is_npu and pending_class == "gpu"
                wants_npu_counterpart = this_is_gpu and pending_class == "npu"
                if wants_gpu_counterpart or wants_npu_counterpart:
                    counterparts.append(pending_name)
            if not counterparts:
                self._fabric_pending[slot_name] = "npu" if this_is_npu else "gpu"
                return None
            try:
                state = await asyncio.to_thread(read_fabric_clock)
            except Exception as exc:  # pragma: no cover - defensive
                log.warning(
                    "slot.fabric_clock_guard_unreadable: %s: %s",
                    slot_name,
                    exc,
                    extra={"slot": slot_name},
                )
                return None
            npu_slot = slot_name if this_is_npu else (counterparts[0] if counterparts else None)
            gpu_slots = counterparts if this_is_npu else [slot_name]
            if state.readable and state.held:
                self._fabric_pending[slot_name] = "npu" if this_is_npu else "gpu"
                return None
            message = fabric_clock_message(state, npu_slot, gpu_slots)
            if not state.readable:
                log.warning(
                    "slot.fabric_clock_unreadable: %s: %s",
                    slot_name,
                    message,
                    extra={"slot": slot_name},
                )
                self._fabric_pending[slot_name] = "npu" if this_is_npu else "gpu"
                return message
            if self._fabric_clock_guard == "warn":
                log.warning(
                    "slot.fabric_clock_unheld: %s: %s",
                    slot_name,
                    message,
                    extra={"slot": slot_name},
                )
                self._fabric_pending[slot_name] = "npu" if this_is_npu else "gpu"
                return message
            raise SlotFabricClockHazard(message, details={"slot": slot_name})

    def _release_fabric_pending(self, slot_name: str) -> None:
        """Drop *slot_name*'s cross-slot fabric-clock reservation, if any.

        Called once the slot either becomes visible to `list()` on its own
        (STARTING published) or the load gives up — a reservation left behind
        would wrongly block the opposite device class forever.
        """
        self._fabric_pending.pop(slot_name, None)

    # ── NPU per-op exclusion (#3666) ─────────────────────────────────────────

    async def _npu_xdna_path(self, cfg: Mapping[str, Any], model_id: str | None) -> XdnaPath:
        """Fused or per-op for an xdna slot, as its launch would run *model_id*.

        Follows the launch env first (``GGML_XDNA_FUSED_LAYER=0`` forces per-op
        without reading the model), then the model's fit. An env the launch
        would refuse, or a model that cannot be found, is per-op: the side that
        excludes FLM.
        """
        try:
            env = _npu_conflict.xdna_launch_env(cfg)
        except Exception:
            return "per-op"
        model_path: str | None = None
        # ``[xdna].env`` values are not type-normalised on write: a TOML or JSON
        # integer 0 forces per-op exactly as the string does.
        if str(env.get("GGML_XDNA_FUSED_LAYER")).strip() != "0" and model_id:
            info = await self._resolve_model_info(
                model_id, provider=_cfg_effective_provider(dict(cfg))
            )
            model_path = str(info.get("path") or "") or None
        return await asyncio.to_thread(_npu_conflict.effective_xdna_path, env, model_path)

    async def _npu_role(
        self, cfg: Mapping[str, Any], model_id: str | None
    ) -> tuple[NpuRole | None, XdnaPath | None]:
        """This slot's NPU role with *model_id* bound, and its xdna path."""
        d = dict(cfg)
        if is_npu_trio_shadow(d):
            return None, None
        path: XdnaPath | None = None
        if is_xdna_slot(d):
            try:
                path = await self._npu_xdna_path(d, model_id)
            except Exception:
                # Same fail-safe as the peer side: a lookup that raises must not
                # escape admission (outside ``_load``'s try); per-op is the side
                # that excludes FLM.
                path = "per-op"
        return _npu_conflict.npu_role(d, path), path

    async def _npu_peers(self, slot_name: str) -> Sequence[NpuPeer]:
        """The other NPU slots as the conflict rule sees them.

        A peer in :data:`~hal0.slots.npu_conflict.NPU_HOLDING_STATES` holds
        the NPU; the rule reports one still loading as ``pending``. An ERROR
        slot whose unit is still running is presented as live (READY), as
        ``_guard_fabric_clock`` treats it: an FLM anchor in a crash loop is
        restarted by systemd and takes the NPU each time it comes up.
        """
        from hal0.slots.npu_conflict import NpuPeer

        peers: list[NpuPeer] = []
        for s in await self.list(exclude=slot_name):
            cfg = await self._maybe_load_config(s.name)
            if cfg is None or cfg.get("device") != "npu":
                continue
            state = s.state
            live = state in _npu_conflict.NPU_HOLDING_STATES
            if state is SlotState.ERROR:
                try:
                    live = await self._is_active(s.name)
                except Exception:  # pragma: no cover - defensive
                    live = False
                if live:
                    state = SlotState.READY
            path: XdnaPath | None = None
            if live and is_xdna_slot(cfg):
                try:
                    path = await self._npu_xdna_path(cfg, s.model_id or _model_default(cfg))
                except Exception:
                    # One peer whose model lookup fails must not turn every NPU
                    # admission into a raw error; per-op is the side that
                    # excludes FLM.
                    path = "per-op"
            pinned = live and await self.is_pinned(s.name)
            peers.append(NpuPeer(name=s.name, cfg=cfg, state=state, pinned=pinned, xdna_path=path))
        return peers

    @staticmethod
    def _npu_conflict_error(slot_name: str, conflict: NpuConflict) -> SlotNpuConflict:
        if conflict.pending:
            holders = ", ".join(conflict.holders)
            message = (
                f"{holders} is still loading on the NPU; wait for it to finish, or stop it first."
            )
        else:
            # Every surface shows this text, dashboard toasts included, so it
            # names the operator's choices before the API flag.
            message = (
                f"{conflict.reason}. Stop {', '.join(conflict.unloads)} first, or start "
                f"{slot_name} from the NPU tab (API: unload_npu_holder: true)."
            )
        return SlotNpuConflict(
            message,
            details={
                "slot": slot_name,
                "holders": list(conflict.holders),
                "holder_engine": conflict.holder_engine,
                "unloads": list(conflict.unloads),
                "pinned": conflict.pinned,
                "pending": conflict.pending,
                "reason": conflict.reason,
            },
        )

    async def _npu_verdict(
        self, slot_name: str, cfg: Mapping[str, Any], path: XdnaPath | None
    ) -> NpuConflict | None:
        """The conflict loading *slot_name* would cause. Caller holds the admission lock."""
        peers = await self._npu_peers(slot_name)
        return _npu_conflict.find_npu_conflict(slot_name, cfg, path, peers, dict(self._npu_pending))

    async def _admit_npu(
        self,
        slot_name: str,
        cfg: Mapping[str, Any],
        model_id: str | None,
        *,
        unload_holder: bool,
        token: object,
    ) -> None:
        """Admit *slot_name* onto the NPU or raise :class:`SlotNpuConflict`.

        Under ``_npu_admission_lock`` this scans the other slots and, when the
        load may go ahead, reserves the slot under *token* so a
        concurrent opposite load sees it as ``pending``. With ``unload_holder``
        a conflict that is not pending is resolved by unloading
        ``conflict.unloads`` (the holder and, for FLM, its shadows) AFTER the
        reservation is made and the admission lock released. ``unload()``
        enforces no pin (only the HTTP route does), so a pinned holder goes
        too. The caller must hold no slot lock and must release the
        reservation (:meth:`_release_npu_pending` with the same *token*) once
        STARTING is visible or the load ends; a failed holder unload releases
        it here.
        """
        # The role needs only this slot's config and model, so a slot that is
        # not on the NPU never queues on the admission lock.
        role, path = await self._npu_role(cfg, model_id or _model_default(dict(cfg)))
        if role is None:
            return
        async with self._npu_admission_lock:
            conflict = await self._npu_verdict(slot_name, cfg, path)
            if conflict is not None and (conflict.pending or not unload_holder):
                log.info(
                    "slot.npu_conflict_refused",
                    extra={"slot": slot_name, "holders": list(conflict.holders)},
                )
                raise self._npu_conflict_error(slot_name, conflict)
            self._npu_holds.setdefault(slot_name, set()).add(token)
            self._npu_pending[slot_name] = role
        if conflict is None:
            return
        log.info(
            "slot.npu_conflict_unloading_holder",
            extra={"slot": slot_name, "unloads": list(conflict.unloads)},
        )
        try:
            for name in conflict.unloads:
                await self.unload(name)
        except BaseException:
            self._release_npu_pending(slot_name, token)
            raise

    async def _admit_npu_for_load(
        self, slot_name: str, model_id: str | None, *, unload_holder: bool, token: object
    ) -> None:
        """``_load``'s admission, outside the slot lock; a refusal leaves the slot OFFLINE."""
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None:
            return  # the load itself reports the unreadable config
        try:
            await self._admit_npu(
                slot_name, cfg, model_id, unload_holder=unload_holder, token=token
            )
        except SlotNpuConflict:
            # ``_admit_npu`` raises before it reserves, so there is nothing of
            # this call's to release. A held slot lock means another caller is
            # mid-operation on this slot and owns its state: answer the 409
            # now rather than queue behind that load.
            lock = self._lock(slot_name)
            if not lock.locked():
                async with lock:
                    await self._settle_npu_refusal(slot_name, cfg)
            raise

    async def _admit_npu_locked(
        self, slot_name: str, model_id: str | None, *, token: object
    ) -> None:
        """``_load``'s admission when it must run under the slot lock: never unloads."""
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None:
            return
        try:
            await self._admit_npu(slot_name, cfg, model_id, unload_holder=False, token=token)
        except SlotNpuConflict:
            await self._settle_npu_refusal(slot_name, cfg)
            raise

    async def _settle_npu_refusal(self, slot_name: str, cfg: Mapping[str, Any]) -> None:
        """Leave a refused slot OFFLINE, as the fabric-clock refusal does. Slot lock held.

        A refusal is not a load failure: no ERROR, no crash-loop count. Only
        an OFFLINE slot, or an ERROR one whose unit is gone, is restamped
        OFFLINE; a slot another caller is loading or unloading, or one still
        running, is left to that caller, since this refusal started nothing.
        """
        current = self._current_state(slot_name)
        if current is SlotState.ERROR:
            try:
                if await self._is_active(slot_name):
                    return
            except Exception:  # pragma: no cover - defensive
                return
        elif current is not SlotState.OFFLINE:
            return
        await self._transition(slot_name, SlotState.OFFLINE, port=_cfg_port(dict(cfg)), force=True)

    def _stamp_npu_converge_warning(self, slot_name: str, warning: str | None) -> None:
        """Record (or retire, with ``None``) why a drifted slot was not re-converged.

        Slot lock held. A ``_load`` of a live slot whose TOML drifted into an
        NPU conflict (#3666) keeps the old unit serving; this leaves the reason
        on the state record's ``extra`` (surfaced in ``status()`` metadata and
        as its message), written the way ``update_config`` refreshes the
        ``extra`` mirrors: in place, with no state transition.
        """
        key = self._key(slot_name)
        rec = self._states.get(key)
        if rec is None or rec.extra.get("npu_conflict_warning") == warning:
            return
        new_extra = dict(rec.extra)
        if warning is None:
            new_extra.pop("npu_conflict_warning", None)
        else:
            new_extra["npu_conflict_warning"] = warning
        refreshed = SlotStateRecord(
            name=rec.name,
            state=rec.state,
            model_id=rec.model_id,
            port=rec.port,
            updated_at=time.time(),
            message=rec.message,
            extra=new_extra,
        )
        write_state_atomic(self._state_file_for(slot_name), refreshed)
        self._states[key] = refreshed

    async def _check_npu(
        self, slot_name: str, model_id: str | None, *, unload_holder: bool
    ) -> None:
        """``restart``/``swap``'s precheck: raise a conflict the load would raise.

        No reservation and no unload: it runs before the slot is torn down, so
        a refused restart or swap leaves everything as it was. A conflict the
        opt-in can resolve passes; the load that follows unloads the holder.
        """
        cfg = await self._maybe_load_config(slot_name)
        if cfg is None:
            return
        role, path = await self._npu_role(cfg, model_id or _model_default(cfg))
        if role is None:
            return
        async with self._npu_admission_lock:
            conflict = await self._npu_verdict(slot_name, cfg, path)
        if conflict is None:
            return
        if conflict.pending or not unload_holder:
            raise self._npu_conflict_error(slot_name, conflict)

    def _release_npu_pending(self, slot_name: str, token: object) -> None:
        """Drop the reservation *token* holds on *slot_name* (see :meth:`_admit_npu`).

        The slot stays reserved while any other load of it still holds one.
        Releasing a token that holds nothing (already released, or a call
        that never reserved) is a no-op.
        """
        holds = self._npu_holds.get(slot_name)
        if holds is None:
            return
        holds.discard(token)
        if not holds:
            del self._npu_holds[slot_name]
            self._npu_pending.pop(slot_name, None)

    @contextlib.asynccontextmanager
    async def _npu_reservation(self, slot_name: str, token: object) -> AsyncIterator[None]:
        """Release this ``_load`` call's NPU reservation however it leaves."""
        try:
            yield
        finally:
            self._release_npu_pending(slot_name, token)

    async def terminate(self, slot_name: str, *, timeout_s: float | None = None) -> None:
        """Stop the slot's container unit and deregister its upstream.

        Idempotent — stopping an already-stopped unit is a no-op.

        Public because callers that need to release VRAM directly can
        do so without going through ``unload()``'s state-machine
        ceremony.

        ``timeout_s`` bounds the wait on the (synchronous, executor-run)
        systemd stop; ``None`` uses :attr:`_terminate_timeout_s`, widened for a
        runtime that declares a shutdown grace
        (:func:`hal0.providers.container.terminate_budget_s`: halogen's engine
        needs up to 120 s, so a 150 s stop bound and a 160 s wait) so the wait
        never ends before ``unload_sync``'s teardown does. Every caller that stops
        a unit without naming a bound (``unload``, ``restart``, the
        output-sanity teardown, the drifted re-converge) gets it. The bound
        matters because ``systemctl stop`` against an already-``failed`` unit
        can block indefinitely — unbounded, that wedged the whole restart and
        left the CLI ReadTimeout'ing with the unit never relaunched (#1224).

        We cannot kill the executor thread, so on expiry we abandon the wait
        and raise :class:`SlotTerminateTimeout`. Callers that must make
        progress regardless (``restart``'s best-effort cleanup, the drifted
        re-converge in ``load``) suppress it and press on; the abandoned
        thread retires on its own if the stop ever returns.
        """
        cfg = await self._maybe_load_config(slot_name)
        # Resilient to the slot config being missing — terminate should
        # never fail just because someone deleted the TOML between load
        # and unload. Synthesise an empty cfg so the provider's
        # no-model-to-unload branch fires.
        if cfg is None:
            cfg = {"name": slot_name}

        # Stop the systemd unit + deregister upstream.
        from hal0.providers.container import container_provider, terminate_budget_s

        cfg_dict = _cfg_to_dict(cfg)
        budget = self._terminate_timeout_s if timeout_s is None else timeout_s
        if timeout_s is None:
            grace_budget = terminate_budget_s(cfg_dict)
            if grace_budget is not None:
                budget = max(budget, grace_budget)
        stop = asyncio.get_event_loop().run_in_executor(
            None, container_provider().unload_sync, cfg_dict
        )
        try:
            await asyncio.wait_for(asyncio.shield(stop), timeout=budget)
        except TimeoutError as exc:
            # shield() keeps the executor future alive (wait_for would
            # otherwise cancel it, which does nothing to the thread but does
            # surface a spurious CancelledError when it finally completes).
            log.warning(
                "slot.terminate_timeout",
                extra={"slot": slot_name, "timeout_s": budget},
            )

            # #2738: the teardown keeps running in the executor. When it
            # finishes, deregister the upstream here so a late success leaves
            # the same registry a prompt one would — no reliance on a stale
            # registration masking the slot until the next api restart.
            def _late_deregister(fut: asyncio.Future[Any]) -> None:
                if fut.cancelled() or fut.exception() is not None:
                    return
                self._deregister_container_upstream(slot_name)

            stop.add_done_callback(_late_deregister)
            timeout_exc = SlotTerminateTimeout(
                f"stopping slot {slot_name!r} did not return within {budget}s"
            )
            timeout_exc.pending = stop  # type: ignore[attr-defined]
            raise timeout_exc from exc
        self._deregister_container_upstream(slot_name)

    # ── slot CRUD ────────────────────────────────────────────────────────────

    async def create(
        self,
        slot_name: str,
        slot_cfg: SlotConfig | dict[str, Any],
    ) -> Slot:
        """Create a new dynamic slot's persistent on-disk state.

        Writes ``/etc/hal0/slots/<name>.toml`` and an initial
        ``state.json`` (OFFLINE). Does NOT start the slot — that's
        ``load()``'s job.

        Does not render the systemd unit — that happens on first
        ``load()``. The TOML is the only on-disk artefact at create
        time.

        PR-11 (plan §5.3): rejects a second ``device=npu,
        type=llm, enabled=true`` slot — the AMDXDNA hardware context
        admits exactly one NPU LLM at a time. Disabled NPU LLM slots
        coexist; only the live anchor count is bounded.

        TOML serialisation routes through
        :func:`hal0.slot_config.write_slot_toml` — the single
        slots/*.toml write path (issue #697).

        The name must match the slot name rule
        (:func:`hal0.slots.naming.is_valid_slot_name`) for every caller, not
        only the HTTP route: it becomes file names and the unit name.
        """
        if not is_valid_slot_name(slot_name):
            raise SlotConfigError(
                f"slot name {slot_name!r} is not allowed: use {SLOT_NAME_RULE}",
                details={"slot": slot_name},
                code="slot.invalid_name",
            )
        cfg_dict = _cfg_to_dict(slot_cfg)
        # The name is the slot_name argument and the id is hal0's: a body that
        # carries another name, or any id, is refused (slot.identity_key_denied).
        reject_identity_change({"name": slot_name}, cfg_dict)
        # The in-process write boundary (ADR-0029 §5): a payload carrying a
        # profile-owned tuning key (slot.tuning_key_denied), a llama-server
        # option in [server].env (slot.llama_env_denied) or a key removed from
        # the schema (slot.removed_key_denied) is refused before any
        # derivation or disk write, in-process creates included — the same
        # screen the HTTP routes and ``update_config`` run.
        guard_slot_write_payload(cfg_dict)
        # #1830: for an embedding/reranking/TTS/STT/image slot the profile is
        # not only a tune, it is the mode flag (``--embedding`` /
        # ``--reranking``) or the runtime engine; without it the slot loads to
        # ``state=ready`` and 501s its own endpoint. A slot created with no
        # profile gets the one its TYPE implies (vetoed by the fit check;
        # ``llm`` slots infer nothing and launch with ``chat``).
        if not cfg_dict.get("profile"):
            implied = type_implied_profile(cfg_dict)
            if implied:
                cfg_dict["profile"] = implied
                log.info(
                    "slot.profile_inferred_from_type",
                    extra={
                        "slot": slot_name,
                        "type": cfg_dict.get("type"),
                        "device": cfg_dict.get("device"),
                        "profile": implied,
                    },
                )
        # spec-hw-slot-ownership §2/§3: no model-driven runner/image adoption on
        # create. The runner is the slot's own ``binary`` field (default ""),
        # from which the launch path derives the image via
        # ``RUNNER_IMAGES[binary]`` or ``runner_for_backend(device)`` when unset;
        # ``image_pin`` stays null. An operator sets ``binary``/``image_pin``
        # explicitly if they want a non-default runner/image — the model never
        # writes one onto the slot.
        # Reject (or normalize) an incoherent device/profile backend pairing
        # before it ever lands on disk — the door the dashboard left open for
        # the utility slot (vulkan device + rocm-dnse profile). Every field is
        # "new" at create time, so a conflicting device+profile is an explicit
        # operator error and raises.
        # A ggml-xdna slot created with no profile takes the seeded ``xdna``
        # profile (runner xdna, ctx 8192, vision off) rather than none; an
        # explicit profile is kept as sent.
        if cfg_dict.get("binary") == "xdna" and not cfg_dict.get("profile"):
            cfg_dict["profile"] = "xdna"
        _reconcile_device_profile(cfg_dict, set(cfg_dict.keys()))
        check_runner_family(cfg_dict, set(cfg_dict.keys()))
        # Same [tune] validation, guard and normalization as the update path.
        if "tune" in cfg_dict:
            guard_and_normalize_tune(cfg_dict, {"tune": cfg_dict["tune"]})
        if "xdna" in cfg_dict:
            guard_and_normalize_xdna(cfg_dict, {"xdna": cfg_dict["xdna"]})
        guard_xdna_slot_shape(cfg_dict)
        self._refuse_xdna_in_flm_port_group(slot_name, cfg_dict)
        await self._check_npu_exclusivity(slot_name, cfg_dict)
        # SC-4, first-of-type: the create modal no longer asks "make this the
        # default?" — the FIRST slot of a type silently becomes that type's
        # default (there is nothing yet to conflict with), and re-pointing it
        # afterwards is the explicit "Set as default" row action on the slot
        # list. Only fills an absent/false marker: an explicit
        # ``default=true`` from the caller is left alone and still goes
        # through the uniqueness guard below.
        if cfg_dict.get("default") is not True:
            type_ = cfg_dict.get("type")
            if type_ and not any(
                peer.get("type") == type_
                for _peer_name, peer in _iter_peer_configs(slot_name, None)
            ):
                cfg_dict["default"] = True
        # SC-4: refuse a second default=true slot of the same type before
        # the TOML lands on disk (belt to default_slot_for's routing-time
        # suspenders). Fast fast path when this write isn't a new default.
        await self._check_default_uniqueness(slot_name, cfg_dict)
        # Bilingual clobber guard: resolve to <id>.toml when a slot of this
        # name is already id-keyed on disk, so a duplicate create() is refused
        # instead of writing a name-keyed sibling next to the id file (split-
        # brain). A genuinely-new slot has no <id>.toml, so this is <name>.toml
        # exactly as before and new slots stay name-keyed until the seam flip.
        cfg_path = self._config_file_for(slot_name)
        # TOCTOU fix: the exists-check + write below used to run unlocked, so
        # two concurrent create() calls (all callers are async — api routes,
        # orchestrator, stacks _create_missing_slots) could both pass the
        # check and the loser clobbered the winner's TOML. Serialize
        # in-process on the per-slot asyncio lock and cross-process on the
        # coarse slot-TOML file lock so the SC-5 guard is race-free.
        async with self._lock(slot_name):
            with slot_write_lock():
                # SC-5: refuse to clobber an existing slot's config. Without
                # this, a duplicate create() overwrote the on-disk TOML and
                # force-reset state.json to OFFLINE, orphaning any running
                # container. Most internal reconcile callers pre-check
                # cfg_path.exists() before create() (orchestrator, backends,
                # stacks._create_missing_slots), so they never reach this
                # guard; install/orchestrate does NOT pre-check but wraps
                # create() in a best-effort except, so a duplicate degrades
                # to a per-slot error rather than a crash. add_slot and
                # POST /api/slots surface the conflict to the caller.
                if cfg_path.exists():
                    raise SlotConfigError(
                        f"slot {slot_name!r} already exists; use update to modify it",
                        details={"slot": slot_name, "config": str(cfg_path)},
                    )
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    write_slot_toml(cfg_path, cfg_dict)
                except OSError as exc:
                    raise SlotConfigError(
                        f"failed to write slot config {cfg_path}: {exc}",
                        details={"slot": slot_name},
                    ) from exc
                self._invalidate_cfg_cache(slot_name)

                # §11.1/§11.2: assign the opaque id + route the port through the
                # single authority. The granted port is written back into the
                # TOML (the field becomes the read-only mirror of the claim).
                # Best-effort: an authority hiccup falls back to the TOML port.
                ident = self._ensure_identity(slot_name, cfg_dict)
                if ident is not None and self._port_authority is not None:
                    _, _, grp, _ = self._derive_identity_fields(slot_name, cfg_dict)
                    preferred = _cfg_port(cfg_dict) or None
                    try:
                        granted = self._port_authority.acquire(
                            ident.id,
                            preferred=preferred,
                            coresident_group=grp,
                            owner_label=f"slot:{slot_name}",
                        )
                    except Exception as exc:
                        log.warning(
                            "slot.port_acquire_failed",
                            extra={"slot": slot_name, "error": str(exc)},
                        )
                        granted = None
                    if granted is not None and granted != _cfg_port(cfg_dict):
                        cfg_dict["port"] = granted
                        with contextlib.suppress(OSError):
                            write_slot_toml(cfg_path, cfg_dict)
                            self._invalidate_cfg_cache(slot_name)

            # Initialise state.
            await self._transition(
                slot_name,
                SlotState.OFFLINE,
                port=_cfg_port(cfg_dict),
                model_id=_model_default(cfg_dict) or None,
                extra={
                    # W3: seed the device-derived effective backend, not a
                    # hardcoded "vulkan" default — the slot's ``device`` is what
                    # will actually run. ``status()`` re-derives from the TOML on
                    # every read, so this is only a fallback, but keeping it
                    # honest avoids a transient lie before the first status call.
                    "backend": _cfg_effective_backend(cfg_dict) or "vulkan",
                    # The provider the launch dispatch picks (the profile's
                    # runtime family), not a hard-coded llama-server.
                    "provider": _cfg_effective_provider(cfg_dict),
                },
                force=True,
            )
        # The name exists again — a deleted-seed tombstone (if any) is now
        # stale; forget it so future seeding decisions see current intent.
        from hal0.install.static_seeds import clear_seed_tombstone

        clear_seed_tombstone(slot_name)
        return await self.status(slot_name)

    async def delete(self, slot_name: str, *, force: bool = False) -> None:
        """Delete a slot. Only a pinned slot is protected (without ``force``).

        Seeded slots are deletable like any other: capability slots are
        recreated on demand when their capability is re-enabled in settings
        (the orchestrator's ``_ensure_slot_exists``), and deleting a static
        seed writes a tombstone (:mod:`hal0.install.static_seeds`) so the
        boot-time seeding pass honours the deletion instead of resurrecting
        the slot. Recreating the name clears the tombstone.

        §21.10 operator-pin hardening: a pinned slot (default-pinned anchor
        or ``SlotConfig.pinned = true``) is refused without ``force=True`` —
        HTTP 409 ``slot.pinned`` — so an accidental delete can't take down
        an always-warm anchor.
        """
        slot_name = self._resolve_alias(slot_name)
        # Existence first: deleting an unknown slot is a 404, not a pinned
        # 409 (the default-pinned anchor names would otherwise 409 even when
        # no such slot exists on disk).
        self._ensure_known(slot_name)
        if not force and await self.is_pinned(slot_name):
            raise SlotPinned(
                f"slot {slot_name!r} is pinned — pass force=true to delete it anyway",
                details={"slot": slot_name, "pinned": True},
            )
        # Make sure it's stopped first.
        current = self._current_state(slot_name)
        if current != SlotState.OFFLINE:
            await self.unload(slot_name)

        # §11.2/§11.1: release the port claim (audit trail preserved via
        # released_at) and drop the identity row before the on-disk artefacts.
        # Best-effort — a store hiccup must not block the delete.
        ident = self._identity_row(slot_name)
        if ident is not None:
            if self._port_authority is not None:
                with contextlib.suppress(Exception):
                    self._port_authority.release(ident.id)
            with contextlib.suppress(Exception):
                self._identity.delete(ident.id)

        # Remove state.json and the slot config (bilingual: the id-keyed
        # <id>.toml / <id>/state.json when this slot was migrated, else the
        # name-keyed artefacts). Resolve BEFORE dropping the identity row above
        # would matter, but the id row is already gone — so also sweep the
        # name-keyed siblings to catch a half-migrated leftover.
        for path in (
            self._state_file_for(slot_name),
            self._config_file_for(slot_name),
            self._state_file(slot_name),
            self._config_file(slot_name),
        ):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        # The per-slot working directory (/var/lib/hal0/slots/<name>/, and
        # its id-keyed sibling once migrated) holds nothing but state.json —
        # unlinked above — so it is always empty at this point. rmdir()
        # rather than leaving it behind as litter (#1796); best-effort and
        # non-fatal (a stray extra file some other component dropped there
        # must not turn a slot delete into an error, it just leaves that one
        # dir behind for a human to look at).
        dirs_to_prune = [paths.slot_data_dir(slot_name)]
        if ident is not None:
            dirs_to_prune.append(paths.slot_data_dir(str(ident.id)))
        for slot_dir in dirs_to_prune:
            with contextlib.suppress(FileNotFoundError, OSError):
                slot_dir.rmdir()
        # Drop in-memory bookkeeping last. Resolve the handle BEFORE forgetting
        # the binding (and note the identity row was just deleted, so peek the
        # cached handle rather than re-resolving through the store).
        key = self._peek_key(slot_name)
        if key is not None:
            self._states.pop(key, None)
            self._locks.pop(key, None)
            self._last_used.pop(key, None)
            self._cfg_cache.pop(key, None)
        self._forget_key(slot_name)

        # Deleting a static seed leaves a tombstone so the boot-time seeding
        # pass honours the deletion (it would otherwise re-copy the seed TOML
        # on the next start — the old "undeletable seeded slot" behaviour).
        # STATIC seeds only: the NPU trio (flm-stt/flm-embed) is reconciled
        # from the anchor by reconcile_trio_slots, which does not consult
        # tombstones — a trio deletion is ephemeral by contract.
        from hal0.install.static_seeds import STATIC_SEED_SLOTS, add_seed_tombstone

        if slot_name in STATIC_SEED_SLOTS:
            add_seed_tombstone(slot_name)

        # Reconcile capability intent: a deleted capability slot must not
        # leave its capabilities.toml selection enabled — the orchestrator
        # would treat the file as converged and never recreate the slot,
        # while the dashboard shows the capability "on" with nothing behind
        # it. Best-effort; re-enabling in settings recreates the slot.
        try:
            from hal0.capabilities.orchestrator import disable_selections_for_slot

            disable_selections_for_slot(slot_name)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning(
                "slot.capability_selection_release_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )

    async def update_config(
        self,
        slot_name: str,
        updates: dict[str, Any],
    ) -> Slot:
        """Apply partial updates to a slot's TOML.

        Rewriting the TOML is enough — the container unit is re-rendered
        from it on the next load/restart.
        """
        slot_name = self._resolve_alias(slot_name)
        self._ensure_known(slot_name)
        # Bilingual: write back to the same key the slot lives under on disk
        # (<id>.toml when id-keyed) so an update never spawns a name-keyed
        # sibling next to the id-keyed file (the split-brain this lane closes).
        cfg_path = self._config_file_for(slot_name)
        # The whole read→merge→guard→write below is one cross-process
        # critical section (slot_write_lock): a concurrent CLI / stacks /
        # capabilities writer can no longer interleave its own RMW and drop
        # this update. Everything awaited inside is sync at heart (plain
        # file IO) so the event loop never actually suspends while the
        # advisory lock is held — do not introduce real awaits here.
        with slot_write_lock():
            cfg = await self._load_slot_config(slot_name)
            cfg_dict = _cfg_to_dict(cfg)
            # One-level deep merge for nested TOML tables ([model], [server])
            # plus the #585 ctx_size→context_size fold and device↔profile
            # backend coherence, via the shared ``reconcile_slot_updates``
            # pipeline — the SAME projection the SlotConfigStore and the
            # stacks apply engine use, so the writers can't silently diverge.
            #
            # A bare shallow ``dict.update`` replaced a sub-table wholesale,
            # so a partial ``PUT /config`` body like ``{"model":
            # {"ctx_size": N}}`` silently dropped sibling keys — most
            # damagingly ``[model].default`` (the model name). The merge
            # touches only the fields the update carries; scalars and lists
            # still replace wholesale. Device/profile coherence: a profile
            # switch re-derives device (the drawer path that previously left
            # a vulkan device under a rocm-dnse profile), a cross-backend
            # device flip re-points the profile (the POST /backend path,
            # which writes device only), and an explicit conflicting pair
            # raises. Only the field(s) the caller changed drive
            # reconciliation.
            #
            # ``reconcile_and_guard_slot_config`` also runs the write
            # boundary on the payload FIRST (ADR-0029 §5: tuning keys,
            # [server].env llama options and removed keys are refused, so an
            # in-process caller can't persist a slot that then fails to load
            # as ``slot.unconverted``), and, on the merged config, the
            # cross-slot guards: PR-11 (a second model-bound device=npu,
            # type=llm anchor, plan §5.3) and SC-4 (a second default=true of a
            # type; ``changed_keys`` is the update's own key set, so an
            # unrelated edit to a slot caught in a pre-existing
            # two-defaults-on-disk state is not rejected for a conflict it did
            # not create). Returns a fresh dict — rebind ``cfg_dict``.
            cfg_dict = reconcile_and_guard_slot_config(slot_name, cfg_dict, updates)
            # A write that makes the slot xdna while its identity row is still
            # in FLM's port group would launch on FLM's port: refused.
            changed = set(updates) | set(
                updates["slot"] if isinstance(updates.get("slot"), dict) else ()
            )
            if changed & {"binary", "device"}:
                self._refuse_xdna_in_flm_port_group(slot_name, cfg_dict)

            try:
                write_slot_toml(cfg_path, cfg_dict)
            except OSError as exc:
                raise SlotConfigError(
                    f"failed to rewrite {cfg_path}: {exc}",
                ) from exc
            self._invalidate_cfg_cache(slot_name)

        # Config edit is operator intent: the crash cause was presumably
        # fixed, so the crash-loop breaker must not refuse the next load.
        self.reset_load_failures(slot_name)

        # Issue #359: invalidate stale top-level metadata in state.json
        # whenever the operator's update changes a field that's also
        # carried in ``extra``. ``_transition()`` shallow-merges extras
        # (intentional — provider/backend stamped at create-time survive
        # start→warm→ready), so without an explicit fix here the persisted
        # ``extra.backend`` survives a ``POST /api/slots/{name}/backend``
        # forever. ``status()`` short-circuits to this stale value as
        # long as the unit stays active (the adoption probe never
        # re-runs once ``rec`` exists).
        #
        # Only touch keys the caller actually changed — leave the rest of
        # ``extra`` (adopted flag, modelless_ready_blocked, etc.) alone.
        rec = self._states.get(self._key(slot_name)) or read_state(self._state_file_for(slot_name))
        if rec is not None:
            # ``backend`` is not a slot key (``device`` is); its mirror is
            # re-derived from ``device`` / ``profile`` below.
            mirrored = {"provider"}
            dirty = mirrored & updates.keys()
            new_extra = dict(rec.extra)
            for key in dirty:
                new_extra[key] = cfg_dict.get(key)
            # W3: a ``device`` change (the canonical path —
            # POST /api/slots/{name}/backend rewrites ``device`` only, never
            # ``backend``) must re-derive the mirrored ``extra.backend`` token
            # too, or state.json keeps advertising the stale seeded backend
            # forever. Without this the chip thrashes back to the old value
            # on the next status read that trusts the mirror. A ``profile``
            # change can also move the effective backend now (it re-derives
            # ``device`` via _reconcile_device_profile), so refresh the mirror
            # for either trigger off the reconciled cfg.
            if "device" in updates or "profile" in updates or "binary" in updates:
                eff = _cfg_effective_backend(cfg_dict)
                if eff is not None:
                    new_extra["backend"] = eff
                    dirty = dirty | {"backend"}
            if dirty:
                refreshed = SlotStateRecord(
                    name=rec.name,
                    state=rec.state,
                    model_id=rec.model_id,
                    port=rec.port,
                    updated_at=time.time(),
                    message=rec.message,
                    extra=new_extra,
                )
                write_state_atomic(self._state_file_for(slot_name), refreshed)
                self._states[self._key(slot_name)] = refreshed

        return await self.status(slot_name)

    async def reconcile_unconfigured_slots(self) -> None:
        """One-shot startup pass: clear stuck ERROR on unconfigured slots.

        Before the empty-default short-circuit in :meth:`load`, slots
        with no ``model.default`` would get stamped ERROR every time
        the reconciler dispatched a load with an empty model name.
        Existing state.json snapshots from that era persist the red
        dot even after this fix lands. This pass rewrites them to
        OFFLINE with a "pick a model" message so the dashboard
        re-renders correctly without requiring the operator to click
        each slot.

        Best-effort — failures are logged and don't block startup.

        Reads in-memory state + state.json directly. Deliberately
        avoids :meth:`list` (which would trigger adoption probes) and
        :meth:`_maybe_adopt_running_slot` (which would flip slots to
        READY without a load) — this pass is a state-machine cleanup,
        not a fresh status check.
        """
        # Walk slot configs on disk via the bilingual enumerator so an id-keyed
        # <id>.toml surfaces under its real name (never the digit stem), and
        # hydrate state.json into _states the same way _current_state does —
        # without going through status() (no adoption probes).
        try:
            configured = self._iter_configured_slots()
        except OSError as exc:
            log.warning(
                "slot.reconcile_unconfigured_dir_failed",
                extra={"error": str(exc)},
            )
            return
        for _sid, slot_name, _cfg_path in configured:
            try:
                rec = self._states.get(self._key(slot_name)) or read_state(
                    self._state_file_for(slot_name)
                )
                if rec is None or rec.state != SlotState.ERROR:
                    continue
                msg = (rec.message or "").lower()
                # Cache the hydrated record so _transition compares
                # against the right baseline.
                self._states[self._key(slot_name)] = rec
                # Pre-fix "no model.default set" ERRORs → OFFLINE+CTA.
                if "no model.default set" in msg:
                    cfg = await self._maybe_load_config(slot_name)
                    if cfg is not None and _model_default(cfg):
                        # TOML now has a default — leave the ERROR
                        # alone so the operator sees that something
                        # else went wrong.
                        continue
                    await self._transition(
                        slot_name,
                        SlotState.OFFLINE,
                        message="no default model — pick one from the dropdown",
                        force=True,
                    )
                    continue
            except Exception as exc:
                log.warning(
                    "slot.reconcile_unconfigured_failed",
                    extra={"slot": slot_name, "error": str(exc)},
                )

    async def reconcile_npu_trio_slots(self) -> int:
        """See :func:`hal0.slots.npu.trio.reconcile_trio_slots`."""
        return await _npu_reconcile_trio_slots(self)

    async def bind_model_default_if_modelless(self, slot_name: str, model_id: str) -> str:
        """Bind ``[model].default`` only if the slot is still MODEL-LESS.

        The atomic twin of :meth:`_persist_model_default`, for the
        install-time reuse path (#4424): a slot the installer REUSED (it
        already existed on disk) must not have an operator's pick stamped
        over it while its pull was in flight.

        The check and the write happen in ONE ``slot_write_lock()``
        critical section — the same coarse cross-process lock every other
        slot-TOML read-modify-write takes — so a concurrent
        ``update_config`` / CLI edit cannot slip between "the slot is
        model-less" and "the model is written". A check-then-write
        outside the lock would race exactly there.

        Returns what the slot names afterwards:

          * ``model_id`` — the slot was model-less and now names *model_id*;
          * the EXISTING id — the slot already named a model; the operator's
            pick wins and nothing is written;
          * ``""`` — the slot could not be read, could not be written, or
            has no config file any more (the slot was deleted while the
            pull ran). Nothing was bound.

        Never raises: this runs on the pull-activation path, where a
        failure must not abort the pull driver.
        """
        if not model_id:
            return ""
        try:
            with slot_write_lock():
                try:
                    cfg = await self._load_slot_config(slot_name)
                except SlotNotFound:
                    # The slot went away while its pull ran — there is
                    # nothing to bind to.
                    return ""
                cfg_dict = _cfg_to_dict(cfg)
                existing_model = cfg_dict.get("model")
                base_model = existing_model if isinstance(existing_model, dict) else {}
                current = str(base_model.get("default") or "")
                if current:
                    # An operator's pick (or an earlier bind) — it wins.
                    return current
                cfg_dict = {**cfg_dict, "model": {**base_model, "default": model_id}}
                cfg_path = self._config_file_for(slot_name)
                try:
                    write_slot_toml(cfg_path, cfg_dict)
                except OSError as exc:
                    log.warning(
                        "slot.bind_model_default_failed",
                        extra={"slot": slot_name, "model_id": model_id, "error": str(exc)},
                    )
                    return ""
                self._invalidate_cfg_cache(slot_name)
            return model_id
        except Exception as exc:
            log.warning(
                "slot.bind_model_default_failed",
                extra={"slot": slot_name, "model_id": model_id, "error": str(exc)},
            )
            return ""

    async def _persist_model_default(self, slot_name: str, model_id: str) -> None:
        """Write ``[model] default = <model_id>`` into the slot's TOML.

        Preserves every other key — only the ``model.default`` field is
        rewritten. Used by :meth:`load` after a successful explicit-
        model load (i.e. swap path) so the next reconciliation pass
        reads the right default instead of drifting back to the empty
        seed value that produced the "no model.default set" ERROR.

        Atomic via :func:`hal0.slot_config.write_slot_toml` — the single
        slots/*.toml write path (issue #697). Failures bubble up so the
        caller can log + soft-fail without affecting the live load state.
        """
        # Cross-process RMW guard: read + rewrite under the shared slot-TOML
        # lock so a concurrent update_config / stacks apply can't be dropped.
        with slot_write_lock():
            cfg = await self._load_slot_config(slot_name)
            cfg_dict = _cfg_to_dict(cfg)
            existing_model = cfg_dict.get("model")
            base_model = existing_model if isinstance(existing_model, dict) else {}
            cfg_dict = {**cfg_dict, "model": {**base_model, "default": model_id}}

            # Bilingual: rewrite the same on-disk key (<id>.toml when id-keyed).
            cfg_path = self._config_file_for(slot_name)
            try:
                write_slot_toml(cfg_path, cfg_dict)
            except OSError as exc:
                raise SlotConfigError(
                    f"failed to persist model.default to {cfg_path}: {exc}",
                    details={"slot": slot_name, "model_id": model_id},
                ) from exc
            self._invalidate_cfg_cache(slot_name)

    async def _check_npu_exclusivity(
        self,
        slot_name: str,
        cfg_dict: dict[str, Any],
    ) -> None:
        """Reject a write that would land a second NPU LLM anchor.

        Plan §5.3: the AMDXDNA hardware context admits ONE ``device=npu,
        type=llm`` slot **with a model bound** at a time. Model-less NPU LLM
        slots are inert config and may coexist freely (the shipped ``flm``
        seed is one), but two model-bound anchors cannot be configured — so
        since #1369 the model write IS the write that 409s. This guard runs
        on every ``create()`` and ``update_config()`` so the constraint holds
        before any TOML hits disk.

        Cheap fast path: the slot being written doesn't claim the anchor
        (not ``device=npu, type=llm``, or has no ``[model].default``) → no
        possible violation, return.

        On the slow path we walk the other configured slots to see whether
        any pre-existing NPU LLM already has a model. Reading the writer's
        own slot from disk is skipped — the in-memory ``cfg_dict`` IS the
        authoritative new state.

        Thin async wrapper (kept for the public method surface and test
        monkeypatchability) over the module-level sync
        :func:`check_npu_exclusivity`, which the stacks apply engine
        shares so its writes obey the same guard.
        """
        check_npu_exclusivity(slot_name, cfg_dict)
        check_npu_autoload_conflict(slot_name, cfg_dict, model_path_for=registry_model_path)

    async def _check_default_uniqueness(
        self,
        slot_name: str,
        cfg_dict: dict[str, Any],
        *,
        changed_keys: set[str] | None = None,
    ) -> None:
        """Reject a write that would land a second ``default=true`` per type.

        SC-4 (ARCHITECTURE.md §defaults): exactly one ``default = true`` slot
        is allowed per ``type``. :meth:`default_slot_for` already raises
        at routing time when two defaults slip onto disk; this guard is
        the belt to that suspenders — it refuses the offending write on
        every ``create()`` and ``update_config()`` so the second default
        never reaches disk.

        Cheap fast path: the write only introduces a conflict when the
        slot being written is itself ``default=true``. A write that
        clears or leaves the default alone can't create a new collision,
        so it returns immediately (mirrors the NPU guard's "not the
        constrained kind → return"). We deliberately do NOT retroactively
        reject writes to unrelated slots just because two stale defaults
        already exist on disk — that's the routing check's job, and
        firing here would brick legitimate edits.

        On the slow path we walk the other configured slots, keying on
        the merged ``cfg_dict``'s own ``type``, and collect any peer of
        the same type that is already ``default=true``. Reading the
        writer's own slot is skipped — the in-memory ``cfg_dict`` IS the
        authoritative new state.

        Thin async wrapper (kept for the public method surface and test
        monkeypatchability) over the module-level sync
        :func:`check_default_uniqueness`, which the stacks apply engine
        shares so its writes obey the same guard.

        ``changed_keys`` narrows the guard to writes that actually touch
        ``default`` — see :func:`check_default_uniqueness`. ``None`` (the
        default) validates the full merged dict, which is what ``create()``
        wants.
        """
        check_default_uniqueness(slot_name, cfg_dict, changed_keys=changed_keys)

    # ── idle / wake-on-request ───────────────────────────────────────────────

    def bump_last_used(self, slot_name: str) -> None:
        """Record activity on a slot — called from request dispatch paths.

        Tier-2 idle-management: the idle monitor (see
        :meth:`start_idle_monitor`) polls these timestamps and transitions
        long-idle READY slots to IDLE.  The dispatcher's ``serving()``
        context also bumps on every request boundary so a steady stream
        keeps the slot READY.
        """
        self._last_used[self._key(slot_name)] = time.time()

    def last_used(self, slot_name: str) -> float | None:
        return self._last_used.get(self._key(slot_name))

    # ── PULLING ──────────────────────────────────────────────────────────────
    #
    # ``load()`` consults ``_needs_pull`` before the STARTING transition.
    # The default cache check looks the model up in ``ModelRegistry`` and
    # verifies the file at ``Model.path`` exists on disk.  Tests inject a
    # custom predicate to force-trigger or skip PULLING deterministically.

    def _needs_pull(self, model_id: str) -> bool:
        """True when load() must flip through PULLING before STARTING.

        Returns ``False`` if no ``pull_runner`` was wired — the legacy
        offline→starting path is preserved for callers that handle their
        own model staging (installer, integration tests).

        Raises:
            RegistryUnavailableError: When the cache check could not
                consult the registry at all (registry outage).  This is
                NOT swallowed: silently treating an unreachable registry
                as "cached" skips PULLING and launches a container
                against a maybe-missing file, which then crash-loops with
                an unrelated-looking error.  The structured
                ``model.registry_unavailable`` code surfaces the real
                cause to the API caller instead.
        """
        if self._pull_runner is None:
            return False
        try:
            return not bool(self._model_cache_check(model_id))
        except RegistryUnavailableError:
            raise
        except Exception as exc:
            # Defensive: a buggy *injected* cache check must not break
            # load().  Log and treat as "cached" so we fall through to
            # STARTING and the slot's own probe surfaces the real failure.
            # (The default check never lands here: it maps registry
            # outages to RegistryUnavailableError above.)
            log.warning(
                "slot.cache_check_failed",
                extra={"model_id": model_id, "error": str(exc)},
            )
            return False

    def _resolve_servable_model(self, model_id: str, cfg: SlotConfig | dict[str, Any]) -> str:
        """Resolve a slot's configured model id to one that can actually serve.

        THIN DELEGATOR (ML-2/ML-3 — the deferred P3-slots extraction): the
        actual heuristic lives in
        :func:`hal0.registry.fallback.resolve_servable_model` now — this
        method exists only so every existing call site
        (``self._resolve_servable_model(...)``) and test
        (``SlotManager._resolve_servable_model``) keeps working unchanged.
        See that function's docstring for the full contract.

        A ComfyUI slot is exempt: its model is a catalog image model ComfyUI
        reads from its own tree, so the LLM registry (and its outages) is
        irrelevant to it — the same carve-out as the pull gate in ``load``.
        """
        if _is_comfyui_cfg(cfg):
            return model_id
        return _registry_fallback.resolve_servable_model(model_id, cfg)

    @staticmethod
    def _fallback_local_model(capability: str, configured_id: str = ""):
        """THIN DELEGATOR to :func:`hal0.registry.fallback.fallback_local_model`
        (ML-2/ML-3 — the deferred P3-slots extraction). See that function's
        docstring for the full contract."""
        return _registry_fallback.fallback_local_model(capability, configured_id=configured_id)

    @staticmethod
    def _default_model_cache_check(model_id: str) -> bool:
        """THIN DELEGATOR to
        :func:`hal0.registry.fallback.default_model_cache_check` (ML-2/ML-3
        — the deferred P3-slots extraction). Still raises this module's
        :class:`RegistryUnavailableError` on a genuine registry outage —
        ``fallback.default_model_cache_check`` imports that exact class
        back from here (deferred) so ``except RegistryUnavailableError``
        elsewhere in this class keeps matching. See that function's
        docstring for the full contract.
        """
        return _registry_fallback.default_model_cache_check(model_id)

    # ── SERVING ──────────────────────────────────────────────────────────────

    @contextlib.asynccontextmanager
    async def serving(self, slot_name: str) -> AsyncIterator[None]:
        """Mark ``slot_name`` as SERVING for the duration of one request.

        Concurrency-safe: a per-manager asyncio.Lock guards an in-flight
        counter.  The first concurrent entry flips READY/IDLE → SERVING;
        the last exit flips SERVING → READY.  ``IllegalSlotTransition``
        from races (e.g. the slot got unloaded mid-request) is swallowed
        so request paths never crash because of state-machine drift.

        ``bump_last_used`` fires on both entry and exit so the idle
        monitor's clock resets every time a request lands.

        # NOTE: callers wire this through ``Dispatcher.forward``; the
        # single-flight prefetch path does NOT enter this context — it
        # only touches /v1/models, never a real inference request, so
        # the slot stays READY for cold-cache fanouts.
        """
        await self._serving_enter(slot_name)
        try:
            yield
        finally:
            await self._serving_exit(slot_name)

    async def _serving_enter(self, slot_name: str) -> None:
        async with self._serving_lock:
            key = self._key(slot_name)
            prev = self._serving_count.get(key, 0)
            self._serving_count[key] = prev + 1
            self.bump_last_used(slot_name)
            if prev > 0:
                return
            current = self._current_state(slot_name)
            if current not in (SlotState.READY, SlotState.IDLE):
                return
            try:
                await self._transition(slot_name, SlotState.SERVING)
            except IllegalSlotTransition:
                log.debug(
                    "slot.serving_enter_illegal_transition",
                    extra={"slot": slot_name, "from": current.value},
                )

    async def _serving_exit(self, slot_name: str) -> None:
        async with self._serving_lock:
            key = self._key(slot_name)
            remaining = self._serving_count.get(key, 1) - 1
            if remaining > 0:
                self._serving_count[key] = remaining
                self.bump_last_used(slot_name)
                return
            self._serving_count.pop(key, None)
            self.bump_last_used(slot_name)
            current = self._current_state(slot_name)
            if current != SlotState.SERVING:
                return
            try:
                await self._transition(slot_name, SlotState.READY)
            except IllegalSlotTransition:
                log.debug(
                    "slot.serving_exit_illegal_transition",
                    extra={"slot": slot_name, "from": current.value},
                )

    def in_flight_count(self, slot_name: str) -> int:
        """Return the number of in-flight requests for ``slot_name``.

        Sums active ``serving()`` contexts AND committed dispatch tickets
        (DR-2): a request that has passed ``Dispatcher.forward``'s image-mode
        guard but has not yet entered ``serving()`` still holds a ticket, so
        the GpuArbiter drain sees it and never unloads the slot out from under
        an in-flight request.  Temporary overlap while both counters hold the
        same request is harmless — both reach 0 only when the request ends.
        """
        key = self._key(slot_name)
        return self._serving_count.get(key, 0) + self._dispatch_tickets.get(key, 0)

    def enter_dispatch(self, slot_name: str) -> None:
        """Synchronously commit a dispatch ticket for ``slot_name`` (DR-2).

        Called by ``Dispatcher.forward`` immediately after the image-mode
        guard and BEFORE the first await.  Being sync (no lock, no await) is
        the whole point: nothing — not even ``GpuArbiter.ensure_img`` — can
        interleave between the guard read and the ticket take, so any request
        that passed the guard registers before the drain's next poll.
        """
        key = self._key(slot_name)
        self._dispatch_tickets[key] = self._dispatch_tickets.get(key, 0) + 1

    def exit_dispatch(self, slot_name: str) -> None:
        """Release the dispatch ticket taken by :meth:`enter_dispatch` (DR-2).

        Balanced on EVERY exit path of ``Dispatcher.forward``'s slot branches
        (success, typed raises, ``UpstreamUnavailable``, cancellation).
        """
        key = self._key(slot_name)
        remaining = self._dispatch_tickets.get(key, 1) - 1
        if remaining > 0:
            self._dispatch_tickets[key] = remaining
        else:
            self._dispatch_tickets.pop(key, None)

    # ── GpuArbiter (Phase D, spec §7) ────────────────────────────────────────

    @property
    def interface(self) -> SlotInterface:
        """The deep intent surface (REWORK.md §E), lazily constructed.

        ``inspect`` / ``apply`` / ``delete`` / ``subscribe`` keyed by stable
        slot id — the narrow counterpart to this class's wide verb surface.
        Additive: it delegates to the existing methods, so both surfaces stay
        live during the migration (principle 6). See :mod:`hal0.slots.interface`.
        """
        if self._interface is None:
            from hal0.slots.interface import SlotInterface

            self._interface = SlotInterface(self)
        return self._interface

    @property
    def arbiter(self) -> GpuArbiter:
        """Lazily-constructed exclusive-GPU arbiter (llm ⇄ img groups).

        State persists under the same var-lib root the slot state files
        use (``paths.var_lib()``, HAL0_HOME-redirected in tests).
        """
        if self._arbiter is None:
            from hal0.slots.arbiter import GpuArbiter

            self._arbiter = GpuArbiter(self, state_path=paths.var_lib() / "gpu_arbiter.json")
        return self._arbiter

    # ── IDLE monitor ─────────────────────────────────────────────────────────
    #
    # P3-slots §1b: logic lives in hal0.slots.reaper.SlotReaper
    # (self._reaper, constructed in __init__). Every method below is a thin
    # delegator so the public surface is unchanged.

    async def start_idle_monitor(
        self,
        *,
        idle_after_s: float | None = None,
        evict_after_s: float | None = None,
        evict_pressure_mb: float | None = None,
        evict_pressure_pct: float | None = None,
        interval_s: float | None = None,
    ) -> None:
        """Start the background sweeper that demotes READY → IDLE and evicts.

        Idempotent — calling twice while the task is alive is a no-op.
        Callers in the API lifespan invoke this once at startup (wiring
        ``evict_after_s`` from ``slots.idle_timeout_s``); tests construct a
        SlotManager with shorter intervals and start the monitor explicitly.

        ``evict_pressure_pct`` (§21.10, new): expresses the pressure floor
        as a percentage of total GTT-aware capacity instead of an absolute
        MiB value. ``None`` (default) leaves ``evict_pressure_mb`` in
        charge — purely additive.
        """
        await self._reaper.start(
            idle_after_s=idle_after_s,
            evict_after_s=evict_after_s,
            evict_pressure_mb=evict_pressure_mb,
            evict_pressure_pct=evict_pressure_pct,
            interval_s=interval_s,
        )

    async def stop_idle_monitor(self) -> None:
        """Cancel the idle-monitor task and any re-admission it started.  Idempotent."""
        await self._reaper.stop()
        await self._cancel_readmit_tasks()
        await self._cancel_boot_restore()

    async def _evict_timeout_for(self, slot_name: str) -> float | None:
        """See :meth:`hal0.slots.reaper.SlotReaper.evict_timeout_for`."""
        return await self._reaper.evict_timeout_for(slot_name)

    def _sweep_candidates(self) -> dict[str, float]:
        """See :meth:`hal0.slots.reaper.SlotReaper.sweep_candidates`."""
        return self._reaper.sweep_candidates()

    async def _sweep_idle_once(self) -> None:
        """See :meth:`hal0.slots.reaper.SlotReaper.sweep_idle_once`."""
        await self._reaper.sweep_idle_once()

    async def _warn_gtt_feasibility(
        self, slot_name: str, model_id: str, model_info: dict[str, Any] | None
    ) -> None:
        """WARN (never block) when a model's weights exceed free HOST GTT.

        Field finding (LXC slot container on a UMA Proxmox host): GTT
        allocations draw from the HOST's free RAM, so the container's
        lxcfs-shaped ``/proc/meminfo`` can show tens of GiB "available"
        while the actual weight allocation dies with ``cudaMalloc failed:
        out of memory``. The amdgpu ``mem_info_gtt_*`` sysfs counters ARE
        host truth and readable inside the container, so compare the
        incoming weights against free GTT
        (:attr:`hal0.hardware.gpu_view.GPUMemorySample.gtt_free_mb`) and
        surface a warning the operator can act on BEFORE the slow failure.

        Deliberately advisory: the load proceeds regardless (the counters
        can lag; :mod:`hal0.slots.preload_evict` stays the blocking gate).
        Fail-soft everywhere — no GPU / non-AMD / unknown model size all
        degrade to silence, and no exception ever escapes into ``load()``.
        """
        try:
            size_bytes = float((model_info or {}).get("size_bytes") or 0)
            if size_bytes <= 0:
                return
            from hal0.hardware import gpu_view
            from hal0.slots.capacity import gtt_fit_warning

            gpu = await asyncio.to_thread(gpu_view.sample)
            warning = gtt_fit_warning(
                size_bytes / (1024.0 * 1024.0),
                gtt_free_mb=gpu.gtt_free_mb,
                gtt_total_mb=gpu.gtt_total_mb,
            )
            if warning is None:
                return
            log.warning(
                "slot.gtt_feasibility: %s: %s",
                slot_name,
                warning,
                extra={
                    "slot": slot_name,
                    "model_id": model_id,
                    "model_mb": round(size_bytes / (1024.0 * 1024.0), 1),
                    "gtt_free_mb": gpu.gtt_free_mb,
                    "gtt_total_mb": gpu.gtt_total_mb,
                },
            )
            if self._event_bus is not None:
                await self._event_bus.emit(
                    "slot.gtt_feasibility",
                    "warn",
                    f"slot:{slot_name}",
                    f"{slot_name}: {warning}",
                    data={
                        "model_id": model_id,
                        "model_mb": round(size_bytes / (1024.0 * 1024.0), 1),
                        "gtt_free_mb": gpu.gtt_free_mb,
                        "gtt_total_mb": gpu.gtt_total_mb,
                    },
                )
        except Exception:  # advisory only — never let the warn path sink a load
            log.debug("slot.gtt_feasibility_probe_failed", exc_info=True)

    def _probe_host_free_mb(self) -> float:
        """Return free host memory in MiB, GTT-aware where possible (§21.10).

        See :func:`hal0.slots.reaper.probe_host_free_mb`. Kept as an
        overridable instance method (rather than calling the module
        function directly from the reaper) so
        ``tests/slots/test_pressure_eviction.py``'s
        ``monkeypatch.setattr(sm, "_probe_host_free_mb", ...)`` pattern
        keeps working unchanged — the reaper always calls back through
        ``self._host._probe_host_free_mb()``.
        """
        return _reaper_probe_host_free_mb()

    def _probe_host_total_mb(self) -> float:
        """Return total host memory in MiB, GTT-aware where possible (§21.10).

        Only consulted when ``evict_pressure_pct`` is set. See
        :func:`hal0.slots.reaper.probe_host_total_mb`.
        """
        return _reaper_probe_host_total_mb()

    async def _pressure_evict_once(self) -> None:
        """See :meth:`hal0.slots.reaper.SlotReaper.pressure_evict_once`."""
        await self._reaper.pressure_evict_once()

    async def readmit_refused_once(self) -> tuple[str, ...]:
        """Schedule a retry of every slot the admission gate refused (#3502).

        ADR-0063. A load refused by :func:`hal0.slots.preload_evict.admit`
        leaves the slot in ERROR with ``error_reason = "admission_refused"``
        and nothing started, so no fail-watcher owns it and a request only
        retries it when it names the slot's bound model. The reaper calls this
        on every tick.

        This only schedules: each retry runs as its own tracked task
        (:meth:`_readmit_one`), at most one per slot, so a load that takes
        minutes to come up never holds the reaper's idle and pressure sweeps
        while it allocates. A slot is scheduled when no lifecycle operation
        holds its lock, no earlier retry of it is still running, and the
        crash-loop breaker permits a trial. The task then decides whether to
        load (see :meth:`_readmit_one`).

        Returns the names it scheduled, in sweep order.
        """
        scheduled: list[str] = []
        for key, rec in list(self._states.items()):
            if rec.state != SlotState.ERROR or rec.extra.get("error_reason") != ADMISSION_REFUSED:
                continue
            name = self._name_for_key(key)
            if not name or self.is_busy(name):
                continue
            running = self._readmit_tasks.get(key)
            if running is not None and not running.done():
                continue
            failures, last_failure = self._load_failures.get(key, (0, 0.0))
            if _crash_loop_remaining_s(failures, last_failure) > 0:
                continue
            task = asyncio.create_task(self._readmit_one(name), name=f"hal0-readmit-{name}")
            self._readmit_tasks[key] = task
            task.add_done_callback(functools.partial(self._forget_readmit_task, key))
            scheduled.append(name)
        return tuple(scheduled)

    async def restore_meant_to_be_up_slots(self) -> tuple[str, ...]:
        """Bring back every meant-to-be-up slot that is offline after an api start (#4605).

        Slot units boot-start from systemd, not from the api, so a unit that
        was stopped (idle reap, an operator unload, a failed boot admission)
        stays down across an api restart until a request lazy-loads it, and
        nothing says so. This pass runs once at start-up over the slots
        :func:`_meant_to_be_up` names (the type's default, pinned, autoload):

        * a slot whose unit is live is adopted by :meth:`status`, never
          restarted;
        * an OFFLINE one with a model bound is loaded through :meth:`load`
          (admission gate and crash-loop breaker included), one at a time so
          two big models do not race for memory, unless the GPU arbiter's mode
          holds the GPU away from it;
        * ERROR slots are left alone (the re-admission sweep owns the
          admission-refused ones; a crashed unit keeps its error).

        Best-effort: a slot that fails to load is logged and the pass moves on.
        Returns the names it loaded.
        """
        try:
            cfgs = await self.iter_configs()
        except Exception as exc:
            log.warning("slot.boot_restore_failed", extra={"error": str(exc)})
            return ()
        restored: list[str] = []
        for cfg in cfgs:
            name = cfg.get("name")
            if not name or is_npu_trio_shadow(cfg) or not _meant_to_be_up(name, cfg):
                continue
            if not _model_default(cfg) or self.is_busy(name):
                continue
            try:
                slot = await self.status(name)  # adopts a live unit
                if slot.state is not SlotState.OFFLINE:
                    continue
                if self._readmit_blocked_by_arbiter(name):
                    continue
                await self.load(name)
                restored.append(name)
                log.info("slot.boot_restore_loaded", extra={"slot": name})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "slot.boot_restore_slot_failed", extra={"slot": name, "error": str(exc)}
                )
        return tuple(restored)

    def schedule_boot_restore(self) -> asyncio.Task[tuple[str, ...]]:
        """Run :meth:`restore_meant_to_be_up_slots` in the background (once)."""
        task = self._boot_restore_task
        if task is None or task.done():
            task = asyncio.create_task(
                self.restore_meant_to_be_up_slots(), name="hal0-boot-restore"
            )
            self._boot_restore_task = task
        return task

    async def _cancel_boot_restore(self) -> None:
        task, self._boot_restore_task = self._boot_restore_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _forget_readmit_task(self, key: int, task: asyncio.Task[bool]) -> None:
        if self._readmit_tasks.get(key) is task:
            self._readmit_tasks.pop(key, None)
        if not task.cancelled() and task.exception() is not None:
            log.warning(
                "slot.admission_readmit_crashed",
                extra={"slot": self._name_for_key(key), "error": str(task.exception())},
            )

    async def _cancel_readmit_tasks(self) -> None:
        """Cancel every in-flight re-admission (idle-monitor shutdown)."""
        tasks = [t for t in self._readmit_tasks.values() if not t.done()]
        self._readmit_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _readmit_blocked_by_arbiter(self, slot_name: str) -> bool:
        """True when the GPU arbiter's exclusive mode forbids loading *slot_name*.

        The request path refuses llm-group dispatch in image mode before it
        lazy-loads (``Dispatcher._guard_gpu_image_mode``); ``_load`` itself has
        no such guard, so the re-admission sweep, the one automatic loader
        outside the request path, asks the arbiter itself (ADR-0063).
        """
        try:
            return not self.arbiter.permits_background_load(slot_name)
        except Exception as exc:  # an unreadable arbiter state must not load blind
            log.warning(
                "slot.admission_readmit_arbiter_unreadable",
                extra={"slot": slot_name, "error": str(exc)},
            )
            return True

    def _check_readmit_still_wanted(self, slot_name: str) -> None:
        """Raise :class:`_ReadmitWithdrawn` unless *slot_name* may be re-admitted now.

        Still wanted means: still ERROR, still carrying the admission-refusal
        mark, and the GPU arbiter's mode permits the load.
        """
        rec = self._states.get(self._key(slot_name))
        if (
            rec is None
            or rec.state != SlotState.ERROR
            or rec.extra.get("error_reason") != ADMISSION_REFUSED
        ):
            raise _ReadmitWithdrawn(f"{slot_name} is no longer an admission-refused slot")
        if self._readmit_blocked_by_arbiter(slot_name):
            raise _ReadmitWithdrawn(f"the GPU arbiter's mode holds the GPU away from {slot_name}")

    async def _readmit_one(self, name: str) -> bool:
        """Retry one admission-refused slot when it would fit now (#3502, ADR-0063).

        Loads only when all of these hold:

        * the slot is still ERROR with the refusal mark and the GPU arbiter
          permits it (an llm-group slot is never loaded in image mode);
        * a dry run of the admission plan
          (:func:`hal0.slots.preload_evict.admission_would_fit`) says the model
          the load would actually admit fits, counting idle, non-pinned slots
          the gate may evict. That model is the configured default after
          :meth:`_resolve_servable_model`, the same substitution ``_load``
          makes, so a stale configured id cannot fail the probe open. A box
          that is still short pays nothing: no eviction, no load attempt, no
          breaker count.

        The load re-checks the first condition under the slot lock, so an
        operator unload (ERROR to OFFLINE retires the mark) at any point before
        the load starts cancels the retry. Returns ``True`` when it loaded.
        """
        try:
            self._check_readmit_still_wanted(name)
            cfg = await self._load_slot_config(name)
        except _ReadmitWithdrawn:
            return False
        except (SlotConfigError, SlotNotFound):
            return False
        model_id = _model_default(cfg)
        if not model_id:
            return False
        if not _meant_to_be_up(name, cfg):
            # ADR-0063: a slot that only loads on request (no anchor flag, no
            # pin, no autoload) waits for the next request that names it.
            # Re-admitting it here would evict idle slots in the background
            # for a model nobody has asked for since the refusal.
            log.debug("slot.admission_readmit_skipped_lazy", extra={"slot": name})
            return False
        model_id = self._resolve_servable_model(model_id, cfg)
        try:
            plan = await _plan_admission(self, slot_name=name, model_id=model_id)
        except Exception as exc:  # a probe failure must not crash the retry
            log.warning(
                "slot.admission_readmit_probe_failed",
                extra={"slot": name, "error": str(exc)},
            )
            return False
        if plan is not None and not plan.fits:
            log.debug("slot.admission_readmit_still_short", extra={"slot": name})
            return False
        log.info("slot.admission_readmit", extra={"slot": name, "model_id": model_id})
        try:
            await self._load(name, readmit=True)
        except _ReadmitWithdrawn as exc:
            log.info("slot.admission_readmit_withdrawn", extra={"slot": name, "reason": str(exc)})
            return False
        except PreloadEvictionFailed as exc:
            # The dry run plans with estimated candidate footprints; the real
            # gate re-reads free memory after each unload. When they disagree
            # the breaker bounds the cost to one trial per cool-down, but say
            # how far apart they were so a systematic gap shows up.
            actual = exc.details or {}
            log.warning(
                "slot.admission_readmit_plan_mismatch",
                extra={
                    "slot": name,
                    "model_id": model_id,
                    "planned_evict": [c.name for c in plan.selected] if plan else [],
                    "planned_free_mb": round(plan.projected_free_mb, 1) if plan else None,
                    "planned_needed_mb": round(plan.needed_mb, 1) if plan else None,
                    "actual_evicted": actual.get("evicted"),
                    "actual_free_mb": actual.get("free_mb"),
                    "actual_needed_mb": actual.get("needed_mb"),
                    "shortfall_mb": actual.get("shortfall_mb"),
                },
            )
            return False
        except Exception as exc:
            # _load stamped ERROR (and the breaker) itself.
            log.warning(
                "slot.admission_readmit_failed",
                extra={"slot": name, "error": str(exc), "error_type": type(exc).__name__},
            )
            return False
        return True

    async def is_pinned(self, slot_name: str) -> bool:
        """True when *slot_name* is exempt from eviction (§21.10 operator pin).

        Combines the default-pinned anchor set (``agent``/``utility``/
        ``npu``) with an explicit ``SlotConfig.pinned = true``. Resolves
        the alias first; a missing/unreadable config is treated as "not
        pinned" beyond the default set (same fail-open contract as
        :meth:`hal0.slots.reaper.SlotReaper.evict_timeout_for`). Used by
        :meth:`delete` and by ``api/routes/slots.py``'s manual-unload
        guard (both require ``force=true`` on a pinned slot, HTTP 409
        ``slot.pinned``).
        """
        canonical = self._resolve_alias(slot_name)
        cfg = await self._maybe_load_config(canonical)
        return _reaper_is_pinned(canonical, cfg)

    async def get_config(self, slot_name: str) -> dict[str, Any]:
        """Return the slot's TOML config as a plain dict (read-only view).

        Public counterpart to ``_load_slot_config``: same semantics, but
        callable from API routes without reaching past the underscore.
        """
        return await self._load_slot_config(slot_name)

    def cached_slot_config(self, slot_name: str) -> dict[str, Any] | None:
        """Sync, best-effort read of ``_cfg_cache`` — no disk I/O, no await.

        For hot-path callers (``Dispatcher.forward``'s admission-queue
        lookup) that cannot await a config read. Returns ``None`` on a cache
        miss (config not yet read this process, or just invalidated) rather
        than reading the TOML — callers must treat a miss as "unknown,
        assume unconfigured" and not as "config says no limit".
        """
        with contextlib.suppress(Exception):
            slot_name = self._resolve_alias(slot_name)
        cache_id = self._key(slot_name)
        cached = self._cfg_cache.get(cache_id)
        if cached is None:
            return None
        return copy.deepcopy(cached[2])

    def cached_slot_configs(self) -> list[dict[str, Any]] | None:
        """Return the latest complete slot inventory without reading disk.

        ``None`` means no complete ``iter_configs_detailed`` pass has run
        since the last config write. Hot-path callers must treat that as
        unknown rather than infer that an uncached slot is absent.
        """
        if not self._cfg_inventory_complete:
            return None
        return [copy.deepcopy(entry[2]) for entry in self._cfg_cache.values()]

    def effective_max_inflight(self, slot_name: str) -> int | None:
        """Sync admission cap for ``slot_name`` (ADR-0056).

        Explicit ``[slot].max_inflight`` wins (``0`` = uncapped). Unset on a
        FastFlowLM slot defaults to ``1``: FLM executes one request at a time
        on the NPU across all of its models, so letting requests queue inside
        FLM only hides the wait from the dispatcher's read timeout. The xdna
        runner (``binary = "xdna"``, fixed ``-np 1``) defaults to ``1`` for
        the same reason. Any other slot stays uncapped. On a config-cache miss the TOML is read
        synchronously (a few hundred bytes) so a cold slot is capped from its
        very first request rather than after warm-up.
        """
        cfg: dict[str, Any] | None = None
        try:
            name = self._resolve_alias(slot_name)
        except Exception:
            name = slot_name
        cached = self._cfg_cache.get(self._key(name))
        if cached is not None:
            cfg = cached[2]
        else:
            try:
                import tomllib

                path = self._config_file_for(name)
                if path.exists():
                    with path.open("rb") as fh:
                        cfg = tomllib.load(fh)
            except Exception:  # never let a cap lookup break forwarding
                cfg = None
        if not cfg:
            return None
        value = cfg.get("max_inflight")
        if value is not None:
            try:
                n = int(value)
            except (TypeError, ValueError):
                return None
            return n if n > 0 else None
        kind = str(cfg.get("provider") or cfg.get("profile") or "").lower()
        if kind == "flm" or kind.startswith("flm-"):
            return 1
        # The ggml-xdna runner (ADR-0057) launches llama-server with a fixed
        # ``-np 1``: another serial backend, so it gets the same default cap.
        return 1 if is_xdna_slot(cfg) else None

    # ── private helpers ──────────────────────────────────────────────────────

    async def _load_slot_config(self, slot_name: str) -> dict[str, Any]:
        """Read /etc/hal0/slots/<name>.toml as a raw dict.

        TIER1: surfaces a typed SlotConfigError on missing / malformed
        TOML.  Replaces haloai's silent `except Exception: pass` at
        lib/slots.py:296 et al.
        """
        try:
            import tomllib
        except ImportError:  # py<3.11
            import tomli as tomllib  # type: ignore[no-redef]

        # Resolve back-compat aliases (embed-rerank→rerank) so a
        # config read by an old slot name lands on the canonical TOML. This is
        # the single chokepoint for config reads; callers that already resolved
        # are unaffected (canonical names pass through unchanged).
        slot_name = self._resolve_alias(slot_name)
        cache_id = self._key(slot_name)
        # Bilingual read: an id-keyed slot resolves to <id>.toml, a name-keyed
        # one to <name>.toml (today's path). The embedded ``name`` in the id
        # TOML is hoisted below, so the returned dict always carries the real
        # display name — never the digit stem.
        path = self._config_file_for(slot_name)
        if not path.exists():
            # In-memory-only slot (test injection) — fall back to the
            # state.json record.  Real callers should always have a TOML.
            rec = self._states.get(cache_id)
            if rec is None:
                # Issue #35: no TOML and no in-memory state means the slot
                # simply doesn't exist — raise the 404-shaped SlotNotFound so
                # the API surfaces 'slot.not_found' instead of the misleading
                # 400 'slot.config_error'. A real config-parse failure on an
                # existing slot still raises SlotConfigError below.
                raise SlotNotFound(
                    f"slot {slot_name!r} is not configured "
                    f"(no config at {path} and no in-memory state)",
                    details={"slot": slot_name, "path": str(path)},
                )
            # W3: no hardcoded "vulkan" fallback — carry whatever backend the
            # state record actually recorded (itself device-derived at
            # create/adopt time). When absent, omit the key so downstream
            # consumers (``_cfg_effective_backend``) honestly report
            # "unknown" / derive from ``device`` instead of a stale lie.
            fallback: dict[str, Any] = {
                "name": slot_name,
                "port": rec.port,
                "provider": rec.extra.get("provider", "llama-server"),
                "model": {"default": rec.model_id or ""},
            }
            rec_backend = rec.extra.get("backend")
            if rec_backend:
                fallback["backend"] = rec_backend
            return fallback
        # ── mtime-keyed parse cache ──────────────────────────────────────
        # Stat BEFORE reading: if the file changes mid-read we may cache
        # the newer content under the older key, and the next write bumps
        # the mtime again so the entry self-corrects on the following call.
        # (st_mtime_ns, st_size) as the key survives coarse-mtime
        # filesystems better than mtime alone; same-process writers also
        # invalidate eagerly (see _invalidate_cfg_cache).
        try:
            st = path.stat()
            cache_key: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            cache_key = None
        if cache_key is not None:
            cached = self._cfg_cache.get(cache_id)
            if cached is not None and (cached[0], cached[1]) == cache_key:
                # Deep-copy: callers freely mutate the returned dict
                # (merge pipelines, _paths injection) and must never
                # write through into the cache.
                return copy.deepcopy(cached[2])
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except OSError as exc:
            raise SlotConfigError(
                f"cannot read slot config {path}: {exc}",
                details={"slot": slot_name, "path": str(path)},
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            # A malformed TOML must not be served from a stale cache entry
            # on subsequent calls either — drop whatever we had.
            self._cfg_cache.pop(cache_id, None)
            raise SlotConfigError(
                f"slot config {path} is not valid TOML: {exc}",
                details={"slot": slot_name, "path": str(path)},
            ) from exc
        # PR #754 follow-up: the on-disk slot TOML nests fields under a
        # [slot] table (the shape config.loader / capabilities / profiles
        # consume). The flat readers in this module (load_sync, _cfg_*
        # helpers) expect those keys at the top level, so hoist the [slot]
        # table up while leaving the sibling [model]/[image]/[npu]/[server]
        # tables in place. A no-op for already-flat configs.
        slot_tbl = data.pop("slot", None)
        if isinstance(slot_tbl, dict):
            for _k, _v in slot_tbl.items():
                data[_k] = _v
        if "name" not in data:
            data["name"] = slot_name
        # Heal-on-load (O23): a type-less, llm-shaped slot (a [model] table
        # served by llama-server) defaults to type="llm" so hal0/<slot> aliases
        # resolve on boxes whose brain/agent TOML predates the seeded type key.
        if heal_missing_llm_type(data):
            log.info("slot.type_healed_llm", extra={"slot": slot_name})
        if cache_key is not None:
            self._cfg_cache[cache_id] = (
                cache_key[0],
                cache_key[1],
                copy.deepcopy(data),
            )
        return data

    def _invalidate_cfg_cache(self, slot_name: str) -> None:
        """Drop the parsed-TOML cache entry for *slot_name* (post-write hook).

        Called by every in-process slot-TOML writer (create / update_config /
        _persist_model_default / delete) right after
        the write lands.  Belt to the (mtime_ns, size) suspenders in
        :meth:`_load_slot_config` — guarantees our own writes are never
        masked even on a filesystem with coarse mtime resolution.
        """
        key = self._peek_key(slot_name)
        self._cfg_inventory_complete = False
        if key is not None:
            self._cfg_cache.pop(key, None)

    async def _resolve_model_info(
        self, model_id: str | None, *, provider: str | None = None
    ) -> dict[str, Any]:
        """Look up model metadata from the registry.

        Returns an empty dict when model_id is None or the registry isn't
        wired yet.  NOTE: codes against the registry-subtree's expected
        ``get(model_id) -> Model`` API; if that lands as ``get_model``,
        the lookup below adjusts.
        """
        if not model_id:
            return {}

        # Stamp _model_key / flm_tag onto every model_info, registry-hit or
        # miss. Providers that look at these (currently FLM, where the
        # "model_id" is a FastFlowLM tag like ``qwen3.5:4b`` rather than a
        # local-file model) use them as the canonical lookup key. Mirrors
        # haloai's haloai-launch behaviour.
        #
        # FLM's ``serve`` only accepts the native ``family:size`` tag
        # (``gemma4-it:e2b``), but slots persist the hal0 catalog id
        # (``gemma4-it-e2b-FLM``). Translate so the FLM provider serves the
        # right tag instead of passing the ``-FLM`` id straight through, which
        # makes FLM answer "Model not found" and the slot crash-loop. Falls
        # back to the raw id when the catalog can't resolve it.
        flm_tag = model_id
        try:
            from hal0.providers.flm import flm_id_to_tag_async
        except ImportError:
            flm_id_to_tag_async = None  # type: ignore[assignment]
        if flm_id_to_tag_async is not None:
            # A cold catalog is probed off the event loop (#2334).
            resolved_tag = await flm_id_to_tag_async(model_id)
            if resolved_tag:
                flm_tag = resolved_tag
        info: dict[str, Any] = {"_model_key": model_id, "flm_tag": flm_tag}

        try:
            from hal0.registry.store import ModelNotFound, ModelRegistry
        except ImportError:
            log.warning("slot.registry_unavailable", extra={"model_id": model_id})
            return info
        try:
            reg = ModelRegistry()
            model = reg.get(model_id)
        except ModelNotFound:
            # Not fatal — the slot manager is not the authoritative gate
            # on "is this model installed"; the toolbox will surface its
            # own load error if the path is wrong.
            if not provider_registry_miss_is_expected(provider):
                log.warning("slot.model_not_in_registry", extra={"model_id": model_id})
            return info
        except NotImplementedError:
            log.warning("slot.registry_stub", extra={"model_id": model_id})
            return info

        registry_dump = model.model_dump() if hasattr(model, "model_dump") else dict(model)
        info.update(registry_dump)
        # #1890: belt-and-suspenders — the pull registration path now stores
        # ``quant`` directly (the root fix), but this is also the ONE place
        # every launch/preview path resolves model_info for
        # ``_guard_fpx_quant_runner``. A row that somehow still has no quant
        # (a hand-staged model, a pre-#1890 registry never re-pulled) must
        # not silently disarm the guard — fall back to the same filename-
        # token derivation the API list serializer already uses
        # (``models_service.lazy_quant``) rather than trusting ``quant`` is
        # always populated.
        if not info.get("quant"):
            from hal0.services.models_service import lazy_quant

            derived_quant = lazy_quant(registry_dump)
            if derived_quant:
                info["quant"] = derived_quant
        return info

    async def _wait_ready_watching_unit(
        self,
        slot_name: str,
        ready: Awaitable[None],
        *,
        model_id: str | None = None,
    ) -> None:
        """Await the provider's readiness wait, ending it early on a terminal unit (#2717).

        The provider waiters only poll ``/health``, so a runner that exits 64
        at once (``RestartPreventExitStatus``) left the load blocked for the
        whole health window although systemd had parked the unit in ``failed``
        within a second. Every ~:data:`_UNIT_WATCH_INTERVAL_S` this asks
        :meth:`unit_failure_reason`; a non-empty answer is systemd's *terminal*
        verdict (``ActiveState=failed`` — including ``start-limit-hit`` — or
        ``LoadState=not-found``) and ends the wait with
        :class:`SlotSpawnFailed` carrying that same reason, exactly what the
        post-timeout check in :meth:`load` would have raised 180 s later.

        Transient states never abort: ``activating`` (a slow model, or a unit
        restarting under its ``Restart=`` policy) and ``active`` read ``""``,
        as does a status probe that errors — absence of evidence keeps waiting.
        A readiness wait that finishes first (or raises ``TimeoutError``)
        behaves exactly as before.
        """
        waiter = asyncio.ensure_future(ready)
        try:
            while True:
                done, _ = await asyncio.wait({waiter}, timeout=_UNIT_WATCH_INTERVAL_S)
                if done:
                    return waiter.result()
                reason = await self.unit_failure_reason(slot_name)
                if reason:
                    raise SlotSpawnFailed(
                        reason,
                        details={"slot": slot_name, "model_id": model_id},
                    )
        finally:
            if not waiter.done():
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await waiter

    # ── health probe (TIER1 tightened) ───────────────────────────────────────

    async def _await_ready(
        self, slot_name: str, port: int, *, model_id: str | None = None
    ) -> SlotState:
        """Resolve the slot's final readiness state after spawning.

        Polls GET /health on the slot's container port until 200, then — for a
        chat-capable (``type=llm``) slot — proves the server can actually
        produce language before it is published as READY (#1922).

        ``model_id`` is the model ``load`` resolved and spawned. The FLM gate
        probes it, not ``[model].default``: an override load (``slot load -m``,
        ``POST /load {"model_id"}``) persists the override only after this
        returns, so the TOML still holds the old model, or none (#3023).

        Returns:
            SlotState.READY when the container is serving. On a health-wait
            timeout — or an output-sanity probe that never came back
            (``output_sanity.AMBIGUOUS_STATUSES``) — resolves to
            SlotState.WARMING (non-dispatchable) rather than a lying READY:
            WARMING keeps the slot retryable so the fail watcher /
            next-request reload governs recovery, instead of live traffic
            being forwarded to a wedged server on a false READY. One policy,
            applied to every ambiguous outcome this method can reach. A
            health-wait timeout is also recorded for ``load`` (#3985), which
            then leaves the engine running and lets the promotion poll finish
            the load (:meth:`_finish_timed_out_load`).

        Raises:
            SlotOutputSanityFailed: the server is healthy, ANSWERED, and what
                it said is not language (garbage / empty / off-topic). Unlike
                a timeout this is not ambiguous — retrying cannot fix a
                backend that mis-computes — so it raises into ``load``'s ERROR
                branch (red dot, actionable message, crash-loop bookkeeping)
                instead of parking the slot in a retryable WARMING.
        """
        self._ready_wait_timeouts.pop(slot_name, None)
        cfg = await self._maybe_load_config(slot_name)
        if not cfg:
            return SlotState.READY  # nothing more to verify

        # Wait for /health 200 on the container port. A runtime family whose
        # provider ships its OWN wait_ready (ComfyUI — no llama-style /health,
        # readiness is GET /system_stats) waits through that instead: the
        # generic waiter 404-polled ComfyUI for the full deadline and wedged
        # the slot in WARMING behind a healthy server.
        slot_port = port or int(_cfg_to_dict(cfg).get("port", 0))
        from hal0.providers.container import _spec_provider_for, container_provider

        spec_provider = _spec_provider_for(cfg)
        wait_ready = getattr(spec_provider, "wait_ready", None) or container_provider().wait_ready
        try:
            await self._wait_ready_watching_unit(
                slot_name, wait_ready(slot_port), model_id=model_id
            )
        except TimeoutError as exc:
            log.warning(
                "slot.container_await_ready_timeout",
                extra={"slot": slot_name, "port": slot_port, "error": str(exc)},
            )
            # DR-3: the inference server never answered /health, so do NOT
            # advertise a dispatchable READY. WARMING is not in
            # _DISPATCHABLE_STATES, so _check_slot_ready_for_dispatch raises
            # the retryable SlotLoading (503 + Retry-After) and the next
            # request re-drives load() — the fail watcher / reload governs
            # recovery instead of live traffic hitting a wedged server.
            # #3985: and tell ``load`` it was the wait that gave up, not a
            # gate, so it leaves this engine running for the promotion poll.
            # The figure is the wait that applied: a provider with its own
            # waiter declares its bound (halogen's is 600 s), every other
            # waiter uses the generic health budget.
            bound = getattr(spec_provider, "READY_TIMEOUT_S", None)
            self._ready_wait_timeouts[slot_name] = (
                float(bound) if isinstance(bound, int | float) and bound > 0 else HEALTH_TIMEOUT_S
            )
            return SlotState.WARMING

        return await self._ready_gates(slot_name, cfg, slot_port, model_id=model_id)

    async def _ready_gates(
        self,
        slot_name: str,
        cfg: dict[str, Any],
        slot_port: int,
        *,
        model_id: str | None = None,
    ) -> SlotState:
        """Run the readiness gates; on READY, record which unit start passed them (#4086).

        The one place a load's gates are run, for a normal load
        (:meth:`_await_ready`) and for one whose wait timed out
        (:meth:`_finish_timed_out_load`). When they pass, the unit's current
        start identity (:meth:`_unit_start_identity`) is put on the record as
        :data:`_GATED_INVOCATION_KEY`, which the READY transition that follows
        carries to disk. The identity is read before the first gate probe and
        after the last, and recorded only when both reads are readable and
        equal. Otherwise nothing is recorded, so no later ERROR of this start
        is adopted on ``/health`` alone.
        """
        # Read before the first gate probe and again after the last: a unit
        # that restarted while the gates ran would otherwise be stamped with a
        # start whose output was not the one checked. A new start gets a new
        # InvocationID, so equal reads mean one start throughout.
        before = await self._unit_start_identity(slot_name)
        state = await self._run_ready_gates(slot_name, cfg, slot_port, model_id=model_id)
        if state is SlotState.READY:
            after = await self._unit_start_identity(slot_name)
            identity = before if before is not None and before == after else None
            rec = self._states.get(self._key(slot_name))
            if rec is not None:
                if identity is not None:
                    rec.extra[_GATED_INVOCATION_KEY] = identity
                else:
                    rec.extra.pop(_GATED_INVOCATION_KEY, None)
        return state

    async def _unit_start_identity(self, slot_name: str) -> list[str] | None:
        """``[InvocationID, ExecMainStartTimestampMonotonic]`` of the unit's current start, or None.

        Read fresh through the unprivileged ``systemctl show`` the watcher uses.
        None when either is missing, empty or zero (a unit not started, or a
        read that failed): that is "cannot tell", never a match.
        """
        props = await self._watchdog._unit_props(slot_name)
        invocation = str(props.get("InvocationID", "")).strip()
        started = str(props.get("ExecMainStartTimestampMonotonic", "")).strip()
        if not invocation or not started or started == "0":
            return None
        return [invocation, started]

    async def _gated_start_matches(
        self,
        slot_name: str,
        rec: SlotStateRecord | None,
    ) -> bool:
        """True only when the unit's current start is the one whose gates passed (#4086).

        This identity applies to all runners. A unit restart after its gates
        passed changes the systemd invocation, so ERROR from that new start
        waits for a load that runs its gates again.
        """
        recorded = rec.extra.get(_GATED_INVOCATION_KEY) if rec is not None else None
        if not isinstance(recorded, list) or len(recorded) != 2:
            return False
        current = await self._unit_start_identity(slot_name)
        return current is not None and [str(v) for v in recorded] == current

    async def _run_ready_gates(
        self,
        slot_name: str,
        cfg: dict[str, Any],
        slot_port: int,
        *,
        model_id: str | None = None,
    ) -> SlotState:
        """The proof a slot gives after ``/health`` answers, before it is READY.

        Runs the one gate that applies to the slot's runtime: the FLM inference
        check, the halogen sentinel, or the output-sanity probe (#1922). Same
        returns and raises as :meth:`_await_ready`, which calls it once the
        readiness wait has finished; :meth:`_finish_timed_out_load` calls it for
        a load whose wait timed out, once ``/health`` answers (#3985). The
        caller holds the slot lock and the slot is not dispatchable, which is
        what lets each gate run exactly once without contention.
        """
        from hal0.providers.container import _spec_provider_for

        # One-shot inference gate for FLM/NPU slots. The hot health paths (2s
        # fail-watch + per-request readiness) use only the cheap /v1/models
        # liveness probe — a repeating/overlapping real completion double-frees
        # the single NPU context (SIGABRT, status 134). We still verify real
        # inferability ONCE, here, where there is no contention: the slot is
        # not yet dispatchable, this load holds the slot lock, and the warming
        # fail-watcher skips /health. A wedged NPU that lists models but can't
        # infer resolves to retryable WARMING instead of a lying READY.
        from hal0.providers.flm import FLMProvider

        provider = _spec_provider_for(cfg)
        if isinstance(provider, FLMProvider):
            # Pick the sentinel by which modality the slot actually serves.
            # An embed/STT-primary slot ([npu].chat=false) has no chat model,
            # so the chat completion sentinel would fail and wedge it in
            # WARMING forever. Probe the real role instead.
            npu_cfg = cfg.get("npu") or {}
            chat_on = npu_cfg.get("chat", True) is not False
            embed_on = bool(npu_cfg.get("embed"))
            if chat_on:
                # Probe the model this load SPAWNED, not FLM's models[0] and
                # not the TOML default. /v1/models lists a catalogue, so
                # models[0] is an arbitrary OTHER model: probing it reloads the
                # wrong weights and deadlocks the load (#1171), and on FLM
                # 1.0.x pulls it into the store if it is not installed (#3023).
                # The TOML default is stale on an override load, which is only
                # persisted after this gate. Translate to the served colon tag
                # the same way the serve path does (_resolve_model_info's
                # flm_tag), so the expected id matches what FLM advertises
                # whether the id is the "-FLM" form or the native tag.
                expected_model = model_id or _model_default(cfg)
                try:
                    from hal0.providers.flm import flm_id_to_tag_async

                    # A cold catalog is probed off the event loop (#2334).
                    resolved_tag = await flm_id_to_tag_async(expected_model)
                    if resolved_tag:
                        expected_model = resolved_tag
                except ImportError:
                    pass
                verdict = await provider.verify_inference(
                    slot_port, expected_model=expected_model or None
                )
            elif embed_on:
                verdict = await provider.verify_embed(slot_port)
            else:
                # ASR-only (no chat, no embed): a transcription sentinel needs
                # an audio upload, so fall back to the cheap /v1/models liveness
                # — the slot is ready once it lists its served model.
                verdict = await provider.health(slot_port)
            if not verdict.get("ok"):
                log.warning(
                    "slot.flm_inference_gate_failed",
                    extra={
                        "slot": slot_name,
                        "port": slot_port,
                        "status": verdict.get("status"),
                        "detail": verdict.get("detail"),
                    },
                )
                return SlotState.WARMING
            return SlotState.READY

        # The halogen Flash-Next engine proves itself with ITS OWN sentinel.
        # It serves ``/v1/chat/completions`` only, so the generic gate below
        # (a raw ``/completion`` probe) cannot judge it, and its provider
        # already ran its own ``wait_ready`` above. Same contract as the
        # generic gate, same place (slot lock held, not yet dispatchable, run
        # once): a verdict on the MODEL raises, a verdict on the CLOCK is a
        # retryable WARMING.
        from hal0.providers.halogen import HalogenProvider

        if isinstance(provider, HalogenProvider):
            return await self._halogen_sentinel(slot_name, slot_port, cfg, provider)

        # ── output-sanity gate (#1922) ───────────────────────────────────────
        #
        # The container/llama-server lane's readiness proof stopped at /health
        # 200 — a TRANSPORT proof. A GPU backend that loads weights and then
        # mis-computes answers /health, streams at 60-120 tok/s and closes with
        # a `done` frame while emitting runs of `)` or nothing at all (#1888,
        # ct151/rc.6: two hours of garbage behind five green surfaces). The FLM
        # lane already had a one-shot inference gate here; this is the same
        # promise for every other llm slot — one greedy completion whose answer
        # is known, run exactly once, where the FLM gate runs and for the same
        # reasons (slot lock held, not yet dispatchable, warming fail-watcher
        # skips /health, so there is no contention and no repetition).
        #
        # Scoped by ``skip_reason``: llm slots only (an embed/rerank/TTS/STT/
        # image slot cannot serve a chat completion), and escapable per box or
        # per slot.
        #
        # A failure that JUDGED THE MODEL raises rather than returning WARMING:
        # a wedged loader may converge on a retry, a backend that computes
        # wrong answers never will, so this is a red dot with an actionable
        # message — not a slot that quietly re-loads at request cadence and
        # burns the GPU. A failure that judged only the CLOCK
        # (``output_sanity.AMBIGUOUS_STATUSES``) returns WARMING instead, the
        # same answer this method already gives an ambiguous health wait: see
        # that constant for why a timeout is not the #1888 signature and must
        # not be re-classified as one.
        if provider is None:
            from hal0.slots import output_sanity

            # A portless slot cannot be probed at all — that is a config
            # fault for the health path to report, not something to
            # mis-attribute to the model's output.
            skip = output_sanity.skip_reason(cfg) if slot_port > 0 else "no_port"
            if skip is not None:
                log.debug(
                    "slot.output_sanity_skipped",
                    extra={"slot": slot_name, "reason": skip},
                )
            else:
                # A cpu-device slot decodes far slower than the accelerated
                # lane the default budget is sized for, so it is judged on its
                # answer instead of on the clock.
                sanity = await output_sanity.probe(
                    slot_port, timeout_s=output_sanity.probe_budget_s(cfg)
                )
                log.info(
                    "slot.output_sanity",
                    extra={
                        "slot": slot_name,
                        "port": slot_port,
                        "ok": sanity.ok,
                        "status": sanity.status,
                        "sample": sanity.sample,
                    },
                )
                if not sanity.ok and output_sanity.is_ambiguous(sanity.status):
                    # Not a verdict: the answer did not arrive, which is not
                    # the same as the answer being wrong. WARMING is not
                    # dispatchable, so nothing is published as READY on this
                    # path — but nothing is condemned either. The next load
                    # re-runs the gate (``load``'s stale-in-flight branch
                    # tears the unit down and re-enters from OFFLINE), and a
                    # unit systemd has given up on is still converted to ERROR
                    # by ``load``'s ``unit_failure_reason`` check.
                    log.warning(
                        "slot.output_sanity_inconclusive",
                        extra={
                            "slot": slot_name,
                            "port": slot_port,
                            "status": sanity.status,
                            "detail": sanity.detail,
                        },
                    )
                    return SlotState.WARMING
                if not sanity.ok:
                    message = output_sanity.failure_message(sanity)
                    log.error(
                        "slot.output_sanity_failed",
                        extra={
                            "slot": slot_name,
                            "port": slot_port,
                            "status": sanity.status,
                            "sample": sanity.sample,
                            "detail": sanity.detail,
                        },
                    )
                    raise SlotOutputSanityFailed(
                        message,
                        details={
                            "slot": slot_name,
                            "port": slot_port,
                            "probe_status": sanity.status,
                            "sample": sanity.sample,
                        },
                    )
        return SlotState.READY

    async def _halogen_sentinel(
        self, slot_name: str, slot_port: int, cfg: dict[str, Any], provider: Any
    ) -> SlotState:
        """The output-sanity verdict for a halogen slot, from its own provider.

        ``provider.verify_inference`` answers ``{"ok", "status", "sample"}``
        over the engine's chat endpoint. ``ok`` is READY; a status the shared
        policy calls ambiguous (``output_sanity.AMBIGUOUS_STATUSES``: the answer
        did not arrive) is WARMING; anything else judged the model and raises
        the same :class:`SlotOutputSanityFailed`, with the same message and
        ``details`` shape, as the generic gate, so ``load``'s ERROR branch (unit
        stopped, verdict stamped, slot un-adoptable) and the dashboard treat
        both identically.

        The operator escape hatches ``failure_message`` advertises
        (``HAL0_SLOT_OUTPUT_SANITY=0``, ``output_sanity = false``) switch the
        sentinel off here too; the engine's own readiness wait still ran.
        """
        from hal0.slots import output_sanity

        opted_out = output_sanity.opt_out_reason(cfg)
        if opted_out is not None:
            log.debug(
                "slot.output_sanity_skipped",
                extra={"slot": slot_name, "reason": opted_out},
            )
            return SlotState.READY
        if slot_port <= 0:
            # A portless slot cannot be probed: a config fault for the health
            # path to report, not something to mis-attribute to the model.
            log.debug(
                "slot.output_sanity_skipped",
                extra={"slot": slot_name, "reason": "no_port"},
            )
            return SlotState.READY

        verdict = await provider.verify_inference(slot_port)
        first_status = str(verdict.get("status") or "")
        if not verdict.get("ok") and output_sanity.is_transient_probe_failure(first_status):
            # No corroboration, no conviction (same rule as the generic gate):
            # one transport error / 5xx must not tear down a load that took
            # minutes. Pause briefly and probe once more; only a repeat convicts.
            log.warning(
                "slot.output_sanity_reprobe",
                extra={"slot": slot_name, "port": slot_port, "status": first_status},
            )
            await asyncio.sleep(_HALOGEN_REPROBE_PAUSE_S)
            verdict = await provider.verify_inference(slot_port)
        ok = bool(verdict.get("ok"))
        status = str(verdict.get("status") or "")
        sample = str(verdict.get("sample") or "")
        detail = str(verdict.get("detail") or "")
        log.info(
            "slot.output_sanity",
            extra={
                "slot": slot_name,
                "port": slot_port,
                "ok": ok,
                "status": status,
                "sample": sample,
                "sentinel": "halogen",
            },
        )
        if ok:
            return SlotState.READY
        if output_sanity.is_ambiguous(status):
            # The completion did not arrive inside its wall clock: a fact about
            # the clock, not a verdict on the model. Same policy as the generic
            # gate (see ``output_sanity.AMBIGUOUS_STATUSES``): WARMING is not
            # dispatchable, nothing is condemned, the next load re-runs this.
            log.warning(
                "slot.output_sanity_inconclusive",
                extra={"slot": slot_name, "port": slot_port, "status": status, "detail": detail},
            )
            return SlotState.WARMING
        failed = output_sanity.SanityVerdict(ok=False, status=status, sample=sample, detail=detail)
        log.error(
            "slot.output_sanity_failed",
            extra={
                "slot": slot_name,
                "port": slot_port,
                "status": status,
                "sample": sample,
                "detail": detail,
            },
        )
        raise SlotOutputSanityFailed(
            output_sanity.failure_message(failed),
            details={
                "slot": slot_name,
                "port": slot_port,
                "probe_status": status,
                "sample": sample,
            },
        )

    # ── adoption / drift reconcile (ISSUE #30) ───────────────────────────────

    async def _maybe_adopt_running_slot(self, slot_name: str, cfg: dict[str, Any]) -> Slot | None:
        """Adopt a slot whose unit is live but whose state.json is stale.

        Checks systemctl is-active (via _is_active). Returns the
        post-adoption Slot snapshot, or ``None`` when the slot is not
        running — caller falls back to the on-disk record.

        Refuses outright for a slot whose record carries a failed
        output-sanity verdict (#1922): "the unit is active" is the ONLY thing
        adoption ever proves, and a slot that failed the gate is active by
        definition — healthy unit, healthy ``/health``, garbage output. Without
        this the gate lasted exactly one ``/api/slots`` poll whenever stopping
        the unit did not work.
        """
        port = _cfg_port(cfg)
        model_id = _model_default(cfg) or None
        if model_id is None:
            # No model configured → nothing to adopt.
            return None

        active = await self._is_active(slot_name)
        if not active:
            return None

        # #1922: an active unit that failed the output-sanity gate is not a
        # slot to recover, it is the slot the gate refused. Read through to
        # disk — after an api restart nothing is in ``_states`` yet, and that
        # restart is the exact moment the boot-time reconcile tries to adopt
        # every active unit it finds.
        from hal0.slots.output_sanity import SANITY_STATUS_KEY, gate_failed

        prior = self._states.get(self._key(slot_name)) or read_state(
            self._state_file_for(slot_name)
        )
        if prior is not None and gate_failed(prior.extra):
            log.warning(
                "slot.adopt_refused_output_sanity",
                extra={
                    "slot": slot_name,
                    "probe_status": prior.extra.get(SANITY_STATUS_KEY),
                },
            )
            return None

        # #4274: an ERROR record goes back to READY (or WARMING, which its poll
        # promotes on /health alone) only while the unit's current start is the
        # one whose readiness gates passed. A restarted engine, or one whose
        # gate raised and was left running, waits for a load that runs them.
        if (
            prior is not None
            and prior.state is SlotState.ERROR
            and not await self._gated_start_matches(slot_name, prior)
        ):
            log.info(
                _event("slot.adopt_refused_not_gated_start", slot=slot_name),
                extra={"slot": slot_name},
            )
            return None

        # #3282: the stall ceiling's ERROR sticks. Adoption's non-strict probe
        # reads a stall (or a probe that raises) as healthy, so without this the
        # slot would flip back to READY (and a fresh watcher) on the next
        # status()/list(). Adopt only once the engine actually answers again;
        # that strict answer is also the /health verdict below, so a silent
        # engine cannot hold this call for the probe's whole read timeout.
        stall_cleared = False
        if prior is not None and prior.extra.get("stall_ceiling"):
            if not await self._watchdog.stall_ceiling_cleared(slot_name, cfg):
                return None
            stall_cleared = True

        # #790: an active unit is not necessarily ready. A still-loading or
        # wedged container is active to systemd while its model server isn't
        # answering /health — adopting it straight to READY publishes it as
        # dispatchable and live traffic 502s. is_active is already confirmed
        # above, so only the /health half remains: probe it and adopt to
        # WARMING (not READY) on a definitive not-ok. _probe_health degrades
        # gracefully (inconclusive → True) so a probe transport error never
        # 500s the best-effort /api/slots list, and short-circuits NPU trio
        # shadows (no own model server) to healthy.
        healthy = stall_cleared or await self._probe_health(slot_name)
        # #3985: a load whose readiness wait timed out left this record, and its
        # readiness gates have not passed. An answering /health is not the proof
        # READY needs, so the slot re-enters WARMING with the mark and the
        # promotion poll runs the gates (the api restart cost it its poll).
        gates_owed = (
            prior is not None
            and prior.state is SlotState.WARMING
            and bool(prior.extra.get(_READY_WAIT_TIMED_OUT_KEY))
        )
        resolved = SlotState.READY if healthy and not gates_owed else SlotState.WARMING
        extras: dict[str, Any] = {
            # W3: mirror the device-derived EFFECTIVE backend, not a
            # hardcoded "vulkan" fallback — the slot's ``device`` (or its
            # legacy ``backend`` field, folded by _cfg_effective_backend)
            # is what is actually running.
            "backend": _cfg_effective_backend(cfg) or cfg.get("backend"),
            "provider": _cfg_effective_provider(cfg),
            "adopted": True,
            # Record the probe result so /api/health + hal0_slot_up can fold
            # in real readiness rather than trusting FSM state alone (#791).
            "health_ok": healthy,
        }
        if resolved is SlotState.WARMING:
            extras[_ADOPTED_WARMING_KEY] = True
        if gates_owed:
            extras[_READY_WAIT_TIMED_OUT_KEY] = True
        if resolved is SlotState.READY:
            detail = "container unit active"
        elif gates_owed:
            detail = "container active, readiness check still owed"
        else:
            detail = "container active, model server not ready"
        # ``force=True`` is required: the legal-transition map does not
        # contain offline→ready. Adoption is the exception — the state
        # machine is recovering from drift, not following load().
        await self._transition(
            slot_name,
            resolved,
            model_id=model_id,
            port=port,
            message=f"adopted running slot ({detail})",
            extra=extras,
            force=True,
        )
        # Start the idle clock: adopted slots were invisible to the idle-TTL
        # and pressure sweeps because nothing ever bumped ``_last_used`` for
        # them (both sweeps key off it), so a container that outlived an api
        # restart could squat on RAM forever. Adoption counts as activity —
        # the TTL runs from now, and the sweeps' state.json fallback covers
        # any dispatchable slot that still slips through in-memory tracking.
        self.bump_last_used(slot_name)
        if resolved is SlotState.WARMING:
            # #2442: no load is in flight to carry an adopted slot to READY,
            # so poll /health until its model server answers.
            self._start_adopt_promoter(slot_name)
        log.info(
            _event(
                "slot.adopted",
                slot=slot_name,
                resolved=resolved.value,
                prior=prior.state.value if prior is not None else None,
                detail=repr(detail),
            ),
            extra={
                "slot": slot_name,
                "port": port,
                "resolved": resolved.value,
                "detail": detail,
            },
        )
        # Build the Slot snapshot directly from the just-written record.
        rec = self._states[self._key(slot_name)]
        return self._stamp_id(
            Slot(
                name=slot_name,
                state=resolved,
                port=rec.port,
                model_id=rec.model_id,
                backend=rec.extra.get("backend"),
                metadata={
                    "updated_at": rec.updated_at,
                    "message": rec.message,
                    **rec.extra,
                },
            )
        )

    async def _adopt_recovered_error_slot(
        self, slot_name: str, cfg: dict[str, Any], model_id: str | None
    ) -> Slot | None:
        """Adopt an ERROR slot whose engine is back, for :meth:`load` (#4086).

        Returns the adopted snapshot, or ``None`` when the slot must be torn
        down and reloaded: the caller asked for another model, the unit is not
        active, the TOML no longer matches the running unit, or ``/health``
        does not answer a strict probe within ``_ADOPTED_WARMING_PROBE_MAX_S``.
        The slot lock is held by the caller. Adoption itself refuses a slot
        that failed the output-sanity gate (#1922), so that ERROR still sticks.
        """
        rec = self._states.get(self._key(slot_name))
        running_model = rec.model_id if rec is not None else None
        wanted = model_id or _model_default(cfg) or None
        if running_model and wanted and wanted != running_model:
            return None
        if not await self._is_active(slot_name):
            return None
        # Only the start whose gates passed may come back on /health alone: an
        # engine systemd restarted (two refused probes are what its reload
        # looks like) never ran them. Checked before either probe, so the
        # adopted WARMING below is also only ever that start's.
        if not await self._gated_start_matches(slot_name, rec):
            log.info(
                _event("slot.load_recovered_error_not_gated_start", slot=slot_name),
                extra={"slot": slot_name},
            )
            return None
        try:
            answered = await asyncio.wait_for(
                self._probe_health(slot_name, strict=True),
                timeout=_ADOPTED_WARMING_PROBE_MAX_S,
            )
        except TimeoutError:
            answered = False
        if not answered:
            return None
        if await self._should_converge(slot_name, cfg):
            return None
        adopted = await self._maybe_adopt_running_slot(slot_name, cfg)
        if adopted is None:
            # Adoption refused it (a failed output-sanity verdict): tear down.
            return None
        if adopted.state is not SlotState.READY:
            # The engine went quiet again between the two probes. Adoption put
            # it in WARMING and armed its promotion poll; leave the engine
            # alone and refuse retryably, as for an adopted WARMING (#4082).
            raise SlotNotReady(
                f"slot {slot_name!r} is running but its model server stopped answering "
                f"/health again; it was left as it is. Retry shortly, or run "
                f"`hal0 slot restart {slot_name}` to recycle it",
                details={
                    "slot": slot_name,
                    "state": adopted.state.value,
                    "retry_after_s": _ADOPTED_WARMING_RETRY_AFTER_S,
                    "restart": f"hal0 slot restart {slot_name}",
                },
            )
        log.info(
            _event("slot.load_adopted_recovered_error", slot=slot_name),
            extra={"slot": slot_name, "prior_message": rec.message if rec else None},
        )
        return adopted

    def _start_adopt_promoter(self, slot_name: str) -> None:
        """Arm the adopted-WARMING ``/health`` poll for ``slot_name`` (#2442)."""
        key = self._key(slot_name)
        existing = self._adopt_promoters.get(key)
        if existing is not None and not existing.done():
            return
        try:
            self._adopt_promoters[key] = asyncio.create_task(
                self._promote_adopted_warming_loop(slot_name),
                name=f"hal0-adopt-promote-{slot_name}",
            )
        except RuntimeError:
            # No running loop (sync-context test). Nothing to poll from.
            log.debug("slot.adopt_promote_no_loop", extra={"slot": slot_name})

    def _cancel_adopt_promoter(self, slot_name: str) -> None:
        """Stop the adopted-WARMING poll, unless it is the caller (#2442)."""
        key = self._key(slot_name)
        task = self._adopt_promoters.get(key)
        if task is None:
            return
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        if task is current_task:
            # The poll's own promotion transition — it returns by itself.
            return
        self._adopt_promoters.pop(key, None)
        if not task.done():
            task.cancel()

    async def _promote_adopted_warming_loop(self, slot_name: str) -> None:
        """Promote an ADOPTED WARMING slot to READY once ``/health`` answers.

        Three things start this loop: adoption of a running slot whose model
        server has not answered yet (#2442), the fail-watcher's re-warm of a
        live slot whose engine systemd restarted (#4104), and a load whose
        readiness wait timed out (#3985). A cold load that is still waiting
        never does: its own ``_await_ready`` owns the WARMING → READY edge,
        and the fail-watcher's rule that ``/health`` is not probed during
        WARMING stays intact for it. For the timed-out load the answer on
        ``/health`` is not enough: :meth:`_finish_timed_out_load` runs the
        load's readiness gates first. Exits on promotion, on any other
        transition (which cancels it, see ``_transition``), or after
        ``_ADOPTED_WARMING_POLL_MAX_S``, when the watchdog's stale-WARMING
        reload takes over.
        """
        key = self._key(slot_name)
        deadline = time.monotonic() + _ADOPTED_WARMING_POLL_MAX_S
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(_ADOPTED_WARMING_POLL_INTERVAL_S)
                if self._current_state(slot_name) is not SlotState.WARMING:
                    return
                # A dead unit is the fail-watcher's call, not ours; and a
                # failing /health just means the model is still loading.
                if not await self._is_active(slot_name):
                    continue
                # Strict: a transport error is inconclusive, and promoting on
                # it would publish a slot nobody has seen answer.
                if not await self._probe_health(slot_name, strict=True):
                    continue
                async with self._lock(slot_name):
                    # Re-check under the lock: a load/unload that won the
                    # lock has transitioned (and so cancelled us) already,
                    # but never stamp over a state we did not adopt.
                    if self._current_state(slot_name) is not SlotState.WARMING:
                        return
                    rec = self._states.get(key)
                    if rec is not None and rec.extra.get(_READY_WAIT_TIMED_OUT_KEY):
                        # #3985: a load that timed out still owes its readiness
                        # gates; never promote it on /health alone. Without the
                        # adopted-WARMING mark they have already run once.
                        if rec.extra.get(_ADOPTED_WARMING_KEY):
                            await self._finish_timed_out_load(slot_name)
                        return
                    # Detach from the cancel hook before promoting. The idle
                    # sweep's READY → IDLE takes no slot lock, and its
                    # ``_transition`` would otherwise cancel this task midway
                    # through the READY transition's event emit — skipping
                    # the event the model-cache refresh keys on.
                    if self._adopt_promoters.get(key) is asyncio.current_task():
                        self._adopt_promoters.pop(key, None)
                    await self._promote_adopted_slot(slot_name)
                return
            log.warning(
                "slot.adopt_promote_gave_up",
                extra={"slot": slot_name, "after_s": _ADOPTED_WARMING_POLL_MAX_S},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "slot.adopt_promote_failed",
                extra={"slot": slot_name, "error": str(exc)},
            )
        finally:
            if self._adopt_promoters.get(key) is asyncio.current_task():
                self._adopt_promoters.pop(key, None)

    async def _promote_adopted_slot(self, slot_name: str) -> None:
        """WARMING → READY for an adopted slot, as a load completion does it.

        A cold load registers the slot's upstream (``_spawn_locked``) and then
        transitions to READY; that transition's ``slot.state`` event is what
        the api's model-cache refresher keys on. Same two steps here, so the
        slot joins the loaded set ``hal0/<name>`` resolution reads (#2442).
        """
        # Restart the idle clock first. Adoption stamped it when the slot
        # entered WARMING, up to ``_ADOPTED_WARMING_POLL_MAX_S`` ago — past
        # the default idle-eviction TTL — so without this the next idle sweep
        # unloads the slot it just saw promoted.
        self.bump_last_used(slot_name)
        cfg = await self._maybe_load_config(slot_name)
        port = _cfg_port(cfg) if cfg else 0
        if cfg and port and not is_npu_trio_shadow(cfg):
            self._register_container_upstream(slot_name, port)
        rec = self._states.get(self._key(slot_name))
        if rec is not None and rec.extra.get(_READY_WAIT_TIMED_OUT_KEY):
            message = "model server ready after a slow load (readiness check passed)"
        elif rec is not None and rec.message == _REWARM_MESSAGE:
            message = "engine restarted by systemd (model server ready)"
        else:
            message = "adopted running slot (model server ready)"
        await self._transition(
            slot_name,
            SlotState.READY,
            port=port,
            message=message,
            extra={"health_ok": True},
        )
        log.info("slot.adopt_promoted", extra={"slot": slot_name, "port": port})

    async def _finish_timed_out_load(
        self, slot_name: str, cfg: dict[str, Any] | None = None
    ) -> SlotState:
        """Finish a load whose readiness wait timed out, now that ``/health`` answers (#3985).

        The caller holds the slot lock and has seen the record carry
        ``_READY_WAIT_TIMED_OUT_KEY`` with ``_ADOPTED_WARMING_KEY``: the
        promotion poll or ``load``'s adopted-WARMING branch. The load gave up
        before its readiness gates ran, so they run here, once, exactly as they
        would have at the end of the load:

        * pass: the slot goes READY (:meth:`_promote_adopted_slot`);
        * failure: the load's own failure path (:meth:`_record_failed_load`:
          unit stopped, verdict stamped, failure counted, ERROR), then the
          exception propagates;
        * inconclusive (an answer that did not arrive in time, or a slot
          configuration that could not be read, so no gate could run): the slot stays
          WARMING with only the timed-out mark. The adopted-WARMING mark goes,
          so the next load restarts the slot, as it does after any load whose
          gate was inconclusive, and the fail-watcher's stale-WARMING ceiling
          restarts it if nothing asks; the timed-out mark stays, so adoption
          after an api restart does not publish it on ``/health`` alone.

        The record is stamped again before the gates run. The fail-watcher's
        stale-WARMING ceiling counts from the last transition and decides
        without the slot lock, so a gate that started just before it would
        otherwise finish into an unload queued behind this lock.
        """
        if cfg is None:
            cfg = await self._maybe_load_config(slot_name)
        rec = self._states.get(self._key(slot_name))
        model_id = rec.model_id if rec is not None else None
        port = _cfg_port(cfg) if cfg else 0
        if not cfg:
            # No configuration, no gates: nothing can say this slot passed
            # them, so it is inconclusive, never READY.
            log.warning(
                _event("slot.timed_out_load_config_unreadable", slot=slot_name),
                extra={"slot": slot_name},
            )
            await self._transition(
                slot_name,
                SlotState.WARMING,
                model_id=model_id,
                port=port,
                message=_READY_WAIT_CONFIG_UNREADABLE_MESSAGE,
                extra={"health_ok": True, _READY_WAIT_TIMED_OUT_KEY: True},
            )
            return SlotState.WARMING
        await self._transition(
            slot_name,
            SlotState.WARMING,
            model_id=model_id,
            port=port,
            message="model server answered; running its readiness check before the slot is used",
            extra={
                "health_ok": True,
                _ADOPTED_WARMING_KEY: True,
                _READY_WAIT_TIMED_OUT_KEY: True,
            },
        )
        try:
            state = await self._ready_gates(slot_name, cfg, port, model_id=model_id)
        except Exception as exc:
            await self._record_failed_load(slot_name, cfg, model_id, exc)
            raise
        if state is SlotState.WARMING:
            log.warning(
                _event("slot.timed_out_load_inconclusive", slot=slot_name),
                extra={"slot": slot_name},
            )
            await self._transition(
                slot_name,
                SlotState.WARMING,
                model_id=model_id,
                port=port,
                message=self._inconclusive_gate_message(cfg),
                extra={"health_ok": True, _READY_WAIT_TIMED_OUT_KEY: True},
            )
            return SlotState.WARMING
        # Detach from the cancel hook before promoting, as the poll does: the
        # idle sweep's READY → IDLE takes no slot lock.
        key = self._key(slot_name)
        if self._adopt_promoters.get(key) is asyncio.current_task():
            self._adopt_promoters.pop(key, None)
        await self._promote_adopted_slot(slot_name)
        log.info(
            _event("slot.timed_out_load_promoted", slot=slot_name),
            extra={"slot": slot_name},
        )
        return SlotState.READY

    @staticmethod
    def _inconclusive_gate_message(cfg: dict[str, Any] | None) -> str:
        """The record message of a timed-out load whose readiness gate was inconclusive."""
        from hal0.providers.container import _spec_provider_for
        from hal0.providers.flm import FLMProvider
        from hal0.slots.output_sanity import SANITY_CFG_KEY

        restart = (
            "the next load restarts the slot, and so does the fail-watcher "
            f"{_WARMING_STALE_AFTER_S:.0f} s from now if nothing asks"
        )
        if cfg and isinstance(_spec_provider_for(cfg), FLMProvider):
            return (
                f"model server answers /health but did not pass its NPU inference check; {restart}"
            )
        return (
            "model server answers /health but did not finish its output check in time; "
            f"{restart}. If the model is only slow, `{SANITY_CFG_KEY} = false` in the slot's "
            "TOML skips the check"
        )


# ── module-level helpers ─────────────────────────────────────────────────────

# NOTE (ML-2/ML-3 — the deferred P3-slots extraction): the model-fallback
# heuristics that used to live here — `_SLOT_TYPE_TO_CAPABILITY`, the
# diffusion/non-text guard (`_looks_diffusion_or_nontext` + its token
# tables), and the id-token-overlap ranking helpers (`_id_tokens`,
# `_leading_token_overlap`) — moved to `hal0.registry.fallback` (imported
# above as `_registry_fallback`). They belong to the registry/discovery
# layer, not slot lifecycle orchestration. `SlotManager._resolve_servable_model`
# / `_fallback_local_model` / `_default_model_cache_check` stay as thin
# delegators for call-site/test compatibility (see those methods above).

# NOTE: _argv_values / _resolve_drift_flags / _config_drift_values_equal /
# _CONFIG_DRIFT_KEYS / compute_config_drift moved to hal0.slots.drift
# (P3-slots §1c — investigated + KEPT, not deleted; see that module's
# docstring). Imported + re-exported above.

# NOTE: _cfg_effective_backend /
# _reconcile_device_profile / _read_slot_toml_dict / _iter_peer_configs /
# check_npu_exclusivity / check_default_uniqueness / reconcile_slot_updates /
# reconcile_and_guard_slot_config / guard_slot_write_payload moved to
# hal0.slots.config_write
# (P3-slots §1f) — imported + re-exported above (see module docstring's
# "New in P3-slots" note and __all__ below).


__all__ = [
    "NPU_SEEDED_SLOTS",
    "SEEDED_SLOTS",
    "SLOT_ALIASES",
    "_CONFIG_DRIFT_KEYS",
    "_FAIL_WATCH_INTERVAL_S",
    "_FAIL_WATCH_LIVE_STATES",
    "_HEALTH_FAIL_STRIKES",
    "_VALID_SLOT_TYPES",
    "_WARMING_INACTIVE_STRIKES",
    "_WARMING_STALE_AFTER_S",
    "LoadedSlot",
    "Slot",
    "SlotManager",
    "_argv_values",
    "_cfg_effective_backend",
    "_cfg_effective_provider",
    "_cfg_port",
    "_cfg_provider",
    "_model_default",
    "check_default_uniqueness",
    "check_npu_autoload_conflict",
    "check_npu_exclusivity",
    "guard_slot_write_payload",
    "is_npu_trio_shadow",
    "reconcile_and_guard_slot_config",
    "reconcile_slot_updates",
]
