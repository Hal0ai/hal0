"""Settings (config) endpoints (mounted under /api/settings).

Typed read/write of ``/etc/hal0/hal0.toml`` (or the HAL0_HOME-rooted
override). All writes go through ``hal0.config.loader.hal0_config_txn``,
which writes a tempfile, fsyncs it and os.replace()s it into place — never a
partial-write.

Endpoints:
    GET  /api/settings              — current parsed Hal0Config as a dict.
    PUT  /api/settings              — partial update; deep-merged into the
                                      existing config, validated against
                                      the pydantic schema, then atomically
                                      written. Response includes
                                      ``_hal0.apply_plan`` and
                                      ``_hal0.changeset`` so the UI can
                                      render the right effect badge and
                                      toast from the real diff without a
                                      second round-trip.
    POST /api/settings/preview      — same body shape as the PUT, same
                                      ChangeSet computation, writes
                                      nothing — for a confirm-before-apply
                                      drawer (#1967, #2195, #2203, #1511).
    POST /api/settings/network      — edit ``[network]`` in place: set or
                                      clear ``public_url``, add or remove
                                      ``extra_origins`` entries, applied to
                                      the list on disk inside the config
                                      transaction (#2382).
    POST /api/settings/reload       — re-read /etc/hal0/hal0.toml from
                                      disk into the running process.
    GET  /api/settings/schema       — pydantic JSON schema of Hal0Config
                                      so the dashboard can render typed
                                      fields without hard-coding shapes.
    GET  /api/settings/apply-plan   — full key→apply-class registry the
                                      dashboard mounts once to render
                                      per-row effect badges (#552).
    GET  /api/settings/fields       — one row per operator-editable schema
                                      key (group/label/description/type/
                                      enum/range/default/current/reload
                                      class/secret) so the dashboard can
                                      render a labelled row for every
                                      config key automatically (#2108).

Validation failures return the structured error envelope with
``code: "config.invalid"`` and ``details`` containing a per-field
``{field_path: message}`` map.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError

from hal0.api._redact import redact_config
from hal0.api._settings_apply import APPLY_CLASSES, get_registry
from hal0.api._settings_changeset import (
    changeset_payload,
    compute_settings_changeset,
    dotted_leaf_keys,
)
from hal0.api._settings_fields import build_settings_fields
from hal0.api.deps import holds_model_store
from hal0.api.middleware.error_codes import BadRequest, Conflict, Hal0Error
from hal0.config.loader import hal0_config_txn, load_hal0_config
from hal0.config.schema import Hal0Config, normalise_origin
from hal0.registry import tombstones
from hal0.registry.model_store import (
    NOT_FINISHED,
    FlmStorePlan,
    MigrationPlan,
    begin_store_change,
    build_suggestions,
    describe_store_state,
    end_store_change,
    execute_migration,
    plan_flm_store_move,
    plan_migration,
    record_store_change,
    recorded_store_change,
    refuse_during_store_change,
    running_store_change,
)

log = logging.getLogger(__name__)

# See slots.py for the writer-gate rationale.

router = APIRouter()


class ConfigInvalidError(Hal0Error):
    """Schema validation failure — typed so the envelope carries field paths."""

    code = "config.invalid"
    status = 400


class MemoryGraphKeysRefused(Hal0Error):
    """``[memory.graph]`` keys sent to the generic settings writer (#1834 review)."""

    code = "settings.use_memory_graph_route"
    status = 400


def _refuse_memory_graph_keys(body: dict[str, Any]) -> None:
    """Refuse a settings body that touches ``memory.graph.*``.

    That section has one writer, ``PUT /api/memory/graph``: the extraction
    slot, LLM timeout and extraction limits only take effect through the
    hindsight-api drop-in rewrite + restart that route performs. This writer
    only persists ``hal0.toml`` and would report an "immediate" apply while
    the running daemon kept its old values — a silent lie. All or nothing:
    the whole request is refused so an unrelated key in the same body is not
    half-applied either.
    """
    keys = sorted(k for k in dotted_leaf_keys(body) if k.startswith("memory.graph."))
    if keys:
        raise MemoryGraphKeysRefused(
            "[memory.graph] is written through PUT /api/memory/graph, which also "
            "applies it to hindsight-api; PUT /api/settings only persists hal0.toml. "
            "Send these keys there instead: " + ", ".join(keys),
            details={"keys": keys, "route": "PUT /api/memory/graph"},
        )


async def _refuse_unknown_helper_slot(request: Request, body: dict[str, Any]) -> None:
    """Refuse ``agents.helper_slot`` naming a slot that is not a model-bound text slot (#4535).

    Empty (automatic) and ``off`` need no slot. The check reads the live slots,
    the same ones the resolver reads at provisioning.
    """
    agents = body.get("agents")
    name = agents.get("helper_slot") if isinstance(agents, dict) else None
    if not isinstance(name, str) or not name.strip() or name.strip().lower() == "off":
        return
    slot_manager = getattr(request.app.state, "slot_manager", None)
    known: list[str] = []
    if slot_manager is not None:
        from hal0.api import hal0_chat_slot_alias_map

        known = sorted(await hal0_chat_slot_alias_map(slot_manager))
    if name.strip() not in known:
        raise ConfigInvalidError(
            f"helper slot {name.strip()!r} is not a text slot with a model",
            details={"agents.helper_slot": f"choose one of: {', '.join(known) or 'none yet'}"},
        )


def _validation_error_details(exc: ValidationError) -> dict[str, str]:
    """Render a pydantic ValidationError into ``{field_path: message}``."""
    out: dict[str, str] = {}
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        out[loc or "<root>"] = err.get("msg", "invalid")
    return out


def _config_to_dict(cfg: Hal0Config) -> dict[str, Any]:
    """Project a Hal0Config into a JSON-safe dict, scrubbing sensitive keys.

    Every config-echoing endpoint routes through this helper so the
    redaction is applied exactly once (#553). The walk masks any
    sensitive-named value (api_key, token, password, …) at any depth,
    which catches stragglers living in the ``extra: dict[str, Any]``
    pydantic escape hatch.
    """
    return redact_config(cfg.model_dump(mode="json"))


@router.get("")
async def get_settings(request: Request) -> dict[str, Any]:
    """Return the current Hal0Config as JSON.

    The dashboard's Settings view reads this on mount. Missing
    ``/etc/hal0/hal0.toml`` is fine: the loader returns the all-defaults
    Hal0Config, which is the legitimate state of a fresh install.
    """
    cfg = getattr(request.app.state, "hal0_config", None)
    if cfg is None:
        cfg = load_hal0_config()
        request.app.state.hal0_config = cfg
    return _config_to_dict(cfg)


#: Settings prefixes that live in hindsight-api's showcase drop-in (#3492).
_SHOWCASE_PREFIXES = ("memory.models.", "memory.decision.", "memory.lanes.")

#: The two keys under those prefixes a save does not carry to the engine
#: (#3518): provider and model are one fact, the embedder, and the drop-in
#: renders the pair the store was built with, from
#: hal0.memory.embedder_record, whatever these keys say.
_EMBEDDER_KEYS = frozenset({"memory.models.embeddings_provider", "memory.models.embeddings_model"})


async def _apply_showcase_dropin(
    cs: Any, *, embedder_pending: bool = False
) -> dict[str, Any] | None:
    """Carry a changed ``[memory.models|decision|lanes]`` value to the engine.

    Those keys reach hindsight-api only through its showcase drop-in, read at
    start — persisting ``hal0.toml`` alone would leave the daemon on the old
    values. Runs only when one of them actually changed. ``None`` when nothing
    to do, which includes a save that changed only :data:`_EMBEDDER_KEYS` on a
    box with a store: those values are not rendered, so writing an identical
    drop-in would cost a memory-engine restart for nothing.
    ``embedder_pending`` says the embedder keys changed on a box with no store
    and no record, where the configured pair IS what gets rendered: the
    drop-in is written then, like any other key.

    Called inside :func:`hal0_config_txn` (the graph PUT's
    ``_propagate_extraction_slot`` precedent) so two saves cannot write their
    drop-ins in the opposite order to their ``hal0.toml`` writes. The worker
    thread cannot be cancelled, so the wait is shielded and a cancelled caller
    still waits it out before the lock is released.
    """
    if not embedder_pending and not any(
        c.path.startswith(_SHOWCASE_PREFIXES) and c.path not in _EMBEDDER_KEYS for c in cs.changes
    ):
        return None
    from hal0.memory.extraction_env import apply_showcase_dropin

    mem = cs.merged.memory
    task = asyncio.ensure_future(
        asyncio.to_thread(
            apply_showcase_dropin,
            models=mem.models,
            decision=mem.decision,
            lanes=mem.lanes,
            graph=mem.graph,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        raise


async def _embedder_status_for(cs: Any) -> dict[str, Any]:
    """Recorded-vs-configured embedder for the config a save just wrote (#3518).

    Reads the embedder record and the engine's environment only, off the
    event loop.
    """
    from hal0.memory.embedder_record import configured_embedder, embedder_status

    return await asyncio.to_thread(embedder_status, configured_embedder(cs.merged.memory.models))


def _embedder_keys_touched(cs: Any) -> set[str]:
    """The embedder keys this save's apply plan classifies (changed or not)."""
    plan = cs.plan
    listed = set(plan.get("immediate", [])) | set(plan.get("manual_restart", []))
    return listed & _EMBEDDER_KEYS


def _embedder_took_effect(status: dict[str, Any], showcase: dict[str, Any] | None) -> bool:
    """True when the engine is, after this save, on the embedder the config asks for.

    Either the configured pair is the one the store was built with (nothing
    had to move), or the box has no store and the drop-in carrying the pair
    was just written.
    """
    same = (status["recorded_provider"], status["recorded"]) == (
        status["configured_provider"],
        status["configured"],
    )
    if not same or status.get("record_error") or status.get("store_unavailable"):
        return False
    if status["source"] == "configured" and not status["recorded_at"]:
        return bool(showcase and showcase.get("written"))
    return True


def _reclass_embedder_keys(
    plan: dict[str, Any], changeset: dict[str, Any], keys: set[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Report ``keys`` as applied: out of ``manual_restart``, into ``immediate``.

    The registry classes the embedder keys for the usual case, a box with a
    store, where a save changes nothing the engine runs. This is the save
    where it did take effect, and the response has to say what happened.
    """
    plan = {
        **plan,
        "manual_restart": [k for k in plan.get("manual_restart", []) if k not in keys],
        "immediate": sorted(set(plan.get("immediate", [])) | keys),
    }
    changes = [
        {k: v for k, v in {**c, "apply_class": "immediate"}.items() if k != "note"}
        if c["path"] in keys
        else c
        for c in changeset["changes"]
    ]
    return plan, {**changeset, "changes": changes}


#: The settings prefix whose save starts the refresh-policy reconcile (ADR-0060).
_REFRESH_PREFIX = "memory.refresh."


def _kick_refresh_policy(request: Request, cs: Any) -> dict[str, Any] | None:
    """Start the refresh-policy reconcile when a ``memory.refresh.*`` value changed.

    The reconcile writes every page's trigger and the banks' config to the
    engine (:mod:`hal0.memory.refresh_runner`); it runs in hal0-api's
    background task, so the save does not wait on the engine. ``None`` when
    no such value changed; otherwise ``{"reconcile": "queued"}``, or
    ``"unavailable"`` when the task is not running (memory off, or turned off
    by its environment switch) and ``hal0 memory refresh-policy apply`` is
    the way to apply it.
    """
    if not any(c.path.startswith(_REFRESH_PREFIX) for c in cs.changes):
        return None
    runner = getattr(request.app.state, "refresh_policy_runner", None)
    if runner is None:
        return {"reconcile": "unavailable"}
    runner.kick()
    return {"reconcile": "queued"}


@router.put("", dependencies=[Depends(holds_model_store)])
async def update_settings(request: Request) -> dict[str, Any]:
    """Apply a partial update to hal0.toml.

    Body shape: any subset of ``Hal0Config`` keys. Nested objects are
    deep-merged into the current config so callers only need to send
    the keys they're changing (e.g. ``{"telemetry": {"enabled": true}}``
    flips one bit without restating the rest of ``telemetry``).

    Validation failures return ``code: "config.invalid"`` with a
    ``details`` map of per-field reasons.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            code="request.invalid_json",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.invalid_json")
    _refuse_memory_graph_keys(body)
    await _refuse_unknown_helper_slot(request, body)
    if "models" in body:
        # A model store change switches [models].store when its move ends (#3987).
        refuse_during_store_change("change the models settings")

    # One serialized RMW path for every hal0.toml writer (#1721). The txn
    # holds the shared in-process lock AND the cross-process advisory lock,
    # and hands back a config read from DISK inside both — never
    # ``app.state.hal0_config``, which any other writer may have invalidated
    # (#1717 review: a settings PUT waiting behind a ~60s graph PUT used to
    # resume on the stale cached snapshot, merge its own unrelated patch into
    # it, and overwrite the graph section the graph route had just written).
    #
    # ``compute_settings_changeset`` is the SAME function
    # ``POST /api/settings/preview`` calls (#1967/#2195/#2203/#1511-shaped
    # fixtures in tests/api/test_settings_changeset.py) — one diff, read
    # here under the write lock so it can never see a value a concurrent
    # writer is mid-changing.
    async with hal0_config_txn(request) as txn:
        try:
            cs = compute_settings_changeset(txn.config, body)
        except ValidationError as exc:
            raise ConfigInvalidError(
                "hal0 config failed schema validation",
                details=_validation_error_details(exc),
            ) from exc

        # Atomic write via the txn — which also refreshes
        # ``app.state.hal0_config`` so no writer can leave that cache stale.
        try:
            txn.save(cs.merged)
        except OSError as exc:
            raise Hal0Error(
                f"could not persist hal0 config: {exc}",
                details={"error": str(exc), "errno": getattr(exc, "errno", None)},
            ) from exc

        # #3518: the embedder keys are saved but rendered from the store's
        # record. Only on a box with no store and no record is the configured
        # pair what the drop-in carries, and there the save applies it.
        embedder_keys = _embedder_keys_touched(cs)
        embedder_changed = any(c.path in _EMBEDDER_KEYS for c in cs.changes)
        embedder = await _embedder_status_for(cs) if embedder_keys else None
        pending = bool(
            embedder_changed
            and embedder is not None
            and embedder["source"] == "configured"
            and not embedder["recorded_at"]
        )
        showcase = await _apply_showcase_dropin(cs, embedder_pending=pending)
        embedder_applied = embedder is not None and _embedder_took_effect(embedder, showcase)
        if embedder is not None and showcase is not None:
            embedder = await _embedder_status_for(cs)  # the write may have recorded it

    refresh_policy = _kick_refresh_policy(request, cs)

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        # Surface a footer chip when the operator saves the config. The
        # data field intentionally carries only the top-level keys touched
        # by the PATCH so secrets / api keys don't leak into the ring.
        await event_bus.emit(
            "system.config_save",
            "info",
            "system",
            "hal0 config saved",
            data={"keys": sorted(body.keys())},
        )

    # Issue #552 — the per-save apply plan. The UI needs to know which
    # keys are live vs. which need a service restart vs. which need a
    # manual operator action *before* it renders the success toast, so
    # the partition rides along in the response under ``_hal0.apply_plan``.
    # The top-level config dict stays the same shape — this is purely
    # additive (#545). ``cs.plan`` is byte-identical to the old inline
    # ``apply_plan(_dotted_leaf_keys(body))`` call — every touched leaf,
    # whether or not its value actually changed, classified or landed in
    # ``unknown`` (never silently dropped).
    #
    # ``_hal0.changeset`` is the newer, stricter view (#1967/#2195/#2203/
    # #1511): only leaves whose value actually changed, each with its own
    # before/after and reload class, so the UI can toast from truth
    # instead of re-deriving "what changed" from the raw PATCH body.
    config_view = _config_to_dict(cs.merged)
    plan: dict[str, Any] = dict(cs.plan)
    changeset = changeset_payload(cs)
    if embedder_applied:
        plan, changeset = _reclass_embedder_keys(plan, changeset, embedder_keys)
    config_view["_hal0"] = {"apply_plan": plan, "changeset": changeset}
    if showcase is not None:
        config_view["_hal0"]["showcase_dropin"] = showcase
    if embedder is not None and embedder_changed:
        config_view["_hal0"]["memory_embedder"] = embedder
    if refresh_policy is not None:
        config_view["_hal0"]["refresh_policy"] = refresh_policy
    return config_view


@router.post("/preview")
async def preview_settings(request: Request) -> dict[str, Any]:
    """Compute the ChangeSet a PUT with this body would apply, without writing.

    Calls :func:`hal0.api._settings_changeset.compute_settings_changeset` —
    the exact same function ``update_settings`` calls — so preview and
    apply can never disagree about what a PATCH would do (the class of bug
    behind #1967/#2195/#2203/#1511: two call sites independently deriving
    "what changed"). Body shape is identical to ``PUT /api/settings``.

    Reads against the live in-process config (``app.state.hal0_config``),
    not a fresh disk re-read under the write lock — a preview never blocks
    on, or competes with, a concurrent writer. The actual apply always
    re-reads fresh under the lock in ``update_settings``, so a preview is a
    best-effort snapshot, same caveat as any dry-run.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            code="request.invalid_json",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.invalid_json")
    _refuse_memory_graph_keys(body)

    cfg = getattr(request.app.state, "hal0_config", None)
    if cfg is None:
        cfg = load_hal0_config()
        request.app.state.hal0_config = cfg

    try:
        cs = compute_settings_changeset(cfg, body)
    except ValidationError as exc:
        raise ConfigInvalidError(
            "hal0 config failed schema validation",
            details=_validation_error_details(exc),
        ) from exc

    return {"changeset": changeset_payload(cs), "apply_plan": cs.plan}


@router.post("/reload")
async def reload_settings(request: Request) -> dict[str, Any]:
    """Re-read hal0.toml from disk into ``app.state.hal0_config``.

    Returns the freshly loaded config. Used after an external editor
    changes the TOML (the dashboard hot-edits go through PUT and don't
    need this).
    """
    try:
        cfg = load_hal0_config()
    except Hal0Error:
        # Loader raises ConfigParseError (a Hal0Error subclass) on bad
        # TOML — let the envelope middleware surface it as-is.
        raise
    request.app.state.hal0_config = cfg
    return _config_to_dict(cfg)


#: ``[network]`` keys holding one URL each, set or cleared whole by a network edit:
#: hal0's own address behind a reverse proxy, then the companion apps' (#4185).
_NETWORK_URL_KEYS = (
    "public_url",
    "comfyui_public_url",
    "hermes_public_url",
)
_NETWORK_EDIT_KEYS = frozenset({*_NETWORK_URL_KEYS, "add_origins", "remove_origins"})


def _origin_list(body: dict[str, Any], key: str) -> list[str]:
    """``body[key]`` as a list of canonical origins; any bad entry refuses the call."""
    value = body.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise BadRequest(f'"{key}" must be a list of strings')
    out: list[str] = []
    for item in value:
        try:
            origin = normalise_origin(item)
        except ValueError as exc:
            raise ConfigInvalidError(
                "hal0 config failed schema validation",
                details={"network.extra_origins": str(exc)},
            ) from exc
        if origin not in out:
            out.append(origin)
    return out


@router.post("/network")
async def edit_network(request: Request) -> dict[str, Any]:
    """Edit ``[network]`` in place, atomically (#2382).

    Body: any of ``{"public_url": str | null,
    "comfyui_public_url": str | null, "hermes_public_url": str | null,
    "add_origins": [str], "remove_origins": [str]}``. A URL key is set whole,
    or cleared with ``null`` or ``""``. Every origin is validated before anything is
    written, so a bad entry changes nothing. The removals and additions are
    applied to the ``extra_origins`` list read from disk inside
    :func:`hal0_config_txn`, never to a list the client read earlier, so two
    clients (``hal0 network origins``, the Settings page, a hand edit) cannot
    write back an origin the other removed or drop one the other added.
    ``PUT /api/settings`` with a whole list would. Returns the same shape as
    ``PUT /api/settings``, so ``_hal0.changeset.changes`` is empty when
    nothing changed.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest(
            "request body must be valid JSON",
            code="request.invalid_json",
            details={"error": str(exc)},
        ) from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object", code="request.invalid_json")
    unknown = sorted(set(body) - _NETWORK_EDIT_KEYS)
    if unknown:
        raise BadRequest(
            "unknown key(s) in a [network] edit: " + ", ".join(unknown),
            details={"allowed": sorted(_NETWORK_EDIT_KEYS)},
        )
    for url_key in _NETWORK_URL_KEYS:
        if body.get(url_key) is not None and not isinstance(body[url_key], str):
            raise BadRequest(f'"{url_key}" must be a string or null')
    add = _origin_list(body, "add_origins")
    remove = _origin_list(body, "remove_origins")

    async with hal0_config_txn(request) as txn:
        patch: dict[str, Any] = {key: body[key] for key in _NETWORK_URL_KEYS if key in body}
        if add or remove:
            kept = [o for o in txn.config.network.extra_origins if o not in remove]
            patch["extra_origins"] = [*kept, *(o for o in add if o not in kept)]
        try:
            cs = compute_settings_changeset(txn.config, {"network": patch})
        except ValidationError as exc:
            raise ConfigInvalidError(
                "hal0 config failed schema validation",
                details=_validation_error_details(exc),
            ) from exc
        if cs.changed:
            try:
                txn.save(cs.merged)
            except OSError as exc:
                raise Hal0Error(
                    f"could not persist hal0 config: {exc}",
                    details={"error": str(exc), "errno": getattr(exc, "errno", None)},
                ) from exc

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None and cs.changed:
        await event_bus.emit(
            "system.config_save",
            "info",
            "system",
            "hal0 config saved",
            data={"keys": ["network"]},
        )

    config_view = _config_to_dict(cs.merged)
    config_view["_hal0"] = {"apply_plan": cs.plan, "changeset": changeset_payload(cs)}
    return config_view


@router.get("/schema")
async def settings_schema() -> dict[str, Any]:
    """Return the pydantic JSON schema of Hal0Config.

    Lets the dashboard render field metadata (description, types,
    constraints) without hard-coding the shape. Mirrors what
    ``/api/openapi.json`` advertises but without the FastAPI envelope.
    """
    return Hal0Config.model_json_schema()


@router.get("/apply-plan")
async def get_apply_plan() -> dict[str, Any]:
    """Return the full settings-apply-plan registry (issue #552).

    Response shape::

        {
          "apply_classes": ["immediate", "service-restart", "manual-restart"],
          "registry": {
            "log_level":          {"apply_class": "immediate",       "services": []},
            "models.store":       {"apply_class": "service-restart", "services": ["slots"]},
            "slots.max_slots":    {"apply_class": "service-restart", "services": ["hal0-api"]},
            "slots.port_range_start": {"apply_class": "manual-restart", "services": []},
            ...
          }
        }

    The dashboard fetches this once on mount so each settings row can
    render the right apply badge (live / ⟳ restart <service> / ⚠
    manual restart) without a per-save server round-trip. The per-save
    partition still rides along on the PUT response as
    ``_hal0.apply_plan`` so the success toast can show the precise
    effect split for just the keys that were touched.
    """
    return {
        "apply_classes": list(APPLY_CLASSES),
        "registry": get_registry(),
    }


async def _live_target_for(request: Request, value: Any) -> bool | None:
    """Whether a ``hal0/<slot>``-style value resolves to a model-bound chain slot.

    A cold but model-bound slot counts: the route layer loads it on demand
    (#2741). Only the anchor fallback (no chain entry has a bound model) is
    reported as ``False``.

    Returns ``None`` when ``value`` isn't a virtual model reference (nothing
    to say), ``True``/``False`` otherwise.
    """
    if not isinstance(value, str) or not value.startswith("hal0/"):
        return None
    try:
        from hal0.api.routes.v1 import _normalize_loaded_models, _normalize_slot_views
        from hal0.normalize.resolver import LiveSlotResolver

        views = await _normalize_slot_views(request)
        resolver = LiveSlotResolver(
            slot_views_provider=lambda: views,
            loaded_models_provider=lambda: _normalize_loaded_models(request),
        )
        res = await resolver.resolve(value)
    except Exception:
        return None
    if res is None:
        return None
    return not (res.fallback or res.waiting)


@router.get("/fields")
async def get_settings_fields(request: Request) -> dict[str, Any]:
    """Schema-driven settings field metadata (#2108, #1967, #2195, #2203, #1511).

    One row per operator-editable ``Hal0Config`` leaf — group, label,
    description, type/enum/range, default, current value, reload class
    (``apply_class``/``services``), and secret flag — so the dashboard
    renders a labelled row for every schema key automatically instead of
    requiring a hand-authored FormRow per field.

    :func:`hal0.api._settings_fields.build_settings_fields` supplies
    everything a live config alone can answer (schema metadata + current
    value + reload class, joined from the same
    :data:`hal0.api._settings_apply.REGISTRY` ``/api/settings/apply-plan``
    serves, so the two endpoints can never disagree on a key's reload
    effect — see ``tests/api/test_settings_fields.py`` for the ratchet that
    keeps every schema leaf classified in that registry). This route adds
    the one thing that needs a live ``Request``: ``live_target``, populated
    only for a ``hal0/<slot>``-shaped current value, ``true``/``false`` for
    whether that alias currently resolves to a loaded slot — ``null`` for
    every other field. That flags #2108's fresh-install gap directly:
    ``tool_model`` defaults to ``hal0/agent``, and that slot ships unbound
    by design, so a fresh box's row renders with ``live_target: false``
    instead of the operator discovering the gap mid-chat.
    """
    cfg = getattr(request.app.state, "hal0_config", None)
    if cfg is None:
        cfg = load_hal0_config()
        request.app.state.hal0_config = cfg
    fields = build_settings_fields(cfg)
    for row in fields:
        row["live_target"] = await _live_target_for(request, row["current"])
    return {"fields": fields}


# ── Model storage (Settings → Models · FirstRun "Storage" step) ────────────
#
# ONE setting that all model consumers point at. Replaces PR #313's roots
# + pull_root with a single ``[models].store`` field; the legacy field is
# retained for round-trip compat (see ModelsConfig.effective_store).
#
# Endpoints:
#   GET  /api/settings/models/store              — current state + suggestions.
#   POST /api/settings/models/store              — set + propagate; dry-run by
#                                                  default when a move is
#                                                  required. Pass migrate=true
#                                                  (or hit /migrate) to commit.
#   POST /api/settings/models/store/migrate      — explicit migrate-then-apply.


def _store_state_payload(cfg: Hal0Config) -> dict[str, Any]:
    """Bundle current store + per-path probe + suggestion chips.

    The UI calls this on mount; firstrun calls it to render its preset
    chips. Keeping it in one helper means the dry-run POST response
    embeds the same shape so callers don't fork their render paths.

    It walks every candidate store to count its files, so routes call it
    on a worker thread, never on the event loop (#3987).
    """
    effective = cfg.models.effective_store()
    state = describe_store_state(effective)
    return {
        "store": cfg.models.store or None,
        "effective": effective,
        "fallback_active": not bool(cfg.models.store),
        "pull_root_legacy": cfg.models.pull_root,
        "current_state": state.to_dict(),
        "suggestions": build_suggestions(current=effective),
    }


@router.get("/models/store")
async def get_model_store(request: Request) -> dict[str, Any]:
    """Return the model-store setting + suggestions for the UI to render.

    The response carries:
      * ``store`` — the raw value of ``[models].store`` (``None`` when
        unset and the legacy ``pull_root`` is being used).
      * ``effective`` — the path the pull engine actually uses.
      * ``fallback_active`` — True when ``store`` is unset and we're
        riding the PR-#313 ``pull_root`` for backward compatibility.
      * ``current_state`` — probe of the effective path (exists / files
        / size / free).
      * ``suggestions`` — preset chips for firstrun + settings.
      * ``running_change`` — the store change running now (its ``source``
        and ``target``), or ``None``.
      * ``last_change`` — the outcome of the last store change (``state``
        ``completed``, ``partial`` or ``failed``, its ``source`` and
        ``target``, and ``migration`` or ``error``), or ``None``. It is kept on
        disk, so it outlives a restart; a change that a stop cut off before it
        could record its end reads ``interrupted``. A caller that dropped its
        request, or stopped waiting, learns the result here (#3987).
    """
    cfg = getattr(request.app.state, "hal0_config", None)
    if cfg is None:
        cfg = load_hal0_config()
        request.app.state.hal0_config = cfg
    payload = await asyncio.to_thread(_store_state_payload, cfg)
    payload["running_change"] = running_store_change()
    # This process's last change, else the one on record: a caller that got
    # "still running" learns the outcome after a restart too (#3987).
    payload["last_change"] = getattr(
        request.app.state, "model_store_last_change", None
    ) or await asyncio.to_thread(recorded_store_change)
    return payload


def _active_downloads(request: Request) -> list[str]:
    """Ids of the model pulls and image-model installs still running in this process."""
    active: list[str] = []
    for attr in ("model_pull_jobs", "image_install_jobs"):
        jobs = getattr(request.app.state, attr, None) or {}
        for model_id, job in list(jobs.items()):
            if getattr(job, "state", None) in ("queued", "running"):
                active.append(str(model_id))
    return sorted(active)


def _refuse_while_downloading(request: Request) -> None:
    """Answer 409 ``models.store_busy`` while a download could still land in the store.

    A pull resolves the store when it starts and renames its file into place
    when it ends, so one that finishes during a move lands in the old store
    after the move has passed it, and one that spans the switch renames across
    filesystems (#3987).
    """
    active = _active_downloads(request)
    if active:
        raise Conflict(
            "the model store cannot be moved while a download is running; wait for "
            f"{', '.join(active)} to finish, or cancel it, then move the store",
            code="models.store_busy",
            details={"downloads": active},
        )


async def _running_slots_that(
    request: Request, mounts_the_store: Callable[[dict[str, Any]], bool]
) -> list[str] | None:
    """Slots ``mounts_the_store`` names that are not stopped, or ``None`` when unsure.

    Only ``offline`` counts as stopped: a slot in ``error`` may still have its
    container up, or be restarted. An ``offline`` slot whose unit is active
    counts too (a start-up adoption that found nothing to adopt leaves one),
    and so does a slot whose config cannot be read, which may be one. A unit
    probe that cannot answer makes the whole answer ``None``.
    """
    from hal0.slots.state import SlotState

    slot_manager = getattr(request.app.state, "slot_manager", None)
    if slot_manager is None:
        return []
    try:
        configs, unreadable = await slot_manager.iter_configs_detailed()
        snapshots = await slot_manager.list()
        # The test may read the profile catalog: off the event loop.
        named = await asyncio.to_thread(
            lambda: {
                str(c.get("name") or "")
                for c in configs
                if isinstance(c, dict) and mounts_the_store(c)
            }
        )
        named.update(unreadable)
        running: list[str] = []
        unit_is_active = getattr(slot_manager, "unit_is_active", None)
        for snap in snapshots:
            if snap.name not in named:
                continue
            if snap.state != SlotState.OFFLINE or (
                callable(unit_is_active) and await unit_is_active(snap.name)
            ):
                running.append(snap.name)
    except Exception:
        return None
    return sorted(running)


async def _running_image_slots(request: Request) -> list[str] | None:
    """Image editor slots that are not stopped, or ``None`` when the slots cannot be read.

    The image editor keeps its data under ``<store>/comfyui`` and bind-mounts
    folders from it, so a move while it runs copies past files it is still
    writing and leaves its mounts on folders the move then removes (#3987).
    A load of the editor that has passed its check holds the store itself
    until its slot reports ``starting``.
    """
    from hal0.slots._cfg_helpers import is_image_editor_cfg

    return await _running_slots_that(request, is_image_editor_cfg)


async def _running_flm_slots(
    request: Request, flm_store: str | None, source: str | None
) -> list[str] | None:
    """Running FLM (NPU) slots over stores this move carries, or ``None`` when unsure.

    They bind-mount the FLM store. When the move carries it, a copy across
    filesystems would delete files under a live mount, and on one filesystem
    the slot would mount the old place again on its next start (#4174). A load
    of such a slot that has passed its check holds the store itself until its
    slot reports ``starting``. An explicit slot override counts if it names
    the moving FLM store or another path the model store move carries.
    """
    from hal0.providers.flm import slot_flm_store
    from hal0.registry.model_store import flm_store_is_carried, same_flm_store
    from hal0.slots._cfg_helpers import is_flm_slot_cfg

    def mounts_it(cfg: dict[str, Any]) -> bool:
        if not is_flm_slot_cfg(cfg):
            return False
        mounted = slot_flm_store(cfg)
        return flm_store_is_carried(mounted, source) or (
            flm_store is not None and same_flm_store(mounted, flm_store)
        )

    return await _running_slots_that(request, mounts_it)


def _refuse_while_image_editor_runs(running: list[str] | None) -> None:
    """Answer 409 ``models.store_busy`` while the image editor's container runs (#3987)."""
    if running is None:
        raise Conflict(
            "the model store cannot be moved now: the slot list could not be read to "
            "check that the image editor is stopped; retry shortly",
            code="models.store_busy",
            details={"image_slots": None},
        )
    if running:
        raise Conflict(
            "the model store cannot be moved while the image editor is running: unload "
            f"the {', '.join(running)} slot, then move the store",
            code="models.store_busy",
            details={"image_slots": running},
        )


def _refuse_while_flm_slots_run(running: list[str] | None) -> None:
    """Answer 409 ``models.store_busy`` while an FLM slot runs over a moving FLM store (#4174)."""
    if running is None:
        raise Conflict(
            "the model store cannot be moved now: the slot list could not be read "
            "to check that no NPU slot uses a store carried by the move; retry shortly",
            code="models.store_busy",
            details={"npu_slots": None},
        )
    if running:
        raise Conflict(
            "the model store cannot be moved while an NPU slot uses an FLM store "
            f"that moves with it: unload the {', '.join(running)} slot(s), "
            "then move the store",
            code="models.store_busy",
            details={"npu_slots": running},
        )


def _flm_store_plan(models: Any, *, source: str | None, target: str) -> FlmStorePlan:
    """What a change from ``source`` to ``target`` does with the FLM store (#4174)."""
    from hal0.config.paths import default_flm_models_dir

    return plan_flm_store_move(
        (models.flm_store or "").strip(),
        environment=os.environ.get("HAL0_FLM_MODELS_DIR", "").strip(),
        default=default_flm_models_dir(),
        source=source,
        target=target,
    )


@router.post("/models/store")
async def set_model_store(request: Request) -> dict[str, Any]:
    """Set ``[models].store`` and propagate to every consumer.

    Body::

        {"path": "/mnt/ai-models", "migrate": false}

    Validation:
      * ``path`` must be a non-empty absolute string. Must exist, be a
        directory, be readable + writable. Empty string is rejected — to
        clear the override and fall back to the legacy ``pull_root``,
        pass the literal ``pull_root`` value.
      * If the effective store currently has files and they don't yet
        live at ``path``, a migration is required.

    Behaviour:
      * **Dry-run** (default, ``migrate=false``): when a move is needed,
        responds 200 with ``{status: "needs_migration", plan: {...}}``
        and does NOT touch hal0.toml or files. The UI renders a
        confirmation modal.
      * **Apply** (``migrate=true`` OR no move needed):
        1. Move files (if needed) atomically.
        2. Persist hal0.toml.

      The order is move-first / persist-last so a failed move leaves
      the prior config + bytes in place. Slot containers observe the
      new path on their next restart.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    # Before the move ran off the event loop nothing else ran during one; now
    # the API stays up, so no second change may start while one runs (#3987).
    refuse_during_store_change("retry the change")

    raw_path = body.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BadRequest(
            "'path' must be a non-empty absolute path string",
            code="config.invalid",
        )
    path = raw_path.strip()
    migrate = bool(body.get("migrate", False))

    candidate = Path(path)
    if not candidate.is_absolute():
        raise BadRequest(
            f"store path {path!r} must be absolute",
            code="config.invalid",
            details={"path": path},
        )
    if not candidate.exists():
        raise BadRequest(
            f"store path {path!r} does not exist",
            code="models.store_missing",
            details={"path": path},
        )
    if not candidate.is_dir():
        raise BadRequest(
            f"store path {path!r} is not a directory",
            code="models.store_not_directory",
            details={"path": path},
        )
    if not os.access(candidate, os.R_OK):
        raise BadRequest(
            f"store path {path!r} is not readable",
            code="models.store_unreadable",
            details={"path": path},
        )
    if not os.access(candidate, os.W_OK):
        raise BadRequest(
            f"store path {path!r} is not writable",
            code="models.store_unwritable",
            details={"path": path},
        )

    # Read from disk, not the startup cache: the change compares this store
    # with a fresh read once it holds the store, and both must agree (#3987).
    current = await asyncio.to_thread(load_hal0_config)
    prev_effective = current.models.effective_store()

    # The plan walks the whole current store to count it (#3987).
    plan = await asyncio.to_thread(plan_migration, current=prev_effective, target=path)

    # Dry-run: confirm needed-migration before touching anything.
    if plan.needed and not migrate:
        return {
            "status": "needs_migration",
            "plan": {
                "source": plan.source,
                "target": plan.target,
                "files_count": plan.files_count,
                "size_bytes": plan.size_bytes,
                "same_filesystem": plan.same_filesystem,
            },
            "state": await asyncio.to_thread(_store_state_payload, current),
        }

    return await _apply_store_change(
        request=request,
        path=path,
        planned_from=prev_effective,
        plan=plan,
    )


@router.post("/models/store/migrate")
async def migrate_model_store(request: Request) -> dict[str, Any]:
    """Explicit migrate-then-apply endpoint.

    Body::

        {"path": "/new/path"}

    Equivalent to POST ``/models/store`` with ``migrate=true``. Exists
    as a standalone route so the UI's confirmation modal has a clean
    URL to fire at after the dry-run round-trip.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    body["migrate"] = True
    # Replay the body through the regular setter — the JSON parse +
    # validation surface is single-sourced there.
    request._json = body  # type: ignore[attr-defined]

    async def _replayed_json() -> Any:
        return body

    request.json = _replayed_json  # type: ignore[assignment]
    return await set_model_store(request)


# Store changes running now. The loop keeps only weak references to tasks, and
# a change outlives its request once the caller goes away (#3987).
_STORE_CHANGES: set[asyncio.Task[dict[str, Any]]] = set()


def _switched_now(target: str, flm_moving: dict[str, str] | None) -> tuple[bool, bool]:
    """``(store, flm_store)``: whether hal0.toml names a change's targets now (#4174)."""
    try:
        models = load_hal0_config().models
    except Exception:
        return False, False
    store = _same_place(models.effective_store() or "", target)
    flm = bool(flm_moving) and _same_place((models.flm_store or "").strip(), flm_moving["to"])
    return store, flm


def _store_change_done(
    task: asyncio.Task[dict[str, Any]],
    *,
    app: Any,
    source: str | None,
    target: str,
    flm_moving: dict[str, str] | None = None,
) -> None:
    """Release the store, and record how the change ended for ``GET /models/store``.

    A change that ends without its switch (stopped, or failed) keeps on record
    where it was moving the FLM store (``flm_moving``): its worker thread may
    still finish moving the folder after the stop, and an NPU slot start then
    has to know (#4174).
    """
    _STORE_CHANGES.discard(task)
    end_store_change()
    outcome: dict[str, Any] = {"source": source, "target": target, "finished_at": time.time()}
    unfinished: dict[str, Any] = {}
    stopped = "the change was stopped before it finished"
    if task.cancelled() or task.exception() is not None:
        # Whether the switch happened is read from the setting now, not from
        # where the task stopped: a stop past the config write (during the
        # link step, the re-point or the rescan) leaves it switched.
        switched, flm_switched = _switched_now(target, flm_moving)
        if switched:
            stopped = (
                "the change was stopped after it switched the store, before it finished; "
                "run the same move again to finish it"
            )
        if flm_moving:
            state = "moved" if flm_switched else "not_switched"
            unfinished = {"flm_store": {"state": state, **flm_moving}}
    if task.cancelled():
        outcome.update(state="failed", error=stopped, **unfinished)
    elif (exc := task.exception()) is not None:
        # Also seen by the request when it is still waiting; logged here for
        # the case where nobody is.
        log.warning("settings.store_change_failed", exc_info=exc)
        outcome.update(
            state="failed",
            error=getattr(exc, "message", None) or str(exc),
            code=getattr(exc, "code", None),
            **unfinished,
        )
    else:
        result = task.result()
        state = "partial" if result.get("status") == "partial" else "completed"
        outcome.update(
            state=state, migration=result.get("migration"), flm_store=result.get("flm_store")
        )
    app.state.model_store_last_change = outcome
    record_store_change(outcome)


async def _apply_store_change(
    *,
    request: Request,
    path: str,
    planned_from: str | None,
    plan: MigrationPlan,
) -> dict[str, Any]:
    """Move the files (if any), then switch ``[models].store``, off the event loop.

    The move, the rescan and the state probe run on worker threads, so the
    API keeps answering while a move to another filesystem copies for
    minutes (#3987). The change holds the store for its whole run
    (:func:`hal0.registry.model_store.begin_store_change`): another store
    change, a ``[models]`` write, a model delete or scan, and a new download
    all get a 409 meanwhile, and a move does not start while a download runs.
    The change runs in its own task, shielded from this request: once files
    start to move, the setting has to follow them even if the caller goes
    away, or the models would sit where hal0.toml does not point. It does not
    outlive hal0-api: a stop ends it before the setting switches, with the
    entries moved so far at the new store and the rest still in the old one
    (a copy cut off part-way sits under a temporary name the next move
    removes), and running the change again moves the rest and switches.
    """
    source = plan.source or planned_from
    # What the change does with the FLM store, read before the claim so the
    # claim can name it, and checked against the fresh read after it (#4174).
    before = await asyncio.to_thread(load_hal0_config)
    flm = _flm_store_plan(before.models, source=source, target=path)
    if plan.needed and flm.state == "pinned":
        # The move would carry an FLM store that an environment variable names,
        # and hal0 cannot rewrite the variable to follow it.
        from hal0.config.paths import api_env

        raise Conflict(
            f"HAL0_FLM_MODELS_DIR names the FLM store {flm.current}, which lies inside the "
            "model store and would move with it, but hal0 cannot rewrite an environment "
            f"variable. Move the FLM store out of the model store, or remove the variable "
            f"from {api_env()} and set [models].flm_store instead (restart hal0-api to "
            "read the file again), then move the store",
            code="models.flm_store_pinned",
            details={"flm_store": flm.current, "env_file": str(api_env())},
        )
    if plan.needed and flm.state == "moves" and flm.entry == "":
        # An FLM store that is the model store itself shares its folder with the
        # other models; a move with entries left behind would hide FLM folders.
        raise Conflict(
            f"[models].flm_store names the model store itself ({flm.current}), so FLM "
            "and the other models share one folder. Point [models].flm_store at a folder "
            "inside it (the installer uses <store>/flm/models) and move the FLM models "
            "there, then move the store",
            code="models.flm_store_is_the_store",
            details={"flm_store": flm.current},
        )
    flm_moves = plan.needed and flm.state == "moves"
    flm_moving = {"from": flm.current, "to": flm.target} if flm.state == "moves" else None
    # The same move run again after a stop past its config write: the setting
    # already names the new place, and only the record still names the old one
    # flm's cache link may point at. Read before this change's own record
    # replaces it.
    flm_moved_from = None
    if flm.state == "moves" and flm.target and _same_place(flm.current, flm.target):
        flm_moved_from = _flm_store_moved_from(
            flm.current, await asyncio.to_thread(recorded_store_change)
        )
    # Again: the plan before this awaited a thread. From this check to the
    # claim nothing awaits, so no other change or download can get in between.
    refuse_during_store_change("retry the change")
    if plan.needed:
        _refuse_while_downloading(request)
    moving_flm = flm.current if flm_moves else None
    begin_store_change(source=source, target=path, flm_store=moving_flm, move_files=plan.needed)
    try:
        if plan.needed:
            # Claimed first, then looked: an editor load that starts from now on
            # refuses on the claim, and one already on its way holds the store,
            # which the claim refused; so the look cannot miss an editor that
            # started while it awaited the slot list. The same holds for an NPU
            # slot over an FLM store the move carries.
            _refuse_while_image_editor_runs(await _running_image_slots(request))
            _refuse_while_flm_slots_run(await _running_flm_slots(request, moving_flm, source))
        # A change that ran while this request was planning moved the store
        # under the plan: its source is no longer where the models are.
        fresh = await asyncio.to_thread(load_hal0_config)
        if fresh.models.effective_store() != planned_from:
            raise Conflict(
                "the model store changed while this request was being planned; "
                "check the store and retry",
                code="models.store_changed",
                details={"planned_from": planned_from, "now": fresh.models.effective_store()},
            )
        if _flm_store_plan(fresh.models, source=source, target=path) != flm:
            raise Conflict(
                "the FLM store setting changed while this request was being planned; "
                "check it and retry",
                code="models.store_changed",
                details={"planned_flm_store": flm.current},
            )
        running: dict[str, Any] = {
            "state": "running",
            "source": source,
            "target": path,
            "started_at": time.time(),
        }
        if flm_moving:
            # On disk, so a start of an NPU slot after a kill can tell whether
            # this change had taken the FLM folder away from the setting.
            running["flm_store"] = {"state": "moving", **flm_moving}
        kept = record_store_change(running)
        task = asyncio.create_task(
            _move_then_switch(
                request=request, path=path, plan=plan, flm=flm, flm_moved_from=flm_moved_from
            )
        )
    except BaseException:
        end_store_change()
        raise
    _STORE_CHANGES.add(task)
    task.add_done_callback(
        functools.partial(
            _store_change_done,
            app=request.app,
            source=source,
            target=path,
            flm_moving=flm_moving,
        )
    )
    result = await asyncio.shield(task)
    if not kept:
        # The record on disk could not be written: say so, since last_change
        # will be lost with this process.
        result = {
            **result,
            "outcome_kept": False,
            "warning": (
                "the outcome of this change could not be written to disk, so "
                "GET /api/settings/models/store will not report it after a restart"
            ),
        }
    return result


def _same_place(a: str, b: str) -> bool:
    return os.path.normpath(a) == os.path.normpath(b)


def _flm_store_moved_from(current: str, record: dict[str, Any] | None) -> str | None:
    """Where the change on record moved the FLM store ``current`` from, if it did (#4174).

    A kill between the config write and the link step leaves the setting on
    the new place and flm's cache link on the old one; running the same move
    again finds the FLM store already where it belongs, and the link step
    needs the old place, which only the record still names.
    """
    if not record or record.get("state") not in NOT_FINISHED:
        return None  # a finished change ran its own link step
    flm = record.get("flm_store")
    if not isinstance(flm, dict):
        return None
    old, new = flm.get("from"), flm.get("to")
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
        return None
    if _same_place(new, current) and not _same_place(old, current):
        return old
    return None


def _flm_store_moved(
    flm: FlmStorePlan, migration: dict[str, Any] | None, *, moved_from: str | None = None
) -> tuple[str | None, dict[str, Any]]:
    """``(new flm_store or None, reply)``: whether the FLM store moved with the store (#4174).

    It moved when this run moved the store entry that holds it (also where
    its old copy could not be removed), or when an earlier run had: its old
    place is gone and its new one is there, or the setting already names its
    place below the new store (the same move run again after a stop past its
    config write; ``moved_from`` is where that change moved it from). An FLM
    store that is the store itself moved when nothing failed. Otherwise it is
    still at its old place, and ``[models].flm_store`` keeps naming it.
    """
    # ``pinned`` only stops a move; a switch with nothing to move leaves it.
    state = "left_alone" if flm.state == "pinned" else flm.state
    reply: dict[str, Any] = {"state": state, "from": flm.current}
    if flm.reason:
        reply["reason"] = flm.reason
    if flm.state != "moves" or not flm.target:
        return None, reply
    if _same_place(flm.current, flm.target):
        if not moved_from:
            # The same store saved again with nothing to finish: nothing moved now.
            reply.update(state="unchanged")
            return None, reply
        reply.update(state="moved", to=flm.target)
        reply["from"] = moved_from
        return flm.target, reply
    moved = set((migration or {}).get("moved") or [])
    if flm.entry == "":
        whole = not (migration and migration.get("failed"))
    else:
        whole = flm.entry in moved or (
            not os.path.lexists(flm.current) and os.path.isdir(flm.target)
        )
    if not whole:
        reply.update(state="left_alone", reason="not_moved")
        return None, reply
    reply.update(state="moved", to=flm.target)
    return flm.target, reply


async def _follow_moved_flm_store(
    new_flm_store: str, reply: dict[str, Any], *, old_store: str, lock_held: bool = False
) -> None:
    """After the switch: point flm's host cache at the moved FLM store, and check ownership.

    The link follows only when it pointed at ``old_store``. A copy across
    filesystems is written by hal0-api's account, which cannot hand the
    folders to the FLM container's account, and a rerun may finish a copy a
    stopped run began; so whenever the FLM store ended up moved, say when the
    container cannot write it, with the command that does (#4174).
    """
    from hal0.providers.flm import (
        _folders_the_container_cannot_write,
        repoint_flm_link_after_store_move,
    )

    if not _same_place(old_store, new_flm_store):
        reply["link"] = await asyncio.to_thread(
            functools.partial(
                repoint_flm_link_after_store_move, old_store, new_flm_store, lock_held=lock_held
            )
        )
    blocked, unreadable = await asyncio.to_thread(
        _folders_the_container_cannot_write, new_flm_store
    )
    if blocked or unreadable:
        reply["warning"] = (
            f"the NPU container cannot write {blocked} folder(s) of the moved FLM store "
            f"{new_flm_store}"
            + (f" ({unreadable} could not be read)" if unreadable else "")
            + "; run `sudo hal0 doctor perms --fix` before the next FLM pull"
        )


@contextlib.asynccontextmanager
async def _hold_flm_store_lock() -> AsyncIterator[None]:
    """Hold flm's cache-move lock across awaits (#4316).

    ``hal0 doctor perms --fix`` moves flm's cache into the FLM store from
    another process, under :func:`~hal0.providers.flm._flm_store_lock` (#4287).
    A store move that carries the FLM store holds it for the file move, the
    hal0.toml switch and the link re-point. The lock is a thread lock plus an
    ``flock``, so one worker thread takes it, parks, and releases it when the
    section ends; the event loop never blocks on it. A second mover waits up to
    ten seconds, then ``FLMStoreLinkError`` stops this move before it has
    changed anything.
    """
    from hal0.config.paths import default_flm_models_dir
    from hal0.providers.flm import _flm_store_lock

    loop = asyncio.get_running_loop()
    acquired: asyncio.Future[None] = loop.create_future()
    release = threading.Event()

    def hold() -> None:
        try:
            with _flm_store_lock(default_flm_models_dir()):
                loop.call_soon_threadsafe(acquired.set_result, None)
                release.wait()
        except BaseException as exc:
            if not acquired.done():
                loop.call_soon_threadsafe(acquired.set_exception, exc)
            else:
                raise

    worker = loop.run_in_executor(None, hold)
    try:
        await acquired
        yield
    finally:
        release.set()
        await asyncio.shield(worker)


async def _move_then_switch(
    *,
    request: Request,
    path: str,
    plan: MigrationPlan,
    flm: FlmStorePlan | None = None,
    flm_moved_from: str | None = None,
) -> dict[str, Any]:
    """Move files (if any) → persist hal0.toml.

    Failure semantics:
      * Every entry fails → 500 envelope; hal0.toml untouched.
      * Some entries fail → the store switches for the rest, and the reply
        and ``last_change`` say ``partial``; the failed entries stay in the
        old store, listed under ``migration.failed`` (#3987).

    Slot containers mount the store path; they observe the new value on
    their next restart (the apply-plan badge tells the operator).

    Lock scope (#1721). The file move is deliberately kept OUTSIDE the config
    lock and only the read-modify-write is serialized: a real multi-file store
    migration can run for minutes, and holding the one hal0.toml lock across it
    would stall every other config writer — including the API's own settings
    and memory/graph routes — for the whole move. Nothing in the move reads or
    writes hal0.toml, so it needs no protection; what needed fixing was the
    save, which used to persist ``current`` — a snapshot taken BEFORE the move,
    possibly minutes stale and possibly the startup ``app.state`` cache — and
    could therefore erase a concurrent writer's section. The txn below re-reads
    from disk under the lock and applies only ``[models].store`` to that fresh
    config, so a concurrent settings/graph/auth/channel write survives and the
    critical section stays as short as every other writer's.
    """
    # One critical section when the move carries the FLM store (#4316): the file
    # move, the hal0.toml switch and the link re-point. ``hal0 doctor perms --fix``
    # takes the same lock from another process and reads ``flm_store`` after it
    # has it, so it sees either the old store with the models still in it or the
    # new store with the link moved, never the old setting over moved models.
    holds_flm_store = flm is not None and flm.state == "moves"
    async with _hold_flm_store_lock() if holds_flm_store else contextlib.nullcontext():
        migration_result_dict: dict[str, Any] | None = None
        if plan.needed:
            try:
                mig = await asyncio.to_thread(execute_migration, plan)
            except OSError as exc:
                raise Hal0Error(
                    f"migration failed: {exc}",
                    code="models.store_migration_failed",
                    details={
                        "source": plan.source,
                        "target": plan.target,
                        "error": str(exc),
                    },
                ) from exc
            if mig.failed and not mig.moved:
                raise Hal0Error(
                    f"migration moved no files; first failure: {mig.failed[0]}",
                    code="models.store_migration_failed",
                    details={
                        "source": plan.source,
                        "target": plan.target,
                        "failed": mig.failed,
                    },
                )
            migration_result_dict = {
                "source": mig.source,
                "target": mig.target,
                "moved": list(mig.moved),
                "failed": list(mig.failed),
                # Moved whole, but the old copy could not be removed (#3987).
                "left_behind": list(mig.left_behind),
            }

        # The FLM store follows the files when the move carried it (#4174): its key
        # is rewritten in the same write as ``store``, so the two never disagree.
        new_flm_store: str | None = None
        flm_reply: dict[str, Any] | None = None
        if flm is not None:
            new_flm_store, flm_reply = _flm_store_moved(
                flm, migration_result_dict, moved_from=flm_moved_from
            )

        # Persist hal0.toml — short critical section, fresh read (see the
        # lock-scope note in this function's docstring).
        async with hal0_config_txn(request) as txn:
            fresh = txn.config
            new_models_raw = dict(fresh.models.model_dump(mode="python"))
            new_models_raw["store"] = path
            if new_flm_store is not None:
                new_models_raw["flm_store"] = new_flm_store
            try:
                merged_models = fresh.models.__class__.model_validate(new_models_raw)
            except ValidationError as exc:
                raise ConfigInvalidError(
                    "models config failed schema validation",
                    details=_validation_error_details(exc),
                ) from exc
            merged = fresh.model_copy(update={"models": merged_models})
            try:
                txn.save(merged)
            except OSError as exc:
                raise Hal0Error(
                    f"could not persist hal0 config: {exc}",
                    details={"error": str(exc), "errno": getattr(exc, "errno", None)},
                ) from exc

        # Only after the write: a failed write leaves the store, the FLM store and
        # flm's host link as they were.
        if flm is not None and new_flm_store is not None and flm_reply is not None:
            await _follow_moved_flm_store(
                new_flm_store,
                flm_reply,
                old_store=flm_moved_from or flm.current,
                lock_held=holds_flm_store,
            )

    registry = getattr(request.app.state, "model_registry", None)
    # The moved models' registry paths follow them, still inside the change's
    # hold: each row pointed at its file in the old store, and the rescan below
    # skipped the moved file as an id collision, so no slot could load a model
    # that moved (#4206). The old store is the one the setting named until
    # now, so this is no guess: every path below it whose file has left it and
    # sits at the same place below the new store is re-pointed. That covers
    # what this run moved and what a run stopped before its switch had already
    # moved (its copy ends on a worker thread hal0-api cannot cancel). An entry
    # still in the old store, or not at the new one, keeps its path.
    # What this change moved whole is the store's now, also where its old copy
    # could not be removed (``left_behind``): the operator named this move, so
    # those rows follow without waiting for the old place to be gone.
    repointed: list[str] = []
    if plan.source and os.path.normpath(plan.source) != os.path.normpath(path):
        moves = [(plan.source, path)]
        rebase = getattr(registry, "rebase_paths", None)
        if callable(rebase):
            try:
                changed: set[str] = set()
                moved_names = (migration_result_dict or {}).get("moved") or []
                if moved_names:
                    entry_moves = [
                        (os.path.join(plan.source, name), os.path.join(path, name))
                        for name in moved_names
                    ]
                    changed.update(
                        await asyncio.to_thread(rebase, entry_moves, require_old_gone=False)
                    )
                changed.update(await asyncio.to_thread(rebase, moves))
                repointed = sorted(changed)
            except Exception:
                log.warning("settings.store_rebase_failed", exc_info=True)
        await asyncio.to_thread(tombstones.rebase, moves)

    # A store change usually means model files already live at the new path
    # (that's why the operator pointed hal0 there). Register them NOW —
    # auto_scan_on_start was the only other automatic trigger, so without
    # this the settings change silently did nothing until the next api
    # restart and slots kept failing with "model file not found" against
    # stale registry paths.
    scan_result: dict[str, Any] | None = None
    if registry is not None:
        try:
            from hal0.registry.discover import scan_and_register

            # Reads the header of every model file under the new store.
            scan_result = await asyncio.to_thread(scan_and_register, registry, merged.models)
        except Exception:
            log.warning("settings.store_rescan_failed", exc_info=True)
    if scan_result is not None:
        from hal0.services.models_service import emit_relink_events

        await emit_relink_events(
            getattr(request.app.state, "events", None), scan_result, source="store change"
        )

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "system.config_save",
            "info",
            "system",
            f"models.store → {path}",
            data={
                "store": path,
                # The store it replaced, so a later scan can name it as a
                # former store (#4206).
                "previous_store": plan.source,
                "migrated_files": len(migration_result_dict["moved"])
                if migration_result_dict
                else 0,
                "scan_added": len((scan_result or {}).get("added", [])),
            },
        )

    return {
        # Some entries failed and stay in the old store (migration.failed), or
        # moved but left their old copy behind (migration.left_behind): the
        # switch went ahead for the rest (#3987).
        "status": "partial"
        if migration_result_dict
        and (migration_result_dict["failed"] or migration_result_dict["left_behind"])
        else "ok",
        "config": _config_to_dict(merged),
        "state": await asyncio.to_thread(_store_state_payload, merged),
        "migration": migration_result_dict,
        # Models whose registry paths now point into the new store (#4206).
        "repointed": repointed,
        # What the change did with the FLM (NPU) store (#4174).
        "flm_store": flm_reply,
        "scan": scan_result,
    }
