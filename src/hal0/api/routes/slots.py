"""Slot lifecycle endpoints (mounted under /api/slots).

Phase 1: real SlotManager-backed lifecycle wired alongside synthetic
upstream-backed entries. Real slots win on name collision; synthetic
entries persist for remote-upstream visibility in the dashboard until
every upstream has a corresponding local slot.

SSE endpoints (note: there is no ``/api/slots/{name}/events`` — the
stream is split by concern):

- ``GET /api/slots/{name}/state/stream`` — state-machine transitions
  for one slot (``starting → warming → ready → serving → idle …``).
- ``GET /api/slots/{name}/logs/stream`` — line-by-line journal tail
  for the slot's systemd unit.

PR-11: list responses are enriched with
config-derived fields (drawer seeds, declared backend) plus live
container state (``container_status`` / ``container_health``), and a
``coresident_group`` ID grouping slots that back the same FLM process
(the NPU trio: ``flm`` + ``flm-stt`` + ``flm-embed``). This is
backward-compatible — every legacy field is preserved; new keys are
purely additive.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError

from hal0.api._audit import record_action
from hal0.api._redact import redact_log_line
from hal0.api.deps import holds_model_store
from hal0.api.middleware.error_codes import BadRequest, Hal0Error
from hal0.model_meta import is_resolvable
from hal0.registry.model_store import refuse_during_store_change
from hal0.slot_view import (
    SlotViewAggregator,
    config_enrichment,
    container_enrichment,
    loaded_model_names_from_slots,
    resolve_ctx_effective,
    resolve_tune_effective,
    serialize_slot,
    synthesize_upstream_entries,
    xdna_enrichment,
)
from hal0.slots import flm_catalog as _flm_catalog
from hal0.slots import image_pull as _image_pull
from hal0.slots import logs as _logs
from hal0.slots import metrics_collect as _metrics_collect
from hal0.slots import port_alloc as _port_alloc
from hal0.slots import voices as _voices
from hal0.slots.manager import Slot, SlotManager
from hal0.slots.naming import SLOT_NAME_RULE, is_valid_slot_name, slot_token_for, slot_unit_name
from hal0.slots.routing import SLOT_ALIASES
from hal0.slots.state import SlotNotFound

log = structlog.get_logger(__name__)

# Auth was removed by design. All routes are open on the local network.


def _invalid_slot_name(name: object) -> BadRequest:
    return BadRequest(
        f"slot name {name!r} is not allowed: use {SLOT_NAME_RULE}",
        code="slot.invalid_name",
        details={"slot": name},
    )


async def _slot_name_in_path(request: Request) -> None:
    """Hold the ``{name}`` of every route on this router to the slot name rule.

    A name that breaks the rule is refused with 400 ``slot.invalid_name``
    unless it names a slot that already exists: a slot stored under such a
    name before the rule was enforced must still list, load and delete. The
    path builders (:func:`hal0.config.paths.slot_path_component`) refuse any
    name that would leave the slots directories, whatever reaches them.
    """
    name = request.path_params.get("name")
    if name is None or is_valid_slot_name(name):
        return
    if name in SLOT_ALIASES:
        return  # an alias names its canonical slot, which is what gets used
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is not None:
        try:
            known = {getattr(s, "name", None) for s in await sm.list()}
        except Hal0Error:
            known = set()
        if name in known:
            return
    raise _invalid_slot_name(name)


router = APIRouter(dependencies=[Depends(_slot_name_in_path)])


@router.get("/flm/models")
async def list_flm_models(request: Request):
    """Return the full FLM catalog for the drawer's NPU model dropdowns.

    The dashboard shows the WHOLE catalog (installed or not) so the operator
    can pick any tag and trigger a download for the ones not yet on disk
    (``POST /api/models/{tag}/pull`` handles FLM tags). Each entry carries an
    ``installed`` flag so the UI can mark/act on the difference.

    Two sources, container-exec primary:

      1. ``<runtime> exec`` into the running FLM container and run ``flm list``.
         This reads the store the slot ACTUALLY serves with — on a box that
         relocates the model store (``[models].flm_store``) the store is a
         bind-mount that only exists inside the container, so the container is
         the only place ``installed`` is accurate. Full list + correct flags.
      2. When the container is down (cold/disabled slot), fall back to the HOST
         ``flm list`` probe (:func:`flm_served_models`). It still knows every
         catalog tag (from the bundled ``model_list.json``) so the dropdowns
         populate; ``installed`` may read false on relocated-store boxes since
         the host can't see the container-only mount — acceptable for the cold
         case, and correct on default-store boxes.

    Shape: ``{"models": [{"model": tag, "installed": bool,
    "capabilities": [...], "family": str, "size_bytes": int,
    "in_use_by": [{"role", "slot"}]}]}`` — ``model``/``installed`` keep the
    dashboard filter contract. ``in_use_by`` names the FLM roles (chat, embed,
    asr, decision) configured or serving the tag, which is what
    ``DELETE /api/slots/flm/models/{tag}`` refuses on (empty when free). The container-exec + host-probe fan-out lives in
    :func:`hal0.slots.flm_catalog.catalog`. ``probe_ok`` is false only when
    the underlying FLM probe gave no answer.
    """
    # Container exec + host ``flm list`` both block; keep them off the event
    # loop (#2334). ``models`` stays fail-soft for the dashboard; probe_ok
    # lets automation distinguish an empty catalog from an unanswered probe.
    catalog = await asyncio.to_thread(_flm_catalog.catalog)
    if catalog:
        from hal0.providers.flm_cli import _slot_configs
        from hal0.slots.flm_remove import flm_tags_in_use

        live = await _live_slot_models(request)
        used = flm_tags_in_use(await asyncio.to_thread(_slot_configs), live)
        catalog = [{**row, "in_use_by": used.get(row["model"], [])} for row in catalog]
    return {"models": catalog if catalog is not None else [], "probe_ok": catalog is not None}


async def _live_slot_models(request: Request) -> list[tuple[str, str | None]]:
    """``(slot name, model id)`` for every slot that is not offline; ``[]`` if unreadable."""
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        return []
    try:
        return [(s.name, s.model_id) for s in await sm.list() if s.state != "offline"]
    except Exception as exc:
        log.warning("flm.live_slots_unread", error=str(exc))
        return []


@router.delete("/flm/models/{tag}", dependencies=[Depends(holds_model_store)])
async def remove_flm_model(tag: str, request: Request) -> dict[str, Any]:
    """Delete a downloaded FLM model's files with ``flm remove <tag>``.

    Runs in a one-shot container of the FLM slot's runner image against the
    store the slot mounts (``hal0-flmctl run-remove``), the same route an FLM
    pull takes. On success the tag's registry row and finished pull job are
    dropped and the catalogue cache is reset, so the next
    ``GET /api/slots/flm/models`` reads it as not installed.

    Response: ``{"tag", "removed", "path", "bytes_freed", "registry_removed",
    "warnings"}`` (``warnings`` are flm's own, e.g. installed tags built on
    this one). Refusals, all before anything runs:

    * 422 ``flm.invalid_tag`` — not a ``family:variant`` tag;
    * 409 ``flm.model_in_use`` — an FLM role (chat, embed, asr, decision) is
      configured or serving it; ``error.details.in_use_by`` lists
      ``{role, slot}``;
    * 409 ``flm.pull_running`` — a pull of the tag is queued or running;
    * 409 ``model.deleting`` — another remove of the tag is running;
    * 404 ``flm.model_not_found`` — the catalogue does not list it;
    * 409 ``flm.model_not_installed`` — the catalogue lists it as not
      downloaded and hal0 has no FLM registry row for it. With such a row
      (files removed outside hal0) nothing is deleted: the row and its stale
      pull job are dropped.

    502 ``flm.remove_failed`` when flm ran but the files are still there (flm
    1.0.12 exits 0 on a failed remove, so the directory is checked); 503
    ``model.flm_runner_unavailable`` when the seam cannot be reached.
    """
    # The model store is being changed: its files are in flight (#3987).
    refuse_during_store_change("remove the FLM model")
    from hal0.slots import flm_remove as _flm_remove

    live = await _live_slot_models(request)
    async with record_action(
        request, category="model", action="flm.model_remove", target=tag
    ) as rec:
        result = await _flm_remove.remove_flm_model(
            tag,
            registry=getattr(request.app.state, "model_registry", None),
            jobs=getattr(request.app.state, "model_pull_jobs", None),
            live=live,
        )
        rec.after = result
    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "model.deleted",
            "info",
            f"model:{tag}",
            f"{tag}: removed from the NPU store",
            data={"id": tag, "affected_slots": [], "bytes_freed": result["bytes_freed"]},
        )
    return result


class NotImplementedYet(Hal0Error):
    code = "system.not_implemented"
    status = 501


# ── helpers ────────────────────────────────────────────────────────────────


def _get_slot_manager(request: Request) -> SlotManager:
    """Pull the SlotManager off app.state (wired in the lifespan).

    Missing manager raises a typed system.internal so the error envelope
    middleware renders consistently — should never happen outside tests
    that bypass the lifespan.
    """
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        # 5xx: internal invariant — the lifespan should always wire this.
        # Not a client validation failure, so it stays at the default 500.
        raise Hal0Error(
            "slot_manager not initialised on app.state",
            details={"hint": "lifespan did not run"},
        )
    return sm


def _slot_to_dict(slot: Slot, request: Request | None = None) -> dict[str, Any]:
    """Serialise a real Slot snapshot into the API shape.

    Request-bound adapter over :func:`hal0.slot_view.serialize_slot`
    (issue #698) — kept here because every per-slot route (create / get /
    config / backend / lifecycle) and ``routes/health.py`` call it with a
    ``Request`` in hand.

    When ``request`` is provided, also includes a ``models`` list pulled
    from the shared model cache. For an FLM slot serving chat + embed +
    asr concurrently, this surfaces all three tags so the dashboard can
    render the slot as multi-model instead of showing only the chat tag.
    """
    model_cache: dict[str, Any] | None = None
    if request is not None:
        model_cache = getattr(request.app.state, "model_cache", {}) or {}
    out = serialize_slot(slot, model_cache=model_cache)
    # Surface the stable opaque slot id (rework §11.1) additively: present
    # only once the identity store has assigned one, so pre-§11.1 snapshots
    # and exact-shape tests are unaffected. The dashboard keys on ``id`` to
    # treat rename as a pure relabel.
    slot_id = getattr(slot, "slot_id", None)
    if slot_id is not None and "id" not in out:
        out["id"] = slot_id
    return out


async def _config_field_enrichment(request: Request) -> dict[str, dict[str, Any]]:
    """Build per-slot config-derived fields for slot snapshots.

    Request-bound adapter over :func:`hal0.slot_view.config_enrichment`
    (issue #698) — kept here for ``get_slot``'s per-card refresh.
    Never raises — a config read failure returns an empty enrichment so
    the dashboard degrades to the on-disk view rather than 500ing.
    """
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        return {}
    try:
        configs = await sm.iter_configs()
    except Exception:
        return {}
    return config_enrichment(configs)


async def _container_state_enrichment(request: Request) -> dict[str, dict[str, Any]]:
    """Build per-slot container state for container-backed slots.

    Request-bound adapter over :func:`hal0.slot_view.container_enrichment`
    (issue #698) — kept here for ``get_slot``'s per-card refresh.

    Never raises — probe failures degrade to ``stopped`` / ``False`` rather
    than surfacing as a 500.
    """
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        return {}
    try:
        configs = await sm.iter_configs()
    except Exception:
        return {}
    return await container_enrichment(
        configs,
        pull_jobs=getattr(request.app.state, "slot_pull_jobs", {}),
    )


async def _loaded_models(request: Request) -> set[str]:
    """Model ids currently served by dispatchable slots.

    The truth source for the synthetic composite slot's ``status``: a
    model is "serving" only when a slot in the dispatchable ready-set
    holds it, not when the catalogue merely lists it. Never raises — a
    slot-list failure yields an empty set so the dashboard degrades to
    "offline" instead of 500ing.

    Adapter over :func:`hal0.slot_view.loaded_model_names_from_slots`
    (issue #698) — kept here for ``routes/health.py``'s composite
    status payload.
    """
    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        return set()
    try:
        slots = await sm.list()
    except Exception:
        return set()
    return loaded_model_names_from_slots(slots)


class _UpstreamsWithHal0Composite:
    """``.list()``-only view of ``upstreams`` plus a stand-in ``hal0`` entry.

    The dashboard's ``hal0`` tile represents the direct-read composite
    model catalogue (``model_cache["hal0"]``, aggregated straight from
    slot config by ``hal0.api._fetch_hal0_composite_models``) — no
    pseudo-upstream is registered in the routing table for it. This thin
    wrapper folds a stand-in descriptor into ``.list()`` purely so
    :func:`hal0.slot_view.synthesize_upstream_entries` (a generic,
    hal0-agnostic function) still surfaces one "local composite" entry,
    unless an operator has defined a real ``hal0`` upstream (already
    present in ``upstreams.list()``).
    """

    def __init__(self, upstreams: Any) -> None:
        self._upstreams = upstreams

    def list(self) -> list[Any]:
        entries = list(self._upstreams.list())
        if not any(u.name == "hal0" for u in entries):
            entries.append(
                SimpleNamespace(name="hal0", kind="slot", url="http://127.0.0.1:8080/v1")
            )
        return entries


def _synthesize_slots_from_upstreams(
    request: Request, loaded_models: set[str] | None = None
) -> list[dict[str, Any]]:
    """Build virtual slot entries from configured upstreams.

    Until every upstream has a corresponding local slot, the dashboard
    still needs to show remote-backed inference targets. Each upstream
    surfaces as a read-only slot entry. ``status`` is computed by kind:

      * local composite (``kind="slot"``) — ``serving`` only when one of
        the upstream's advertised models appears in the live loaded
        set (``loaded_models``). The catalogue cache lists every configured
        chat model, so it is NOT a liveness signal; consulting the loaded
        set is what keeps the dashboard from showing evicted models as
        resident. Falls back to the catalogue heuristic only when health
        was unreadable (``loaded_models is None``).
      * remote (``kind="remote"``) — ``serving`` when its model cache is
        populated, since that cache is a live ``/v1/models`` probe of the
        remote. ``offline`` otherwise.

    The slot's ``model`` reflects the most recently dispatched model id
    for this upstream (tracked in ``app.state.last_used_model``); falls
    back to the first non-alias from the catalog before any inference
    has happened.

    Request-bound adapter over
    :func:`hal0.slot_view.synthesize_upstream_entries` (issue #698) —
    kept here for ``get_slot``'s synthetic fall-through and
    ``routes/health.py``'s composite status payload.
    """
    return synthesize_upstream_entries(
        _UpstreamsWithHal0Composite(request.app.state.upstreams),
        getattr(request.app.state, "model_cache", {}),
        getattr(request.app.state, "last_used_model", {}),
        loaded_models=loaded_models,
    )


# ── /api/status enrichment mirror ────────────────────────────────────────────
# The fast /api/status poll serialises slots via _slot_to_dict only — it must
# NOT run the heavy per-slot container probe (systemctl is-active + /health)
# that list_slots' aggregator does, or it loses its cheap-liveness role. But the
# dashboard unions /api/status with /api/slots, and a status-only entry arrives
# bare (container_status null → a downgraded dot + zeroed metrics), so it
# flickers whenever it wins a poll that the slow /api/slots lost. As a cheap
# bridge, list_slots caches the enrichment it already computed and get_status
# overlays the last-good values (no extra syscalls) onto its bare entries within
# a short TTL. Mirrors the client-side reconcileEnrichment carry-forward.
_STATUS_ENRICH_TTL_S = 30.0


def _cache_slot_enrichment(request: Request, dicts: list[dict[str, Any]]) -> None:
    """Stash list_slots' freshly-probed container state for /api/status reuse."""
    store = getattr(request.app.state, "slot_enrich_cache", None)
    if store is None:
        store = {}
        request.app.state.slot_enrich_cache = store
    now = time.monotonic()
    for d in dicts:
        name = d.get("name")
        if not name or d.get("_synthetic") or d.get("container_status") is None:
            continue
        store[name] = {
            "container_status": d.get("container_status"),
            "container_health": d.get("container_health"),
            "metrics": d.get("metrics"),
            "ts": now,
        }


def overlay_cached_enrichment(
    request: Request, entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fill bare /api/status entries with list_slots' last-good enrichment.

    Only touches entries that lack their own ``container_status`` and only when
    the cached probe is within :data:`_STATUS_ENRICH_TTL_S`. Never runs a
    syscall — a pure dict overlay — so /api/status keeps its cheap-poll
    contract while its slot cards stop flickering in the dashboard union.
    """
    store = getattr(request.app.state, "slot_enrich_cache", {}) or {}
    now = time.monotonic()
    for e in entries:
        if e.get("container_status") is not None:
            continue
        cached = store.get(e.get("name"))
        if not cached or now - cached["ts"] > _STATUS_ENRICH_TTL_S:
            continue
        e["container_status"] = cached["container_status"]
        e["container_health"] = cached["container_health"]
        if cached.get("metrics") is not None and not e.get("metrics"):
            e["metrics"] = cached["metrics"]
    return entries


#: How long a ``GET /api/slots`` snapshot may be re-served. Well under the
#: dashboard's 2.5 s poll cadence — bounded staleness, one probe fan-out per
#: window no matter how many panes/tabs poll concurrently.
_SLOTS_SNAPSHOT_TTL_S = 2.0


def _invalidates_snapshot(fn):
    """Drop the /api/slots snapshot cache after a slot-mutating handler.

    A mutation (create/rename/delete/config/load/swap/restart) must be
    visible on the very next poll — TTL alone would let a stale snapshot
    answer for up to :data:`_SLOTS_SNAPSHOT_TTL_S` after the change (and
    break every test that mutates then immediately lists).
    """
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        finally:
            req = kwargs.get("request") or next((a for a in args if isinstance(a, Request)), None)
            if req is not None:
                req.app.state._slots_snapshot_cache = None

    return wrapper


# ── list / create ──────────────────────────────────────────────────────────


@router.get("")
async def list_slots(request: Request) -> list[dict[str, object]]:
    """List configured slots.

    Thin adapter over :meth:`hal0.slot_view.SlotViewAggregator.snapshot`
    (issue #698): the aggregator merges real SlotManager-backed entries
    with synthetic upstream-backed ones (real slots win on name
    collision), enriches each real entry with config-derived fields +
    container probe results, stamps per-slot resident memory, and embeds
    live metrics in the card-expected shape. The route only wires the
    aggregator's dependencies off ``app.state`` and serializes the typed
    :class:`hal0.slot_view.SlotView` rows.
    """
    import functools
    import time as _time

    state = request.app.state

    # Single-flight + short-TTL snapshot cache (#1507 follow-up). The probe
    # fan-out behind snapshot() spawns dozens of systemctl/podman children;
    # with the dashboard polling every 2.5 s and the probe itself taking
    # seconds on a wide box, overlapping requests piled up and multiplied
    # the subprocess load. One probe per TTL window serves every concurrent
    # caller; staleness is bounded well under the poll cadence.
    cached = getattr(state, "_slots_snapshot_cache", None)
    if cached is not None and _time.monotonic() - cached[0] < _SLOTS_SNAPSHOT_TTL_S:
        return cached[1]
    lock = getattr(state, "_slots_snapshot_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        state._slots_snapshot_lock = lock
    async with lock:
        # A concurrent caller may have refreshed while we waited on the lock.
        cached = getattr(state, "_slots_snapshot_cache", None)
        if cached is not None and _time.monotonic() - cached[0] < _SLOTS_SNAPSHOT_TTL_S:
            return cached[1]
        sm = _get_slot_manager(request)
        aggregator = SlotViewAggregator(
            sm,
            registry=getattr(state, "model_registry", None),
            metrics=functools.partial(slot_metrics, request),
            model_cache=getattr(state, "model_cache", {}) or {},
            upstreams=_UpstreamsWithHal0Composite(state.upstreams),
            last_used_model=getattr(state, "last_used_model", {}),
            slot_pull_jobs=getattr(state, "slot_pull_jobs", {}),
        )
        dicts = [view.to_dict() for view in await aggregator.snapshot()]
        _cache_slot_enrichment(request, dicts)
        state._slots_snapshot_cache = (_time.monotonic(), dicts)
    return dicts


# The slot port allocator (pool resolution, claim collection, next-free,
# conflict rejection) moved to ``hal0.slots.port_alloc`` (P3-routers §J;
# MERGE TARGET rework §11.2 PortAuthority). The route layer keeps underscore
# re-export bindings so ``routes/ports``, ``capabilities/orchestrator`` and the
# test-suite keep resolving ``routes.slots._next_free_slot_port`` &c.
_slot_port_range = _port_alloc.slot_port_range
_collect_port_claims = _port_alloc.collect_port_claims
_next_free_slot_port = _port_alloc.next_free_slot_port
_reject_port_conflict = _port_alloc.reject_port_conflict
_validate_explicit_slot_port = _port_alloc.validate_explicit_slot_port


def _validation_error_details(exc: ValidationError) -> dict[str, str]:
    """Render a pydantic ValidationError into ``{field_path: message}``.

    Same shape as the identically-named helper in ``config.py`` /
    ``settings.py`` — kept local per-module rather
    than shared, matching the house pattern.
    """
    out: dict[str, str] = {}
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        out[loc or "<root>"] = err.get("msg", "invalid")
    return out


# ── typed command bodies (typed-bodies inc-3) ────────────────────────────────
#
# In-handler pydantic validation for the COMMAND bodies where a missing/
# wrong-type key used to silently degrade into a bad downstream call (a
# non-string model_id tunnelling into SlotManager.load/.swap, eventually
# either 500ing inside is_resolvable() or riding out the 180s container
# health timeout) instead of failing fast with a clean 400. Deliberately
# NOT FastAPI body-params: every site here already emits 400 + the hal0
# typed envelope on bad input, and body-params would flip that to FastAPI's
# 422 + a different envelope shape — a second dashboard break layered on
# top of the one this lane exists to avoid. So: parse the body by hand
# exactly as before, run it through ``Model.model_validate``, and translate
# any ``ValidationError`` into the SAME ``BadRequest`` (status + code) the
# site already raises for the equivalent bad-value case today.
#
# The SlotConfig config-write pair — create_slot / update_slot_config — is
# deliberately LEFT LOOSE: those bodies are loose dicts already gated by
# ``_reject_unknown_config_keys`` (dynamic field-set validation against the
# SlotConfig/ModelConfig/ServerConfig pydantic schemas). Adding a second,
# narrower pydantic model in front of that boundary would duplicate it and
# risk drifting out of sync with the real schema — the existing boundary IS
# the typed layer for those two.


class _RenameSlotBody(BaseModel):
    """``POST /{name}/rename`` body — either key names the new label."""

    new_name: str | None = None
    name: str | None = None


class _SlotLoadBody(BaseModel):
    """``POST /{name}/load`` body — both keys accepted for the same field."""

    model_id: str | None = None
    model: str | None = None


class _SlotSwapBody(BaseModel):
    """``POST /{name}/swap`` body — model_id is required (checked after parse)."""

    model_id: str | None = None


def _validate_autoload_priority(body: dict[str, Any]) -> None:
    """Value-level guard for the two spec-2026-08-02 fields.

    The config write path merges RAW dicts (reconcile_slot_updates), so
    SlotConfig's ge/le never runs — an out-of-range priority would persist
    to TOML silently and the eviction helper would clamp it forever.
    """
    if "autoload" in body and not isinstance(body["autoload"], bool):
        raise BadRequest(
            "autoload must be a boolean",
            details={"autoload": repr(body["autoload"])},
            code="validation.invalid_value",
        )
    if "priority" in body:
        prio = body["priority"]
        if isinstance(prio, bool) or not isinstance(prio, int) or not 0 <= prio <= 100:
            raise BadRequest(
                "priority must be an integer between 0 and 100",
                details={"priority": repr(prio)},
                code="validation.invalid_value",
            )


def _rerender_slot_unit_best_effort(cfg: dict[str, Any]) -> None:
    """Rewrite a slot's on-disk Quadlet unit after an ``autoload`` change.

    The unit's [Install] stanza is baked at render time; without this, a
    toggle only takes effect on the next load — and a reboot in between
    boot-starts a slot the operator just opted out. Same provider trio as
    the updater's post-update unit sweep (updater.py). Never raises past
    the caller's guard; never starts/stops anything.
    """
    from hal0.providers.container import ContainerProvider, _best_effort_model_info

    provider = ContainerProvider()
    model_info = _best_effort_model_info(cfg, None)
    if provider.rerender_unit_sync(cfg, model_info):
        provider.daemon_reload()


def _reject_unknown_config_keys(payload: dict[str, Any]) -> None:
    """400 when a slot-config write body carries keys the schema doesn't declare.

    ``SlotConfig``/``ModelConfig``/``ServerConfig`` are ``extra="forbid"``, so
    a typo'd key (``ctx_sizee``, ``enabeld``) would persist a slot file that
    fails its next load. Thin route-layer wrapper over
    :func:`hal0.slot_config.reject_unknown_slot_keys` (the field sets are derived
    dynamically from the pydantic models; there is no allow-list beyond them),
    which the in-process write guard runs too.

    Called AFTER :func:`_reject_slot_tuning_keys` at every call site —
    ``mtp``/``enable_thinking``/``vision`` would otherwise just fall out as
    generic "unknown slot config key(s)" here instead of the more actionable
    "belongs on a profile" message. Keys REMOVED from the schema (``enabled``,
    #1369) are split out inside the shared function, so all write boundaries
    stay in sync.
    """
    from hal0.slot_config import reject_unknown_slot_keys

    reject_unknown_slot_keys(payload)


def _reject_slot_tuning_keys(payload: dict[str, Any]) -> None:
    """400 when a slot-config write body carries a tuning key (ADR-0029).

    Thin route-layer wrapper over :func:`hal0.slot_config.reject_slot_tuning_keys`,
    called BEFORE :func:`_reject_unknown_config_keys` at every slot-config
    write boundary so the operator gets the specific "belongs on a profile"
    message instead of a generic unknown-key 400.
    """
    from hal0.slot_config import reject_slot_tuning_keys

    reject_slot_tuning_keys(payload)


def _device_backend(device: str | None) -> str:
    """Bare backend token for a slot ``device`` enum (mirrors the UI helper).

    gpu-rocm → rocm, gpu-vulkan → vulkan, gpu-cuda → cuda, cpu → cpu, npu → npu.
    """
    d = str(device or "").lower()
    if not d:
        return ""
    return d[4:] if d.startswith("gpu-") else d


def _fit_check_warning(device: str | None, binary: str | None) -> str | None:
    """Non-blocking hardware fit-check (spec-hw-slot-ownership §4).

    WARN (never reject) when the slot's device backend is not in the chosen
    BINARY runner's ``supported_backends``. Mirrors the UI slot-HW-grid warning
    and the "warn at assignment, not at spawn" rule. Returns a message string or
    ``None``. No BINARY (empty) = HW-gated default derived from ``device`` → no
    check; an unknown BINARY key is left to the launch path to report.
    """
    if not binary:
        return None
    from hal0.runners import RUNNER_IMAGES

    runner = RUNNER_IMAGES.get(str(binary))
    if runner is None:
        return None
    supported = tuple(runner.supported_backends)
    backend = _device_backend(device)
    if backend and supported and backend not in supported:
        return (
            f'device backend "{backend}" is not in {binary}\'s supported '
            f"backends ({', '.join(supported)}); the slot may fall back or "
            "fail at spawn"
        )
    return None


def _normalize_create_body(
    body: dict[str, Any],
    *,
    port_start: int | None = None,
    port_end: int | None = None,
    slot_snapshots: list[dict] | None = None,
) -> dict[str, Any]:
    """Normalize a POST /api/slots body to the canonical nested shape.

    Two compat hops (#275 bugs 1 + 2):

    1. Top-level ``model: "name"`` (flat shape) → ``model: {"default":
       "name"}`` (nested [model] table). The serializer reads
       ``cfg.get("model").get("default")`` and the SlotConfig pydantic
       model has a nested ModelConfig — but callers may POST a
       top-level string. The result was ``model_default`` MISSING from
       /api/slots responses for any slot created via POST.
    2. Missing or zero ``port`` → auto-assign via
       :func:`_next_free_slot_port` over the configured
       ``[slots].port_range_start/end`` pool. Without this, new slots
       persist ``port=0`` and the dashboard card shows ``port=0``
       instead of a useable port.
    """
    out = dict(body)
    model_val = out.get("model")
    if isinstance(model_val, str):
        out["model"] = {"default": model_val}
    if "port" not in out or not isinstance(out.get("port"), int) or out.get("port") in (0, None):
        out["port"] = _next_free_slot_port(port_start, port_end, slot_snapshots)
    return out


#: Slot names whose creation/deletion can change what OpenWebUI's dynamic
#: env blocks claim (RAG embeddings / image generation — see
#: hal0.openwebui.wiring). These are the fixed system slot names the
#: capability orchestrator targets for the "embed" and "img" capability
#: lanes (hal0.capabilities.orchestrator's slot mapping), not
#: operator-chosen names.
_OWUI_WIRED_SLOT_NAMES = frozenset({"embed", "img"})


@router.post("", status_code=201)
@_invalidates_snapshot
async def create_slot(request: Request, background_tasks: BackgroundTasks) -> dict[str, object]:
    """Create a new slot. Body: SlotConfig schema.

    Writes /etc/hal0/slots/<name>.toml, the systemd drop-in override, the
    env file, and the initial state.json. Does NOT start the slot — the
    caller follows with POST /api/slots/<name>/load when ready.

    Accepts both the flat body shape (top-level ``model: "name"``,
    ``device: "gpu-vulkan"``, no ``port``) and the legacy nested shape
    (``[model] default = "name"``, ``[server] port = 8081``). The body
    is normalized to the nested shape via :func:`_normalize_create_body`
    before persistence so the serializer + persistent TOML loaders see
    one canonical shape.
    """
    sm = _get_slot_manager(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            details={"error": str(exc)},
            code="request.invalid_json",
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.not_an_object")

    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise BadRequest(
            "slot 'name' is required (non-empty string)",
            code="slot.name_required",
        )
    if not is_valid_slot_name(name):
        raise _invalid_slot_name(name)

    # "Set as default" from the create modal: a top-level ``default: true`` here
    # means "promote this slot's MODEL as its type's default" (the model-layer
    # marker), NOT the SC-4 slot-level default flag. Pop it out of the slot body
    # before persistence so it neither lands in the slot TOML nor triggers the
    # slot-level uniqueness guard — the promotion happens post-create through
    # the models_service chokepoint (see below). Absent/false = no change.
    make_default = bool(body.pop("default", False))

    # [slots] policy is read from the live config on every create, so a PUT
    # /api/settings change applies to the next creation without a restart.
    slots_cfg = getattr(getattr(request.app.state, "hal0_config", None), "slots", None)
    max_slots = int(getattr(slots_cfg, "max_slots", 0) or 0)
    # Runtime rows feed the port registry: a slot's LIVE port can differ
    # from any TOML (FLM-trio virtual ports), so auto-assign and conflict
    # checks must see them or they hand out an occupied port.
    existing = await sm.list()
    runtime_ports = [
        {
            "name": getattr(s, "name", None),
            "port": getattr(s, "port", None),
            "coresident_group": getattr(s, "coresident_group", None),
        }
        for s in existing
    ]
    if max_slots and len(existing) >= max_slots:
        raise BadRequest(
            f"slot budget reached: [slots].max_slots={max_slots} and "
            f"{len(existing)} slots already exist (seeded slots count "
            "toward the budget — raise max_slots or delete a slot)",
            code="slot.capacity_exhausted",
            details={"max_slots": max_slots, "existing_slots": len(existing)},
        )

    # An EXPLICIT port is validated before normalisation: after it, ``port`` may
    # be one auto-assigned from the operator's ``[slots].port_range_*`` pool,
    # which is allowed to lie outside 8081-8200 and must not be refused.
    # Missing / null / 0 mean "auto-assign".
    raw_port = body.get("port")
    if raw_port is not None and (isinstance(raw_port, bool) or raw_port != 0):
        _validate_explicit_slot_port(raw_port)
    body = _normalize_create_body(
        body,
        port_start=(int(slots_cfg.port_range_start) if slots_cfg else None),
        port_end=(int(slots_cfg.port_range_end) if slots_cfg else None),
        slot_snapshots=runtime_ports,
    )
    # Spec 2026-08-02: new slots never inherit the pre-field implicit boot
    # start — persist an explicit autoload so the migration shim (absent
    # key + bound model → true) only ever applies to pre-field TOMLs.
    body.setdefault("autoload", False)
    if isinstance(body.get("port"), int):
        _reject_port_conflict(int(body["port"]), name, runtime_ports)
    _reject_slot_tuning_keys(body)
    _reject_unknown_config_keys(body)
    _validate_autoload_priority(body)
    await _guard_model_registered(request, name, body, _bound_model_id(body))
    await _guard_model_fits_slot(request, name, body, _bound_model_id(body))
    async with record_action(
        request,
        category="slot",
        action="slot.create",
        target=name,
    ) as _rec:
        snap = await sm.create(name, body)
        _rec.after = {"config": body}

    out = _slot_to_dict(snap, request)

    # Fit-check (spec-hw-slot-ownership §4): warn — never reject — when the
    # created slot's (device, BINARY) pair is incompatible. Attached to the
    # response like ``default_promotion`` below so the UI can surface a soft
    # notice; mirrors the client-side slot-HW-grid warning.
    fit_warn = _fit_check_warning(body.get("device"), body.get("binary"))
    if fit_warn:
        out["fit_warning"] = fit_warn

    # Post-create model-default promotion. The slot is the primary object and is
    # already persisted — a promotion failure (unresolved / unregistered model,
    # e.g. a "will pull" pick or an FLM tag) must NOT 500 the create. Route
    # through the SAME single chokepoint the dedicated endpoint uses so the
    # demote logic is never duplicated. Report the outcome on the response so
    # the UI can surface a soft warning if it didn't take.
    if make_default:
        from hal0.services import models_service as _models_svc

        model_sect = body.get("model")
        model_id = model_sect.get("default") if isinstance(model_sect, dict) else None
        registry = getattr(request.app.state, "model_registry", None)
        if not model_id or registry is None:
            out["default_promotion"] = {
                "promoted": False,
                "reason": "no model bound to the slot to promote",
            }
        else:
            try:
                result = _models_svc.set_model_type_default(registry, model_id, default=True)
                out["default_promotion"] = {"promoted": True, **result}
            except Exception as exc:  # ModelNotFound / registry hiccup — fail soft
                out["default_promotion"] = {
                    "promoted": False,
                    "model_id": model_id,
                    "reason": str(exc),
                }

    if name in _OWUI_WIRED_SLOT_NAMES:
        from hal0.components.openwebui_arm import reconcile_openwebui_env_background

        background_tasks.add_task(reconcile_openwebui_env_background)
    return out


# ── id-keyed lookups + rename (rework §11.1) ─────────────────────────────────
#
# These literal-prefix routes (``by-name`` / ``by-id``) are registered before
# the ``/{name}`` catch-alls below; FastAPI matches them first because their
# first path segment is a literal, not a wildcard.


@router.get("/by-name/{name}")
async def get_slot_by_name(name: str, request: Request) -> dict[str, object]:
    """Name-keyed lookup (rework §11.1): the same payload as ``GET /api/slots/{name}``.

    ``GET /api/slots/{name}`` stays — the dashboard, the CLI and the admin MCP
    ``slot_status`` tool all read it — so this route simply delegates to it.
    """
    return await get_slot(name, request)


@router.get("/by-id/{slot_id}")
async def get_slot_by_id(slot_id: int, request: Request) -> dict[str, object]:
    """Resolve the stable id to the current name and return the enriched slot payload."""
    sm = _get_slot_manager(request)
    name = sm.slot_id_to_name(slot_id)
    return await get_slot(name, request)


@router.post("/{name}/rename")
@_invalidates_snapshot
async def rename_slot(name: str, request: Request) -> dict[str, object]:
    """Rename a slot's display label. Body: ``{"new_name": "..."}``.

    The identity ``id`` is stable, so a rename never touches the slot's
    port or state semantics. The slot must be OFFLINE (the systemd unit is
    still name-keyed until the id-migration lands). A name collision surfaces
    as the typed ``slot.config_error`` envelope.
    """
    sm = _get_slot_manager(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            details={"error": str(exc)},
            code="request.invalid_json",
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.not_an_object")
    try:
        parsed_body = _RenameSlotBody.model_validate(body)
    except ValidationError as exc:
        # A wrong-type new_name/name (e.g. an int) fails isinstance the same
        # way an empty one does today — same code, same message.
        raise BadRequest(
            "rename requires a non-empty 'new_name' in the request body",
            code="slot.name_required",
            details={"slot": name, **_validation_error_details(exc)},
        ) from exc
    new_name = parsed_body.new_name or parsed_body.name
    if not new_name or not new_name.strip():
        raise BadRequest(
            "rename requires a non-empty 'new_name' in the request body",
            code="slot.name_required",
            details={"slot": name},
        )
    if not is_valid_slot_name(new_name.strip()):
        raise _invalid_slot_name(new_name)
    async with record_action(
        request,
        category="slot",
        action="slot.rename",
        target=name,
        message=f"rename → {new_name}",
    ) as _rec:
        snap = await sm.rename(name, new_name)
        _rec.after = {"new_name": new_name}
    return _slot_to_dict(snap, request)


# ── metrics / capacity ─────────────────────────────────────────────────────


# The per-slot metric collectors moved to ``hal0.slots.metrics_collect``
# (P3-routers §J): the systemctl/cgroup/llama-server IO adapters, the fan-out,
# and the rolling tok/s + TTFT views. The route layer keeps thin re-export
# bindings + request adapters so ``slot_metrics`` reads as a service call,
# external callers keep resolving ``routes.slots._scrape_llama_metrics``
# (``hal0.metrics.sampler``), and the monkeypatch/import seams the test-suite
# uses still resolve. New callers import from ``hal0.slots.metrics_collect``.
_tps_from_events = _metrics_collect.tps_from_events
_systemd_show = _metrics_collect.systemd_props
_scrape_llama_metrics = _metrics_collect.llama_metrics
_docker_container_mem_bytes = _metrics_collect.container_mem_bytes


def _per_slot_local_tps(request: Request, window_s: float = 5.0) -> dict[str, float]:
    """Per-slot/upstream tok/s on this process's streaming path (see
    ``metrics_collect.local_tps``)."""
    return _metrics_collect.local_tps(request.app.state, window_s)


def _per_slot_ttft(request: Request) -> dict[str, dict[str, float]]:
    """Per-slot TTFT view — latest + windowed mean (see
    ``metrics_collect.local_ttft``)."""
    return _metrics_collect.local_ttft(request.app.state)


async def _local_slot_metrics(request: Request) -> dict[str, dict[str, Any]]:
    """Per-slot mem/uptime/request-count fan-out (see
    ``metrics_collect.collect_local``)."""
    return await _metrics_collect.collect_local(getattr(request.app.state, "slot_manager", None))


@router.get("/metrics")
async def slot_metrics(request: Request) -> dict[str, Any]:
    """Per-slot runtime metrics keyed by slot name.

    Drives the dashboard's per-slot tok/s row + sparkline. Three layers:

    1. hal0 *peer* upstreams' /api/slots/metrics (haloai-style fanouts).
       Third-party OpenAI-compatible providers are NOT asked — see
       ``hal0.upstreams.peers`` / issue #1425.
    2. Local per-slot tok/s measured on the dispatcher's streaming path.
    3. Local per-slot MEM/UP scraped from systemd + /proc for the
       hal0-slot@<name>.service template instance.

    Layer 2 wins over layer 1 on tok/s when locally higher (the local
    rolling window reflects the request that's happening *right now*);
    layer 3 fills MEM/UP for any slot that didn't get values from
    layer 1, which is the single-host LXC case where there are no
    upstreams to proxy.
    """
    from hal0.api.routes.hardware import stats_slots

    merged = await stats_slots(request)
    # 30s lookback (not the 5s streaming default): non-streaming callers
    # land one event per completed request, often tens of seconds apart —
    # a 5s window made their tok/s flash briefly then read 0 between
    # requests even while the slot was visibly working.
    for name, tps in _per_slot_local_tps(request, window_s=30.0).items():
        if tps <= 0:
            continue
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        existing = entry.get("tokens_per_sec") or entry.get("tps") or 0
        if tps > existing:
            entry["tokens_per_sec"] = tps
    for name, local in (await _local_slot_metrics(request)).items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = dict(local)
            merged[name] = entry
            continue
        # Only fill fields the upstream didn't already report. Truthy-only
        # to avoid overwriting a real 0 with another real 0; for these
        # three fields a 0 from systemd means "no data", so this is safe.
        for key in ("mem_rss_mb", "uptime_seconds", "requests_processing"):
            if not entry.get(key):
                entry[key] = local.get(key, 0)
        # KV-cache is a gauge — present only on llama-backed slots,
        # which the remote upstream may not know about. Always prefer
        # the local scrape when we have one.
        if "kv_cache_usage" in local:
            entry["kv_cache_usage"] = local["kv_cache_usage"]
        if local.get("ctx"):
            entry["ctx"] = local["ctx"]
        if local.get("spec"):
            entry["spec"] = {**local["spec"], **(entry.get("spec") or {})}
    # Live draft acceptance over the same 30 s window as tok/s.
    for name, live in _metrics_collect.local_spec_acceptance(
        request.app.state, window_s=30.0
    ).items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        spec = dict(entry.get("spec") or {})
        spec["live_acceptance"] = round(live, 4)
        entry["spec"] = spec
    # TTFT samples are captured on the dispatcher's streaming wrapper
    # and only exist locally — fold them in last so they win.
    for name, ttft in _per_slot_ttft(request).items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        entry.update(ttft)
    # FLM / NPU per-slot throughput + KV column occupancy — captured
    # from the ``usage`` block of non-streaming chat completions.
    flm_tps = getattr(request.app.state, "slot_throughput", {})
    flm_kv = getattr(request.app.state, "slot_kv_occupancy", {})
    for name, tps in flm_tps.items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        entry["tokens_per_sec"] = tps
    for name, kv in flm_kv.items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        entry["kv_cache_usage"] = kv
    # Per-slot request counts (shadow slots inherit from parent)
    req_store = getattr(request.app.state, "slot_request_count", {})
    for name, count in req_store.items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        entry["request_count"] = count
    # Per-slot last-use timestamps (drives most-recent animation)
    last_used = getattr(request.app.state, "slot_last_used", {})
    for name, ts in last_used.items():
        entry = merged.get(name)
        if not isinstance(entry, dict):
            entry = {"name": name}
            merged[name] = entry
        entry["last_used_ts"] = ts
    return merged


@router.get("/capacity")
async def slot_capacity(request: Request) -> dict[str, object]:
    """Per-slot resident memory + slot-count budget for the dashboard.

    Returns ``{"per_slot": {slot_name: {vram_mb, ram_mb, mem_mb, state,
    model_id}}, "slot_budget": {"used_slots", "max_slots"}}``. ``per_slot``
    mirrors the block also stamped onto ``GET /api/stats/hardware``;
    ``slot_budget`` reflects the ``[slots].max_slots`` creation gate
    (max_slots 0 = unlimited).
    """
    from hal0.slots.capacity import build_per_slot

    sm = _get_slot_manager(request)
    slots = await sm.list()
    registry = getattr(request.app.state, "model_registry", None)
    slots_cfg = getattr(getattr(request.app.state, "hal0_config", None), "slots", None)
    return {
        "per_slot": await build_per_slot(slots, registry=registry),
        "slot_budget": {
            "used_slots": len(slots),
            "max_slots": int(getattr(slots_cfg, "max_slots", 0) or 0),
        },
    }


# ── per-slot ───────────────────────────────────────────────────────────────


@router.get("/{name}")
async def get_slot(name: str, request: Request) -> dict[str, object]:
    """Return a snapshot of a single slot.

    Real slots come from the SlotManager; if the name isn't a configured
    local slot, fall through to the synthetic upstream-backed entry.
    SlotNotFound surfaces as the typed slot.not_found envelope.

    PR-11: real-slot snapshots are enriched with config-derived fields
    so the dashboard's per-card refresh stays consistent with the list
    endpoint.
    """
    sm = _get_slot_manager(request)
    try:
        snap = await sm.status(name, include_config_drift=True)
        out = _slot_to_dict(snap, request)
        enrichment = await _config_field_enrichment(request)
        extra = enrichment.get(name)
        if extra:
            for k, v in extra.items():
                out.setdefault(k, v)
        try:
            all_configs = await sm.iter_configs()
        except Exception:
            all_configs = []
        x_extra = xdna_enrichment(
            all_configs, getattr(request.app.state, "model_registry", None)
        ).get(name)
        if x_extra:
            for k, v in x_extra.items():
                out.setdefault(k, v)
        c_enrichment = await _container_state_enrichment(request)
        c_extra = c_enrichment.get(name)
        if c_extra:
            for k, v in c_extra.items():
                out.setdefault(k, v)

        # ADR-0029: the effective window comes from the slot's profile — the
        # same resolver the list route and the launch path use. ADR-0045: the
        # merged tune rides beside it (``None`` where a [tune] cannot apply).
        try:
            cfg = await sm._load_slot_config(name)
        except Exception:
            cfg = None
        if isinstance(cfg, dict):
            if out.get("type", "llm") in ("llm", "embedding", "reranking"):
                ctx, source = resolve_ctx_effective(
                    cfg, getattr(request.app.state, "model_registry", None)
                )
                out["ctx_effective"] = ctx
                out["ctx_source"] = source
            out["tune_effective"] = resolve_tune_effective(cfg)
        return out
    except Exception:
        # Fall through to synthetic lookup before re-raising — a remote
        # upstream named ``haloai`` should be observable via this endpoint
        # even though it isn't a real slot.
        for entry in _synthesize_slots_from_upstreams(request):
            if entry["name"] == name:
                return entry
        raise


def _state_value(snap: Any) -> str | None:
    """Extract a serialisable state string from a slot snapshot for audit."""
    state = getattr(snap, "state", None)
    return getattr(state, "value", None) or (str(state) if state is not None else None)


async def _safe_config(sm: Any, name: str) -> dict[str, Any] | None:
    """Best-effort current config snapshot for an audit before-image."""
    try:
        cfg = await sm.get_config(name)
        return cfg if isinstance(cfg, dict) else None
    except Exception:
        return None


def _bound_model_id(body: dict[str, Any]) -> str | None:
    """The model id a slot-config write binds (``model.default`` / flat ``model``)."""
    model = body.get("model")
    if isinstance(model, dict):
        model = model.get("default")
    return model if isinstance(model, str) and model else None


def _model_not_resolvable(model_id: str, slot: str) -> Hal0Error:
    """The 404 for a slot ``load``/``swap`` onto an id no slot can resolve.

    An image model (a renderable catalog id or ``ckpt/<path>``) is never a registry row, so
    the refusal points at the selection that does move the ``img`` slot onto it.
    """
    from hal0.comfyui.resolve import is_image_selection_id
    from hal0.registry.store import ModelNotFound

    details = {"model_id": model_id, "slot": slot}
    if is_image_selection_id(model_id):
        return ModelNotFound(
            f"model {model_id!r} is an image model, not a registry model: select it with "
            f"`hal0 capabilities set img img --model {model_id}` (slot {slot!r} not touched)",
            details=details,
        )
    return ModelNotFound(
        f"model {model_id!r} is not resolvable — not in the registry and "
        f"not an installed FLM model (slot {slot!r} not touched)",
        details=details,
    )


async def _guard_model_fits_slot(
    request: Request, name: str, cfg: dict[str, Any] | None, model_id: str | None
) -> None:
    """Refuse a model the slot's engine cannot run, before any write.

    Two rules ride this one guard: an FLM model on a non-FLM slot (and vice
    versa), and a halogen checkpoint on a non-halogen slot (and a non-halogen
    model on a halogen one, ``slot.model_runtime_mismatch``).

    ``cfg`` is the slot config AS IT WILL BE after the request. Off the event
    loop: the FLM-id check reads the host-flm probe (same reason as
    ``is_resolvable`` above, #2334).
    """
    if not model_id or cfg is None:
        return
    from hal0.slots.config_write import check_model_fits_slot
    from hal0.slots.model_fit import slot_model_runtime_mismatch, xdna_slot_model_unloadable

    registry = getattr(request.app.state, "model_registry", None)

    def _check() -> str | None:
        check_model_fits_slot(name, cfg, model_id, registry)
        return slot_model_runtime_mismatch(
            name, cfg, model_id, registry
        ) or xdna_slot_model_unloadable(name, cfg, model_id, registry)

    mismatch = await asyncio.to_thread(_check)
    if mismatch:
        raise BadRequest(
            mismatch,
            code="slot.model_runtime_mismatch",
            details={"slot": name, "model_id": model_id},
        )


async def _guard_model_registered(
    request: Request,
    name: str,
    cfg: dict[str, Any] | None,
    model_id: str | None,
    *,
    current_model_id: str | None = None,
) -> None:
    """Refuse a create/edit that binds an id the model registry cannot resolve (#2668).

    The one gate ``POST /api/slots`` and ``PUT /api/slots/{name}/config`` share, so
    the CLI (``slot create`` / ``slot edit --model``), the dashboard and the
    ``slot_create`` / ``slot_edit`` MCP tools — all of which end in these two
    handlers — refuse the same id with ``validation.model_not_registered``.
    ``current_model_id`` is the id the slot already carries: re-sending it is not a
    new bind. Off the event loop for the same reason as :func:`_guard_model_fits_slot`
    (``is_resolvable`` reads the host-flm probe, #2334).
    """
    if not model_id or cfg is None:
        return
    from hal0.slots.config_write import check_model_registered

    registry = getattr(request.app.state, "model_registry", None)
    await asyncio.to_thread(
        check_model_registered,
        name,
        cfg,
        model_id,
        registry,
        current_model_id=current_model_id,
    )


async def _refresh_composite_catalogue(
    request: Request, before: dict[str, Any] | None = None
) -> None:
    """Re-derive ``model_cache["hal0"]`` after a catalogue-changing write.

    #1837: deleting a slot, or rebinding its ``model.default``, changes
    which model ids ``/v1/models`` (and the dashboard's synthetic ``hal0``
    tile) should advertise — but emits no ``slot.state`` ``ready`` event,
    which is the only thing the runtime re-prime listens to. So the old id
    stayed advertised, hard-404ing on dispatch, until an unrelated slot
    went ready or hal0-api restarted.

    ``before`` is the pre-write config: everything it used to contribute to
    the catalogue is passed as a known eviction so those ids disappear even
    if the fresh slot-config read comes back degraded (one unrelated
    malformed TOML must not keep them alive). That is the slot's own model
    id AND any FLM multiplex tag it opted into — an FLM slot serves
    ``embed-gemma:300m`` / ``whisper-v3:turbo`` from the same process, and
    deleting it takes those with it. Ids another slot still binds are
    spared by the refresh itself.
    """
    from hal0.api import _flm_multiplex_tags, _slot_model_id, hal0_refresh_composite_models

    cfg = before or {}
    stale = [mid for mid in (_slot_model_id(cfg), *_flm_multiplex_tags(cfg)) if mid]
    await hal0_refresh_composite_models(request.app, evict=stale)


@router.delete("/{name}")
@_invalidates_snapshot
async def delete_slot(
    name: str, request: Request, background_tasks: BackgroundTasks, force: bool = False
) -> dict[str, object]:
    """Delete a slot. If the slot is running, it is stopped first.

    #2112: only **pinned** slots are protected — the default-pinned anchors
    (``agent``/``utility``/``npu``, :data:`hal0.slots.reaper._PINNED_BY_DEFAULT`)
    plus any slot carrying ``SlotConfig.pinned = true``. ``SlotManager.delete``
    raises ``SlotPinned`` for those, which the envelope middleware surfaces as
    409 ``slot.pinned``; pass ``?force=true`` to delete one anyway.

    Being *seeded* protects nothing. Every name in
    :data:`hal0.install.static_seeds.STATIC_SEED_SLOTS` (``flm``, ``tts``,
    ``rerank``, ``memory``, ``img``, ``agent``, ``brain``, ``qwen3tts``,
    ``coder``, ``embed`` — note there is no ``primary`` and no ``stt``) deletes
    like any other slot, and deleting one writes a tombstone so the boot-time
    seeding pass honours the deletion instead of resurrecting it. Recreating
    the name clears the tombstone. Of those seeds, ``agent`` is pinned by
    default, which is the only reason it needs ``force``. An existing
    ``utility`` slot stays pinned the same way — through the default anchor
    set (``agent``/``utility``/``npu``) that
    :func:`hal0.slots.reaper.is_pinned` applies when the slot's own ``pinned``
    key is absent. ``SlotConfig.pinned`` itself defaults to ``False``.
    """
    sm = _get_slot_manager(request)
    # Snapshot before the delete so the composite refresh below knows which
    # id just went away even if the post-delete read comes back degraded.
    before = await _safe_config(sm, name)
    async with record_action(request, category="slot", action="slot.delete", target=name):
        await sm.delete(name, force=force)
    # #1837: deleting a slot unloads it (ready -> offline) and emits no
    # ``ready`` event, so the composite-catalogue re-prime that rides on
    # slot-ready never fires — the dead slot's model id kept being
    # advertised by /v1/models (hard-404ing on dispatch) until an
    # unrelated slot went ready or hal0-api restarted. Evict here.
    await _refresh_composite_catalogue(request, before)
    if name == "memory":
        try:
            from hal0.api.agents.repair import reprovision_hermes_auxiliary

            await reprovision_hermes_auxiliary(request)
        except Exception as exc:
            log.warning("slots.memory_hermes_aux_reprovision_unavailable", error=str(exc))
    if name in _OWUI_WIRED_SLOT_NAMES:
        from hal0.components.openwebui_arm import reconcile_openwebui_env_background

        background_tasks.add_task(reconcile_openwebui_env_background)
    return {"name": name, "deleted": True, "forced": force}


@router.get("/{name}/config")
async def get_slot_config(name: str, request: Request) -> dict[str, object]:
    """Return the slot's TOML config as a dict."""
    sm = _get_slot_manager(request)
    cfg = await sm.get_config(name)
    return cfg


@router.get("/{name}/voices")
async def get_slot_voices(name: str, request: Request) -> dict[str, object]:
    """Proxy the slot's ``GET /v1/audio/voices`` (TTS engines expose it).

    Kokoro and qwen3tts containers serve the list of loaded voices; the
    dashboard's Voice settings populate the default-voice picker from it
    instead of hardcoding the pack. Fail-soft: a cold/unreachable slot (or
    an engine without the route) returns ``{"voices": [], "source":
    "offline"}`` rather than an error — the UI falls back to a seed list.
    Unknown slot names still 404 via ``SlotManager.get_config``. The httpx
    proxy + fail-soft shaping live in
    :func:`hal0.slots.voices.fetch_for_slot`.
    """
    sm = _get_slot_manager(request)
    cfg = await sm.get_config(name)
    return await _voices.fetch_for_slot(name, cfg.get("port"))


@router.get("/{name}/resolved")
async def get_slot_resolved(
    name: str, request: Request, flags: str | None = None, profile: str | None = None
) -> dict[str, object]:
    """Return the resolved llama-server argv with per-flag provenance.

    The auditable single-source-of-truth view: the deduped command plus, for
    each surviving flag, the layer that set its final value (``base`` /
    ``model`` / ``profile`` / ``slot``, ADR-0029) and how many duplicate flags
    were collapsed. A slot whose launch llama-server does not compose (FLM,
    Kokoro, Moonshine, Qwen3-TTS, ComfyUI) answers
    ``{"argv": None, "provenance": [], "removed": 0}`` rather than an error or
    an invented command, as does a slot that cannot launch.

    Every answer carries ``footprint``: the halogen slot's live memory readout
    (:func:`_halogen_footprint`), ``None`` for any other slot and for a halogen
    slot that has no figure to give.
    """
    from hal0.providers.container import resolved_argv_detail_for_slot

    sm = _get_slot_manager(request)
    cfg = await sm.get_config(name)
    detail = resolved_argv_detail_for_slot(cfg)
    preview_profile = None
    if flags is not None or profile is not None:
        from hal0.providers.container import resolve_slot_profile

        cfg = {**cfg, **({"profile": profile} if profile is not None else {})}
        preview_profile = resolve_slot_profile(cfg)
        if flags is not None:
            from dataclasses import replace

            preview_profile = replace(preview_profile, flags=flags)
    footprint = await _halogen_footprint(request, sm, name, cfg, profile=preview_profile)
    if detail is None:
        return {"name": name, "argv": None, "provenance": [], "removed": 0, "footprint": footprint}
    return {"name": name, **detail, "footprint": footprint}


async def _halogen_footprint(
    request: Request, sm: SlotManager, name: str, cfg: dict[str, Any], *, profile: Any = None
) -> dict[str, object] | None:
    """The drawer's memory readout for a halogen slot, else ``None``.

    Every figure and the verdict come from
    :func:`hal0.slots.capacity.halogen_footprint_readout` (ADR-0039); the route
    only gathers what it needs from the request: the slot's state, read with the
    non-probing :meth:`SlotManager.state` (the in-memory record, else
    ``state.json``; never ``status()``/``list()``, which probe the unit and
    reconcile), so a loaded slot reads ``"loaded"`` instead of being judged
    against the pool it already holds, and the host's GPU memory sample. Both
    are handed over as callables that run only once a figure exists, so a slot
    on another runtime reads neither. ``None`` is
    "no readout", not a failure. Nothing here raises: this rides the
    resolved-command answer.
    """
    from hal0.slots.capacity import halogen_footprint_readout

    def _state() -> str | None:
        try:
            return str(sm.state(name).value)
        except Exception:
            log.warning("slots.resolved_footprint_state_failed", slot=name, exc_info=True)
            return None

    stats = getattr(request.app.state, "hardware_stats", None)

    async def _sample_gpu() -> Any:
        return None if stats is None else await asyncio.to_thread(stats.gpu_sample)

    return await halogen_footprint_readout(
        sm,
        cfg,
        state=_state,
        model_registry=getattr(request.app.state, "model_registry", None),
        sample_gpu=_sample_gpu,
        profile=profile,
    )


@router.put("/{name}/config")
@_invalidates_snapshot
async def update_slot_config(name: str, request: Request) -> dict[str, object]:
    """Update a slot's config. Body: partial SlotConfig (shallow merge)."""
    sm = _get_slot_manager(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            details={"error": str(exc)},
            code="request.invalid_json",
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.not_an_object")
    _reject_slot_tuning_keys(body)
    _reject_unknown_config_keys(body)
    _validate_autoload_priority(body)
    # Port moves go through the registry so an edit can't land on a port
    # another slot (config or runtime) or listener already owns.
    # Edit has no auto-assign: any ``port`` key must be a valid explicit port
    # (0 / null / "8297" would be written to the TOML and fail SlotConfig).
    if "port" in body:
        new_port = _validate_explicit_slot_port(body["port"])
        runtime_ports = [
            {
                "name": getattr(s, "name", None),
                "port": getattr(s, "port", None),
                "coresident_group": getattr(s, "coresident_group", None),
            }
            for s in await sm.list()
        ]
        _reject_port_conflict(new_port, name, runtime_ports)
    before = await _safe_config(sm, name)
    # Engine fit: judge the bound model against the slot AS IT WILL BE after
    # this write (a body may change ``device`` and ``model`` together). Only a
    # write that carries a model is checked — a stale GGUF default already on
    # an NPU slot must not veto an unrelated modality toggle.
    from hal0.slot_config import merge_slot_config

    projected = merge_slot_config(before or {}, body)
    await _guard_model_registered(
        request,
        name,
        projected,
        _bound_model_id(body),
        current_model_id=_bound_model_id(before or {}),
    )
    await _guard_model_fits_slot(request, name, projected, _bound_model_id(body))
    async with record_action(
        request, category="slot", action="slot.edit_config", target=name, before=before
    ) as _rec:
        snap = await sm.update_config(name, body)
        _rec.after = body
    if "autoload" in body:
        try:
            cfg_after = await _safe_config(sm, name)
            if cfg_after:
                await asyncio.to_thread(_rerender_slot_unit_best_effort, cfg_after)
        except Exception as exc:
            # Best-effort: the TOML is the source of truth; the updater
            # sweep / next load converges the unit if this fails.
            log.warning(
                "slot.config_autoload_unit_rerender_failed",
                slot=name,
                error=str(exc),
            )
    # #1837: a config write can rebind ``model.default`` (or flip the slot's
    # type), which changes the composite catalogue without producing a
    # ``ready`` event. Re-derive it now rather than advertising the old id
    # until some unrelated slot happens to go ready.
    await _refresh_composite_catalogue(request, before)
    if name == "memory" and _bound_model_id(before or {}) != _bound_model_id(projected):
        try:
            from hal0.api.agents.repair import reprovision_hermes_auxiliary

            await reprovision_hermes_auxiliary(request)
        except Exception as exc:
            log.warning("slots.memory_hermes_aux_reprovision_unavailable", error=str(exc))
    # NOTE (#1369): this route is a PURE config write — no lifecycle side
    # effect. It used to unload a running slot on an ``enabled: false`` body
    # (so the faded card matched reality); with the field gone, config edits
    # and lifecycle are separate verbs and stopping a slot is
    # ``POST /{name}/unload`` (pin-gated per #1367).
    out = _slot_to_dict(snap, request)
    # Fit-check (spec-hw-slot-ownership §4): warn — never reject — when the
    # slot's post-save (device, BINARY) pair is incompatible. Compute over the
    # merged pair (this write's values win over the pre-write config) so a HW
    # edit that touches only one of the two still checks against the other.
    _before = before or {}
    merged_device = body.get("device", _before.get("device"))
    merged_binary = body.get("binary", _before.get("binary"))
    fit_warn = _fit_check_warning(merged_device, merged_binary)
    if fit_warn:
        out["fit_warning"] = fit_warn
    return out


# ── lifecycle ──────────────────────────────────────────────────────────────


def _unload_npu_holder_flag(body: object) -> bool:
    """The NPU opt-in (#3666): only the JSON value ``true`` counts."""
    return isinstance(body, dict) and body.get("unload_npu_holder") is True


@router.post("/{name}/load")
@_invalidates_snapshot
async def load_slot(name: str, request: Request) -> dict[str, object]:
    """Load a model into a slot. Optional body: {"model_id": "..."}.

    Validates ``model_id`` against the registry up-front when supplied
    — a bad id otherwise tunnels into ``SlotManager.load``, which
    happily spawns a container that never goes healthy, leaving the
    operator to wait out the 180s health timeout. Empty / None model_id
    is fine: that path falls back to the slot's TOML default.

    ``{"unload_npu_holder": true}`` is the operator's opt-in to unload the FLM
    anchor (or per-op xdna slot) that holds the NPU; without it a conflict is
    a 409 ``slot.npu_conflict`` (#3666).
    """
    sm = _get_slot_manager(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        # POST without a body is fine — fall back to the slot's default model.
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        parsed_body = _SlotLoadBody.model_validate(body)
    except ValidationError as exc:
        # A non-string model_id (e.g. an int, or a falsy-but-wrong-typed 0)
        # used to slip past the old truthy `if model_id:` guard below and
        # tunnel into SlotManager.load, which either 500s inside
        # is_resolvable() (AttributeError: int has no .endswith) or spawns a
        # container that never goes healthy — the operator eats the 180s
        # timeout the docstring warns about. This is a NEW guard (no prior
        # site error to reuse — a missing model_id was always legal here),
        # so it gets its own code rather than reusing another route's.
        raise BadRequest(
            "model_id must be a string",
            code="slot.invalid_model_id",
            details={"slot": name, **_validation_error_details(exc)},
        ) from exc
    # Some callers post {"model": "..."} for symmetry with the slot
    # config schema. Accept both so a dashboard typo doesn't 422.
    model_id = parsed_body.model_id or parsed_body.model
    if model_id:
        registry = getattr(request.app.state, "model_registry", None)
        # is_resolvable reads the FLM catalog for ``-FLM`` ids; off the event
        # loop (#2334).
        if registry is not None and not await asyncio.to_thread(is_resolvable, model_id, registry):
            raise _model_not_resolvable(model_id, name)
        await _guard_model_fits_slot(request, name, await _safe_config(sm, name), model_id)
    async with record_action(
        request,
        category="slot",
        action="slot.load",
        target=name,
        message=f"load {model_id or 'default'}",
    ) as _rec:
        # Manual load is operator intent — clear the crash-loop breaker
        # (issue i4) so an ERROR/parked slot always gets a real attempt.
        sm.reset_load_failures(name)
        snap = await sm.load(
            name, model_id=model_id, unload_npu_holder=_unload_npu_holder_flag(body)
        )
        _rec.after = {"model_id": model_id, "state": _state_value(snap)}
    return _slot_to_dict(snap, request)


@router.post("/{name}/unload")
@_invalidates_snapshot
async def unload_slot(name: str, request: Request, force: bool = False) -> dict[str, object]:
    """Unload a slot. A pinned slot (§21.10) requires ``?force=true``.

    Pass ``?force=true`` to unload a pinned anchor (``agent``/``utility``/
    ``npu`` by default, or any slot with ``SlotConfig.pinned = true``)
    anyway — mirrors the existing seeded-slot ``force`` guard on
    ``DELETE /{name}``. Automatic idle/pressure eviction is unaffected by
    this guard (it already excludes pinned slots at candidate-selection).
    """
    sm = _get_slot_manager(request)
    # 404 slot.not_found before the pin check: the default pin set applies to a
    # name with no config, so a missing ``utility``/``npu`` would read as pinned.
    await sm.status(name)
    if not force and await sm.is_pinned(name):
        from hal0.slots.state import SlotPinned

        raise SlotPinned(
            f"slot {name!r} is pinned — pass ?force=true to unload it anyway",
            details={"slot": name, "pinned": True},
        )
    async with record_action(request, category="slot", action="slot.unload", target=name) as _rec:
        snap = await sm.unload(name)
        _rec.after = {"state": _state_value(snap)}
    return _slot_to_dict(snap, request)


@router.post("/{name}/restart")
@_invalidates_snapshot
async def restart_slot(name: str, request: Request) -> dict[str, object]:
    sm = _get_slot_manager(request)
    try:
        body = await request.json()
    except Exception:
        body = {}  # POST without a body is fine
    async with record_action(request, category="slot", action="slot.restart", target=name) as _rec:
        snap = await sm.restart(name, unload_npu_holder=_unload_npu_holder_flag(body))
        _rec.after = {"state": _state_value(snap)}
    return _slot_to_dict(snap, request)


@router.post("/{name}/swap")
@_invalidates_snapshot
async def swap_slot(name: str, request: Request) -> dict[str, object]:
    """Hot-swap a slot's model. Body: {"model_id": "..."}.

    The swap path is destructive — it unloads the live slot before
    attempting to load the new model — so we validate ``model_id``
    against the registry up-front. A bad id without this check used to
    leave the slot in ERROR after a 180s health timeout (the container
    started but had no resolvable model file); now it 404s in <10ms
    with the slot untouched.
    """
    sm = _get_slot_manager(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        parsed_body = _SlotSwapBody.model_validate(body)
    except ValidationError as exc:
        # A truthy non-string model_id (e.g. an int) used to sail past this
        # guard (only an empty/falsy value was rejected) and crash inside
        # is_resolvable()'s .endswith() call — reuse the SAME missing-model
        # error the empty-body case already raises below.
        raise BadRequest(
            "swap requires a non-empty model_id in the request body",
            details={"slot": name, **_validation_error_details(exc)},
            code="swap.missing_model",
        ) from exc
    model_id = parsed_body.model_id
    if not model_id:
        raise BadRequest(
            "swap requires a non-empty model_id in the request body",
            details={"slot": name},
            code="swap.missing_model",
        )
    registry = getattr(request.app.state, "model_registry", None)
    # is_resolvable reads the FLM catalog for ``-FLM`` ids; off the event
    # loop (#2334).
    if registry is not None and not await asyncio.to_thread(is_resolvable, model_id, registry):
        raise _model_not_resolvable(model_id, name)
    await _guard_model_fits_slot(request, name, await _safe_config(sm, name), model_id)
    async with record_action(
        request,
        category="slot",
        action="slot.swap",
        target=name,
        message=f"swap → {model_id}",
    ) as _rec:
        snap = await sm.swap(name, model_id)
        _rec.after = {"model_id": model_id, "state": _state_value(snap)}
    out = _slot_to_dict(snap, request)
    return out


# ── logs ───────────────────────────────────────────────────────────────────
#
# journalctl-backed per-slot log access. Slot containers run under the
# ``hal0-slot@<name>.service`` template unit (podman ``--log-driver=none``
# so conmon→journal is the single sink), so the container's llama-server /
# ComfyUI stdout — including the one-shot model-loading lines — lands in
# journald and is reachable here. The journalctl subprocess (one-shot tail +
# follow generator) and heartbeat-noise filter moved to ``hal0.slots.logs``
# (P3-routers §J); the SSE wrapper below stays in the route because it holds
# the ``StreamingResponse``.


def _find_synthetic_entry(request: Request, name: str) -> dict[str, Any] | None:
    """Return the synthetic upstream-backed entry for ``name``, if any."""
    for entry in _synthesize_slots_from_upstreams(request):
        if entry["name"] == name:
            return entry
    return None


def _degraded_frame(message: str) -> str:
    """The named ``degraded`` SSE frame — NOT the reserved ``error`` name (B13):
    EventSource's onmessage/onerror never fire for a named ``error`` frame,
    so the log drawer used to spin forever. The dashboard (``useLogs.ts``)
    and ``hal0 slot logs --follow`` both listen for ``degraded``."""
    return "event: degraded\ndata: " + json.dumps({"message": message}) + "\n\n"


async def _hold_open_after_degraded() -> Any:
    """Keep an SSE log stream open after its ``degraded`` frame.

    The client's degraded listener only records the message, while its
    onerror closes and RECONNECTS (ui/src/api/hooks/useLogs.ts) — so a stream
    that ended after the frame would put the viewer in a silent retry loop
    against this endpoint forever (#1905). Keepalive cadence follows
    :data:`hal0.slots.logs.KEEPALIVE_S` (read per tick so tests can shorten
    it) so one proxy idle-timeout value covers every hal0 SSE stream (#1472).
    The CLI follower treats ``degraded`` as terminal and returns on its own.
    """
    while True:
        await asyncio.sleep(_logs.KEEPALIVE_S)
        yield ": keepalive\n\n"


def _synthetic_logs_hint(entry: dict[str, Any]) -> str:
    """Explain why a synthetic entry has no journal, worded per entry.

    #1905 asked about the ``hal0`` composite, but remote upstreams and
    (in stale-registry states) ordinary container-slot registrations
    reach this path too — calling those a "composite" would be wrong, so
    mirror the classification ``slot_view._synthetic_reason`` makes: the
    composite hint needs BOTH the reserved name and ``kind="slot"``.
    """
    from hal0.upstreams.registry import RESERVED_UPSTREAM_NAME

    if entry.get("kind") == "slot":
        if entry.get("name") == RESERVED_UPSTREAM_NAME:
            return "synthetic composite slot has no journal of its own"
        return "upstream registration without a configured slot; no journal to read"
    return "backed by a remote upstream; no local journal to read"


@router.get("/{name}/logs")
async def slot_logs(
    name: str, request: Request, lines: int = 200, quiet: bool = True
) -> dict[str, object]:
    """Return the last ``lines`` of this slot's journal output.

    ``quiet`` (default on) drops idle heartbeat spam so the window holds
    signal (model-load lines, errors) rather than ``all slots are idle``
    repeats. Best-effort: on hosts without systemd or where the slot has
    never started, returns an empty string with a hint. The UI tolerates
    that (renders "No logs available") rather than treating it as an error.
    The journalctl tail lives in :func:`hal0.slots.logs.read_tail`.

    #1905: a synthetic upstream entry (e.g. the ``hal0`` composite) isn't
    a real slot and has no ``hal0-slot@{name}.service`` journal of its
    own, but it also isn't "not found" — it's a legitimate, listable
    entry. Distinguish the two: a genuinely unknown name still 404s with
    the typed ``slot.not_found`` envelope, but a synthetic entry gets a
    200 with an explanatory hint instead, mirroring how :func:`get_slot`
    already falls through for its detail view.
    """
    sm = _get_slot_manager(request)
    # Validate slot exists so unknown names get the typed slot.not_found
    # envelope instead of an empty 200. Catch ONLY SlotNotFound: every
    # loaded container slot registers a same-name ``kind="slot"`` upstream
    # (SlotManager._register_container_upstream), so a broad except here
    # would convert a real slot's operational failure (e.g. SlotConfigError
    # from a corrupt state.json) into a fake synthetic 200.
    try:
        await sm.status(name)
    except SlotNotFound:
        entry = _find_synthetic_entry(request, name)
        if entry is not None:
            return {
                "name": name,
                "logs": "",
                "hint": _synthetic_logs_hint(entry),
            }
        raise

    unit = slot_unit_name(await slot_token_for(sm, name))
    text, hint = await _logs.read_tail(unit, lines, quiet)
    # Redacted per line with the same helper as /api/logs and the SSE twin
    # below: read_tail returns raw journal text (#2435 made it non-empty).
    text = "\n".join(redact_log_line(ln) for ln in text.split("\n"))
    if hint is not None:
        return {"name": name, "logs": text, "hint": hint}
    return {"name": name, "logs": text}


@router.get("/{name}/logs/stream")
async def slot_logs_stream(
    name: str, request: Request, backfill: int = 400, quiet: bool = True
) -> StreamingResponse:
    """SSE stream that tails this slot's journal output line-by-line.

    ``backfill`` (default 400) replays recent history before the live
    tail — CRITICAL because the model-loading lines are emitted once at
    container start, so a stream opened with ``-n 0`` (future-only) would
    never show them. ``quiet`` (default on) drops idle heartbeat spam so
    the backfill window holds signal.

    Best-effort: gracefully exits when journalctl is missing or the slot
    has no journal entries yet. Client disconnects close the subprocess.
    The journalctl follow generator lives in
    :func:`hal0.slots.logs.tail_journal`.

    Each line is redacted via :func:`hal0.api._redact.redact_log_line`
    before it's framed — same shared helper as ``/api/logs`` and
    ``/api/logs/stream`` (api-logs-redact). This route has its own
    independent journalctl plumbing in :mod:`hal0.slots.logs`
    (``tail_journal``), which does not redact on its own, so the
    redaction happens here at the SSE framing boundary instead.
    """
    import shutil

    sm = _get_slot_manager(request)
    try:
        await sm.status(name)  # 404 fast if unknown
    except SlotNotFound:
        # #1905: same synthetic fall-through as the one-shot ``/logs`` route
        # above — the dashboard log viewer and ``hal0 slot logs --follow``
        # both drive THIS route, so fixing only the one-shot twin left the
        # user-facing flow 404ing (EventSource.onerror → endless reconnect
        # loop). Emit a terminal 'degraded' frame with the hint instead; the
        # client already listens for 'degraded' (see B13 below). Only
        # SlotNotFound falls through — other failures on a real slot must
        # keep surfacing as errors.
        entry = _find_synthetic_entry(request, name)
        if entry is None:
            raise

        async def synthetic_source() -> Any:
            yield _degraded_frame(_synthetic_logs_hint(entry))
            async for frame in _hold_open_after_degraded():
                yield frame

        return StreamingResponse(
            synthetic_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    unit = slot_unit_name(await slot_token_for(sm, name))

    async def event_source() -> Any:
        if shutil.which("journalctl") is None:
            # B13: use a custom 'degraded' event name, NOT the reserved SSE
            # 'error' name — EventSource's onmessage/onerror never fire for a
            # named 'error' frame, so the log drawer used to spin forever on
            # "waiting for log lines…". The client listens for 'degraded'.
            yield 'event: degraded\ndata: {"message":"journalctl unavailable"}\n\n'
            return
        # #1472: pulse through silence. A quiet slot (warming, idle, or simply
        # not logging) used to emit zero bytes indefinitely, so a proxy idle
        # timeout reaped the stream while the client still read
        # ``disconnected=false`` — and the client's reconnect then replayed the
        # 400-line backfill into a ring with content-dedup deliberately off.
        # ``None`` is the idle tick; matches the 15 s cadence of the journal
        # and activity streams so one proxy timeout value covers them all.
        async for item in _logs.tail_journal_keepalive(unit, backfill, quiet):
            if item is None:
                yield ": keepalive\n\n"
                continue
            if isinstance(item, _logs.JournalDegraded):
                # journalctl exited underneath the tail (journal read denied
                # — #2435 — bad unit, journald down). Ending the response
                # here is what the viewer saw as an endless "reconnecting…":
                # EventSource treats stream-end as an error and retries, and
                # every retry got the same zero-byte close. Say why, then
                # hold the stream open exactly like the synthetic branch.
                yield _degraded_frame(item.reason)
                async for frame in _hold_open_after_degraded():
                    yield frame
                return
            yield f"data: {json.dumps(redact_log_line(item))}\n\n"

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── state ──────────────────────────────────────────────────────────────────


@router.get("/{name}/state")
async def slot_state(name: str, request: Request) -> dict[str, object]:
    """Return just the state-machine fields for this slot.

    Lighter than /api/slots/{name} — used by clients that poll for a
    transition without needing the full metadata payload.
    """
    sm = _get_slot_manager(request)
    snap = await sm.status(name)
    return {
        "name": snap.name,
        "state": snap.state.value,
        "port": snap.port,
        "model_id": snap.model_id,
        "backend": snap.backend,
    }


@router.get("/{name}/state/stream")
async def slot_state_stream(name: str, request: Request) -> StreamingResponse:
    """SSE stream of state transitions for ``name`` (and only ``name``).

    The SlotManager's state_stream() is fanned out across all slots; this
    endpoint filters to a single slot to keep the wire chatty only where
    the UI is looking. Initial event carries the current snapshot so a
    client that subscribes after a transition still sees the latest
    state without a separate GET.

    SSE event shape::

        event: state
        data: {"name": "...", "state": "ready", "port": 8081, ...}
    """
    sm = _get_slot_manager(request)
    # Confirm the slot exists before opening the long-lived stream — keeps
    # the 404 surface fast and synchronous.
    snap = await sm.status(name)
    initial = {
        "name": snap.name,
        "state": snap.state.value,
        "port": snap.port,
        "model_id": snap.model_id,
        "backend": snap.backend,
    }

    async def event_source() -> Any:
        # Initial snapshot so late subscribers don't wait for the next
        # transition just to learn the current state.
        yield f"event: state\ndata: {json.dumps(initial)}\n\n"
        try:
            async for rec in sm.state_stream():
                if rec.name != name:
                    continue
                payload = {
                    "name": rec.name,
                    "state": rec.state.value,
                    "port": rec.port,
                    "model_id": await sm.model_id_for_record(rec),
                    "message": rec.message,
                    "updated_at": rec.updated_at,
                }
                yield f"event: state\ndata: {json.dumps(payload)}\n\n"
        except asyncio.CancelledError:
            # Client disconnected — let the generator wind down cleanly so
            # the SlotManager removes the subscriber queue.
            raise

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── container image pull ───────────────────────────────────────────────────────
#
# The job object, background pull runner, profile→image resolver and
# present|missing inspection moved to ``hal0.slots.image_pull`` (P3-routers §J).
# The re-export bindings preserve the test-suite's ``routes.slots._ImagePullJob``
# import + ``routes.slots._run_image_pull`` patch seam.
_ImagePullJob = _image_pull.ImagePullJob
_run_image_pull = _image_pull.run_image_pull


@router.post("/{name}/pull", status_code=202)
async def pull_slot_image(
    name: str, request: Request, background: BackgroundTasks
) -> dict[str, object]:
    """Start a background container image pull for slot ``name``.

    Idempotent: if a pull is already in-flight for this slot, returns
    the existing job's snapshot rather than starting a second pull.

    Returns a job snapshot::

        {"slot_name": "...", "image": "...", "state": "pulling",
         "layer": 0, "total_layers": 0}

    Clients should open ``GET /api/slots/{name}/pull/stream`` to receive
    live layer-progress events after POSTing here.
    """
    sm = _get_slot_manager(request)
    # Validate slot exists.
    await sm.status(name)

    slot_pull_jobs: dict[str, Any] = getattr(request.app.state, "slot_pull_jobs", {})

    existing = slot_pull_jobs.get(name)
    if existing is not None and existing.state == "pulling":
        return {"resumed": True, **existing.as_dict()}

    # Resolve image from profile.
    image = await _image_pull.resolve_slot_image(sm, name)
    if not image:
        raise BadRequest(
            f"slot {name!r} has no container profile / image — cannot pull",
            details={"slot": name},
        )

    job = _ImagePullJob(name, image)
    if not hasattr(request.app.state, "slot_pull_jobs"):
        request.app.state.slot_pull_jobs = {}
    request.app.state.slot_pull_jobs[name] = job
    background.add_task(_run_image_pull, job, request)
    return {"resumed": False, **job.as_dict()}


@router.get("/{name}/pull/stream")
async def pull_slot_image_stream(name: str, request: Request) -> StreamingResponse:
    """SSE stream of container image-pull layer progress for slot ``name``.

    Emits one frame immediately (snapshot or terminal-already state),
    then one per layer line, and a final terminal frame on completion or
    failure. Graceful when no pull is active: emits a ``present`` or
    ``missing`` frame and closes.

    Frame shape::

        data: {"slot_name": "...", "image": "...", "state": "pulling",
               "layer": N, "total_layers": M}

    Terminal states: ``completed`` | ``failed`` | ``present`` | ``missing`` |
    ``unknown`` (#1939 — the image store could not be read).
    """

    async def _gen() -> Any:
        slot_pull_jobs: dict[str, Any] = getattr(request.app.state, "slot_pull_jobs", {})
        job = slot_pull_jobs.get(name)

        if job is None:
            # No active pull — inspect the image to surface
            # present|missing|unknown.
            sm = _get_slot_manager(request)
            image = await _image_pull.resolve_slot_image(sm, name)
            state = await _image_pull.inspect_image_state(image)
            yield f"data: {json.dumps({'slot_name': name, 'image': image, 'state': state, 'layer': 0, 'total_layers': 0})}\n\n"
            return

        # Emit initial snapshot.
        yield f"data: {json.dumps(job.as_dict())}\n\n"
        last_layer = job.layer
        while job.state == "pulling":
            await asyncio.sleep(0.5)
            if job.layer != last_layer or job.state != "pulling":
                last_layer = job.layer
                yield f"data: {json.dumps(job.as_dict())}\n\n"
        # Terminal frame.
        yield f"data: {json.dumps(job.as_dict())}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{name}/pull/status")
async def pull_slot_image_status(name: str, request: Request) -> dict[str, object]:
    """Poll fallback for container image-pull progress (mirror of #9).

    The SSE stream (``/{name}/pull/stream``) is the live path; this is the
    one-shot poll equivalent for clients that can't hold an EventSource
    open. Returns the in-flight job snapshot when a pull is active,
    otherwise inspects the slot's image and reports ``present`` |
    ``missing`` | ``unknown`` — the same terminal vocabulary the stream's
    no-job branch emits, so a poller and a streamer converge on the same
    states.

    Frame shape::

        {"slot_name": "...", "image": "...", "state": "...",
         "layer": N, "total_layers": M, "error": null}

    States: ``pulling`` | ``completed`` | ``failed`` | ``present`` |
    ``missing`` | ``unknown`` (#1939 — the image store could not be read; NOT
    a report that the image is absent).
    """
    slot_pull_jobs: dict[str, Any] = getattr(request.app.state, "slot_pull_jobs", {})
    job = slot_pull_jobs.get(name)
    if job is not None:
        return job.as_dict()

    # No active pull — resolve the slot's image + inspect presence so the
    # poller gets the same present|missing terminal the SSE stream emits.
    sm = _get_slot_manager(request)
    image = await _image_pull.resolve_slot_image(sm, name)
    state = await _image_pull.inspect_image_state(image)

    return {
        "slot_name": name,
        "image": image,
        "state": state,
        "layer": 0,
        "total_layers": 0,
        "error": None,
    }
