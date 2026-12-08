"""FastAPI application factory.

The module-level `app` exists so `uvicorn hal0.api:app` works directly.
Run that way, hal0-api serves as usual but cannot tell which account a local
connection comes from: that is recorded at accept by the protocol `hal0 serve`
passes uvicorn (`hal0.api.local_attribution`, #4184), so every local caller
then reads as unattributed in `GET /api/auth/local-callers` and `hal0 doctor`.
For tests and alternate entrypoints, call `create_app()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from fastapi import FastAPI

from hal0 import __version__
from hal0.activity import AuditStore
from hal0.api.agents import (
    command_approvals as agents_command_approvals_routes,
)
from hal0.api.agents import (
    memory_stats as agents_memory_stats_routes,
)
from hal0.api.agents import (
    overview as agents_overview_routes,
)
from hal0.api.agents import (
    personas as agents_personas_routes,
)
from hal0.api.agents import (
    repair as agents_repair_routes,
)
from hal0.api.agents import (
    restart as agents_restart_routes,
)
from hal0.api.auth import AuthEnforcementMiddleware
from hal0.api.middleware import error_codes, log_scrub, request_id
from hal0.api.openrouter import router as openrouter_auth_router
from hal0.api.plugins import router as plugin_manifest_router
from hal0.api.routes import (
    activity as activity_routes,
)
from hal0.api.routes import (
    agents as agents_routes,
)
from hal0.api.routes import (
    approvals as approvals_routes,
)
from hal0.api.routes import (
    auth as auth_routes,
)
from hal0.api.routes import (
    backends as backends_routes,
)
from hal0.api.routes import (
    benchmarks as benchmarks_routes,
)
from hal0.api.routes import (
    board as board_routes,
)
from hal0.api.routes import (
    brain as brain_routes,
)
from hal0.api.routes import (
    bridge as bridge_routes,
)
from hal0.api.routes import (
    capabilities as capabilities_routes,
)
from hal0.api.routes import (
    chat_templates as chat_templates_routes,
)
from hal0.api.routes import (
    comfyui,
    doctor,
    hardware,
    health,
    hf,
    images,
    installer,
    logs,
    models,
    npu,
    power,
    providers,
    services_health,
    settings,
    slots,
    throughput,
    updater,
    v1,
)
from hal0.api.routes import (
    config as config_routes,
)
from hal0.api.routes import (
    events as events_routes,
)
from hal0.api.routes import (
    journal as journal_routes,
)
from hal0.api.routes import (
    mcp as mcp_routes,
)
from hal0.api.routes import (
    memory as memory_routes,
)
from hal0.api.routes import (
    memory_admin as memory_admin_routes,
)
from hal0.api.routes import (
    memory_compat as memory_compat_routes,
)
from hal0.api.routes import (
    memory_health as memory_health_routes,
)
from hal0.api.routes import (
    memory_lanes as memory_lanes_routes,
)
from hal0.api.routes import (
    meta as meta_routes,
)
from hal0.api.routes import (
    oauth as oauth_routes,
)
from hal0.api.routes import (
    ports as ports_routes,
)
from hal0.api.routes import (
    profile_addons as profile_addons_routes,
)
from hal0.api.routes import (
    profiles as profiles_routes,
)
from hal0.api.routes import (
    proxmox as proxmox_routes,
)
from hal0.api.routes import (
    realtime as realtime_routes,
)
from hal0.api.routes import (
    runner_images as runner_images_routes,
)
from hal0.api.routes import (
    runners as runners_routes,
)
from hal0.api.routes import (
    secrets as secrets_routes,
)
from hal0.api.routes import (
    services as services_routes,
)
from hal0.api.routes import (
    stacks as stacks_routes,
)
from hal0.capabilities.orchestrator import CapabilityOrchestrator
from hal0.config.loader import ConfigParseError, load_hal0_config, load_upstreams_config
from hal0.config.paths import activity_db
from hal0.config.schema import BridgeConfig
from hal0.dispatcher.router import Dispatcher
from hal0.events import EventBus
from hal0.hardware.probe import HardwareProbe
from hal0.providers.flm import FLM_EMBED_TAG
from hal0.registry.discover import _collect_referenced_model_ids, scan_and_register
from hal0.registry.model import _BLESSED_PREFIX
from hal0.registry.runner_image_store import RunnerImageStore
from hal0.registry.store import ModelRegistry
from hal0.security.exposure import COMPAT_MEMORY_PREFIX
from hal0.slots.manager import SlotManager
from hal0.upstreams.catalog import participates, reseed_curated_cache
from hal0.upstreams.discovery import DiscoveryCache
from hal0.upstreams.huggingface import hf_token_from_env
from hal0.upstreams.registry import Upstream, UpstreamRegistry, upstream_from_entry

if TYPE_CHECKING:
    from hal0.bridge.hermes_client import HermesGateway
    from hal0.bridge.service import BridgeService
    from hal0.bridge.store import BridgeStore

log = structlog.get_logger(__name__)


# Module-level cache for the composite model catalogue's aggregated
# /v1/models response — a direct read over slot config, not a registered
# Upstream. Keyed by a fixed cache key (there's only ever one composite);
# value is a tuple of (expires_monotonic, model_ids). The TTL (default 5s)
# keeps repeated ``/v1/models`` fans-out cheap during the cold-start race
# window (R4 H3) without making the catalogue stale enough that a freshly
# loaded slot stays invisible to Hermes for long. Use
# ``time.monotonic()`` rather than ``functools.lru_cache`` because the
# stdlib LRU has no time-based expiry.
_HAL0_MODEL_CACHE: dict[str, tuple[float, list[str]]] = {}
_HAL0_MODEL_CACHE_TTL_SECONDS = 5.0
# Fixed key into ``_HAL0_MODEL_CACHE`` — matches the ``model_cache["hal0"]``
# bucket used by /v1/models and the dashboard's synthetic slot tile.
_HAL0_COMPOSITE_CACHE_KEY = "hal0"


def _hal0_model_cache_clear() -> None:
    """Punch the composite catalogue's cached model list.

    Exposed so slot-swap / slot-restart paths can invalidate the cache
    when they know the next call will see a different model. Tests
    also call this to keep state isolated between cases.
    """
    _HAL0_MODEL_CACHE.clear()


async def _fetch_hal0_composite_models(
    slot_manager: SlotManager,
    *,
    now: Callable[[], float] = time.monotonic,
    ttl_seconds: float = _HAL0_MODEL_CACHE_TTL_SECONDS,
) -> list[str]:
    """Aggregated catalogue only — see :func:`_fetch_hal0_composite_models_detailed`.

    Drops the ``degraded`` flag, so callers that REPLACE state from this
    result should use the detailed form instead (#1837 follow-up).
    """
    models, _degraded = await _fetch_hal0_composite_models_detailed(
        slot_manager, now=now, ttl_seconds=ttl_seconds
    )
    return models


async def _fetch_hal0_composite_models_detailed(
    slot_manager: SlotManager,
    *,
    now: Callable[[], float] = time.monotonic,
    ttl_seconds: float = _HAL0_MODEL_CACHE_TTL_SECONDS,
) -> tuple[list[str], bool]:
    """Aggregate every ready chat-capable slot's model id into one catalogue.

    Direct read over the live slot config — no pseudo-upstream is
    registered in the routing table for this. Container slots register
    their own ``kind="remote"`` upstreams for actual dispatch; this
    aggregation exists purely so ``/v1/models`` and the dashboard's
    synthetic ``hal0`` tile can list every configured chat model in one
    place without an operator having to wire a matching upstreams.toml
    entry per slot.

    Also folds in the FLM multiplex tags (``embed-gemma:300m`` /
    ``whisper-v3:turbo``, see :func:`_seed_multiplex_models`) for any FLM
    slot whose config opts into them — those tags never appear in an FLM
    slot's own ``model.default`` (they ride along on the same process) so
    they have to be derived here, freshly, on every fetch. Doing it inside
    this fetch (rather than as a separate merge step downstream) is what
    lets callers safely REPLACE their cache with this return value instead
    of merging it forward (#1837 — a merge-forward is how a deleted slot's
    model id kept getting advertised after the slot was gone).

    The returned list is sorted + deduplicated and cached for
    ``ttl_seconds`` to keep the cold-start fan-out cheap while still
    picking up new slots within a handful of seconds.

    Returns:
        ``(models, degraded)``. ``degraded=True`` means the enumeration
        did NOT see every configured slot — ``iter_configs`` raised, or
        it skipped a slot whose TOML wouldn't parse. A degraded result is
        a floor, not a catalogue: because callers REPLACE their bucket
        with it, a degraded result must never be cached under the TTL nor
        written over a known-good bucket, or one momentarily unparseable
        slot TOML un-advertises a healthy slot's model until the next
        refresh (and, since ``/v1/models`` reads the bucket rather than
        this fetch, there is no self-heal short of another slot-ready
        event or an ``hal0-api`` restart).
    """
    cached = _HAL0_MODEL_CACHE.get(_HAL0_COMPOSITE_CACHE_KEY)
    monotonic_now = now()
    if cached is not None and cached[0] > monotonic_now:
        return list(cached[1]), False

    skipped: list[str] = []
    try:
        detailed = getattr(slot_manager, "iter_configs_detailed", None)
        if callable(detailed):
            cfgs, skipped = await detailed()
        else:  # pragma: no cover — test doubles / older managers
            cfgs = await slot_manager.iter_configs()
    except Exception as exc:
        log.warning("upstream.hal0_composite_iter_failed", error=str(exc))
        # Enumeration failed outright — report an empty FLOOR, flagged
        # degraded, and leave the TTL cache untouched so the next call
        # retries immediately instead of serving this failure for 5s.
        return [], True
    if skipped:
        log.warning("upstream.hal0_composite_partial_enumeration", skipped=list(skipped))

    seen: set[str] = set()
    models: list[str] = []
    for cfg in cfgs:
        if (cfg.get("type") or "").lower() != "llm":
            continue
        # Slot TOML conventions vary: real on-disk TOMLs put the model id
        # under nested ``[model] default``; live /api/slots payloads
        # expose it as ``model_default``; test fixtures sometimes pass
        # ``model_id`` directly. Check every shape so the composite
        # listing works regardless of the entry's origin.
        model_section = cfg.get("model") or {}
        defaults = cfg.get("defaults") or {}
        model_id = (
            cfg.get("model_default")
            or cfg.get("model_id")
            or (model_section.get("default") if isinstance(model_section, dict) else None)
            or defaults.get("model")
            or ""
        )
        if not isinstance(model_id, str) or not model_id:
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        models.append(model_id)

    for cfg in cfgs:
        for tag in _flm_multiplex_tags(cfg):
            if tag in seen:
                continue
            seen.add(tag)
            models.append(tag)

    models.sort()
    if skipped:
        return models, True
    _HAL0_MODEL_CACHE[_HAL0_COMPOSITE_CACHE_KEY] = (monotonic_now + ttl_seconds, list(models))
    return models, False


def _slot_model_id(cfg: dict[str, Any]) -> str:
    """Extract a chat slot's configured model id from a raw config dict.

    Slot TOML conventions vary: real on-disk TOMLs put the model id under
    nested ``[model] default``; live /api/slots payloads expose it as
    ``model_default``; test fixtures sometimes pass ``model_id`` directly.
    Check every shape so callers work regardless of the entry's origin.
    Mirrors the lookup inlined in :func:`_fetch_hal0_composite_models`.
    """
    model_section = cfg.get("model") or {}
    defaults = cfg.get("defaults") or {}
    model_id = (
        cfg.get("model_default")
        or cfg.get("model_id")
        or (model_section.get("default") if isinstance(model_section, dict) else None)
        or defaults.get("model")
        or ""
    )
    return model_id if isinstance(model_id, str) else ""


def _slot_ctx_size(
    cfg: dict[str, Any],
    model_registry: ModelRegistry | None = None,
    model_id: str = "",
) -> int | None:
    """The context window a slot runs with: its profile's (ADR-0029).

    Delegates to :func:`hal0.providers.container.slot_effective_context`, the
    same resolver the launch path uses, so ``/v1/models`` never advertises a
    number llama-server was not started with.
    """
    from hal0.providers.container import slot_effective_context

    del model_id  # the slot's own [model].default names it
    ctx, _source = slot_effective_context(cfg, model_registry)
    return ctx


def _model_recipe(entry: Any) -> str | None:
    """Return the curated "recipe" bucket name for a registry ``Model``.

    Mirrors :func:`hal0.registry.model._derive_ns`'s blessed-path rule
    (issue #220: a path is "blessed" iff it sits under
    ``<_BLESSED_PREFIX><recipe>/<capability>/...``) without importing that
    private helper's name-mangled internals — this only reads the same
    published ``_BLESSED_PREFIX`` constant, so the two stay in lockstep by
    construction. Hand-pulled ("pulled") models have no recipe → ``None``.
    """
    path = (getattr(entry, "path", "") or "").strip()
    if not path or not path.startswith(_BLESSED_PREFIX):
        return None
    parts = path[len(_BLESSED_PREFIX) :].split("/")
    if len(parts) < 3 or not parts[0] or not parts[1]:
        return None
    return parts[0]


def hal0_apply_registry_detail(obj: dict[str, Any], entry: Any) -> None:
    """Fold extra registry-row fields (§21.5) onto an OpenAI ``model`` object.

    ``entry`` is a :class:`hal0.registry.model.Model` (or ``None`` when the
    id doesn't resolve in the registry — a hand-staged file, a remote
    passthrough id, …), in which case this is a no-op: the caller's base
    object (id/object/created/owned_by/…) already stands on its own.

    Adds, only when present on ``entry``:

    * ``labels`` — the model's ``capabilities`` list (the same "labels"
      vocabulary ``POST /api/models/add-from-path`` accepts, e.g.
      ``["chat", "vision"]``).
    * ``checkpoint`` — the quantisation label (``Model.quant``, e.g.
      ``"Q4_K_M"``).
    * ``recipe`` — the curated bucket name for a blessed model (see
      :func:`_model_recipe`); omitted for hand-pulled models.
    """
    if entry is None:
        return
    capabilities = getattr(entry, "capabilities", None)
    if capabilities:
        obj["labels"] = list(capabilities)
    quant = getattr(entry, "quant", None)
    if quant:
        obj["checkpoint"] = quant
    recipe = _model_recipe(entry)
    if recipe:
        obj["recipe"] = recipe


async def hal0_slot_alias_models(
    slot_manager: SlotManager,
    model_registry: ModelRegistry,
    *,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI ``model`` objects for every model-bound chat slot, alias-addressed.

    Each chat slot (``type == "llm"``) with a configured model
    surfaces as one model object whose ``id`` is the slot **alias = slot
    name** (e.g. ``chat``, ``agent``, ``utility``). The alias is the stable
    handle: it does not change when the underlying model is swapped, so
    callers can pin a co-resident slot without tracking the GGUF filename.

    Both warm and cold slots are advertised — dispatch cold-loads on demand
    when a request addresses a cold slot by alias, so restricting discovery
    to only warm slots needlessly hid slots the gateway would happily serve.

    Fields:

    * ``id`` — slot name (the stable alias).
    * ``name`` — ``"<slot> · <model display name>"``; the display name is
      pulled from the model registry when the slot's model id is
      registered, falling back to the bare model id otherwise.
    * ``context_length`` / ``max_context_window`` — the slot's EFFECTIVE
      context window, from its profile (ADR-0029; see :func:`_slot_ctx_size`,
      #1788). Both keys
      carry the same value — some OpenAI-compat clients probe
      ``max_context_window`` instead of the canonical ``context_length``.
    * ``owned_by`` — ``"hal0"``.
    * ``downloaded`` — always ``True``: a bound llm slot's configured
      model is, by construction, a real file already resident on this
      host (§21.5).
    * ``labels`` / ``checkpoint`` / ``recipe`` — extra registry-row detail
      (§21.5), only present when the slot's model id resolves in the
      model registry (a hand-staged model that isn't registered omits
      them, same fallback as ``display`` above).

    Slots that are disabled or lack a configured model are omitted.
    """
    created = int(time.time()) if now is None else now
    try:
        cfgs = await slot_manager.iter_configs()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("v1.slot_alias_iter_failed", error=str(exc))
        return []

    out: list[dict[str, Any]] = []
    for cfg in cfgs:
        if (cfg.get("type") or "").lower() != "llm":
            continue
        slot_name = str(cfg.get("name") or "").strip()
        if not slot_name:
            continue
        model_id = _slot_model_id(cfg)
        if not model_id:
            continue

        display = model_id
        entry: Any = None
        try:
            entry = model_registry.get(model_id)
            registry_name = getattr(entry, "name", "")
            if isinstance(registry_name, str) and registry_name.strip():
                display = registry_name.strip()
        except Exception:
            # Model not in the registry (hand-staged, …) — fall back to
            # the bare model id for the display label.
            entry = None
            display = model_id

        obj: dict[str, Any] = {
            "id": slot_name,
            "object": "model",
            "created": created,
            "owned_by": "hal0",
            "name": f"{slot_name} · {display}",
            # A live llm slot's model is always a real local file
            # (§21.5) — unlike the raw upstream-catalog rows below, there's
            # no "advertised but not pulled" state for a slot alias.
            "downloaded": True,
        }
        ctx = _slot_ctx_size(cfg, model_registry, model_id)
        if ctx is not None:
            obj["context_length"] = ctx
            # Alias some OpenAI-compat clients look for (§21.5); same value.
            obj["max_context_window"] = ctx
        hal0_apply_registry_detail(obj, entry)
        out.append(obj)
    return out


async def hal0_chat_slot_alias_map(slot_manager: SlotManager) -> dict[str, str]:
    """Return ``{slot_alias: model_id}`` for model-bound llm slots.

    The slot **alias** is the slot name. ADR-0023: the canonical llm roles
    are ``agent`` (default anchor) + ``utility`` (helper); any other bound
    llm slot is included by its own name.
    Used by the ``/v1`` route layer to translate an alias-addressed request
    into the slot's configured model id before routing, so dispatch resolves
    the correct distinct model. This is a thin translation map, not a routing
    target.

    Best-effort: returns ``{}`` on any failure so the route layer forwards
    the request untranslated rather than 500ing. Disabled slots and slots
    with no configured model are skipped.
    """
    try:
        cfgs = await slot_manager.iter_configs()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("v1.chat_slot_alias_map_iter_failed", error=str(exc))
        return {}
    out: dict[str, str] = {}
    for cfg in cfgs:
        if (cfg.get("type") or "").lower() != "llm":
            continue
        slot_name = str(cfg.get("name") or "").strip()
        if not slot_name:
            continue
        model_id = _slot_model_id(cfg)
        if model_id:
            out.setdefault(slot_name, model_id)
    # Inject the remaining slot aliases (SLOT_ALIASES: embed-rerank, the NPU
    # curated-model ids) so requests using those names still reach the right
    # model. A literal slot still named like an alias on-disk takes precedence
    # (it was added above via setdefault, so the alias injection below is
    # skipped).
    from hal0.slots.manager import SLOT_ALIASES

    for old_name, new_name in SLOT_ALIASES.items():
        if old_name not in out and new_name in out:
            out[old_name] = out[new_name]
    return out


async def hal0_llm_slot_views(
    slot_manager: SlotManager,
    model_registry: ModelRegistry | None = None,
) -> list[dict[str, Any]]:
    """Return one dict per model-bound llm slot: {name, device, model_id, context_length}.

    Source for normalize.LiveSlotResolver's SlotView list. Mirrors
    hal0_chat_slot_alias_map's iteration but carries device + context (the
    legacy ``role`` field was retired — slot identity is the name).
    """
    try:
        cfgs = await slot_manager.iter_configs()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("v1.llm_slot_views_iter_failed", error=str(exc))
        return []
    out: list[dict[str, Any]] = []
    for cfg in cfgs:
        if (cfg.get("type") or "").lower() != "llm":
            continue
        name = str(cfg.get("name") or "").strip()
        model_id = _slot_model_id(cfg)
        if not name or not model_id:
            continue
        # FLM/NPU slots: the resolver matches against the loaded set (FLM's
        # advertised catalog of native ``family:size`` tags) and returns the
        # model id dispatched downstream. Both must be the colon tag
        # (``gemma4-it:e2b``), not hal0's ``-FLM`` catalog id — otherwise
        # ``hal0/utility``/``hal0/npu`` never match the slot and fall through
        # to the chat slot. Translate via the same map as the FLM provider.
        from hal0.slots.activation import is_xdna_slot, slot_binary

        xdna = is_xdna_slot(cfg)
        if not xdna and (
            (cfg.get("device") or "").strip() == "npu" or (cfg.get("backend") or "") == "flm"
        ):
            from hal0.providers.flm import flm_id_to_tag_async

            # A cold catalog is probed off the event loop (#2334).
            tag = await flm_id_to_tag_async(model_id)
            if tag:
                model_id = tag
        out.append(
            {
                "name": name,
                "device": (cfg.get("device") or "").strip(),
                "binary": slot_binary(cfg),
                "model_id": model_id,
                "context_length": int(_slot_ctx_size(cfg, model_registry, model_id) or 0),
            }
        )
    return out


async def hal0_chat_slot_model_ids(slot_manager: SlotManager) -> set[str]:
    """Return the configured model ids of every model-bound chat slot.

    Used by ``GET /v1/models`` to suppress raw chat model-id rows from the
    direct-read composite catalogue so each chat slot is represented exactly
    once — by its alias entry (see :func:`hal0_slot_alias_models`). Unlike
    the alias builder this does NOT filter on loaded state: a chat model
    that the composite catalogue advertises must be deduped regardless of
    whether it's currently warm, so the catalog never shows both an alias
    and a bare ``id=<model_id>`` row for the same slot.

    Best-effort: returns an empty set on any failure so the catalog
    degrades to "no dedup" rather than 500ing.
    """
    try:
        cfgs = await slot_manager.iter_configs()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("v1.chat_slot_model_ids_iter_failed", error=str(exc))
        return set()
    out: set[str] = set()
    for cfg in cfgs:
        if (cfg.get("type") or "").lower() != "llm":
            continue
        model_id = _slot_model_id(cfg)
        if model_id:
            out.add(model_id)
    return out


async def _prime_hal0_composite_cache(
    upstreams: UpstreamRegistry,
    slot_manager: SlotManager,
    model_cache: dict[str, list[str]],
    *,
    evict: Iterable[str] = (),
) -> None:
    """Warm the ``model_cache["hal0"]`` bucket via a direct slot-config read.

    No pseudo-upstream is registered for this — ``/v1/models`` and the
    dashboard's synthetic ``hal0`` tile both read ``model_cache["hal0"]``
    directly (see :func:`_fetch_hal0_composite_models`). Priming it here
    means the first request after startup doesn't have to pay the
    slot-iteration cost.

    REPLACES ``model_cache["hal0"]`` wholesale on every call — it must NOT
    merge the fresh catalogue read with whatever was there before. A slot
    that's since been deleted (or rebound to a different model) must have
    its old id fall out of the bucket, not accumulate forever (#1837: a
    merge-forward left deleted slots' model ids advertised via
    ``/v1/models`` for the life of the ``hal0-api`` process — ids that hard
    404 on dispatch since neither a slot nor a registry entry backs them
    anymore). FLM multiplex tags (``embed-gemma:300m`` / ``whisper-v3:turbo``)
    are freshly re-derived on every call too — see
    :func:`_fetch_hal0_composite_models` — so replacing here doesn't drop
    them.

    The one exception to the replace is a DEGRADED enumeration — see
    :func:`_fetch_hal0_composite_models_detailed`. If the slot catalogue
    couldn't be read in full (``iter_configs`` raised, or a slot's TOML
    wouldn't parse) the previous bucket is left exactly as it was: a
    partial read is a floor, and replacing with it would un-advertise a
    healthy slot's model permanently. Deletion still evicts — a deleted
    slot is simply absent from a complete enumeration.

    ``evict`` is for callers that KNOW an id just went away (the delete /
    config-rebind routes). Those ids are dropped from the bucket even on
    the degraded path, unless the partial read shows another slot still
    binding them — otherwise one unrelated malformed slot TOML would keep
    a genuinely deleted model id advertised.

    Skipped if an explicit ``upstreams.toml`` entry already claims the
    name ``hal0`` — operator overrides win, and their entry's model cache
    is populated the same way as any other remote upstream (dispatch
    prefetch / ``/api/status`` hydration). Best-effort: failures are
    already logged inside the fetch helper.
    """
    if upstreams.get("hal0") is not None:
        log.info("slots.hal0_composite_skipped", reason="explicit_upstream_registered")
        return
    models, degraded = await _fetch_hal0_composite_models_detailed(slot_manager)
    if degraded:
        log.warning(
            "slots.hal0_composite_prime_skipped",
            reason="degraded_enumeration",
            kept=len(model_cache.get("hal0", []) or []),
        )
        _evict_from_composite_bucket(model_cache, evict, still_bound=set(models))
        return
    model_cache["hal0"] = list(models)


def _evict_from_composite_bucket(
    model_cache: dict[str, list[str]],
    evict: Iterable[str],
    *,
    still_bound: set[str],
) -> None:
    """Drop caller-KNOWN-dead ids from the bucket without a full replace.

    Only used on the degraded path: the enumeration was partial, so the
    bucket has to be kept, but a caller that just deleted a slot (or
    rebound its model) knows for certain that id is gone and shouldn't
    have to wait for a healthy read. ``still_bound`` is the partial read's
    own catalogue — if the id is in there, another slot still serves it
    and it must survive.
    """
    doomed = {mid for mid in evict if mid and mid not in still_bound}
    if not doomed:
        return
    bucket = model_cache.get("hal0")
    if not bucket:
        return
    model_cache["hal0"] = [mid for mid in bucket if mid not in doomed]
    log.info("slots.hal0_composite_partial_evict", evicted=sorted(doomed))


async def hal0_refresh_composite_models(app: Any, *, evict: Iterable[str] = ()) -> None:
    """Re-derive ``model_cache["hal0"]`` right now, from live slot config.

    Slot mutations that change the composite catalogue — DELETE
    ``/api/slots/{name}``, or a config write that rebinds
    ``model.default`` — produce no ``slot.state`` ``ready`` event, so the
    event-driven re-prime in :func:`_refresh_model_cache_on_ready` never
    fires for them. Without this, a deleted slot's model id stayed
    advertised by ``/v1/models`` (and the dashboard's synthetic ``hal0``
    tile) until some UNRELATED slot happened to go ready, or ``hal0-api``
    restarted — #1837, reproduced on ct152.

    ``evict`` carries the ids the caller KNOWS it just removed (a deleted
    slot's model id, the pre-write id of a rebind). They're dropped even
    when the fresh read comes back degraded — see
    :func:`_prime_hal0_composite_cache` — so one unrelated malformed slot
    TOML can't keep a deleted id advertised.

    Best-effort and never raises: the catalogue is a discovery surface,
    and failing a successful delete because the cache refresh hiccupped
    would be worse than a few seconds of staleness.
    """
    state = getattr(app, "state", None)
    upstreams = getattr(state, "upstreams", None)
    slot_manager = getattr(state, "slot_manager", None)
    model_cache = getattr(state, "upstream_models", None)
    if upstreams is None or slot_manager is None or model_cache is None:
        return
    try:
        _hal0_model_cache_clear()
        await _prime_hal0_composite_cache(upstreams, slot_manager, model_cache, evict=evict)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("model_cache.hal0_composite_refresh_failed", error=str(exc))


# ── FLM multiplex model seeding ────────────────────────────────────────────
# An FLM slot can serve up to three models from one process — the chat tag
# in ``model.default`` plus embed-gemma:300m (``[npu] embed=true``) plus
# whisper-v3:turbo (``[npu] asr=true``; legacy ``[defaults] load_*`` keys
# still honoured, #733). Those auxiliary models don't show up in FLM's
# ``/v1/models`` response (it only lists chat tags), so the dispatcher's
# passthrough cache never learns about them and routes the canonical tags
# to nowhere. Seed the cache explicitly.
_FLM_EMBED_TAG = FLM_EMBED_TAG
_FLM_ASR_TAG = "whisper-v3:turbo"


def _flm_multiplex_tags(cfg: dict[str, Any]) -> list[str]:
    """Multiplex tags an FLM slot's config opts into, in stable order.

    One shared derivation for both consumers — the composite fetch
    (:func:`_fetch_hal0_composite_models_detailed`, which re-derives them
    on every read so a REPLACE-based prime can't drop them) and
    :func:`_seed_multiplex_models`. They used to be verbatim copies; a
    drift between them would show as tags present at startup and silently
    vanishing on the first slot-ready re-prime.

    Two config shapes are accepted: the container-era ``[npu]`` table
    (what FLMProvider builds its ``--asr`` / ``--embed`` argv from) and
    the pre-#733 ``[defaults] load_*`` legacy keys.
    """
    if not cfg.get("name"):
        return []
    from hal0.slots.activation import is_xdna_slot

    # An xdna slot (ADR-0057) is on the NPU but is not FLM: a leftover [npu]
    # table from before a binary flip must not advertise FLM ASR/embed tags.
    if is_xdna_slot(cfg):
        return []
    # An FLM slot is named by its NPU device (the launch dispatch's signal and
    # the only one a converted slot keeps: ADR-0029's conversion drops the
    # ``backend`` key) or by an explicit ``provider``/``backend`` of ``flm``.
    if cfg.get("device") != "npu" and "flm" not in (
        cfg.get("provider", ""),
        cfg.get("backend", ""),
    ):
        return []
    npu_table = cfg.get("npu") or {}
    defaults = cfg.get("defaults") or {}
    tags: list[str] = []
    if npu_table.get("embed") or defaults.get("load_embed"):
        tags.append(_FLM_EMBED_TAG)
    if npu_table.get("asr") or defaults.get("load_asr"):
        tags.append(_FLM_ASR_TAG)
    return tags


def _raise_if_cancel_requested() -> None:
    """Raise ``CancelledError`` if the current task has a pending cancel.

    For long-lived loops that call into libraries which may swallow a
    ``CancelledError`` and return normally. The swallowed cancel still
    shows up in ``Task.cancelling()``, so a loop that checks it before
    its next wait stops instead of waiting forever (#2727).
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


async def _refresh_model_cache_on_ready(
    event_bus: EventBus,
    upstreams: UpstreamRegistry,
    slot_manager: SlotManager,
    fetch_and_cache: Callable[[Upstream], Awaitable[list[str]]],
    model_cache: dict[str, list[str]],
) -> None:
    """Re-fetch ``model_cache[slot]`` whenever a slot transitions to ready.

    The cache backs ``Dispatcher.dispatch`` Step 2 passthrough. When a slot's
    loaded GGUF changes (model swap, restart with a new config), the cache
    must follow — otherwise the dispatcher matches by stale ids and routes
    ``/v1/chat/completions`` to whichever slot last advertised that filename.
    SlotManager already emits ``slot.state`` events; subscribing here keeps
    the cache aligned without coupling the manager to app state.

    Cancellation is re-checked before every wait (#2727). On shutdown,
    uvicorn's cancel of an in-flight chat flips its slot serving -> ready,
    so this task is usually inside the ``fetch_and_cache`` HTTP GET when
    the lifespan cancels it. httpx/httpcore can complete that GET normally
    and drop the ``CancelledError``, leaving only ``Task.cancelling()``
    set. Without this check the loop went back to ``q.get()`` and waited
    forever, and ``systemctl stop hal0-api`` hung until systemd's SIGKILL.
    """
    async with event_bus.subscribe() as q:
        while True:
            _raise_if_cancel_requested()
            event = await q.get()
            if event.get("type") != "slot.state":
                continue
            data = event.get("data") or {}
            if data.get("to") != "ready":
                continue
            slot_name = data.get("slot")
            if not isinstance(slot_name, str) or not slot_name:
                continue
            upstream = upstreams.get(slot_name)
            if upstream is not None:
                try:
                    await fetch_and_cache(upstream)
                except Exception as exc:  # pragma: no cover — defensive
                    log.warning(
                        "model_cache.refresh_failed",
                        slot=slot_name,
                        error=str(exc),
                    )
            # Every chat slot's model id also lives in the direct-read
            # composite catalogue (no per-slot upstream needed). Punch its
            # TTL cache and re-prime so the next /v1/models call and the
            # dashboard's synthetic ``hal0`` tile both rediscover the new
            # lineup right away.
            _hal0_model_cache_clear()
            try:
                await _prime_hal0_composite_cache(upstreams, slot_manager, model_cache)
            except Exception as exc:  # pragma: no cover — defensive
                log.warning(
                    "model_cache.hal0_composite_refresh_failed",
                    slot=slot_name,
                    error=str(exc),
                )


async def _seed_multiplex_models(
    registry: UpstreamRegistry,
    slot_manager: SlotManager,
    model_cache: dict[str, list[str]],
) -> None:
    """Add FLM multiplex tags (embed-gemma, whisper-v3:turbo) to the model
    cache for slots whose config opts into the matching multiplex.

    Idempotent — appends only when missing. Historically ran after
    ``_prime_hal0_composite_cache`` to backfill tags a merge-based prime
    wouldn't otherwise produce; :func:`_fetch_hal0_composite_models` (and
    therefore ``_prime_hal0_composite_cache``, which now REPLACES rather
    than merges — #1837) derives the same tags itself on every call, so
    this is a no-op belt-and-braces call on the startup path. Kept as a
    standalone helper for direct unit coverage and for any caller that
    populates ``model_cache["hal0"]`` some other way (e.g. an explicit
    ``upstreams.toml`` override, where priming is skipped entirely).
    """
    try:
        cfgs = await slot_manager.iter_configs()
    except Exception as exc:
        log.warning("slots.multiplex_seed_failed", error=str(exc))
        return
    bucket = model_cache.setdefault("hal0", [])
    for cfg in cfgs:
        for tag in _flm_multiplex_tags(cfg):
            if tag in bucket:
                continue
            bucket.append(tag)
            log.info("slots.multiplex_seeded", slot=cfg.get("name", ""), model=tag)


def _hydrate_upstreams(registry: UpstreamRegistry) -> None:
    """Populate the upstream registry from /etc/hal0/upstreams.toml.

    Missing file is fine — fresh installs have an empty registry until
    the user adds an upstream via the UI or `hal0 upstream create`.  Malformed
    files surface a typed ConfigParseError that propagates to the lifespan;
    we log+continue rather than crashing the API so the UI can still load
    and show the config error to the user.
    """
    try:
        cfg = load_upstreams_config()
    except ConfigParseError as exc:
        log.warning("upstreams.config_parse_failed", error=str(exc))
        return
    for entry in cfg.upstream:
        try:
            registry.upsert(upstream_from_entry(entry))
        except Exception as exc:
            log.warning(
                "upstreams.entry_skipped",
                name=entry.name,
                error=str(exc),
                error_type=type(exc).__name__,
            )


def _auto_resume_interrupted_pulls(app: FastAPI) -> None:
    """Auto-resume pulls that were mid-flight when a prior process died.

    A non-terminal snapshot is resumed only when its recorded worker process
    is no longer alive. This preserves recovery after a crash while avoiding
    a second downloader when hal0-api starts alongside a CLI or installer
    process that still owns the persisted pull.

    The download's own resume sidecar (hal0.registry.pull's Range-request
    support) means picking the pull back up is just calling ``run_pull``
    again with the same ``(model_id, hf_repo, hf_filename)``; this does
    that automatically instead of leaving it to the operator to notice and
    re-POST.

    Scope: only plain HF pulls whose registry row still carries
    ``hf_repo`` + ``hf_filename``, and whose bytes aren't already sitting
    on disk (a terminal persist can itself fail-soft, leaving a stale
    non-terminal snapshot for a pull that actually completed — nothing to
    resume there). FLM/NPU tag pulls and ad-hoc (hand-registered, no HF
    coords) entries are left alone — there is no safe way to resume those
    here, and the reconciliation in
    ``routes.models._reconcile_persisted_pull_job`` already surfaces them
    as ``failed`` (or ``completed``, if the bytes actually landed) on the
    next status poll.
    """
    from pathlib import Path

    from hal0.registry.pull import (
        list_persisted_jobs,
        make_job,
        persist_pull_job,
        worker_process_is_alive,
    )

    registry = app.state.model_registry
    jobs: dict[str, Any] = app.state.model_pull_jobs
    event_bus = getattr(app.state, "events", None)

    for snapshot in list_persisted_jobs():
        if snapshot.get("state") not in ("queued", "running"):
            continue
        if worker_process_is_alive(snapshot):
            continue
        model_id = snapshot.get("model_id")
        if not isinstance(model_id, str) or not model_id or model_id in jobs:
            continue
        try:
            entry = registry.get(model_id)
        except Exception:
            continue
        hf_repo = (getattr(entry, "hf_repo", "") or "").strip()
        hf_file = (getattr(entry, "hf_filename", "") or "").strip()
        if not hf_repo or not hf_file:
            continue
        existing_path = (getattr(entry, "path", "") or "").strip()
        if existing_path and Path(existing_path).exists():
            continue  # bytes already landed — the terminal persist just didn't

        caps = list(getattr(entry, "capabilities", None) or [])
        capability = caps[0] if caps else None

        job = make_job(model_id)
        jobs[model_id] = job
        persist_pull_job(job)

        from hal0.api.routes.models import _run_pull_with_events, _schedule_pull_task

        hf_token = hf_token_from_env()
        _schedule_pull_task(
            app.state,
            model_id,
            _run_pull_with_events(
                job,
                hf_repo=hf_repo,
                hf_file=hf_file,
                registry=registry,
                hf_token=hf_token,
                event_bus=event_bus,
                capability=capability,
            ),
        )
        log.info("model.pull_auto_resumed", model_id=model_id, hf_repo=hf_repo, hf_file=hf_file)


_PULL_SHUTDOWN_TIMEOUT_S = 10.0


async def _shutdown_pull_jobs(app: FastAPI, timeout_s: float = _PULL_SHUTDOWN_TIMEOUT_S) -> None:
    """Cancel every in-flight model pull and image-model install so shutdown doesn't wait.

    Issue #1225: pulls run as detached ``asyncio.Task``\\ s (see
    ``routes.models._schedule_pull_task``) precisely so a live download
    doesn't keep an HTTP connection open for the whole transfer — but a
    detached task still has to be told to stop. Cancelling raises
    ``asyncio.CancelledError`` inside the download's chunk loop, which
    (per ``_download_one``'s contract) preserves the partial file and
    writes a resume sidecar, so the next pull attempt — a manual re-POST,
    or the startup auto-resume above — continues from the last complete
    chunk rather than restarting from zero. Bounded so shutdown itself
    stays fast even if a task is slow to unwind.
    """
    app.state.shutting_down.set()
    # An image-model install is the same kind of detached download (hal0.comfyui.install).
    live = [
        t
        for attr in ("model_pull_tasks", "image_install_tasks")
        for t in (getattr(app.state, attr, {}) or {}).values()
        if not t.done()
    ]
    if not live:
        return
    log.info("hal0.api.shutdown_cancelling_pulls", count=len(live))
    for t in live:
        t.cancel()
    _done, pending = await asyncio.wait(live, timeout=timeout_s)
    if pending:
        log.warning("hal0.api.shutdown_pull_cancel_timed_out", count=len(pending))


@dataclass
class BootPhaseRecord:
    """One boot phase's outcome — surfaced via ``app.state.boot_report``."""

    name: str
    status: str = "ok"  # "ok" | "skip" | "error"
    duration_ms: float = 0.0
    detail: str | None = None


@dataclass
class BootReport:
    """Structured, additive record of what each boot phase did.

    Attached to ``app.state.boot_report`` so a degraded boot is observable
    (which phase ran, how long it took, whether it errored) without changing
    any existing startup behaviour. The report only observes; it never alters
    control flow.
    """

    phases: list[BootPhaseRecord] = field(default_factory=list)

    def record(
        self,
        name: str,
        status: str = "ok",
        duration_ms: float = 0.0,
        detail: str | None = None,
    ) -> None:
        self.phases.append(
            BootPhaseRecord(name=name, status=status, duration_ms=duration_ms, detail=detail)
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "phases": [
                {
                    "name": p.name,
                    "status": p.status,
                    "duration_ms": round(p.duration_ms, 3),
                    "detail": p.detail,
                }
                for p in self.phases
            ]
        }


@dataclass
class BootState:
    """Typed container for the ``app.state`` members owned by :func:`lifespan`.

    Replaces the loose ``app.state.<attr> = ...`` soup with a single typed
    record of every runtime object the boot sequence constructs. Each boot
    phase populates its fields here and mirrors the published subset onto
    ``app.state`` (the Starlette read surface every request handler uses) at
    the exact point the original monolithic lifespan did — so behaviour and
    boot order stay byte-for-byte equivalent.

    NOTE: ``app.state`` also carries members owned by ``create_app()`` and the
    routers (e.g. ``memory_provider``, ``mcp_servers``, ``mcp_session_managers``,
    ``approval_queue``, ``realtime_backends``, ``board_store``); those are
    deliberately NOT in this container — this owns only the lifespan-set facts.
    """

    # --- published to app.state (readers use request.app.state.<name>) ---
    upstreams: UpstreamRegistry | None = None
    model_registry: ModelRegistry | None = None
    hal0_config: Any = None
    hardware_probe: HardwareProbe | None = None
    hardware_stats: Any = None
    model_pull_jobs: dict[str, Any] = field(default_factory=dict)
    model_pull_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    image_install_jobs: dict[str, Any] = field(default_factory=dict)
    image_install_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    image_tree_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    runner_image_registry: RunnerImageStore | None = None
    runner_image_pull_jobs: dict[str, Any] = field(default_factory=dict)
    runner_image_pull_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    shutting_down: asyncio.Event | None = None
    slot_pull_jobs: dict[str, Any] = field(default_factory=dict)
    events: EventBus | None = None
    audit: AuditStore | None = None
    audit_epoch: str = ""
    hermes_kanban: Any = None
    upstream_models: dict[str, list[str]] = field(default_factory=dict)
    dispatcher: Dispatcher | None = None
    slot_manager: SlotManager | None = None
    model_cache: dict[str, list[str]] = field(default_factory=dict)
    capability_orchestrator: CapabilityOrchestrator | None = None
    last_used_model: dict[str, str] = field(default_factory=dict)
    tps_events: Any = None
    ttft_events: Any = None
    spec_events: Any = None
    slot_throughput: dict[str, float] = field(default_factory=dict)
    slot_kv_occupancy: dict[str, float] = field(default_factory=dict)
    slot_request_count: dict[str, int] = field(default_factory=dict)
    slot_last_used: dict[str, float] = field(default_factory=dict)
    metrics_service: Any = None
    metrics_seam: Any = None
    gpu_arbiter_idle_task: asyncio.Task[None] | None = None
    omni_router: Any = None
    npu_trio_router: Any = None

    # --- boot-internal working set (NOT published to app.state) ---
    identity_store: object | None = None
    port_authority: object | None = None
    audit_sink: Any = None
    fetch_and_cache: Any = None
    managers: list[Any] = field(default_factory=list)
    refresh_task: asyncio.Task[None] | None = None
    stop_refresh_task: Any = None
    stop_gpu_arbiter_idle_loop: Any = None
    image_drift_task: asyncio.Task[None] | None = None
    stop_image_drift_task: Any = None
    stop_runner_catalogue_sync_task: Any = None
    memory_reprobe_task: asyncio.Task[None] | None = None
    stop_memory_reprobe_task: Any = None
    hermes_reconcile_task: asyncio.Task[None] | None = None
    stop_hermes_reconcile_task: Any = None
    upstream_conversion_task: asyncio.Task[None] | None = None
    stop_upstream_conversion_task: Any = None
    refresh_policy_task: asyncio.Task[None] | None = None
    stop_refresh_policy_task: Any = None
    write_watch_task: asyncio.Task[None] | None = None
    stop_write_watch_task: Any = None
    bridge_reattach_task: asyncio.Task[int] | None = None
    bridge_maintenance_task: asyncio.Task[None] | None = None
    stop_bridge: Any = None
    omni_router_client: httpx.AsyncClient | None = None
    boot_report: BootReport = field(default_factory=BootReport)


async def _run_boot_phase(
    report: BootReport,
    name: str,
    phase: Callable[[], Awaitable[None]],
) -> None:
    """Run one boot phase, recording its outcome + timing on ``report``.

    Re-raises on failure so a phase that must fail the boot (the original
    un-guarded structural steps) still does — the BootReport only observes,
    it never swallows.
    """
    start = time.monotonic()
    try:
        await phase()
    except Exception as exc:
        report.record(name, "error", (time.monotonic() - start) * 1000.0, type(exc).__name__)
        raise
    report.record(name, "ok", (time.monotonic() - start) * 1000.0)


async def _boot_local_attribution(_app: FastAPI, _ctx: BootState) -> None:
    """Check which kernel lookup attributes a local connection (#4184). Never fails the boot.

    uvicorn runs the lifespan before it binds, so the check dials a throwaway
    loopback listener of its own rather than hal0-api's port
    (:func:`hal0.api.local_attribution.run_self_test`). It reports only.
    """
    from hal0.api import local_attribution

    try:
        await asyncio.wait_for(
            asyncio.to_thread(local_attribution.run_self_test, timeout=1.0), timeout=5.0
        )
    except Exception as exc:
        log.warning("hal0.local_attribution.self_test_failed", error=type(exc).__name__)


def _pending_pull_model_ids() -> set[str]:
    """Model ids with a persisted non-terminal pull snapshot (best-effort)."""
    from hal0.registry.pull import list_persisted_jobs

    try:
        return {
            str(s["model_id"])
            for s in list_persisted_jobs()
            if s.get("state") in ("queued", "running") and s.get("model_id")
        }
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("models.pending_pulls_unreadable", error=str(exc))
        return set()


async def _boot_background_catalogue_sync(app: FastAPI) -> None:
    """Refresh the runner-image catalogue once at boot, off the startup path."""
    try:
        from hal0.registry.runner_image_sync import sync_runner_images

        result = await sync_runner_images(app.state.runner_image_registry)
        if result.images_json_error:
            log.warning("runner_images.boot_sync_failed", error=result.images_json_error)
    except Exception as exc:  # pragma: no cover — defensive, never fails boot
        log.warning("runner_images.boot_sync_failed", error=str(exc))


async def _boot_registries(app: FastAPI, ctx: BootState) -> None:
    """Phase — core registries + hardware probe + parsed config + model auto-scan."""
    ctx.upstreams = UpstreamRegistry()
    _hydrate_upstreams(ctx.upstreams)
    ctx.model_registry = ModelRegistry()
    ctx.runner_image_registry = RunnerImageStore()
    ctx.hardware_probe = HardwareProbe()

    # Cache the parsed top-level config so request handlers don't repeatedly
    # re-read hal0.toml. The /api/settings PUT path keeps this in sync.
    try:
        ctx.hal0_config = load_hal0_config()
    except ConfigParseError as exc:
        log.warning("hal0.config.parse_failed", error=str(exc))
        from hal0.config.schema import Hal0Config

        ctx.hal0_config = Hal0Config()

    # Auto-scan configured model roots so a fresh /mnt/ai-models drop-in
    # shows up in the registry without operator intervention.  Failures
    # here must NOT block startup — the API still has to come up so the
    # user can fix the offending root.
    #
    # The startup scan also prunes rows whose file is gone (an operator
    # ``rm``'d it), so they do not linger as ghosts. Rows a slot, stack or
    # hal0.toml field references, and rows with a pending pull, are
    # protected and reported instead; if any reference source fails to
    # load, the protected set is incomplete and pruning is skipped for this
    # boot rather than risk deleting a referenced row. FLM rows are never
    # pruned, and neither is a row under an empty/absent root (an unmounted
    # share) — see prune_missing (ADR-0026).
    if ctx.hal0_config.models.auto_scan_on_start:
        try:
            ref_ids, refs_complete = _collect_referenced_model_ids()
            # A row whose interrupted pull has not landed yet has no file;
            # _auto_resume_interrupted_pulls needs that row later in boot.
            ref_ids |= _pending_pull_model_ids()
            if not refs_complete:
                log.warning(
                    "models.auto_scan_prune_skipped",
                    reason="a slot/stack/config reference failed to load",
                )
            scan_result = scan_and_register(
                ctx.model_registry,
                ctx.hal0_config.models,
                prune=refs_complete,
                protected_ids=ref_ids,
            )
            from hal0.services.models_service import emit_relink_events

            await emit_relink_events(
                getattr(ctx, "events", None), scan_result, source="start-up scan"
            )
            log.info(
                "models.auto_scan_complete",
                added=len(scan_result.get("added", [])),
                # Rows re-pointed at their file after a store move (#4206).
                relinked=len(scan_result.get("relinked", [])),
                relink_refused=len(scan_result.get("relink_refused", [])),
                skipped=len(scan_result.get("skipped", [])),
                pruned=len(scan_result.get("pruned", [])),
                missing_referenced=len(scan_result.get("missing_referenced", [])),
                # Rows kept because their root is empty/absent (an unmounted
                # share?) — reconciliation was incomplete for those.
                missing_unverified=len(scan_result.get("missing_unverified", [])),
                roots=len(scan_result.get("scanned_roots", [])),
            )
        except Exception as exc:
            log.warning("models.auto_scan_failed", error=str(exc))


async def _boot_model_cache(app: FastAPI, ctx: BootState) -> None:
    """Phase — shared in-process /v1/models cache + its fetch-and-merge helper.

    The dispatcher's cold-cache prefetch path needs ``cached_models()`` and
    ``fetch_models()`` to share state — without this, prefetch fans out then
    re-checks the cache and finds it empty, and every request 404s. No TTL
    yet; ``ctx.model_cache`` persists for the life of the process.
    """

    # Discovery results for the UI (``/v1/models`` reads through it).
    app.state.upstream_discovery = DiscoveryCache()
    # A curated upstream's entry is its enabled rows; seed it before any request.
    reseed_curated_cache(ctx.upstreams, ctx.model_cache)

    async def _fetch_and_cache(u: Upstream) -> list[str]:
        current = ctx.upstreams.get(u.name) or u
        if current.curated:
            # Never from the network: the enabled list is the whole truth.
            reseed_curated_cache(ctx.upstreams, ctx.model_cache, current.name)
            return list(ctx.model_cache.get(current.name, []))
        models = await ctx.upstreams.fetch_models(u.name)
        # Preserve multiplex tags seeded at startup (e.g. embed-gemma /
        # whisper-v3:turbo on FLM slots). Without this, the dispatcher's
        # cold-cache prefetch overwrites the seeded entries and embed /
        # asr routing breaks until process restart.
        existing = ctx.model_cache.get(u.name, [])
        merged = list(models)
        for tag in existing:
            if tag not in merged:
                merged.append(tag)
        ctx.model_cache[u.name] = merged
        return merged

    ctx.fetch_and_cache = _fetch_and_cache


async def _run_upstream_conversion(
    registry: UpstreamRegistry,
    model_cache: dict[str, list[str]],
    discovery: DiscoveryCache | None,
) -> None:
    """Convert pre-catalog upstream rows once their providers answer; never raises.

    Unreachable providers are deferred (row untouched, retried next boot), so
    this is safe to run on every boot. Afterwards each other curated provider's
    listing is fetched once and newly offered models are stored as switched-off
    rows (:func:`hal0.upstreams.convert.sync_new_models`). Cancellation is the one thing that passes
    through, so shutdown can stop it.
    """
    from hal0.config import paths
    from hal0.upstreams import convert

    try:
        result = await convert.convert_legacy_upstreams(
            registry,
            providers_toml=paths.etc() / "providers.toml",
            model_cache=model_cache,
            discovery=discovery,
        )
    except Exception as exc:
        log.warning("upstreams.convert.failed", error=type(exc).__name__)
        return
    if result.converted or result.deferred:
        log.info(
            "upstreams.convert.done",
            converted=len(result.converted),
            deferred=len(result.deferred),
            folded_provider_rows=result.folded_provider_rows,
        )
    # Keep every other curated provider's rows current: models it has started
    # offering become switched-off rows. A row converted just now came from the
    # same listing, so it is skipped.
    # sync_new_models logs and swallows its own failures.
    names = [u.name for u in registry.list() if participates(u) and u.name not in result.converted]
    await asyncio.gather(
        *(
            convert.sync_new_models(registry, name, model_cache=model_cache, discovery=discovery)
            for name in names
        )
    )


async def _boot_upstream_conversion(app: FastAPI, ctx: BootState) -> None:
    """Phase - convert pre-catalog upstream rows to per-model rows, off the startup path.

    Scheduled, not awaited: boot never waits on a provider. Runs after the
    model cache exists so a converted row's routing switches without a restart.
    """
    registry = ctx.upstreams
    if registry is not None:
        ctx.upstream_conversion_task = asyncio.create_task(
            _run_upstream_conversion(
                registry, ctx.model_cache, getattr(app.state, "upstream_discovery", None)
            ),
            name="upstream-conversion",
        )

    async def _stop_upstream_conversion_task() -> None:
        task = ctx.upstream_conversion_task
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    ctx.stop_upstream_conversion_task = _stop_upstream_conversion_task


async def _boot_audit_store(app: FastAPI, ctx: BootState) -> None:
    """Phase — durable audit/activity store + the event-bus sink closure.

    Constructed before the event bus so the bus can forward every emitted
    event into it (the durable mirror). High-frequency pull.progress is
    filtered out of the mirror so it can't evict lifecycle history.
    """
    ctx.audit_epoch = uuid.uuid4().hex
    audit_store: AuditStore | None = None
    if ctx.hal0_config.activity.enabled:
        retention = int(
            os.environ.get("HAL0_ACTIVITY_RETENTION_DAYS")
            or ctx.hal0_config.activity.retention_days
        )
        audit_store = AuditStore(
            activity_db(),
            retention_days=retention,
            max_rows=ctx.hal0_config.activity.max_rows,
        )
        try:
            audit_store.init_schema()
            await audit_store.prune()
        except Exception as exc:  # init must never block startup
            log.warning("activity.init_failed", error=str(exc))
            audit_store = None
    ctx.audit = audit_store

    async def _audit_sink(event: dict[str, Any]) -> None:
        if ctx.audit is None or event.get("type") == "pull.progress":
            return
        await ctx.audit.record_event(event)

    ctx.audit_sink = _audit_sink


async def _boot_slot_manager(app: FastAPI, ctx: BootState) -> None:
    """Phase — event bus + stable-id identity/port authority + SlotManager.

    The event bus is constructed first so the SlotManager can side-channel
    every transition through it (the footer subscribes to /api/events).
    SlotManager is built before the Dispatcher so it can be threaded in.
    """
    ctx.events = EventBus(sink=ctx.audit_sink if ctx.audit is not None else None)
    # rework §11.1/§11.2: wire the stable-id identity bridge + the single port
    # authority into the manager. Best-effort — a DB/init hiccup degrades to the
    # existing name-keyed/TOML-port behaviour rather than blocking boot.
    ctx.identity_store = None
    ctx.port_authority = None
    try:
        from hal0.config.schema import _SLOT_PORT_MAX, _SLOT_PORT_MIN
        from hal0.ports.authority import PortAuthority
        from hal0.slots.identity import SlotIdentityStore

        ctx.identity_store = SlotIdentityStore()
        ctx.port_authority = PortAuthority(
            pool=(_SLOT_PORT_MIN, _SLOT_PORT_MAX),
            reserved={8080: "api"},
        )
        with contextlib.suppress(Exception):
            ctx.port_authority.reserve(8080, label="api")
    except Exception as _exc:  # pragma: no cover - defensive boot guard
        log.warning("slot.identity_store_init_failed", extra={"error": str(_exc)})
        ctx.identity_store = None
        ctx.port_authority = None
    ctx.slot_manager = SlotManager(
        event_bus=ctx.events,
        upstreams_registry=ctx.upstreams,
        identity_store=ctx.identity_store,
        port_authority=ctx.port_authority,
        preload_evict_enabled=ctx.hal0_config.slots.preload_evict_enabled,
        preload_evict_headroom_mb=ctx.hal0_config.slots.preload_evict_headroom_mb,
        fabric_clock_guard=ctx.hal0_config.slots.fabric_clock_guard,
        port_dnat_auto_repair=ctx.hal0_config.slots.port_dnat_auto_repair,
    )


#: Seconds between background Hermes upstream reconciles. The boot reconcile
#: can run while ``hermes-gateway.service`` is still starting; the periodic
#: re-run picks up profiles added, removed or re-keyed since.
HERMES_RECONCILE_INTERVAL_S: float = 120


async def _boot_hermes_upstreams(app: FastAPI, ctx: BootState) -> None:
    """Phase — mirror Hermes gateway profiles into the upstream registry (non-fatal).

    The key sweep runs first (inside ``sync_hermes_upstreams``), so every
    hal0-api start (and so every ``hal0 update``, which restarts hal0-api)
    delivers the profiles' API-server keys.
    """
    from hal0.agents.hermes_upstreams import sync_hermes_upstreams

    try:
        report = await sync_hermes_upstreams(
            ctx.upstreams, model_cache=getattr(ctx, "upstream_models", None)
        )
    except Exception as exc:
        log.warning("api.boot.hermes_upstreams_failed", error=str(exc))
        return
    if report.get("keys_written"):
        log.info("api.boot.hermes_profile_keys", written=report["keys_written"])
    log.info(
        "api.boot.hermes_upstreams",
        registered=len(report.get("registered", [])),
        removed=len(report.get("removed", [])),
    )


async def _boot_openwebui_bridge_client(app: FastAPI, ctx: BootState) -> None:
    """Phase — mint the ``openwebui`` bridge client and render its MCP block, once.

    Non-fatal and fire-and-forget: the reconcile runs on a worker thread and is a
    no-op while the bridge is off, the Open WebUI unit is not installed, or the
    client exists and the rendered env is unchanged. Runs after ``bridge_store`` so
    the singleton it mints through is open.
    """
    from hal0.components.openwebui_arm import reconcile_openwebui_env_at_boot

    app.state.openwebui_bridge_task = asyncio.create_task(
        asyncio.to_thread(reconcile_openwebui_env_at_boot)
    )


async def _boot_bridge_store(app: FastAPI, ctx: BootState) -> None:
    """Phase — record ``[bridge].enabled`` and open the bridge's client store (ADR-0043).

    Non-fatal. Records ``enabled`` on the auth module first
    (:func:`hal0.api.auth.set_bridge_enabled`), the one place the gate and the
    ``/api/bridge/*`` routes read it, so it is the value this process booted
    with until the next restart. Publishes ``app.state.bridge_store``: the same
    process-wide instance the auth middleware verifies keys against
    (:func:`hal0.api.auth.bridge_store`), so a row a route writes is honoured
    on the next request.

    Enabled, the store is created if needed and migrated. Disabled, no bridge
    key verifies and ``bridge.db`` is never created; a file that already exists
    is still opened, so the operator can list and revoke clients while the
    bridge is off. ``app.state.bridge_store`` is ``None`` when the bridge is off
    and there is no file, or when ``bridge.db`` cannot be opened: the routes
    then answer 503 ``bridge.store_unavailable`` (or an empty list while off)
    and bridge keys do not verify, but the rest of hal0 boots.
    """
    from hal0.api import auth as auth_module
    from hal0.config import paths

    def _open() -> BridgeStore:
        store = auth_module.bridge_store()
        # Idempotent; also recreates a file that went away after the lazy open
        # the singleton caches (the singleton is keyed on the path alone).
        store.open()
        return store

    app.state.bridge_store = None
    # The config phase always sets hal0_config (a default one if hal0.toml is
    # unreadable); a boot that skipped it gets the shipped default, on.
    config = ctx.hal0_config
    enabled = True if config is None else bool(config.bridge.enabled)
    auth_module.set_bridge_enabled(enabled)
    try:
        if not enabled:
            present = await asyncio.to_thread(paths.bridge_db().exists)
            log.info("api.boot.bridge_disabled", store_present=present)
            if not present:
                return
        app.state.bridge_store = await asyncio.to_thread(_open)
    except Exception as exc:
        log.warning("hal0.bridge.store_unavailable", error=f"{type(exc).__name__}: {exc}")


#: Seconds between the agent bridge's retention passes (ADR-0043 decision 9).
BRIDGE_MAINTENANCE_INTERVAL_S: float = 3600

#: Longest the bridge boot phase waits for ``BridgeService.reattach`` before it
#: lets the rest of boot go ahead. Reattach asks Hermes about each live run (a
#: call with a 600 s read timeout), so a Hermes that accepts connections and never
#: answers must not hold hal0-api's start; the reattach carries on in the background.
BRIDGE_REATTACH_WAIT_S: float = 20.0


def _make_bridge_gateway() -> HermesGateway:
    """The Hermes client the bridge boot phase hands the service (tests swap this).

    Imported here, not at module level: ``hal0.api`` must pull in no Hermes
    module (golden path #15, ADR-0043).
    """
    from hal0.agents import hermes_api
    from hal0.bridge.hermes_client import HermesGateway

    return HermesGateway(home=hermes_api.hermes_home(), environ=os.environ)


def _live_bridge_config(boot: BridgeConfig) -> Callable[[], BridgeConfig]:
    """A callable returning ``[bridge]`` as ``hal0.toml`` has it now (ADR-0043 decision 6).

    Limits (concurrency, retention, the clarify timeout) apply to the next
    request or pass without a restart. ``enabled`` stays what it was at boot,
    like the mount and the routes; a ``hal0.toml`` that cannot be read keeps the
    boot values instead of failing the call.
    """

    def current() -> BridgeConfig:
        try:
            live = load_hal0_config().bridge
        except Exception as exc:
            log.warning("hal0.bridge.config_unreadable", error=f"{type(exc).__name__}: {exc}")
            return boot
        return live.model_copy(update={"enabled": boot.enabled})

    return current


async def _bridge_maintenance_loop(
    store: BridgeStore,
    config: Callable[[], BridgeConfig],
    *,
    interval_s: float = BRIDGE_MAINTENANCE_INTERVAL_S,
) -> None:
    """Delete bridge runs older than ``[bridge].run_retention_days``, every ``interval_s``.

    The first pass runs at once (hal0-api restarts often, an hour's wait would
    skip it); the retention is read fresh each pass. A failed pass is logged and
    the loop goes on; it ends only when cancelled.
    """
    while True:
        try:
            days = config().run_retention_days
            pruned = await asyncio.to_thread(store.prune_runs, time.time() - days * 86400)
            if pruned:
                log.info("hal0.bridge.runs_pruned", runs=pruned, retention_days=days)
        except Exception as exc:
            log.warning("hal0.bridge.maintenance_failed", error=f"{type(exc).__name__}: {exc}")
        await asyncio.sleep(interval_s)


async def _nothing_to_stop() -> None:
    """The shutdown step of a phase that started nothing."""


async def _boot_bridge(app: FastAPI, ctx: BootState) -> None:
    """Phase — build the agent bridge's run service and resume live runs (non-fatal; ADR-0043).

    Publishes ``app.state.bridge_service`` for the ``/api/bridge/runs*`` routes
    and the ``hal0-agents`` tools: a :class:`BridgeService` over the bridge store,
    the Hermes gateway, the approval inbox and the event bus. Every run the
    ledger still holds as live is followed again (:meth:`BridgeService.reattach`),
    and an hourly pass deletes runs past ``[bridge].run_retention_days``.
    ``None`` when the bridge is disabled, when the store did not open, or when
    any of this fails: the routes then answer 503 ``bridge.unavailable`` and the
    rest of hal0 boots.
    """
    app.state.bridge_service = None
    ctx.stop_bridge = _nothing_to_stop
    store: BridgeStore | None = getattr(app.state, "bridge_store", None)
    if store is None:  # disabled, or bridge.db did not open (_boot_bridge_store says which)
        return
    # Imported here: the service pulls in the Hermes client, and hal0.api must not (gp15).
    from hal0.bridge.service import BridgeService

    service: BridgeService | None = None
    try:
        boot_config = ctx.hal0_config.bridge
        if not boot_config.enabled:
            return
        config = _live_bridge_config(boot_config)
        service = BridgeService(
            store=store,
            gateway=_make_bridge_gateway(),
            config=config,
            approval_queue=app.state.approval_queue,
            events=ctx.events,  # app.state.events is published by a later phase
            memory_dispatcher=getattr(app.state, "memory_dispatcher", None),
        )
        reattach = asyncio.create_task(service.reattach(), name="bridge-reattach")
        done, _pending = await asyncio.wait({reattach}, timeout=BRIDGE_REATTACH_WAIT_S)
        if reattach in done:
            log.info("api.boot.bridge_reattached", runs=reattach.result())
        else:
            log.warning("hal0.bridge.reattach_slow", wait_s=BRIDGE_REATTACH_WAIT_S)
            ctx.bridge_reattach_task = reattach
            reattach.add_done_callback(_log_bridge_reattach)
    except Exception as exc:
        log.warning("hal0.bridge.boot_failed", error=f"{type(exc).__name__}: {exc}")
        if service is not None:
            with contextlib.suppress(Exception):
                await service.close()
        return
    built: BridgeService = service
    app.state.bridge_service = built
    ctx.bridge_maintenance_task = asyncio.create_task(
        _bridge_maintenance_loop(store, config), name="bridge-maintenance"
    )

    async def _stop_bridge() -> None:
        for task in (ctx.bridge_maintenance_task, ctx.bridge_reattach_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        await built.close()

    ctx.stop_bridge = _stop_bridge


def _log_bridge_reattach(task: asyncio.Task[int]) -> None:
    """Report how a reattach that outlived the boot wait ended."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.warning("hal0.bridge.reattach_failed", error=f"{type(error).__name__}: {error}")
    else:
        log.info("api.boot.bridge_reattached", runs=task.result())


async def _hermes_reconcile_loop(registry: Any, model_cache: Any = None) -> None:
    """Re-run the Hermes key sweep + reconcile every ``HERMES_RECONCILE_INTERVAL_S``.

    A profile created while hal0-api runs gets its key and its upstream on the
    next pass. Errors are logged and the loop keeps going; it ends only when
    cancelled.
    """
    from hal0.agents import hermes_upstreams

    while True:
        await asyncio.sleep(HERMES_RECONCILE_INTERVAL_S)
        try:
            await hermes_upstreams.sync_hermes_upstreams(registry, model_cache=model_cache)
        except Exception as exc:
            log.warning("api.hermes_upstreams.periodic_reconcile_failed", error=str(exc))


def _start_hermes_reconcile_task(ctx: BootState) -> None:
    """Start the periodic Hermes reconcile; its stop callback goes on ``ctx``."""
    ctx.hermes_reconcile_task = asyncio.create_task(
        _hermes_reconcile_loop(ctx.upstreams, getattr(ctx, "upstream_models", None))
    )

    async def _stop_hermes_reconcile_task() -> None:
        if ctx.hermes_reconcile_task is not None:
            ctx.hermes_reconcile_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.hermes_reconcile_task

    ctx.stop_hermes_reconcile_task = _stop_hermes_reconcile_task


async def _boot_dispatcher(app: FastAPI, ctx: BootState) -> None:
    """Phase — Dispatcher wired to the shared model cache + slot manager."""
    ctx.dispatcher = Dispatcher(
        upstream_registry=ctx.upstreams,
        model_registry=ctx.model_registry,
        prefetch_timeout_s=ctx.hal0_config.dispatcher.prefetch_timeout_s,
        direct_read_timeout_s=ctx.hal0_config.dispatcher.direct_read_timeout_s,
        stream_total_timeout_s=ctx.hal0_config.dispatcher.stream_total_timeout_s,
        stream_idle_timeout_s=ctx.hal0_config.dispatcher.stream_idle_timeout_s,
        prefetch_parallel_cap=ctx.hal0_config.dispatcher.prefetch_parallel_cap,
        admission_wait_timeout_s=ctx.hal0_config.dispatcher.admission_wait_timeout_s,
        cached_models=lambda name: ctx.model_cache.get(name, []),
        fetch_models=ctx.fetch_and_cache,
        slot_manager=ctx.slot_manager,
    )


async def _start_model_cache_refresher(ctx: BootState) -> None:
    """Start the READY-event model-cache refresher and wait until it listens.

    Started before any slot reconciliation (#2442): startup reconcile can
    adopt a slot into WARMING, and its promotion poll fires the READY
    ``slot.state`` event this listener keys on. Started any later, a
    promotion landing during boot would never refresh the model cache, and
    ``hal0/<name>`` would keep falling back to the anchor. The stop
    callback is registered with the lifespan's AsyncExitStack.
    """
    ctx.refresh_task = asyncio.create_task(
        _refresh_model_cache_on_ready(
            ctx.events, ctx.upstreams, ctx.slot_manager, ctx.fetch_and_cache, ctx.model_cache
        )
    )

    async def _stop_refresh_task() -> None:
        ctx.refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ctx.refresh_task

    ctx.stop_refresh_task = _stop_refresh_task
    # One loop turn lets the task enter ``event_bus.subscribe()`` and park on
    # its queue, so events emitted from here on are delivered.
    await asyncio.sleep(0)


async def _boot_slot_reconcile(app: FastAPI, ctx: BootState) -> None:
    """Phase — one-shot slot reconciliation passes + idle-monitor start.

    ORDERING: ``_start_model_cache_refresher`` (#2442) →
    ``check_outstanding_migrations`` (#1960, safety net) →
    ``retire_model_type_tags`` → ``reconcile_unconfigured_slots`` →
    ``reconcile_npu_trio_slots`` → ``fold_identity`` (folds identity for the
    trio shadows just reconciled) → ``start_idle_monitor``.
    """
    # #2442: listen for READY events before anything can adopt and promote.
    await _start_model_cache_refresher(ctx)
    # #1960 safety net, FIRST of the reconciliation passes: heal a box whose post-activation data
    # migrations (schema, slot-TOML relabels, registry cleanup) never ran —
    # either because it upgraded before this fix existed, or because
    # Updater.commit()'s post-swap migration subprocess itself failed (see
    # that function's docstring). Every pass check_outstanding_migrations
    # runs is a documented idempotent "stale? fix it : no-op" sweep, so a
    # converged box pays for one hal0.toml read plus five near-instant
    # no-ops. Runs before every pass below because those passes read slot
    # TOMLs / registry rows this can rewrite. Never raises — see its own
    # docstring — so no try/except is needed here, but exceptions are boxed
    # anyway (defensive-in-depth, matching every neighbouring pass in this
    # phase) in case the import itself fails.
    try:
        from hal0.updater.updater import check_outstanding_migrations

        check_outstanding_migrations()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("slot.outstanding_migrations_check_failed", error=str(exc))

    # One-shot: fold retired behaviour tags (mtp/vision → typed fields) and
    # strip the curated "type" chips' tags from registry rows — nothing
    # routes on Model.tags any more (see hal0.registry.tag_retirement).
    try:
        from hal0.registry.tag_retirement import retire_model_type_tags

        retired = retire_model_type_tags(ctx.model_registry)
        if retired:
            log.info("registry.type_tags_retired_sweep", models=retired)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("registry.type_tags_retirement_failed", error=str(exc))

    # One-shot reconciliation: clear pre-fix stuck ERROR on slots whose
    # only problem was an empty model.default. After fix(slots): empty
    # default is OFFLINE+CTA, not ERROR; this pass migrates existing
    # state.json snapshots forward so the dashboard doesn't render red
    # until the operator clicks each slot.
    await ctx.slot_manager.reconcile_unconfigured_slots()

    # Reconcile the FLM-trio shadow slots (flm-stt / flm-embed) to canon:
    # normalize device/profile/port/served_by/type, and seed any missing shadow so the slots page + trio
    # dispatch are coherent on fresh installs and after upgrades. No-op when
    # there is no container NPU anchor; best-effort so it never blocks startup.
    try:
        await ctx.slot_manager.reconcile_npu_trio_slots()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("slot.reconcile_trio_failed", error=str(exc))

    # rework §11.1/§11.2 boot fold: ensure a stable-id ``slot`` row + a seeded
    # ``port_claim`` for every configured slot (incl. the trio shadows just
    # reconciled above). Idempotent + additive — no artefact/unit rename. No-op
    # when the identity store isn't wired. Best-effort so it never blocks boot.
    try:
        await ctx.slot_manager.fold_identity()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("slot.identity_fold_failed", error=str(exc))

    # Idle monitor — demotes READY → IDLE after the configured timeout
    # (so the dashboard distinguishes "warm but quiet" from "warm and
    # actively serving") AND hard-evicts slots idle past their TTL to free
    # host RAM (#902).  The global default evict TTL comes from
    # slots.idle_timeout_s; per-slot TOML idle_timeout_s overrides it and
    # idle_timeout_s = 0 pins a slot.  Defaults to 300s for tests.
    await ctx.slot_manager.start_idle_monitor(
        evict_after_s=ctx.hal0_config.slots.idle_timeout_s,
        evict_pressure_mb=ctx.hal0_config.slots.evict_pressure_mb,
    )


async def _boot_model_priming(app: FastAPI, ctx: BootState) -> None:
    """Phase — prime composite catalogue, seed multiplex tags, restore upstreams."""
    # Prime the direct-read composite model catalogue (``model_cache["hal0"]``)
    # so /v1/models and the dashboard's synthetic ``hal0`` tile can read it
    # synchronously immediately after startup. Explicit upstreams.toml
    # entries (hydrated above) win — priming skips when the ``hal0`` name
    # is already taken by a real upstream.
    try:
        await _prime_hal0_composite_cache(ctx.upstreams, ctx.slot_manager, ctx.model_cache)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("upstream.hal0_prime_failed", error=str(exc))
    await _seed_multiplex_models(ctx.upstreams, ctx.slot_manager, ctx.model_cache)

    # #732: re-register per-slot remote upstreams for containers that
    # survived the api restart (the registry is in-memory; the containers
    # are not). Prime each restored upstream's model cache so dispatch
    # routes immediately — no operator unload+load sweep.
    try:
        restored_slots = await ctx.slot_manager.reconcile_container_upstreams()
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("container.upstream_reconcile_failed", error=str(exc))
        restored_slots = []
    for restored_name in restored_slots:
        restored_upstream = ctx.upstreams.get(restored_name)
        if restored_upstream is None:
            continue
        try:
            await ctx.fetch_and_cache(restored_upstream)
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("upstream.reconcile_prime_failed", slot=restored_name, error=str(exc))


async def _boot_pull_registry(app: FastAPI, ctx: BootState) -> None:
    """Phase — publish core registries + pull-job registries, sweep, auto-resume.

    ORDERING INVARIANT: the registries + pull dicts are published to
    ``app.state`` BEFORE ``_auto_resume_interrupted_pulls(app)`` (which reads
    ``app.state.model_registry`` / ``model_pull_jobs`` / ``model_pull_tasks``),
    and ``app.state.events`` is deliberately NOT published until the next
    phase — auto-resume reads ``getattr(app.state, "events", None)`` and MUST
    observe ``None`` here (resumed pulls emit no events), matching the
    original monolithic order.
    """
    from hal0.hardware import HardwareStats

    ctx.hardware_stats = HardwareStats()
    app.state.upstreams = ctx.upstreams
    app.state.model_registry = ctx.model_registry
    app.state.hal0_config = ctx.hal0_config
    app.state.hardware_probe = ctx.hardware_probe
    app.state.hardware_stats = ctx.hardware_stats
    # Model-pull job registry — keyed by model_id, value is the
    # ``PullJob`` dataclass holding live progress + cancel flags. SSE
    # and status routes snapshot ``as_dict()`` rather than hold the
    # dataclass across event-loop ticks.
    app.state.model_pull_jobs = ctx.model_pull_jobs
    # Task handles for the SAME keys (issue #1225). A pull is launched as a
    # detached ``asyncio.Task`` (routes.models._schedule_pull_task), not a
    # Starlette BackgroundTask, specifically so its HTTP request can return
    # immediately instead of keeping the connection open for the whole
    # download — this dict is what lets the shutdown path below (
    # _shutdown_pull_jobs) find and cancel any still-running pull.
    app.state.model_pull_tasks = ctx.model_pull_tasks
    # Image-model installs (hal0.comfyui.install): the latest ``PullJob`` per catalog
    # model id and the task running it, so shutdown can cancel an install in flight.
    app.state.image_install_jobs = ctx.image_install_jobs
    app.state.image_install_tasks = ctx.image_install_tasks
    # Serialises an install's check-then-start with a removal in a worker thread
    # (routes.comfyui). Created here, in the running loop, and owned by this app.
    app.state.image_tree_lock = ctx.image_tree_lock
    # Runner-image catalogue store + its own pull-job/task dicts, same
    # shape as the model-pull pair above but keyed by GHCR repo path
    # (feat/runner-image-catalogue).
    app.state.runner_image_registry = ctx.runner_image_registry
    app.state.runner_image_pull_jobs = ctx.runner_image_pull_jobs
    app.state.runner_image_pull_tasks = ctx.runner_image_pull_tasks
    # Flipped at the START of shutdown (see the lifespan finally block) so
    # long-lived generators (the pull SSE stream) can notice a restart is in
    # progress and close promptly instead of blocking uvicorn's connection
    # drain indefinitely.
    ctx.shutting_down = asyncio.Event()
    app.state.shutting_down = ctx.shutting_down
    # Reap orphaned *.part staging files left by a SIGKILL/OOM mid-pull
    # (MR-9). Age-gated so an in-flight pull from another worker is never
    # touched; housekeeping must never block startup.
    try:
        from hal0.registry.pull import sweep_orphaned_partials

        sweep_orphaned_partials()
    except Exception as exc:  # housekeeping must never block startup
        log.warning("model.partial_sweep_startup_failed", error=str(exc))
    # Reap stale terminal pull-job snapshots left by deleted / failed /
    # cancelled pulls or older builds (#MR-8). Best-effort — a broken sweep
    # must never block startup.
    try:
        from hal0.registry.pull import sweep_pull_jobs

        reaped = sweep_pull_jobs()
        if reaped:
            log.info("model.pull_jobs_swept", count=reaped)
    except Exception as exc:
        log.warning("model.pull_jobs_sweep_failed", error=str(exc))
    # Auto-resume any pull left mid-flight by a prior hal0-api process that
    # died without a clean shutdown (issue #1225) — e.g. an older build (pre
    # this fix) that got SIGKILLed by systemd, or a hard crash. Best-effort:
    # only resumes plain HF pulls whose registry row still carries hf_repo +
    # hf_filename; anything else is left for the operator to re-POST.
    try:
        _auto_resume_interrupted_pulls(app)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("model.pull_auto_resume_failed", error=str(exc))
    # Container image-pull job registry — keyed by slot name, value is a
    # dict with keys: state (pulling|completed|failed), layer, total_layers,
    # error, and a threading.Event for SSE fan-out.
    app.state.slot_pull_jobs = ctx.slot_pull_jobs


async def _boot_publish_runtime(app: FastAPI, ctx: BootState) -> None:
    """Phase — publish the event bus, audit, board client + core runtime handles.

    ``app.state.events`` is published HERE (after auto-resume in the pull-
    registry phase), and the ``system.restart`` event is emitted once the bus
    is live.
    """
    # Dashboard footer event bus. Constructed earlier (so SlotManager could
    # be wired with the same instance); published on app.state here so
    # request handlers can reach it via ``request.app.state.events``.
    app.state.events = ctx.events
    # Durable audit/activity store + a per-process epoch so the ActivityLog
    # can detect a restart and reset its cursor (events ids restart at 1).
    app.state.audit = ctx.audit
    app.state.audit_epoch = ctx.audit_epoch
    # Operator Board: thin audited proxy client to the Hermes kanban plugin
    # (loopback :9119). Constructed once per process; the board router funnels
    # every /api/board/* call through it. from_env() resolves the dashboard
    # base URL (HERMES_DASHBOARD_BASE_URL, loopback default); the session
    # bearer is re-read per request from the shim's token file.
    from hal0.board import HermesKanbanClient

    ctx.hermes_kanban = HermesKanbanClient.from_env()
    app.state.hermes_kanban = ctx.hermes_kanban
    await ctx.events.emit(
        "system.restart",
        "info",
        "system",
        f"hal0 {__version__} starting",
        data={"version": __version__},
    )
    # /api/upstreams hands the dashboard the cached model list so the
    # "models advertised" column reflects live state without an extra
    # round trip per upstream. ``upstream_models`` is the same object as
    # ``model_cache`` so live updates propagate.
    ctx.upstream_models = ctx.model_cache
    app.state.upstream_models = ctx.upstream_models
    app.state.dispatcher = ctx.dispatcher
    app.state.slot_manager = ctx.slot_manager
    app.state.model_cache = ctx.model_cache
    # The memory engine picker warms cold remote buckets through the same
    # fetch-and-merge path the dispatcher's prefetch uses (#2926 follow-up).
    app.state.fetch_and_cache = ctx.fetch_and_cache


async def _boot_seeds(app: FastAPI, ctx: BootState) -> None:
    """Phase — idempotent persona + static-slot fresh-install seeds.

    RELOCATE(brain-lane): folds in two of the five relocated
    hermes_provision install steps — both are local-FS-only, no memory
    call, so they belong here beside the pre-existing seed calls rather
    than in the memory-dependent terminal ``_boot_brain_lane`` phase:

    - ``persona_seed`` — DEDUPED, not re-added. This phase already called
      ``seed_default_personas`` below before persona_seed existed as an
      install step at all; that call IS this relocation for personas — the standalone
      ``hermes_provision._phase_persona_seed`` function is kept only for
      its own direct-call unit coverage (its wider agent_id/overwrite
      handling collapses to the same defaults this call already used).
    - ``brain_profile_mcp_wire`` — genuinely new here (see below).
    """
    # Agent personas — idempotently seed any missing defaults (hermes /
    # coder / hal0-brain). The dashboard's agent-chat slide-out embodies the
    # hal0-brain profile (routes/board_chat), so a box updated from a release
    # that predates a seed must still grow its editable TOML: this seed
    # is the only hook every install path (update, editable/dev, fresh)
    # shares, now that RELOCATE(brain-lane) retired the install-time
    # persona_seed step entirely (see hermes_provision.py). Existing files
    # are never touched (overwrite=False) — there is no boot-time
    # equivalent of `hal0 agent install hermes --repair`'s forced reset;
    # an operator who needs a hard reset removes the persona TOML(s) and
    # restarts hal0-api, or re-runs `--repair` (still installed, just no
    # longer touching personas). The store is personas.personas_root(), under
    # paths.var_lib(), so HAL0_HOME installs (tests, dev boxes) seed under their
    # own tree instead of the host's /var/lib/hal0.
    #
    # Files hal0 reads as configuration live in a path hal0 owns: the store is
    # /var/lib/hal0/personas, and the files a box kept in HERMES_HOME/personas
    # are copied there first (migrate_out_of_agent_home, as hal0), so the
    # seeder sees them and only fills in what is missing.
    try:
        from hal0.agents.hermes_provision import mark_home_managed_if_owned
        from hal0.agents.personas import migrate_out_of_agent_home, seed_default_personas
        from hal0.config import paths as _hal0_paths

        hermes_home = _hal0_paths.var_lib() / ".hermes"
        # Stamp `.hal0-managed` on the agent's home: the agent manager's
        # uninstall gate refuses to remove a home without it.
        claimed = await asyncio.to_thread(mark_home_managed_if_owned, hermes_home)
        if not claimed:
            log.info("personas.startup_seed_foreign_home", home=str(hermes_home))

        # Logs what it copied and what it refused itself.
        await asyncio.to_thread(migrate_out_of_agent_home)
        seeded_personas = await asyncio.to_thread(seed_default_personas)
        if seeded_personas:
            log.info("personas.startup_seed", ids=[p.id for p in seeded_personas])
    except Exception as exc:  # seeding must never block startup
        log.warning("personas.startup_seed_failed", error=str(exc))

    # Static slot seeds (flm/tts/rerank/utility/img/agent/brain) — same
    # fresh-install-only gap as the persona seed above: install.sh's copy
    # loop never re-runs on `hal0 update`, so a box upgrading past a
    # release that added a new seed (e.g. `brain`, the dashboard
    # steward's slot) never grows the file. Copy-if-absent; an existing
    # <name>.toml (operator edit or prior seed) is never touched.
    try:
        from hal0.install.static_seeds import seed_static_slots

        # P3-runtime-db inc3 (seed split-brain fix): thread the identity
        # store's known names in. This phase runs AFTER slot_reconcile+
        # fold_identity, so a slot migrated to id-keying (living at <id>.toml,
        # with NO <name>.toml) is already an identity row here — passing its
        # name lets the seeder skip it instead of re-materialising a stale
        # <name>.toml beside the id-keyed file.
        existing_names = ctx.slot_manager.identity_names()
        seeded_slots = await asyncio.to_thread(seed_static_slots, existing_names=existing_names)
        if seeded_slots:
            log.info("slots.startup_seed", names=seeded_slots)
            # GH #1475: this phase runs AFTER slot_reconcile's fold_identity
            # (see _boot_slot_reconcile), so a slot just seeded above has no
            # identity row for the rest of THIS boot — a name-keyed file
            # sitting beside every other slot's <id>.toml, unregistered
            # until the next restart. That's the exact state #1422 reports
            # as duplicate /api/slots entries. Re-fold (idempotent +
            # additive — no artefact/unit rename, same as the original
            # call) so the freshly-seeded slot(s) get a row immediately.
            try:
                await ctx.slot_manager.fold_identity()
            except Exception as exc:  # pragma: no cover — defensive
                log.warning("slots.startup_seed_refold_failed", error=str(exc))
    except Exception as exc:  # seeding must never block startup
        log.warning("slots.startup_seed_failed", error=str(exc))

    # RELOCATE(brain-lane): brain_profile_mcp_wire — deep-merge hal0's two
    # MCP servers (hal0-admin, hal0-memory) + memory.provider into the
    # hal0-brain hermes profile's config.yaml, reproducibly. Local FS only
    # (reads/writes ~/.hermes/profiles/hal0-brain/config.yaml, no memory
    # call), so it runs here instead of the memory-dependent
    # _boot_brain_lane phase. Skips when the profile config is absent (the
    # upstream hermes binary owns profile creation) or PyYAML is missing;
    # only rewrites when the merged content actually differs, so a
    # correctly configured box is left byte-untouched on every restart.
    try:
        from hal0.agents.hermes_provision import BootstrapState as _BrainWireState
        from hal0.agents.hermes_provision import InstallIO as _BrainWireIO
        from hal0.agents.hermes_provision import _phase_brain_profile_mcp_wire
        from hal0.agents.hermes_provision import _StepCtx as _BrainWireCtx
        from hal0.config import paths as _hal0_paths_wire

        wire_home = _hal0_paths_wire.var_lib() / ".hermes"
        wire_result = await asyncio.to_thread(
            _phase_brain_profile_mcp_wire,
            _BrainWireCtx(state=_BrainWireState(hermes_home=str(wire_home)), io=_BrainWireIO()),
        )
        if wire_result.details.get("wired") and wire_result.details.get("changed"):
            log.info("brain_profile.mcp_wire_startup_seed", path=wire_result.details.get("path"))
        elif str(wire_result.status) == "fail":
            # The terminal is off and the brain profile did not take the gate
            # (#2878): the gateway's side agents in that profile still see the
            # terminal tool. Not cosmetic, so not a warning.
            log.error(
                "brain_profile.mcp_wire_startup_failed",
                path=wire_result.details.get("path"),
                reason=wire_result.reason,
            )
    except Exception as exc:  # seeding must never block startup
        log.warning("brain_profile.mcp_wire_startup_seed_failed", error=str(exc))

    # #3569: the default Hermes profile's hal0 MCP entries carry the identity
    # key that backs their X-hal0-Agent claim. Provisioning writes it; this
    # converges a box upgraded from before the key existed, so its private
    # memory keeps working without a --repair. Local FS only, rewrites only
    # on a difference (the key is derived, so a converged file is untouched).
    try:
        from hal0.agents import hermes_api as _hermes_api_key
        from hal0.agents.hermes_provision import converge_default_profile_agent_key_on_boot

        await asyncio.to_thread(
            converge_default_profile_agent_key_on_boot, _hermes_api_key.hermes_home()
        )
    except Exception as exc:  # must never block startup
        log.warning("hermes.default_profile_agent_key_failed", error=str(exc))

    # #2304: drop Hermes/brain joins for user-installed MCP servers whose
    # record no longer loads (e.g. refused by the TLS gate after an
    # upgrade). sync_exposure otherwise runs only on MCP mutation routes, so
    # the stale entry and its resolved secret headers would stay live.
    # No-op on a converged box. Imported here, not at module scope (GP-15).
    try:
        from hal0.mcp import hermes_join as _hermes_join

        await asyncio.to_thread(_hermes_join.reconcile_stale_joins)
    except Exception as exc:  # must never block startup
        log.warning("mcp.hermes_join.startup_reconcile_failed", error=str(exc))


async def _boot_comfyui_workflows(app: FastAPI, ctx: BootState) -> None:
    """Phase — give hand-installed image models the ComfyUI workflow their install would write.

    A model whose weights were put on disk by hand reports ``complete``, so the install route
    refuses it and nothing else ever provisions its workflow. Best-effort and local-FS only:
    a failure is logged and never blocks the boot.
    """
    try:
        from hal0.comfyui.install import ensure_workflows

        written = await asyncio.to_thread(ensure_workflows)
        if written:
            log.info("comfyui.workflows_provisioned", workflows=written)
    except Exception as exc:
        log.warning("comfyui.workflows_provision_failed", error=str(exc))


async def _boot_capabilities(app: FastAPI, ctx: BootState) -> None:
    """Phase — capability orchestrator overlay (built after slots + registry)."""
    # Capability orchestrator — overlay that maps the dashboard's
    # capability-grouped children (embed/voice/img) onto regular slots.
    # The orchestrator is intentionally constructed AFTER the slot
    # manager + registry are ready so initialize_if_missing() can lift
    # current slot config into capabilities.toml on first boot.
    ctx.capability_orchestrator = CapabilityOrchestrator(
        slot_manager=ctx.slot_manager,
        registry=ctx.model_registry,
    )
    try:
        await ctx.capability_orchestrator.initialize_if_missing()
    except Exception as exc:
        # Never let an overlay seeding failure block API startup — the
        # dashboard can still hit GET /api/capabilities and see empty
        # selections, which is the correct "blank slate" UX.
        log.warning("capabilities.init_failed", error=str(exc))
    app.state.capability_orchestrator = ctx.capability_orchestrator

    # #1974: start the FLM-image probe now, in the background, so NPU is
    # advertised from the first dashboard request rather than the second.
    # Fire-and-forget: starts a daemon thread (no-op without an NPU) and
    # never waits on the seam, so it cannot delay or fail the boot.
    try:
        from hal0.capabilities.catalog import start_flm_image_probe

        start_flm_image_probe()
    except Exception as exc:
        log.warning("capabilities.flm_image_probe_start_failed", error=str(exc))


async def _boot_metrics_state(app: FastAPI, ctx: BootState) -> None:
    """Phase — per-slot metric registries + the SQLite MetricsService."""
    # Tracks the most recent model id sent to each upstream so the
    # dashboard's synthetic slot reflects current usage instead of the
    # first-non-alias from the catalog. Populated by v1 routes after
    # dispatch resolves.
    app.state.last_used_model = ctx.last_used_model
    # Per-slot rolling window of (monotonic_ts, tokens_in_chunk) tuples
    # measured on the streaming forward path. Keyed by the dispatcher's
    # `call.upstream_name` (a slot name for local slots, an upstream id
    # for remote providers) so /api/slots/metrics can attribute current
    # tok/s to the right SlotCard. A defaultdict so any new slot name
    # picks up its own bounded deque without route-side bookkeeping.
    import collections

    def _new_tps_deque() -> collections.deque[tuple[float, int]]:
        return collections.deque(maxlen=4096)

    ctx.tps_events = collections.defaultdict(_new_tps_deque)
    app.state.tps_events = ctx.tps_events

    def _new_ttft_deque() -> collections.deque[tuple[float, float]]:
        return collections.deque(maxlen=128)

    ctx.ttft_events = collections.defaultdict(_new_ttft_deque)
    app.state.ttft_events = ctx.ttft_events

    # Per-slot (monotonic_ts, draft_n, accepted_n) from proxied completions'
    # llama-server ``timings`` — feeds metrics.spec.live_acceptance.
    def _new_spec_deque() -> collections.deque[tuple[float, int, int]]:
        return collections.deque(maxlen=1024)

    ctx.spec_events = collections.defaultdict(_new_spec_deque)
    app.state.spec_events = ctx.spec_events

    # FLM / NPU per-slot metrics — updated by v1._record_nonstreaming_throughput
    # when the upstream (FLM container) returns decoding_speed_tps and
    # kv_token_occupancy_rate_percentage in the usage block.
    app.state.slot_throughput = ctx.slot_throughput
    app.state.slot_kv_occupancy = ctx.slot_kv_occupancy
    app.state.slot_request_count = ctx.slot_request_count
    app.state.slot_last_used = ctx.slot_last_used

    # OBS-1 (§13): the SQLite metrics core. Does NOT replace the deques
    # above -- those keep feeding /api/stats/throughput/history and
    # /api/slots/metrics unchanged -- it observes the same v1 request seam
    # a second time and persists an exact request_metric row, plus runs
    # the T2 per-slot sampler as a background task. Construction never
    # touches the filesystem; ``start()`` (inside the AsyncExitStack below)
    # applies the 001/002 migrations and launches the background tasks.
    # ``[metrics].enabled = false`` (or HAL0_METRICS_ENABLED=0) makes every
    # background task a no-op — never blocks startup either way.
    from hal0.metrics.service import MetricsService

    ctx.metrics_service = MetricsService(slot_manager=ctx.slot_manager, registry=ctx.model_registry)
    app.state.metrics_service = ctx.metrics_service
    ctx.metrics_seam = ctx.metrics_service.seam
    app.state.metrics_seam = ctx.metrics_seam


async def _memory_reprobe_loop(
    provider: Any, interval_s: float, *, max_replay_attempts: int = 20
) -> None:
    """Poll a boot-degraded memory provider until the durable engine answers.

    Armed by ``_boot_background_tasks`` only when ``create_app`` wrapped a
    degraded boot result in ``SelfHealingMemoryProvider`` (#1613). ``try_heal``
    is synchronous, probe-bounded I/O, so it runs off-loop via ``to_thread``.

    After the swap, drain the provider's heal hooks (#1897) — the writes hal0-api
    made through the volatile fallback during the degrade window are gone from
    the engine that just came up, and the phases that issued them registered a
    replay. Draining here, on the loop, is what makes those writes durable
    without waiting for the next hal0-api restart.

    A drain that reports failure keeps its hooks armed, so the loop keeps
    ticking and retries — up to ``max_replay_attempts``, after which it gives
    up loudly rather than retrying forever. Only a replay that was actually
    TRIED spends the budget: a drain whose armed hooks were all still waiting
    on their arming boot phase (``last_drain_attempted`` False) is free, so a
    short ``HAL0_MEMORY_REPROBE_INTERVAL_S`` cannot exhaust the cap before
    the brain lane finishes and hands its replay over (#1912 review). A tick
    while the memory write gate is set runs no hook and is free too: every
    replayed write would be refused until ``hal0 memory embedder switch``
    lifts it (#3518).
    """
    from hal0.memory import write_gate

    attempts = 0
    paused_noted = False
    while True:
        await asyncio.sleep(interval_s)
        if not await asyncio.to_thread(provider.try_heal):
            continue
        run_hooks = getattr(provider, "run_heal_hooks", None)
        if run_hooks is not None and write_gate.read_gate() is not None:
            # Memory writes are paused (``hal0 memory embedder switch``): the
            # engine can be back at its normal address a moment before the
            # gate lifts, and a replay now would only be refused. Wait for
            # the gate without spending the retry budget, however long it
            # stays (a run that needs ``--resume`` keeps it set).
            if not paused_noted:
                log.info(
                    "hal0.memory.heal_replay_waiting_for_write_gate",
                    detail="memory writes are paused; the boot-write replay runs once "
                    "they are allowed again",
                )
                paused_noted = True
            continue
        if run_hooks is None or await run_hooks():
            return
        if not getattr(provider, "last_drain_attempted", True):
            # Every armed replay is still waiting on its boot lane — nothing
            # was tried, so this tick does not count against the budget.
            continue
        attempts += 1
        if attempts >= max_replay_attempts:
            log.error(
                "hal0.memory.heal_replay_abandoned",
                attempts=attempts,
                detail="post-heal replay of degraded-window writes kept failing — "
                "restart hal0-api to re-run the boot writes against the durable engine",
            )
            return
        log.warning("hal0.memory.heal_replay_retry", attempt=attempts)


def _omni_router_http_client() -> httpx.AsyncClient:
    """The OmniRouter's own client, decoupled from the dispatcher's pool.

    It re-enters hal0's ``/v1`` on ``HAL0_SELF_BASE_URL`` (loopback by
    default) with the caller's prompt in the body. :func:`hal0.http_client.
    async_client` keeps that loopback hop off ``HTTP(S)_PROXY`` /
    ``ALL_PROXY`` while any remote target keeps the proxy environment
    (#2585).
    """
    from hal0.http_client import async_client

    return async_client(
        timeout=httpx.Timeout(connect=5.0, read=300.0, write=10.0, pool=5.0),
        follow_redirects=False,
    )


async def _boot_background_tasks(app: FastAPI, ctx: BootState) -> None:
    """Phase — MCP session managers + refresh / GPU-arbiter loops + omni & NPU routers.

    The MCP session managers, refresh task and GPU-arbiter idle loop are set up
    here; their stop callbacks live on ``ctx`` so the orchestrator's
    AsyncExitStack can register them for shutdown.
    """
    log.info(
        "hal0.api.upstreams_loaded",
        count=len(ctx.upstreams.list()),
        names=[u.name for u in ctx.upstreams.list()],
    )

    # Each mounted FastMCP server has a ``StreamableHTTPSessionManager``
    # whose anyio task group must be started inside an async-context
    # before any request can be dispatched. Mounted sub-apps don't get
    # their own lifespans run automatically, so we enter each manager's
    # ``run()`` ctxmgr from the parent lifespan via an AsyncExitStack.
    # Without this every /mcp/* request fails with
    # ``Task group is not initialized``.
    ctx.managers = getattr(app.state, "mcp_session_managers", []) or []

    # The READY-event model-cache refresher is started earlier, at the top of
    # ``_boot_slot_reconcile`` (see ``_start_model_cache_refresher``), so a
    # slot promoted during boot is not missed (#2442). Its stop callback is
    # still registered with the AsyncExitStack in ``lifespan``.

    # GpuArbiter restore loop: hands the GPU back to the LLM slots
    # ``_RESTORE_GRACE_S`` after the last render, when ComfyUI's queue is empty
    # (an LLM request does it sooner through ``make_room_for_llm``).
    # Mirrors the refresh_task pattern above: created at startup, cancelled +
    # awaited on shutdown via the AsyncExitStack. Guarded so an arbiter
    # construction failure never blocks API startup (omni-router precedent).
    gpu_arbiter_idle_task: asyncio.Task[None] | None = None
    try:
        gpu_arbiter_idle_task = asyncio.create_task(ctx.slot_manager.arbiter.run_restore_loop())
        log.info("gpu_arbiter.restore_loop_started")
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("gpu_arbiter.restore_loop_start_failed", error=str(exc))
    ctx.gpu_arbiter_idle_task = gpu_arbiter_idle_task
    app.state.gpu_arbiter_idle_task = ctx.gpu_arbiter_idle_task

    async def _stop_gpu_arbiter_idle_loop() -> None:
        if ctx.gpu_arbiter_idle_task is not None:
            ctx.gpu_arbiter_idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.gpu_arbiter_idle_task

    ctx.stop_gpu_arbiter_idle_loop = _stop_gpu_arbiter_idle_loop

    # Post-start image-drift restart (#2096): one-shot, scheduled (not awaited)
    # so API startup never waits on a container bounce. A running container on
    # a replaced runner image is restarted whichever path installed the release.
    try:
        from hal0.api.routes.updater import post_start_image_drift_restart

        ctx.image_drift_task = asyncio.create_task(
            post_start_image_drift_restart(
                app.state,
                enabled=ctx.hal0_config.updates.auto_restart_image_drift,
            )
        )
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("updater.post_start_image_drift_restart_schedule_failed", error=str(exc))

    async def _stop_image_drift_task() -> None:
        if ctx.image_drift_task is not None:
            ctx.image_drift_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.image_drift_task

    ctx.stop_image_drift_task = _stop_image_drift_task

    # Runner-image catalogue refresh (ADR-0028): one sync per boot, scheduled
    # (not awaited) so startup never waits on the network. Best-effort; the
    # dashboard's Sync button and `hal0 update` sync too.
    # HAL0_RUNNER_CATALOGUE_SYNC=0 turns it off (the unit-test suite does).
    if os.environ.get("HAL0_RUNNER_CATALOGUE_SYNC", "1").strip() not in ("0", "false", "no"):
        app.state.runner_catalogue_sync_task = asyncio.create_task(
            _boot_background_catalogue_sync(app)
        )

    async def _stop_runner_catalogue_sync_task() -> None:
        task = getattr(app.state, "runner_catalogue_sync_task", None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    ctx.stop_runner_catalogue_sync_task = _stop_runner_catalogue_sync_task

    # Memory provider self-heal loop (#1613). Armed only when create_app
    # wrapped a boot-degraded provider in SelfHealingMemoryProvider; polls
    # until the hindsight engine answers a probe, then the shell swaps its
    # delegate in place and the loop exits. The probe is sync + bounded
    # (HAL0_HINDSIGHT_PROBE_TIMEOUT_S), run off-loop via to_thread.
    ctx.memory_reprobe_task = None
    _mem_provider = getattr(app.state, "memory_provider", None)
    if hasattr(_mem_provider, "try_heal"):
        _reprobe_interval = float(os.environ.get("HAL0_MEMORY_REPROBE_INTERVAL_S", "30") or "30")
        ctx.memory_reprobe_task = asyncio.create_task(
            _memory_reprobe_loop(_mem_provider, _reprobe_interval)
        )
        log.info("hal0.memory.reprobe_loop_started", interval_s=_reprobe_interval)
        # #3518: an engine that was not up when install.sh ran never had its
        # default banks seeded. Seed whatever is missing when the engine is
        # swapped in; a bank that already has a retain mission is left alone.
        from hal0.memory import bank_seed

        _mem_provider.add_heal_hook(bank_seed.heal_hook(_mem_provider))

    async def _stop_memory_reprobe_task() -> None:
        if ctx.memory_reprobe_task is not None:
            ctx.memory_reprobe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.memory_reprobe_task

    ctx.stop_memory_reprobe_task = _stop_memory_reprobe_task

    # Knowledge-page refresh policy (ADR-0060): reconciles every page's
    # refresh trigger with [memory.refresh] once the engine answers, again on
    # a memory.refresh.* save, and runs scheduled consolidation. Scheduled,
    # never awaited; a failure to start never blocks the boot.
    try:
        from hal0.memory import refresh_runner

        _runner, ctx.refresh_policy_task = refresh_runner.start_for_app(app)
        if _runner is not None:
            log.info("hal0.memory.refresh_policy_task_started")
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("hal0.memory.refresh_policy_task_start_failed", error=str(exc))
        app.state.refresh_policy_runner = None

    async def _stop_refresh_policy_task() -> None:
        if ctx.refresh_policy_task is not None:
            ctx.refresh_policy_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.refresh_policy_task

    ctx.stop_refresh_policy_task = _stop_refresh_policy_task

    # Memory write watch (#3945): samples write health and retries dead
    # letters once a minute, so neither depends on a dashboard polling
    # /api/status. Scheduled, never awaited; a failure to start never blocks
    # the boot.
    try:
        from hal0.memory import write_watch

        ctx.write_watch_task = write_watch.start_for_app(app)
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("hal0.memory.write_watch_start_failed", error=str(exc))

    async def _stop_write_watch_task() -> None:
        if ctx.write_watch_task is not None:
            ctx.write_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ctx.write_watch_task

    ctx.stop_write_watch_task = _stop_write_watch_task

    # Periodic Hermes upstream reconcile: the boot phase may have probed a
    # gateway that was still starting.
    _start_hermes_reconcile_task(ctx)

    # OmniRouter (PR-16). Client-side OpenAI
    # tool-calling loop. Wired here so the /v1/chat/completions route
    # can pick it up via ``request.app.state.omni_router`` when a
    # request body carries ``omni: true``. The router holds a
    # dedicated httpx client so its lifetime is decoupled from the
    # dispatcher's pool. Chat completions re-enter hal0's own /v1
    # surface (#709) so the full dispatch chain — GpuArbiter
    # image-mode guard, readiness gates, container routing — applies
    # to omni traffic too.
    ctx.omni_router_client = None
    try:
        from hal0.omni_router import OmniRouter

        ctx.omni_router_client = _omni_router_http_client()
        api_base_url = os.environ.get("HAL0_SELF_BASE_URL", "http://127.0.0.1:8080")
        ctx.omni_router = OmniRouter(
            slot_manager=ctx.slot_manager,
            http_client=ctx.omni_router_client,
            api_base_url=api_base_url,
        )
        app.state.omni_router = ctx.omni_router
        log.info("omni_router.attached", base_url=api_base_url)
    except Exception as exc:
        # Never let OmniRouter failure block API startup — the chat
        # route falls back to direct dispatch when ``omni_router`` is
        # absent, which is the same behaviour as the pre-PR-16 baseline.
        log.warning(
            "omni_router.start_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )
        ctx.omni_router = None
        app.state.omni_router = None

    # NPU trio router. The containerized npu
    # slot's single ``flm serve`` process answers chat + STT + embed on
    # one static port; chat routes through the slot upstream like any
    # other slot, while v1.py's STT/embed routes post the two shadow
    # roles straight to the container when they detect an enabled
    # ``flm-stt`` / ``flm-embed`` slot record. Degrades cleanly when the
    # container isn't dispatchable (NpuTrioNotAvailable raised at
    # dispatch time so the user sees a clear envelope).
    try:
        from hal0.dispatcher.npu_trio import NpuTrioRouter

        ctx.npu_trio_router = NpuTrioRouter(slot_manager=ctx.slot_manager)
        app.state.npu_trio_router = ctx.npu_trio_router
        log.info("npu_trio.attached")
    except Exception as exc:
        log.warning(
            "npu_trio.start_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )
        ctx.npu_trio_router = None
        app.state.npu_trio_router = None


# RELOCATE(brain-lane): namespace_register, brain_profile_seed, and
# self_report (hermes_provision.py) used to run once at `hal0 agent install
# hermes` time. They now run on every hal0-api boot instead, via the
# terminal ``_boot_brain_lane`` phase below. All three call out through
# hermes_provision's ``ctx.io.mcp_memory_call`` seam, whose production
# default (``_mcp_memory_call``) POSTs to ``/api/memory/*`` over loopback
# HTTP (http://127.0.0.1:8080) — that only works once uvicorn's socket is
# bound and accepting connections. uvicorn.Server.startup() runs
# ``await self.lifespan.startup()`` BEFORE it creates the listening socket,
# so at every point during lifespan startup (including every boot phase in
# this module) that socket does not exist yet — reusing ``_mcp_memory_call``
# as-is here would always fail with connection-refused, regardless of which
# phase it ran in.
#
# ``_boot_memory_dispatch`` / ``_boot_mcp_memory_call`` below are a drop-in
# substitute for hermes_provision's IO seam that instead reaches the memory
# provider IN-PROCESS — the same seam
# ``hal0.dispatcher.memory_dispatcher.MemoryDispatcher`` uses so the admin
# MCP server's own memory_* tools skip the loopback tax. That dispatcher
# isn't reused directly because it's bound to AMBIENT per-request resolvers
# (Bearer/header derived); there is no HTTP request during boot, so those
# would resolve to "anonymous"/non-private and silently mis-stamp the
# agent identity. Building a fresh ``make_dispatcher(...)`` per call with
# explicit ``agent_id``/``private`` reproduces exactly what the HTTP path's
# ``X-hal0-Agent`` / ``X-hal0-Private`` headers used to do.
async def _boot_memory_dispatch(
    app: FastAPI,
    method: str,
    params: dict[str, Any],
    *,
    agent_id: str,
    private: bool = False,
) -> dict[str, Any]:
    """Boot-time, in-process substitute for ``hermes_provision._mcp_memory_call``.

    Same ``{"ok": bool, "result": ...}`` / ``{"ok": False, "error": ...}``
    envelope the hermes_provision phase bodies already expect, so they need
    no changes to consume this instead of the HTTP-based default.
    """
    if method != "tools/call" or not isinstance(params, dict):
        return {"ok": False, "error": f"unsupported method {method!r}"}
    tool = params.get("name")
    if tool not in ("memory_search", "memory_add", "memory_delete"):
        return {"ok": False, "error": f"unsupported tool {tool!r}"}
    arguments = params.get("arguments") or {}
    memory_provider = getattr(app.state, "memory_provider", None)
    if memory_provider is None:
        # [memory].enabled = false, or provider construction failed in
        # create_app() — same warn-as-OK degradation the HTTP path hits
        # when hal0-memory is unreachable.
        return {"ok": False, "error": "memory provider not configured"}

    from hal0.api.routes.memory import make_add_preflight
    from hal0.mcp.memory import make_dispatcher

    dispatcher = make_dispatcher(
        memory_provider,
        client_id_resolver=lambda: agent_id,
        private_resolver=lambda: private,
        # Boot-time brain-lane publishes are memory_add too (#1930).
        add_preflight=make_add_preflight(app, memory_provider),
    )
    try:
        result = await dispatcher(tool, arguments)
    except Exception as exc:  # pragma: no cover — defensive; make_dispatcher already catches
        return {"ok": False, "error": str(exc)}
    if result.get("status") == "ok":
        return {"ok": True, "result": {k: v for k, v in result.items() if k != "status"}}
    error = result.get("error") or {}
    detail = error.get("detail") or error.get("code") or "memory dispatch failed"
    return {"ok": False, "error": detail}


def _boot_mcp_memory_call(
    app: FastAPI,
    loop: asyncio.AbstractEventLoop,
    method: str,
    params: dict[str, Any],
    *,
    agent_id: str,
    base_url: str = "http://127.0.0.1:8080",
    timeout: float = 5.0,
    private: bool = False,
) -> dict[str, Any]:
    """Sync bridge matching ``InstallIO.mcp_memory_call``'s callable shape.

    The hermes_provision phase bodies (``_phase_namespace_register`` et al.)
    are plain synchronous functions run off the event-loop thread via
    ``asyncio.to_thread`` (see ``_boot_brain_lane``) — required because
    blocking that worker thread on ``future.result()`` below would deadlock
    if it were the loop's own thread. From the worker thread this submits
    :func:`_boot_memory_dispatch` onto the SAME running loop the memory
    provider was constructed on (``run_coroutine_threadsafe``) and blocks
    only the worker thread for the result — never the loop. Bounded so a
    hung memory engine can never block boot indefinitely; ``base_url`` is
    accepted (unused) purely for call-site / signature compatibility with
    ``_mcp_memory_call``.
    """
    del base_url
    coro = _boot_memory_dispatch(app, method, params, agent_id=agent_id, private=private)
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return future.result(timeout=timeout + 5.0)
    except Exception as exc:
        future.cancel()
        return {"ok": False, "error": str(exc)}


class _BrainLaneReplay:
    """Heal hook that re-issues the brain-lane publishes lost while degraded (#1897).

    Armed on the self-healing provider BEFORE the lane's publishes run, so a
    heal that lands mid-lane cannot drain an empty replay and leave the lane
    with nothing to register onto. Until :meth:`finish` hands over the result,
    the hook reports "not done" (``False``) so the drain keeps it armed.

    Each run narrows ``pending`` to the publishes that still did not land, so
    a partially successful retry never repeats one that already succeeded —
    ``_phase_self_report`` has no dedupe, and re-running it would leave one
    extra private self-report per tick.
    """

    def __init__(self, app: FastAPI, ctx: BootState) -> None:
        self._app = app
        self._ctx = ctx
        self.pending: tuple[str, ...] = ()
        self.ready = False

    def finish(self, owed: tuple[str, ...]) -> None:
        """Hand over the publishes the degraded window lost (may be empty)."""
        self.pending = owed
        self.ready = True

    async def __call__(self) -> bool:
        if not self.ready:
            return False
        if not self.pending:
            return True
        self.pending = await _boot_brain_lane(self._app, self._ctx, only=self.pending, replay=True)
        return not self.pending


def _card_fingerprint(card: dict[str, Any]) -> str:
    """SHA-256 of a card's content, without the time it was built at.

    ``registered_at`` is the build time, so it differs on every start; every
    other field (text, tags, roles, the hal0 and Hermes versions) is content.
    """
    import copy
    import hashlib

    content = copy.deepcopy(card)
    hal0_state = (content.get("metadata") or {}).get("hal0_state")
    if isinstance(hal0_state, dict):
        hal0_state.pop("registered_at", None)
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()


def _brain_lane_keys(state: Any) -> dict[str, str]:
    """What each publish would write now, as the value its record entry holds.

    A step whose key matches the record is skipped: the cards by content, the
    self-report once per hal0 and Hermes version. A step whose key cannot be
    built is left out, so it runs as before.
    """
    from hal0.agents import hermes_provision as hp

    builders: dict[str, Callable[[], str]] = {
        "namespace_register": lambda: _card_fingerprint(hp._build_identity_card(state)),
        "brain_profile_seed": lambda: _card_fingerprint(hp._build_brain_identity_card()),
        "self_report": lambda: f"{hp._hal0_version_string()}|{hp._hermes_version_pin()}",
    }
    keys: dict[str, str] = {}
    for name, build in builders.items():
        try:
            keys[name] = build()
        except Exception as exc:  # never block boot on a key
            log.warning("brain_lane.key_failed", step=name, error=str(exc))
    return keys


async def _boot_brain_lane(
    app: FastAPI,
    ctx: BootState,
    *,
    only: tuple[str, ...] | None = None,
    replay: bool = False,
) -> tuple[str, ...]:
    """Phase — RELOCATE(brain-lane): identity-card + self-report memory publishes.

    Runs LAST (after ``background_tasks``, the final named phase before this
    one) so ``app.state``/``ctx.boot_report`` reflect a fully-booted process
    by the time ``self_report`` writes its summary. Reuses hermes_provision's
    ``_phase_namespace_register`` / ``_phase_brain_profile_seed`` /
    ``_phase_self_report`` bodies UNCHANGED via the same ``InstallIO`` /
    ``_StepCtx`` injection seam their tests already use — only
    ``mcp_memory_call`` is swapped for the boot-safe in-process adapter
    above (see its docstring for why the HTTP-loopback default can't be
    reused during lifespan startup). All three are warn-as-OK: memory-layer
    unavailability must never fail boot, matching their install-time posture.

    ``self_report`` originally read ``ctx.output_of("smoke_tests")`` for its
    failure rollup — there is no lifespan analogue to a smoke-test pass, so
    this substitutes a ``{"failures": [<phase name>, ...]}`` shape built
    from ``ctx.boot_report``'s phases that ended in ``status == "error"``.
    This is a DESIGN SUBSTITUTION, not a real smoke test: it reports boot
    *phase* failures (a phase that had to raise), not a functional
    self-test of chat/memory/etc. Flagged here and in the relocation
    handoff notes; a future lane could add a lightweight post-boot
    self-check if a closer smoke_tests equivalent is wanted.

    #1897 — degraded-window replay. On a fresh install this phase always runs
    inside the memory degrade window: the installer starts hal0-api and the
    hindsight daemon in the same pass, so the engine is still cold-starting
    (embedded postgres init + model load) and ``create_app`` handed every
    consumer the volatile in-memory ``PgVectorProvider``. All three publishes
    below are then accepted, warned about ("VOLATILE and will be LOST"), and
    dropped — the durable ``agents`` bank is never created. The #1613 self-heal
    swaps the engine in later but cannot recover writes the engine never saw,
    so the bank stayed missing until an unrelated hal0-api restart happened to
    re-run this phase against a healthy provider. Each publish is therefore run
    with the fallback's volatile-write counter watched: the ones whose writes
    the fallback actually swallowed are armed for replay on the heal path
    (``only=`` re-runs exactly those, ``replay=True`` stops the re-run arming
    another). Re-running a publish is safe — each searches + deletes its prior
    card before rewriting — but is not free of consequence, which is why only
    the lost ones are replayed: a replay of a write that already landed
    durably races the engine's asynchronous retain and can duplicate the card.

    Returns the names of the publishes it ran that did NOT report success —
    empty means everything landed. :class:`_BrainLaneReplay` narrows its retry
    set to exactly that, so a retry never repeats a publish that already
    succeeded (``_phase_self_report`` has no dedupe of its own; repeating it
    would leave a second private self-report per tick).
    """
    import functools

    from hal0.memory import write_gate

    if write_gate.read_gate() is not None:
        # Memory writes are paused (``hal0 memory embedder switch`` or a fold-in):
        # every publish would be refused, so nothing is written and nothing is
        # armed for replay. The record is untouched, so the next start writes
        # whatever is still owed.
        log.info("brain_lane.skipped_writes_paused")
        return ()

    provider = getattr(app.state, "memory_provider", None)
    degraded_on_entry = bool(getattr(provider, "degraded", False))

    # #1897: arm the replay BEFORE the publishes run. The hook reports
    # "not done" until this lane hands it its result, so a heal that lands
    # mid-lane cannot drain-and-drop an empty replay and leave the lane with
    # nothing to register onto afterwards.
    replay_state: _BrainLaneReplay | None = None
    if not replay and degraded_on_entry:
        _add_heal_hook = getattr(provider, "add_heal_hook", None)
        if _add_heal_hook is not None:
            replay_state = _BrainLaneReplay(app, ctx)
            if not _add_heal_hook(replay_state):  # pragma: no cover — heal beat the arm
                replay_state = None

    from hal0.agents.hermes_provision import (
        BootstrapState,
        InstallIO,
        _phase_brain_profile_seed,
        _phase_namespace_register,
        _phase_self_report,
        _StepCtx,
    )

    state = BootstrapState()
    loop = asyncio.get_running_loop()
    io = InstallIO(mcp_memory_call=functools.partial(_boot_mcp_memory_call, app, loop))

    # self_report MUST run last — see docstring above re: the smoke_tests
    # substitution.
    boot_failures = [p.name for p in ctx.boot_report.phases if p.status == "error"]
    steps: tuple[tuple[str, Any, str, dict[str, Any] | None], ...] = (
        ("namespace_register", _phase_namespace_register, "registered", None),
        ("brain_profile_seed", _phase_brain_profile_seed, "registered", None),
        (
            "self_report",
            _phase_self_report,
            "published",
            {"smoke_tests": {"failures": boot_failures}},
        ),
    )

    # #1897: the volatile fallback counts the writes it swallows, so we can
    # ask — per step — whether THAT step's writes were lost, instead of
    # replaying the whole lane on the assumption that they all were. The
    # counter lives on the fallback object itself, so once the shell rebinds
    # to the durable engine mid-lane it stops moving and later steps are
    # (correctly) not replayed. Replaying a step whose writes already landed
    # durably is what would duplicate cards: the dedupe search that makes a
    # replay safe races the engine's asynchronous retain of the write it is
    # meant to supersede.
    #
    # Known, pre-existing, very narrow window (Codex review on #1912): if the
    # swap lands between a phase's dedupe search (ran against the empty
    # fallback) and its add (durable), the counter does not move, the step is
    # not replayed, and the durable dedupe never ran — a degraded RESTART on a
    # box whose agents bank already holds a prior card can duplicate it. The
    # window is one in-process search round-trip against a 30s reprobe tick,
    # and it predates this replay (the #1613 loop already ran concurrently
    # with the lane).
    fallback = getattr(provider, "target", provider)

    def _volatile_writes() -> int:
        return int(getattr(fallback, "volatile_writes", 0) or 0)

    # ``volatile`` and ``failed`` are DIFFERENT findings and drive different
    # messaging: "the fallback swallowed this write" (durable data loss unless
    # replayed) vs "this publish just failed" (a normal warn-as-OK outcome the
    # per-step log above already covers — including every boot with
    # [memory].enabled = false, where all three fail). Only their union feeds
    # the replay set; the degraded-window warnings key off ``volatile`` alone,
    # so a healthy-provider publish failure can never fire a WARNING claiming
    # volatile data loss (rc-validate greps the journal for exactly that key).
    volatile: list[str] = []
    failed: list[str] = []
    # #4225: skip a publish whose last durable write already holds what it would
    # write now; record each one that lands durably.
    from hal0.memory import brain_lane_record

    keys = _brain_lane_keys(state)
    record = brain_lane_record.read_record()
    recorded = False
    for name, phase, done_key, prior in steps:
        if only is not None and name not in only:
            continue
        if name in keys and record.get(name) == keys[name]:
            log.debug(f"brain_lane.{name}_unchanged")
            continue
        before = _volatile_writes()
        step_ctx = (
            _StepCtx(state=state, io=io)
            if prior is None
            else _StepCtx(state=state, io=io, _prior=prior)
        )
        try:
            result = await asyncio.to_thread(phase, step_ctx)
            if not result.details.get(done_key):
                failed.append(name)
                log.info(
                    f"brain_lane.{name}_degraded",
                    warnings=result.details.get("warnings") or result.details.get("warning"),
                )
        except Exception as exc:  # pragma: no cover — defensive, must never block boot
            failed.append(name)
            log.warning(f"brain_lane.{name}_failed", error=str(exc))
        if _volatile_writes() > before:
            volatile.append(name)
        elif name not in failed and name in keys:
            record[name] = keys[name]
            recorded = True
    if recorded:
        await asyncio.to_thread(brain_lane_record.write_record, record)

    # Owed a replay when a step's write was swallowed by the volatile fallback,
    # or when it did not land at all — in both cases no durable card exists, so
    # re-running cannot duplicate one.
    owed = [name for name, *_rest in steps if name in volatile or name in failed]

    if replay:
        # The drain narrows the retry set to what came back here.
        return tuple(failed)
    if replay_state is not None:
        # Hand the armed hook its work; empty means the drain drops it and
        # the re-probe loop can exit.
        replay_state.finish(tuple(owed))
        if owed:
            log.warning(
                "brain_lane.degraded_replay_armed",
                steps=owed,
                detail="brain-lane publishes landed in the volatile pgvector fallback — "
                "queued for replay once the durable memory engine heals",
            )
        return tuple(failed)
    if not volatile:
        # Nothing was swallowed by a volatile fallback. Any failed steps were
        # plain publish failures against whatever provider is live (or absent —
        # every [memory].enabled = false boot lands here with all three
        # failed), already logged per-step above; no durable data was lost, so
        # the degraded-window warnings below would be false alarms.
        return tuple(failed)
    if getattr(provider, "add_heal_hook", None) is None:
        # Deliberate [memory].engine = "pgvector": no durable engine is ever
        # coming, so there is nothing to replay onto.
        log.warning(
            "brain_lane.degraded_writes_volatile",
            steps=volatile,
            detail="brain-lane publishes accepted by a volatile provider with no self-heal "
            "shell — the agents dataset will not survive a restart",
        )
        return tuple(failed)
    # Provider healed between the degraded-on-entry check and the arming, so
    # the shell refused the hook and nothing else will run the replay: do it
    # inline. A replay that still does not land is out of retries here — say
    # so loudly rather than pretending the cards are durable.
    log.warning(
        "brain_lane.degraded_replay_inline",
        steps=owed,
        detail="memory provider healed before the replay could be armed — replaying "
        "the lost brain-lane publishes against the durable engine now",
    )
    still_owed = await _boot_brain_lane(app, ctx, only=tuple(owed), replay=True)
    if still_owed:
        log.error(
            "brain_lane.replay_incomplete",
            steps=still_owed,
            detail="inline replay of the degraded-window publishes did not land — "
            "restart hal0-api to re-run them against the durable engine",
        )
    return tuple(failed)


#: Bound on each shutdown step in the lifespan teardown (#2727). uvicorn
#: has already spent up to ``timeout_graceful_shutdown`` (20 s) draining
#: requests by the time these run, and hal0-api.service gives the whole
#: stop ``TimeoutStopSec=30``.
_SHUTDOWN_STEP_TIMEOUT_S = 3.0


def _bounded_shutdown_step(
    name: str,
    step: Callable[[], Awaitable[Any]],
    *,
    timeout_s: float | None = None,
) -> Callable[[], Awaitable[None]]:
    """Wrap a teardown callback so it can never stall the lifespan unwind.

    The step runs as its own task and is waited on for at most
    ``timeout_s``. A step still running then is cancelled and NOT awaited
    again: ``asyncio.wait_for`` would wait for the cancellation to finish,
    which is exactly what never happens when something in the step swallows
    ``CancelledError`` (#2727). A step that raises is logged, not
    propagated, so the remaining steps, ``hal0.api.shutdown`` and uvicorn's
    "Application shutdown complete." always run.
    """

    async def _run() -> None:
        bound = _SHUTDOWN_STEP_TIMEOUT_S if timeout_s is None else timeout_s
        task = asyncio.ensure_future(step())
        try:
            done, _ = await asyncio.wait({task}, timeout=bound)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()
            log.warning("hal0.api.shutdown_step_timed_out", step=name, timeout_s=bound)
            return
        if task.cancelled():
            log.warning("hal0.api.shutdown_step_cancelled", step=name)
            return
        exc = task.exception()
        if exc is not None:
            log.warning("hal0.api.shutdown_step_failed", step=name, error=repr(exc))

    return _run


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application boot/shutdown, decomposed into named, ordered boot phases.

    Behaviour and boot order are byte-for-byte equivalent to the original
    monolithic lifespan — each phase runs in the same sequence and publishes
    the same ``app.state`` members at the same relative point. State flows
    through a single typed :class:`BootState` container (``ctx``) instead of
    loose locals + ``app.state`` attribute soup. Phases are wrapped by
    :func:`_run_boot_phase` for an additive :class:`BootReport`
    (``app.state.boot_report``); the report only observes — a phase that must
    fail the boot still raises.
    """
    # Read the release this process starts from now, before any update or
    # rollback can move ``current`` to another tree: the answer is cached and
    # is what the restart contract compares against (#3969).
    from hal0.build_info import serving_release

    log.info("hal0.api.startup", version=__version__, release=serving_release())

    ctx = BootState()
    report = ctx.boot_report
    app.state.boot_report = report

    await _run_boot_phase(report, "local_attribution", lambda: _boot_local_attribution(app, ctx))
    await _run_boot_phase(report, "registries", lambda: _boot_registries(app, ctx))
    await _run_boot_phase(report, "model_cache", lambda: _boot_model_cache(app, ctx))
    await _run_boot_phase(
        report, "upstream_conversion", lambda: _boot_upstream_conversion(app, ctx)
    )
    await _run_boot_phase(report, "audit_store", lambda: _boot_audit_store(app, ctx))
    await _run_boot_phase(report, "slot_manager", lambda: _boot_slot_manager(app, ctx))
    await _run_boot_phase(report, "dispatcher", lambda: _boot_dispatcher(app, ctx))
    await _run_boot_phase(report, "hermes_upstreams", lambda: _boot_hermes_upstreams(app, ctx))
    await _run_boot_phase(report, "bridge_store", lambda: _boot_bridge_store(app, ctx))
    await _run_boot_phase(
        report, "openwebui_bridge_client", lambda: _boot_openwebui_bridge_client(app, ctx)
    )
    await _run_boot_phase(report, "bridge", lambda: _boot_bridge(app, ctx))
    # ``slot_reconcile`` starts the READY model-cache refresher (#2442) before
    # the AsyncExitStack below exists; a later phase failing must not leave
    # it subscribed.
    try:
        await _run_boot_phase(report, "slot_reconcile", lambda: _boot_slot_reconcile(app, ctx))
        await _run_boot_phase(report, "model_priming", lambda: _boot_model_priming(app, ctx))
        await _run_boot_phase(report, "pull_registry", lambda: _boot_pull_registry(app, ctx))
        await _run_boot_phase(report, "publish_runtime", lambda: _boot_publish_runtime(app, ctx))
        await _run_boot_phase(report, "seeds", lambda: _boot_seeds(app, ctx))
        await _run_boot_phase(
            report, "comfyui_workflows", lambda: _boot_comfyui_workflows(app, ctx)
        )
        await _run_boot_phase(report, "capabilities", lambda: _boot_capabilities(app, ctx))
        await _run_boot_phase(report, "metrics_state", lambda: _boot_metrics_state(app, ctx))
        await _run_boot_phase(report, "background_tasks", lambda: _boot_background_tasks(app, ctx))
        # RELOCATE(brain-lane): terminal phase — namespace_register,
        # brain_profile_seed, self_report (in that order; self_report last).
        # Runs after every other phase so its self-report reflects a fully
        # booted process. See _boot_brain_lane's docstring.
        await _run_boot_phase(report, "brain_lane", lambda: _boot_brain_lane(app, ctx))
    except BaseException:
        if ctx.stop_upstream_conversion_task is not None:
            with contextlib.suppress(Exception):
                await ctx.stop_upstream_conversion_task()
        if ctx.stop_refresh_task is not None:
            with contextlib.suppress(Exception):
                await ctx.stop_refresh_task()
        if ctx.stop_bridge is not None:
            with contextlib.suppress(Exception):
                await ctx.stop_bridge()
        raise

    from contextlib import AsyncExitStack

    try:
        async with AsyncExitStack() as stack:
            for mgr in ctx.managers:
                await stack.enter_async_context(mgr.run())
            # Each teardown callback is bounded (#2727): one that never
            # returns must not hold the unwind until systemd's SIGKILL.
            for name, stop in (
                ("upstream_conversion_task", ctx.stop_upstream_conversion_task),
                ("refresh_task", ctx.stop_refresh_task),
                ("gpu_arbiter_idle_loop", ctx.stop_gpu_arbiter_idle_loop),
                ("image_drift_task", ctx.stop_image_drift_task),
                ("runner_catalogue_sync_task", ctx.stop_runner_catalogue_sync_task),
                ("memory_reprobe_task", ctx.stop_memory_reprobe_task),
                ("refresh_policy_task", ctx.stop_refresh_policy_task),
                ("write_watch_task", ctx.stop_write_watch_task),
                ("hermes_reconcile_task", ctx.stop_hermes_reconcile_task),
                ("bridge", ctx.stop_bridge),
            ):
                stack.push_async_callback(_bounded_shutdown_step(name, stop))
            # The root CLI's way to decide an approval (ADR-0048). Never fails
            # the boot: without it the dashboard still decides.
            from hal0.mcp import approval_socket

            stack.push_async_callback(
                _bounded_shutdown_step("approval_socket", await approval_socket.start_server(app))
            )
            ctx.metrics_service.start()
            stack.push_async_callback(
                _bounded_shutdown_step("metrics_service", ctx.metrics_service.stop)
            )
            yield
    finally:
        # First — issue #1225: cancel any in-flight model pull before doing
        # anything else, so a live multi-GB download doesn't keep this
        # shutdown (and thus `systemctl restart hal0-api`) waiting.
        with contextlib.suppress(Exception):
            await _shutdown_pull_jobs(app)
        with contextlib.suppress(Exception):
            from hal0.registry.runner_pull_jobs import shutdown_pull_jobs as _shutdown_runner_pulls

            await _shutdown_runner_pulls(app.state)
        if ctx.omni_router_client is not None:
            with contextlib.suppress(Exception):
                await ctx.omni_router_client.aclose()
        await _bounded_shutdown_step("slot_idle_monitor", ctx.slot_manager.stop_idle_monitor)()
        await _bounded_shutdown_step("dispatcher", ctx.dispatcher.aclose)()
        with contextlib.suppress(Exception):
            await comfyui.aclose_client()
        log.info("hal0.api.shutdown")


def create_app() -> FastAPI:
    app = FastAPI(
        title="hal0",
        version=__version__,
        description="Open-source home AI inference platform",
        lifespan=lifespan,
        # OpenAPI docs at /api/docs to keep `/docs` reserved for the UI later
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    request_id.install(app)
    error_codes.install(app)
    # PR-9 (DA-sec-ops MUST-FIX #3): strip query strings from the
    # uvicorn access log so a future sensitive parameter never lands
    # in journald.
    log_scrub.install(app)

    # KB-1 / §1: deny-by-default auth gate. Installed here -- right after
    # log_scrub, before any app.include_router() call -- so every request
    # (http incl. SSE, and websocket) passes through path classification
    # (hal0.security.exposure, seam S9) before it can reach a route
    # handler. Dev-open (loopback + no keys configured) bypasses this
    # entirely, which is what keeps the pre-existing TestClient suite
    # green without every test needing to know auth exists; see
    # AuthEnforcementMiddleware / require_auth_enabled docstrings.
    app.add_middleware(AuthEnforcementMiddleware)

    # KB-1 hardening: per-IP brute-force throttle for POST /api/auth/login.
    # One limiter per app instance (fresh per create_app() so tests stay
    # isolated); the login route reads it off app.state and meters every
    # attempt before the key compare. Budget tunes via HAL0_LOGIN_RATELIMIT_*.
    from hal0.security.ratelimit import login_limiter_from_env

    app.state.login_limiter = login_limiter_from_env()

    # OAuth passthrough (study 3.3): single-use state-nonce store for the
    # start->callback CSRF/replay defense. Process-local like login_limiter
    # above — one hal0-api instance, no shared store to coordinate.
    from hal0.oauth.state import OAuthStateStore

    app.state.oauth_state = OAuthStateStore()

    # /api/auth: login (mints the admin-equivalent session cookie via the
    # SAME HMAC cookie agents/_auth.py already ships) + status (posture
    # report for the dashboard's own auth gate). Both routes are OPEN in
    # security/exposure.py -- you can't require a cookie to obtain one.
    app.include_router(auth_routes.router, prefix="/api/auth", tags=["auth"])

    # /v1 is split into a public probe (GET /v1/models + /v1/models/{id})
    # and a writer surface that requires auth. The split lives in v1.py
    # via v1.public_router (probes) + v1.router (inference). OpenAI
    # clients historically GET /v1/models before sending an Authorization
    # header — keeping that probe auth-free preserves SDK compatibility.
    app.include_router(v1.public_router, prefix="/v1", tags=["v1"])
    app.include_router(v1.router, prefix="/v1", tags=["v1"])
    # WS /v1/realtime — OpenAI Realtime surface (HP-realtime inc-1). CLIENT tier
    # (exposure.py "realtime ws" row); reaches STT/TTS/chat over loopback only.
    app.include_router(realtime_routes.router, prefix="/v1", tags=["realtime"])

    # /api/install drives the first-run wizard. These endpoints are open
    # until an admin key exists. After that the installer surface is held to
    # the admin rule, including from another machine while enforcement is
    # off (see _lan_admin_gate in hal0.api.auth).
    app.include_router(
        installer.router,
        prefix="/api/install",
        tags=["installer"],
    )
    app.include_router(slots.router, prefix="/api/slots", tags=["slots"])
    # Global port-claim map (hal0.ports registry) — slots, runtime rows,
    # reserved ports, live listeners, conflicts, next-free.
    app.include_router(ports_routes.router, prefix="/api/ports", tags=["ports"])
    # Read-only ComfyUI "generation engine" status for the slots-page Image-Gen
    # tab (docker + systemd + ComfyUI HTTP), plus arbiter switchover controls.
    app.include_router(comfyui.router, prefix="/api/comfyui", tags=["comfyui"])
    # hardware.router is registered BEFORE models.router: it owns the
    # literal path GET /api/models/health (OBS-1 §21.3), which must match
    # before models.router's GET /api/models/{model_id} catch-all — routes
    # are tried in registration order, so the more specific literal path
    # has to land first or every request to /api/models/health 404s as a
    # "model 'health' not found" lookup instead.
    app.include_router(hardware.router, prefix="/api", tags=["hardware"])
    app.include_router(models.router, prefix="/api/models", tags=["models"])
    # Runner Image catalogue — subpage of Models (feat/runner-image-catalogue).
    app.include_router(
        runner_images_routes.router, prefix="/api/runner-images", tags=["runner-images"]
    )
    app.include_router(runners_routes.router, prefix="/api/runners", tags=["runners"])
    # Issue #311: HuggingFace Hub discovery (search proxy). Sits next
    # to the models surface so the dashboard's "Search HF" button has a
    # backend to call; the inspect endpoint already lives under
    # /api/models/inspect and is a *different* flow (known coord →
    # variants) than this search proxy (free-text → coord candidates).
    app.include_router(hf.router, prefix="/api/hf", tags=["hf"])
    # Dashboard-overhaul backend endpoints (CONTRACTS.md §2):
    #   throughput.router → GET /api/stats/throughput/history (bucketed tps_events)
    #   services_health.router → GET /api/services/health
    app.include_router(throughput.router, prefix="/api", tags=["stats"])
    app.include_router(power.router, prefix="/api", tags=["stats"])
    # GET /api/doctor — doctor verdict feed (D6 diagnostics panel). GET
    # /api/stats/requests (dispatcher rollup, D5 requests card) lives on
    # hardware.router above -- already mounted at prefix="/api".
    app.include_router(doctor.router, prefix="/api", tags=["doctor"])
    app.include_router(services_health.router, prefix="/api/services", tags=["services"])
    # Services management page (registry-driven detail + lifecycle + mDNS):
    #   services_routes.router → GET /api/services, POST /api/services/{id}/action,
    #   GET/POST /api/services/mdns — see hal0/services/ for the registry.
    app.include_router(services_routes.router, prefix="/api/services", tags=["services"])
    app.include_router(logs.router, prefix="/api/logs", tags=["logs"])
    app.include_router(
        settings.router,
        prefix="/api/settings",
        tags=["settings"],
    )
    # Operator-managed secrets store (Settings → Secrets). Persists to the
    # same /etc/hal0/api.env file the provider-credential writer targets,
    # via the shared atomic mode-0600 writer in hal0.api._env_store. Values
    # are write-only — never returned, never logged.
    app.include_router(
        secrets_routes.router,
        prefix="/api/secrets",
        tags=["secrets"],
    )
    # Agent-driven OAuth passthrough (study 3.3): provider registry +
    # start/callback/status/disconnect for skills that need OAuth (Google
    # Calendar, Spotify, GitHub, ...). Routes are declared as /oauth/... on
    # the router (see routes/oauth.py) so the "/api" prefix here composes
    # to exactly /api/oauth/{provider_id}/callback — the literal path
    # security/exposure.py's OPEN rule is pinned against.
    app.include_router(
        oauth_routes.router,
        prefix="/api",
        tags=["oauth"],
    )
    # Proxmox integration sub-router (config file at /etc/hal0/proxmox.json).
    # Mounted as a sibling under /api/settings/proxmox so the dashboard's
    # Settings panel can read/write it without touching hal0.toml.
    app.include_router(
        proxmox_routes.router,
        prefix="/api/settings/proxmox",
        tags=["settings", "proxmox"],
    )
    # memory.graph gate + status. Mounted under /api/memory
    # so the dashboard Memory tab + `hal0 memory graph` CLI both read
    # + write through one surface. Constructed early enough that the
    # dashboard SPA fallback doesn't shadow these paths.
    app.include_router(
        memory_routes.router,
        prefix="/api/memory",
        tags=["memory"],
    )
    # Hindsight engine admin surface (banks/graph/recall/operations…) —
    # the dashboard Memory view's data plane. Same prefix, separate router
    # so the engine-agnostic provider routes above stay engine-agnostic.
    app.include_router(
        memory_admin_routes.router,
        prefix="/api/memory",
        tags=["memory"],
    )
    # Memory showcase surface — allowlisted raw engine passthrough, lanes
    # status board, coding-agent install helper, models summary.
    app.include_router(
        memory_lanes_routes.router,
        prefix="/api/memory",
        tags=["memory"],
    )
    # Memory health: the ordered repair path behind the Memory area's Health
    # tab (ADR-0058, decision 12). ADMIN by the /api/memory prefix rule.
    app.include_router(
        memory_health_routes.router,
        prefix="/api/memory",
        tags=["memory"],
    )
    # The engine-compatible memory endpoint for coding agents (ADR-0058
    # decision 4b): the Hindsight coding-agents plugin is pointed here instead
    # of at the engine's own port. BRIDGE-class, with the ``memory`` scope
    # checked by its handlers. It ends in a catch-all, which only sees paths
    # under its own prefix.
    app.include_router(
        memory_compat_routes.router,
        prefix=COMPAT_MEMORY_PREFIX,
        tags=["memory"],
    )

    # Operator Board (#board) — thin AUDITED proxy to the Hermes kanban plugin.
    # FROZEN FE↔BE contract (SPEC §4). Mounted PRE-dashboard so /api/board/*
    # (incl. the /events WS) is not shadowed by the SPA fallback.
    app.include_router(board_routes.router, prefix="/api/board", tags=["board"])

    # hal0-brain steward chat (SPEC §G / R4) — PRIMARY route. First-class
    # brain engine (hal0.brain.chat) with zero Hermes/board import dependency.
    # Mounted PRE-dashboard so /api/brain/chat (SSE) is not shadowed by the SPA
    # fallback. ADMIN-gated
    # (deny-by-default) via hal0.security.exposure's /api/brain rule.
    app.include_router(brain_routes.router, prefix="/api/brain", tags=["brain"])

    app.include_router(providers.router, prefix="/api", tags=["providers"])
    app.include_router(
        updater.router,
        prefix="/api/updates",
        tags=["updater"],
    )

    # Capability slots overlay — operator-facing grouping of embed /
    # voice / img children on top of the SlotManager. Admin-gated like
    # the slots router itself; selections trigger underlying slot
    # lifecycle operations.
    app.include_router(
        capabilities_routes.router,
        prefix="/api/capabilities",
        tags=["capabilities"],
    )

    # Backend introspection — live status + currently-loaded children
    # per backend (NPU / GPU-Vulkan / GPU-ROCm / CPU). Read-only and
    # used by the dashboard footer; admin-gated for consistency with
    # the rest of the capability surface.
    app.include_router(
        backends_routes.router,
        prefix="/api/backends",
        tags=["backends"],
    )

    # NPU trio swap-status (PR-20). One read-only endpoint deriving the
    # swap window from the npu container slot's lifecycle state so the
    # dashboard's "Swap incoming" banner has a single source of truth.
    app.include_router(
        npu.router,
        prefix="/api/npu",
        tags=["npu"],
    )

    # Health + config/urls routers carry endpoints that are entirely
    # public (e.g. /api/status, /api/config/urls). Auth was removed;
    # all endpoints on this server are open on the local network.
    app.include_router(health.router, prefix="/api", tags=["health"])
    # Static backend vocabulary (GET /api/meta/enums) — the canonical
    # device/backend/capability enums from hal0.model_meta, read once by the
    # dashboard at startup. Code-level constants only; no auth.
    app.include_router(meta_routes.router, prefix="/api/meta", tags=["meta"])
    app.include_router(config_routes.router, prefix="/api/config", tags=["config"])

    # Profile catalog — read-only, no auth. Returns every profile
    # from /etc/hal0/profiles.toml (falling back to the built-in seeds on a
    # fresh install). Profiles are P1 container-runtime templates (issue #653).
    app.include_router(profiles_routes.router, prefix="/api/profiles", tags=["profiles"])
    # Import catalog: the addon index a site publishes (hal0.dev by default),
    # or the addons this release ships when it cannot be reached. Read-only.
    app.include_router(
        profile_addons_routes.router, prefix="/api/profile-addons", tags=["profiles"]
    )

    # Stack catalog — named, portable bundles of slots + profiles + model
    # assignments + capability selections. Read + declarative apply (dry-run
    # diff → atomic commit → lifecycle converge) + export/import/snapshot.
    # Public on the local network, same rationale as profiles.
    app.include_router(stacks_routes.router, prefix="/api/stacks", tags=["stacks"])

    # Benchmarks — roster board, run detail, history, evals, and the run-queue
    # actions (queue/control; the API process never drives the GPU — the
    # `hal0 bench worker` service drains the queue). Public on the local
    # network (same rationale as profiles/stacks: admin-only by network
    # convention, no creds). Router carries its own /api/benchmarks prefix.
    app.include_router(benchmarks_routes.router)

    # Chat-template catalog — bundled templates seeded into the model store at
    # startup; operator can add custom templates via POST. Read + write, public
    # (same rationale as profiles: admin-only by network convention, no creds).
    from hal0.templates import seed_chat_templates

    try:
        seed_chat_templates()
    except Exception as exc:  # pragma: no cover — defensive, store may be absent
        log.warning("hal0.chat_templates.seed_failed", error=str(exc))
    app.include_router(
        chat_templates_routes.router,
        prefix="/api/chat-templates",
        tags=["chat-templates"],
    )

    # Dashboard footer event surface — read-only, public for the same
    # reason as /api/status: the footer renders during first-run before
    # any credential exists. No mutating endpoints live on this router.
    app.include_router(events_routes.router, prefix="/api/events", tags=["events"])

    # Durable activity / audit surface — the source of truth for config
    # changes + state transitions, backing the slots-page ActivityLog.
    # Read-only + public for the same first-run reason as /api/events.
    app.include_router(activity_routes.router, prefix="/api/activity", tags=["activity"])

    # Unified journal panel (issue #323, epic #322 Phase 1). Serves
    # /api/events in the journal envelope for the dashboard's journal
    # panel. Read-only; same first-run rationale as /api/events.
    app.include_router(
        journal_routes.router,
        prefix="/api/journal",
        tags=["journal"],
    )

    # Image cache — generated PNGs from /v1/images/generations.  Admin
    # auth gate: cached PNGs live at predictable /api/images/cache/<uuid>
    # URLs and could leak prompts via filename if exposed publicly.
    app.include_router(images.router, prefix="/api/images", tags=["images"])

    # Bundled-agent lifecycle. Install / uninstall / list /
    # status. Single-pick + atomic switch enforced inside AgentManager.
    app.include_router(
        agents_routes.router,
        prefix="/api/agents",
        tags=["agents"],
    )

    # Agent personas (v0.3 PR-4). Per-agent persona TOML browse + activate
    # under the SAME ``/api/agents`` prefix so the dashboard's agent view
    # nests personas under the agent it belongs to. Routes are
    # parameterized by agent id; v0.3 only resolves ``"hermes"``.
    app.include_router(
        agents_personas_routes.router,
        prefix="/api/agents",
        tags=["agents", "personas"],
    )

    # Agent service restart (v0.3 PR-11). Wraps systemctl restart of the
    # hal0-agent@<id>.service template unit. Flagged as missing during
    # PR-6/PR-8/PR-10 integration: the sidecar agent block + the
    # service-status chip both want a one-click restart action. Audit
    # log emitted on every invocation via the ``hal0.agents.audit``
    # logger; matches the slot-restart pattern.
    app.include_router(
        agents_restart_routes.router,
        prefix="/api/agents",
        tags=["agents", "restart"],
    )

    # Hermes repair job. POST /api/agents/hermes/repair registers a tracked job
    # in the updater's registry (phase ``repair:hermes``) and runs the
    # provisioner with --repair in a child process; progress is read through
    # GET /api/updates/status/{id}. Same ``/api/agents`` prefix, so the exposure
    # rule classifies it ADMIN like the restart routes. Audit: agent.repair.*.
    app.include_router(
        agents_repair_routes.router,
        prefix="/api/agents",
        tags=["agents", "repair"],
    )

    # Hermes command approvals (Hermes's approvals.mode: smart | manual).
    # Persists to the root-owned seed TOML, re-renders config.yaml and
    # restarts hal0-agent@hermes. Never an MCP tool (EXCLUDED_TOOLS).
    app.include_router(
        agents_command_approvals_routes.router,
        prefix="/api/agents",
        tags=["agents", "command-approvals"],
    )

    # Agent memory stats (v0.3 PR-11). GET /api/agents/{id}/memory/stats
    # returns the counts the dashboard sidecar memory chip renders.
    # Fallback to ``available=false`` when the wrapper isn't initialised,
    # so a hal0 install without a memory engine still renders sensibly.
    app.include_router(
        agents_memory_stats_routes.router,
        prefix="/api/agents",
        tags=["agents", "memory"],
    )

    # Agent overview. GET /api/agents/{name}/overview is the one payload the
    # Hermes and Pi cards render: versions, units, API health, provision and
    # doctor state, approvals, memory. Built from live probes, cached 30 s.
    app.include_router(
        agents_overview_routes.router,
        prefix="/api/agents",
        tags=["agents", "overview"],
    )

    # Approval inbox. The dashboard bell, the MCP admin
    # server's gated-tool enqueue, and the ``hal0 agent approvals``
    # CLI all read from the same lifespan-scoped ApprovalQueue. The prefix is
    # ADMIN class; approve and deny also refuse every key and take a session
    # only (ADR-0048, declared in the route module). The CLI decides over
    # hal0.mcp.approval_socket, not through these routes.
    app.include_router(
        approvals_routes.router,
        prefix="/api/agent/approvals",
        tags=["approvals"],
    )

    # Agent bridge (ADR-0043): bridge clients (coding agents on other machines)
    # and the caller's own record. ``/api/bridge/me`` is BRIDGE class, the rest
    # ADMIN class; both are enforced centrally in hal0.security.exposure. With
    # ``[bridge].enabled`` false every route except list and revoke answers 404
    # ``bridge.disabled`` (``GET /clients`` and ``DELETE /clients/{name}`` stay up).
    app.include_router(
        bridge_routes.router,
        prefix="/api/bridge",
        tags=["bridge"],
    )

    # MCP introspection (issue #206). Read-only view of hosted MCP
    # servers, connected clients (audit-derived), the installable
    # catalog, and an SSE tail of ``mcp.tool.*`` events. The lifecycle
    # mutations (install / uninstall / restart / config-write) stub at
    # 501 — future ``mcp_client.py`` work owns those.
    app.include_router(
        mcp_routes.router,
        prefix="/api/mcp",
        tags=["mcp"],
    )

    # OpenRouter OAuth callback scaffold (Phase 0).  The route
    # is gated behind HAL0_OPENROUTER_OAUTH_ENABLED so the 501 placeholder
    # does not appear in the API surface while the linked-account PKCE flow
    # is unimplemented (#775).  Set the env var to "1" or "true" to mount
    # the callback route so V1 (the OpenRouter-as-Hermes-upstream PR) can
    # inherit the loopback guard from day 1.
    if os.environ.get("HAL0_OPENROUTER_OAUTH_ENABLED", "").lower() in ("1", "true"):
        app.include_router(
            openrouter_auth_router,
            tags=["openrouter", "auth"],
        )

    # Hermes dashboard plugin host (v0.3 PR-7). hal0-api proxies the
    # upstream manifest list + the per-plugin static-asset surface so
    # the v3 dashboard can mount upstream's plugin bundles (kanban
    # today) inside an ``<AgentView>`` tab without crossing the
    # loopback boundary directly. The router declares its own absolute
    # paths (``/api/dashboard/plugins`` + ``/dashboard-plugins/...``);
    # mounted BEFORE ``_mount_dashboard`` so the SPA fallback doesn't
    # shadow them.
    app.include_router(
        plugin_manifest_router,
        tags=["plugins"],
    )

    # 2.0 identity: agents, installs, ``GET /api/me`` (additive; own auth).
    from hal0.api.routes.agents2 import router as identity_router

    app.include_router(identity_router)
    # 2.0 projects and the merge gate (additive; own auth).
    from hal0.api.routes.projects2 import router as projects_router

    app.include_router(projects_router)
    # 2.0 delegated runs and their run-scoped tokens (additive; own auth).
    from hal0.api.routes.runs import install_run_tokens
    from hal0.api.routes.runs import router as runs_router

    app.include_router(runs_router)
    install_run_tokens(app)

    from hal0.mcp.auth_meta import router as mcp_sign_in_meta_router

    app.include_router(mcp_sign_in_meta_router)

    from hal0.mcp.authorize import router as mcp_sign_in_router

    app.include_router(mcp_sign_in_router)

    # ── MCP servers ──────────────────────────────────────────────
    # Mounted BEFORE _mount_dashboard so the dashboard's SPA fallback
    # doesn't shadow /mcp/* paths. ApprovalQueue + the memory provider are
    # constructed eagerly here (no async setup needed for either) so
    # the mount can wire them in immediately.
    from hal0.mcp import ApprovalQueue

    app.state.approval_queue = ApprovalQueue()

    memory_provider = None
    # Gated by [memory].enabled in hal0.toml (default True) — see
    # 'hal0 memory enable'/'hal0 memory disable'. Every downstream caller
    # (admin MCP routing, /api/memory/* routes, the Hermes memory provider,
    # per-agent memory stats) already degrades to a no-op / 503 when
    # app.state.memory_provider is None, so flipping the flag is the whole
    # toggle. Consumed once here at create_app() — a change needs a
    # hal0-api restart to take effect (memory.enabled is registered
    # service-restart[hal0-api] in _settings_apply.py). create_app() runs
    # before lifespan(), so this is a fresh load rather than the cached
    # app.state.hal0_config lifespan() sets up later.
    try:
        create_app_cfg = load_hal0_config()
    except ConfigParseError as exc:
        log.warning("hal0.config.parse_failed", error=str(exc))
        from hal0.config.schema import Hal0Config

        create_app_cfg = Hal0Config()
    if not create_app_cfg.memory.enabled:
        log.info("hal0.memory.disabled", reason="memory.enabled=false")
    else:
        try:
            from hal0.memory import SelfHealingMemoryProvider, provider_from_config

            memory_provider = provider_from_config(create_app_cfg)
            # #1613: a degraded boot result (hindsight lost the boot race,
            # pgvector fallback) used to be permanent because every consumer
            # below captures this object. Wrap ONLY the degraded case in the
            # self-healing shell; the lifespan polls try_heal() until the
            # durable engine answers. Deliberate pgvector config is not a
            # degradation — no shell, no re-probe loop.
            engine_cfg = str(
                getattr(create_app_cfg.memory, "engine", "hindsight") or "hindsight"
            ).lower()
            if engine_cfg != "pgvector" and getattr(memory_provider, "degraded", False):
                memory_provider = SelfHealingMemoryProvider(memory_provider, create_app_cfg)
                log.warning(
                    "hal0.memory.boot_degraded",
                    detail="hindsight unreachable at boot — pgvector fallback active, "
                    "self-heal re-probe armed",
                )
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("hal0.memory.init_failed", error=str(exc))
    app.state.memory_provider = memory_provider

    # In-process memory dispatcher (Phase 8 closeout).
    # When memory is up, instantiate one MemoryDispatcher and hand it to
    # mount_mcp_servers so the admin MCP server's ``memory_*`` tools hit
    # the memory engine directly instead of looping back through HTTP to
    # ``/mcp/memory``. The same client-id + private-mode resolvers the
    # memory MCP uses thread through the dispatcher so audit grounding
    # and namespace promotion stay identical across transports.
    memory_dispatcher = None
    if memory_provider is not None:
        try:
            from hal0.api.mcp_mount import client_id_resolver, private_resolver
            from hal0.api.routes.memory import make_add_preflight
            from hal0.dispatcher.memory_dispatcher import MemoryDispatcher

            memory_dispatcher = MemoryDispatcher(
                memory_provider,
                client_id_resolver=client_id_resolver,
                private_resolver=private_resolver,
                add_preflight=make_add_preflight(app, memory_provider),
            )
        except Exception as exc:  # pragma: no cover — defensive
            log.warning("hal0.memory.dispatcher_init_failed", error=str(exc))
    app.state.memory_dispatcher = memory_dispatcher

    # A mount failure is NOT cosmetic: it removes /mcp/admin and /mcp/memory
    # entirely, which is the whole agent control surface. We still don't let it
    # abort boot (a serving API with no MCP beats no API), but it must be
    # LOUD and OBSERVABLE — the fastapi-0.138 route-walker regression hid here
    # for 21 boots on a live box behind a single warning line, with every
    # health endpoint still reporting "ok". Log at error level and record the
    # reason on app.state so /api/health/system can degrade and name it.
    app.state.mcp_mount_error = None
    try:
        from hal0.api.mcp_mount import mount_mcp_servers

        mount_mcp_servers(
            app,
            approval_queue=app.state.approval_queue,
            memory_provider=memory_provider,
            memory_dispatcher=memory_dispatcher,
        )
    except Exception as exc:  # pragma: no cover — defensive
        app.state.mcp_mount_error = str(exc)
        log.error("hal0.mcp.mount_failed", error=str(exc))

    # 2.0 agent endpoint: one exact route, so the 1.x /mcp/* mounts stay as
    # they are. Its session manager joins the lifespan list.
    from hal0.mcp.surface import McpEndpoint

    mcp2 = McpEndpoint()
    app.add_route("/mcp", mcp2, methods=["GET", "POST", "DELETE"], include_in_schema=False)
    app.state.mcp_session_managers = [
        *(getattr(app.state, "mcp_session_managers", []) or []),
        mcp2.session_manager,
    ]

    _mount_dashboard(app)

    return app


def _mount_dashboard(app: FastAPI) -> None:
    """Serve the built Vue dashboard at ``/`` with SPA fallback.

    Resolution order for ``ui/dist`` (the built Vue bundle):
      1. ``HAL0_UI_DIST`` env override (used by tests + dev installs).
      2. ``/usr/lib/hal0/ui/dist`` (FHS install path per PLAN §2).
      3. ``<repo>/ui/dist`` (editable install — find by walking up from
         this file).

    If none exist (e.g. backend-only smoke tests), skip silently — the
    api still serves ``/api/*`` and ``/v1/*`` as before.

    SPA fallback: any GET that doesn't match a route, doesn't start with
    ``/api`` or ``/v1``, and isn't a static asset returns ``index.html``
    so client-side routing (``/slots``, ``/firstrun`` etc.) survives a
    page reload.
    """
    import os
    from pathlib import Path

    from fastapi.responses import FileResponse, RedirectResponse, Response
    from fastapi.staticfiles import StaticFiles

    candidates: list[Path] = []
    env_dir = os.environ.get("HAL0_UI_DIST", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path("/usr/lib/hal0/ui/dist"))
    here = Path(__file__).resolve()
    for parent in here.parents:
        repo_dist = parent / "ui" / "dist"
        if repo_dist.exists():
            candidates.append(repo_dist)
            break

    dist = next((p for p in candidates if p.is_dir() and (p / "index.html").is_file()), None)
    if dist is None:
        log.info("dashboard.dist_not_found", searched=[str(c) for c in candidates])
        return

    log.info("dashboard.mounted", dist=str(dist))
    index = dist / "index.html"
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    brand_dir = dist / "brand"
    if brand_dir.is_dir():
        app.mount("/brand", StaticFiles(directory=brand_dir), name="brand")

    @app.get("/favicon.svg", include_in_schema=False)
    async def _favicon() -> Response:
        return FileResponse(dist / "favicon.svg")

    # Bare top-level paths that collide with a real ``/api/...`` endpoint —
    # an uptime probe or client hitting the un-prefixed name by habit (or by
    # following a generic FastAPI tutorial) got 200 HTML from the SPA catch-
    # all instead of ever reaching the real route (#1796): a probe pointed at
    # ``/health`` reports "healthy" forever, static HTML has no failure mode.
    # 307 preserves the method (a probe may HEAD it) unlike a 302/303.
    _SPA_API_REDIRECTS = {
        "health": "/api/health",
        "openapi.json": "/api/openapi.json",
        "docs": "/api/docs",
        "redoc": "/api/redoc",
    }

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _spa(full_path: str) -> Response:
        # Don't shadow API routes — those return 404 normally if missing.
        if full_path.startswith("api/") or full_path.startswith("v1/"):
            return Response(status_code=404)
        redirect_target = _SPA_API_REDIRECTS.get(full_path)
        if redirect_target is not None:
            return RedirectResponse(redirect_target, status_code=307)
        # no-cache so browsers always revalidate index.html and pick up a new
        # build's hashed assets immediately (hashed /assets stay cacheable).
        # Without this the dashboard serves stale after a deploy until a hard
        # reload — the "can't see my change on 105" trap.
        return FileResponse(index, headers={"Cache-Control": "no-cache"})


app = create_app()
