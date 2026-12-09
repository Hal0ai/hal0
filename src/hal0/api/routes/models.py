"""Model registry endpoints (mounted under /api/models).

This is the *internal* models surface for the dashboard — distinct from
OpenAI-compat `/v1/models`.  Aggregates entries from every configured
upstream so the dashboard's Models view shows what's actually reachable,
plus any locally-registered models from the ModelRegistry.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError

from hal0.api._audit import record_action
from hal0.api.deps import holds_model_store
from hal0.api.middleware.error_codes import BadRequest, NotFound
from hal0.config.loader import load_hal0_config
from hal0.model_meta import derive_model_provider
from hal0.registry import pull_jobs as _pull_jobs
from hal0.registry.curated import CURATED_MODELS
from hal0.registry.discover import is_comfyui_asset
from hal0.registry.fileset import SHARD_RE
from hal0.registry.model_store import refuse_during_store_change
from hal0.registry.pull import ImageAsset, PullInvalidSource
from hal0.registry.update_check import (
    evaluate_model_update,
    fetch_remote_lfs_shas,
    load_shard_shas,
    resplit_first_parts,
)
from hal0.runners import RUNNER_IMAGES as _runner_images_registry
from hal0.services import models_service as _svc
from hal0.slots.capacity import estimate_file_size_kv_mb, gtt_feasibility_verdict
from hal0.upstreams.huggingface import hf_token_from_env

# See slots.py for the writer-gate rationale.

router = APIRouter()

log = logging.getLogger(__name__)


# ── durable pull-job store (#626 / #MR-1) ─────────────────────────────────────
#
# The snapshot writer lives in registry.pull (``persist_pull_job``/
# ``pull_job_file``) so ``run_pull`` persists terminal state for EVERY caller —
# the dashboard route AND the installer/bundle-tier pulls that call run_pull
# directly. The full pull-job orchestration (start/track/update/cancel flows,
# the disk-fallback READ path ``load_persisted``/``reconcile_persisted``) now
# lives in ``hal0.registry.pull_jobs``; the route handlers below are thin shells
# over it and the underscore names are re-bound below.


# ── service-layer bindings (P3-routers §J) ───────────────────────────────────
#
# The registry classification, row-serialisation, scan-commit and delete-cascade
# logic moved to ``hal0.services.models_service``; the HuggingFace/FLM pull-job
# orchestration (source/capability resolution, registry seeding, task scheduler,
# progress-event wrapper, terminal emit, persisted-snapshot fallback, FLM pull)
# moved to ``hal0.registry.pull_jobs`` — so the route handlers below are
# request→service→envelope shells. These module-level underscore names keep the
# handler bodies reading as thin call sites, preserve the monkeypatch seams the
# test-suite depends on (``routes.models._run_pull_with_events``), and preserve
# the ``hal0.api.__init__`` import of ``_run_pull_with_events``/
# ``_schedule_pull_task``. New callers should import from the service modules
# (``hal0.services.models_service`` / ``hal0.registry.pull_jobs``) directly.
_ALIAS_NAMES = _svc.ALIAS_NAMES
_FLM_DISPATCH_TYPE = _svc.FLM_DISPATCH_TYPE
_MODALITY_TO_SLOT_TYPE = _svc.MODALITY_TO_SLOT_TYPE
_is_alias = _svc.is_alias
_dispatch_type = _svc.dispatch_type
_model_to_dict = _svc.model_to_dict
_lazy_quant = _svc.lazy_quant
_pull_entry = _svc.pull_entry
_speed_for_entry = _svc.speed_for_entry
_eta_for_entry = _svc.eta_for_entry
_hf_repo_for_model = _svc.hf_repo_for_model
_suggest_id_from_path = _svc.suggest_id_from_path

# Runner-key registry (UI-API-1 item 2): the set of valid ``preferred_runner``
# keys the model PUT validates against. Bound here so the handler reads as a
# thin membership check.
_RUNNER_IMAGES = _runner_images_registry

# Pull-job orchestration bindings (P3-routers §J → hal0.registry.pull_jobs).
_load_persisted_pull_job = _pull_jobs.load_persisted
_reconcile_persisted_pull_job = _pull_jobs.reconcile_persisted
_resolve_pull_source = _pull_jobs.resolve_pull_source
_resolve_pull_capability = _pull_jobs.resolve_pull_capability
_seed_registry_from_body = _pull_jobs.seed_registry_from_body
_resolve_pull_source_with_body = _pull_jobs.resolve_pull_source_with_body
_schedule_pull_task = _pull_jobs.schedule_pull_task
_run_pull_with_events = _pull_jobs.run_pull_with_events
_emit_terminal_pull_event = _pull_jobs.emit_terminal_pull_event
_speed_bps = _pull_jobs.speed_bps
_eta_s = _pull_jobs.eta_s
_start_flm_pull = _pull_jobs.start_flm_pull


# ── typed command bodies (typed-bodies inc-3) ────────────────────────────────
#
# House pattern (precedent: config.py / settings.py):
# parse the body by hand exactly as before (so a malformed-JSON / non-object
# body keeps its existing 400 + hal0 envelope), then run the parsed dict
# through a pydantic model and translate ``ValidationError`` into the SAME
# ``BadRequest`` (status + code) the site already raises for the equivalent
# bad-value case today. Deliberately NOT FastAPI body-params — every site
# below already 400s on bad input with the typed envelope, and body-params
# would flip that to FastAPI's 422 + a different envelope shape.
#
# LEFT LOOSE (not typed here — already screened downstream, typing would
# duplicate + risk drifting out of sync with the real boundary):
#   - create_model  — ``Model(**body)`` IS the validation (registry.store.Model
#     is the pydantic schema of record for a model row).
#   - update_model  — ``registry.update()`` re-validates through the same
#     ``Model`` schema; ``_svc.screen_model_write`` additionally screens the
#     file facts (a ``defaults`` table or a tuning key is a 422) and the
#     vision↔mmproj pairing.
#   - add-from-path / inspect / validate — thin route shells whose body
#     shape is screened inside ``hal0.services.models_service``
#     (``add_from_path`` / ``inspect_hf_repo`` / ``screen_model_write``).
#   - scan (plain ``POST /scan``) — already defensive by design: any body
#     read failure or a non-list ``rows`` falls back to the old
#     roots-walk auto-scan rather than 400ing; that fallback IS the
#     intended contract, not a validation gap.


class _ScanPreviewBody(BaseModel):
    """``POST /scan/preview`` body — only ``paths`` needs real typing.

    ``recursive`` is intentionally left OUT of this model (see
    ``scan_preview`` below) — its existing ``bool(body.get(...))`` truthy
    coercion must not be replaced by pydantic's stricter bool parsing.
    """

    paths: list[str] = []


class _SetModelDefaultBody(BaseModel):
    """``POST /{model_id}/default`` body.

    ``default`` is typed ``Any`` ON PURPOSE, not ``bool`` — see
    ``set_model_default`` below for why: pydantic's bool coercion parses
    the STRING ``"false"`` as ``False``, but the existing code path does
    ``bool(body["default"])``, and Python's ``bool("false")`` is ``True``
    (any non-empty string is truthy). Typing this field ``bool`` would
    silently flip that result — a real behavior change this lane must not
    introduce. Kept as a pydantic model anyway (rather than a bare dict)
    so the body-shape validation still follows the house pattern.
    """

    default: Any = None


def _validation_error_details(exc: ValidationError) -> dict[str, str]:
    """Render a pydantic ValidationError into ``{field_path: message}``.

    Same shape as the identically-named helper in ``config.py`` /
    ``settings.py`` / ``slots.py`` — kept local
    per-module rather than shared, matching the house pattern.
    """
    out: dict[str, str] = {}
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        out[loc or "<root>"] = err.get("msg", "invalid")
    return out


async def _list_all_models(request: Request) -> dict[str, Any]:
    """The unfiltered aggregate behind ``GET /api/models`` and ``GET /api/models/{id}``."""
    return await _svc.list_all(
        registry=request.app.state.model_registry,
        upstreams=request.app.state.upstreams,
        cache=getattr(request.app.state, "model_cache", {}),
        update_state=getattr(request.app.state, "model_update_state", None),
    )


@router.get("")
async def list_models(
    request: Request,
    installed: bool | None = Query(None, description="Keep rows whose installed flag matches"),
    type: str | None = Query(None, description="Comma list of dispatch types"),
    capability: str | None = Query(None, description="Comma list; rows must have ALL"),
    device: str | None = Query(None, description="Comma list of lanes; rows need ANY"),
    q: str | None = Query(None, description="Case-insensitive substring of id or name"),
    fields: str | None = Query(None, description="Comma list of row keys to keep (id always)"),
    limit: int | None = Query(None, ge=1, le=500, description="Page size"),
    offset: int | None = Query(None, ge=0, description="Page start"),
) -> dict[str, Any]:
    """Aggregate models from the local registry + every upstream.

    Local registry entries (a real file on disk) win on id collision —
    the upstream might still advertise the id, but the user has the
    bytes locally and that's the truth. Each row carries ``installed``
    so the UI can render an installed/advertised badge. The three-source
    aggregation lives in :func:`hal0.services.models_service.list_all`.

    The optional query parameters (``installed``, ``type``, ``capability``,
    ``device``, ``q``, ``fields``, ``limit``, ``offset``) narrow, page and
    project the rows via :func:`hal0.services.models_service.narrow_models`
    and add ``total`` to the envelope. With none of them the response is
    ``list_all``'s payload unchanged.
    """
    payload = await _list_all_models(request)
    narrowing: dict[str, Any] = {
        "installed": installed,
        "type": type,
        "capability": capability,
        "device": device,
        "q": q,
        "fields": fields,
        "limit": limit,
        "offset": offset,
    }
    if all(v is None for v in narrowing.values()):
        return payload
    return _svc.narrow_models(payload, **narrowing)


@router.get("/catalogue")
async def list_catalogue() -> dict[str, Any]:
    """The curated catalogue of pullable (HuggingFace-coordinate) models."""
    # Only HF-coordinate entries are pullable. FLM/NPU-served curated entries
    # (empty hf_repo, recommended_slot="flm") are not HF-pullable — the FLM
    # slot serves them locally — so they don't appear here.
    pullable = [e.model_dump(mode="json") for e in CURATED_MODELS if e.hf_repo]
    return {
        "pullable": pullable,
        "counts": {"pullable": len(pullable), "total": len(pullable)},
    }


@router.post("/scan/preview")
async def scan_preview(request: Request) -> dict[str, Any]:
    """Walk the requested paths and return :class:`DetectionResult` rows.

    Inspection-only: no registry mutation, no event emission. The UI uses
    this to populate the "Scan directory" preview table where the user
    edits backends + capabilities + id before committing via POST /scan.

    Body::

        {
          "paths":     ["/abs/dir/or/file", ...],   # required
          "recursive": bool                          # default True
        }

    Files matching the configured ``[models].file_extensions`` are
    selected when walking directories. A path that is a file is detected
    directly regardless of extension.

    ``recursive`` defaults to True because the operator-facing flow
    (dashboard "Scan directory", CLI) almost always points at a model
    store root (e.g. ``/mnt/ai-models``) whose .gguf files live under
    per-repo subdirs; a flat ``iterdir()`` returns zero rows there and
    looks broken. Callers that want a shallow walk pass ``recursive:
    false`` explicitly.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")

    try:
        parsed_body = _ScanPreviewBody.model_validate({"paths": body.get("paths") or []})
    except ValidationError as exc:
        # Covers both a non-list `paths` (old behavior: same message) and a
        # list containing non-string entries (NEW: the old code only checked
        # `isinstance(raw_paths, list)`, so e.g. `{"paths": [1, 2]}` used to
        # sail through and crash downstream Path()/detect() calls on the int
        # instead of failing here with a clean 400).
        raise BadRequest(
            "'paths' must be a non-empty list of absolute path strings",
            details=_validation_error_details(exc),
        ) from exc
    raw_paths = parsed_body.paths
    if not raw_paths:
        raise BadRequest("'paths' must be a non-empty list of absolute paths")
    # `recursive` stays a raw truthy-coerce exactly like before — see
    # `_ScanPreviewBody`'s docstring for why it's not a typed bool field.
    recursive = bool(body.get("recursive", True))

    cfg = load_hal0_config()
    extensions = {e.lower() for e in cfg.models.file_extensions}

    registry = request.app.state.model_registry
    skipped: list[dict[str, Any]] = []
    paired_drafts: list[dict[str, Any]] = []
    preview = _svc.preview_scan_rows(
        raw_paths,
        recursive,
        extensions,
        registry=registry,
        skipped=skipped,
        paired_drafts=paired_drafts,
    )

    # Drift view: existing registry rows whose backing file is now absent.
    # Surfaced so the operator/UI can see what a `{"prune": true}` scan would
    # remove BEFORE committing. ``referenced`` flags rows a slot/stack still
    # points at — those are protected from prune (repair, don't delete).
    missing = _svc.missing_registry_rows(registry)

    return {
        "preview": preview,
        "count": len(preview),
        "missing": missing,
        "skipped": skipped,
        "paired_drafts": paired_drafts,
    }


@router.post("/scan", dependencies=[Depends(holds_model_store)])
async def scan_models(request: Request) -> dict[str, Any]:
    """Walk model roots and register new files — legacy auto-scan, or
    commit a user-edited preview when ``rows`` is supplied.

    Two body shapes:

    * **Legacy / empty body** — walk the configured ``[models].roots`` and
      auto-register every new candidate via the discover module. Each
      added model fires a ``model.registered`` event with
      ``source='scan'``. Pass ``{"prune": true}`` to also reconcile the
      registry: rows whose backing file is missing on disk are removed
      (each firing a ``model.pruned`` event) UNLESS the id is referenced by
      a slot or stack, in which case it is reported under
      ``missing_referenced`` for repair rather than deleted. Every auto-scan
      also drops earlier auto-scan rows whose path now sits under a skipped
      directory (e.g. ComfyUI ``custom_nodes/``), reported under
      ``reconciled`` (slot/stack-referenced ones under
      ``reconcile_referenced``, kept).

    * **``{"rows": [...]}``** — commit pre-vetted preview rows. Each row
      may carry user-edited ``backends`` / ``capabilities`` / ``name`` /
      ``id`` overrides and the top-level file facts (``chat_template`` /
      ``tokenizer_repo`` / ``mtp`` / ``jinja``; a ``defaults`` table skips
      the row as ``model.defaults_removed``); otherwise we fall back to the
      detection output for that path. User overrides always win — that's
      the whole point of the preview round-trip. A row whose path is in
      ComfyUI's model tree is skipped (``image_asset``); the rest still commit.

    Returns ``{added, skipped, scanned_roots}`` in both modes (plus
    ``pruned`` / ``missing_referenced`` / ``reconciled`` /
    ``reconcile_referenced``, and ``relinked`` / ``relink_refused`` for rows
    re-pointed at a file that moved into the store or left with the file
    found, on the auto-scan path; #4206) so the UI's toast-render path is
    unchanged.
    """
    # Mid-move a model is in neither store, or both: a scan would register or
    # prune the wrong rows (#3987).
    refuse_during_store_change("scan the models")
    registry = request.app.state.model_registry
    event_bus = getattr(request.app.state, "events", None)

    body: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        body = await request.json()
    rows = body.get("rows") if isinstance(body, dict) else None

    if isinstance(rows, list) and rows:
        return await _svc.commit_scan_rows(rows, registry, event_bus)

    prune = bool(body.get("prune", False)) if isinstance(body, dict) else False
    cfg = load_hal0_config()
    return await _svc.auto_scan_and_register(registry, cfg.models, event_bus, prune=prune)


@router.post("/repoint", dependencies=[Depends(holds_model_store)])
async def repoint_models(request: Request) -> dict[str, Any]:
    """Re-point the models that lived under a former store the operator names (#4206).

    Body: ``{"from": "/old/store", "apply": false}``. For a box whose store was
    moved before hal0 re-pointed models itself, and whose old store no scan can
    name: the operator's statement that the setting once named ``from`` makes
    it a former store. Each row under it whose file is gone is re-pointed to
    the same place below the current store, with the same checks as the scan
    (a file the scan would register, no tombstone, no other model on it, the
    size on record). ``apply`` false (the default) changes nothing and lists
    under ``would_repoint`` what would change; true does it and lists
    ``repointed``. ``refused`` lists the rows under ``from`` that were left,
    and why. ``from`` is used as a path prefix and for existence checks only.

    Errors: 400 ``models.repoint_invalid_from`` (no ``from``, or one that cannot
    be a former store), 400 ``models.repoint_invalid_apply`` (``apply`` is not a
    JSON boolean); a request with no JSON body is a 400, never an apply.
    """
    refuse_during_store_change("re-point the models")
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict) or not isinstance(body.get("from"), str):
        raise BadRequest(
            "body must be a JSON object with 'from', the former store's absolute path",
            code="models.repoint_invalid_from",
        )
    apply = body.get("apply", False)
    if not isinstance(apply, bool):
        # ``"false"`` or ``0`` must never read as a yes: only JSON true applies.
        raise BadRequest(
            "'apply' must be true or false",
            code="models.repoint_invalid_apply",
            details={"type": type(apply).__name__},
        )
    from hal0.registry.discover import repoint_from

    registry = request.app.state.model_registry
    cfg = load_hal0_config()
    result = await asyncio.to_thread(repoint_from, registry, cfg.models, body["from"], apply=apply)
    if apply:
        from hal0.services.models_service import emit_relink_events

        await emit_relink_events(
            getattr(request.app.state, "events", None),
            {"relinked": result.get("repointed", [])},
            source="repoint",
        )
    return result


@router.post("/add-from-path", status_code=201, dependencies=[Depends(holds_model_store)])
async def add_model_from_path(request: Request) -> dict[str, Any]:
    """Register a single already-downloaded model file by absolute path.

    Convenience wrapper around ``detect()`` + ``ModelRegistry.add()``
    aimed at the dashboard's "Add by path" flow — the operator points at
    one file, we read its header (or fall back to filename heuristic),
    derive id + capabilities + backends, then write the entry. No
    network, no copy — the file stays where it lives.

    Body::

        {
          "path":      "/abs/path/to/model.gguf",  # required
          "id":        "optional explicit registry id",
          "name":      "optional display name",
          "labels":    ["llm", "chat", ...],       # optional capabilities override
          "overwrite": false,                      # default false
          "draft":     "/abs/path/to/drafter.gguf" # optional; fit-checked, 422 on mismatch
        }

    Errors:
      * ``400 validation.invalid`` — body shape wrong.
      * ``400 model.path_missing`` — file does not exist or is not readable.
      * ``400 model.unsupported_format`` — extension not in the registry's
        ``[models].file_extensions`` allow-list.
      * ``409 model.already_exists`` — id already registered and
        ``overwrite=false``.

    The file must be readable by the hal0-api process; we do **not**
    `chown` or copy.  When the file lives under a scan root pinned in
    ``[models].roots`` we trust the operator owns the path; when it's
    elsewhere we still allow it (the operator can point anywhere they
    have read access to).

    Detection + derivation + registry write + event emit live in
    :func:`hal0.services.models_service.add_from_path`.
    """
    # The model store is being changed: its files are in flight (#3987).
    refuse_during_store_change("register the model")
    registry = request.app.state.model_registry
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    event_bus = getattr(request.app.state, "events", None)
    return await _svc.add_from_path(body, registry=registry, event_bus=event_bus)


def _refuse_comfyui_path(body: dict[str, Any]) -> None:
    """Refuse a write body whose ``path`` is in ComfyUI's models tree.

    The tree belongs to the image catalog, never to a registry row: create and
    update both answer 422 ``model.image_asset``.
    """
    raw_path = body.get("path")
    if isinstance(raw_path, str) and is_comfyui_asset(Path(raw_path).expanduser()):
        raise ImageAsset(details={"path": raw_path})


@router.post("", status_code=201, dependencies=[Depends(holds_model_store)])
async def create_model(request: Request) -> dict[str, Any]:
    """Register a new model in the local ModelRegistry.

    Body shape: serialized ``Model`` — see ``hal0.registry.store.Model``.
    The model must already exist on disk (e.g. dropped into
    ``/var/lib/hal0/models/``) — this endpoint records metadata, it does
    not download. Use POST /api/models/{id}/pull for downloads.

    Optional ``source`` (top-level, not part of ``Model``) tags the
    emitted ``model.registered`` event so the footer can colour-code
    catalogue picks vs hand-registered files. Defaults to ``"manual"``.

    A body carrying tag-era ``backends`` tags but no ``provider`` gets one
    derived (``hal0.model_meta.derive_model_provider``) before screening, so
    create never mints a permanently ``provider=None`` row (Task 3) — an
    explicit non-empty ``provider`` in the body is never overridden; a null
    or blank ``provider`` is replaced with the derived value (#2199).
    """
    # The model store is being changed: its files are in flight (#3987).
    refuse_during_store_change("register the model")
    from hal0.registry.store import Model

    registry = request.app.state.model_registry
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    _refuse_comfyui_path(body)
    # Pop ``source`` before validation — it's an event-only tag, not a
    # Model field. Default to "manual" for hand-registered single files.
    source = body.pop("source", "manual")
    # Task 3 fix: a create body can still hand-carry tag-era ``backends``
    # tags (create, unlike PUT, isn't retiring the field as an input) — but
    # a create with ``backends`` and no ``provider`` must not mint a
    # permanently provider=None row. Derive only when provider is absent;
    # an explicit ``provider`` keeps flowing through screen_model_write's
    # validity check unchanged.
    #
    # #2199: a body carrying the key with an explicit ``null``/blank string
    # is the SAME "no provider supplied" intent as an omitted key —
    # ``dict.setdefault`` alone is a no-op once the key is PRESENT (even
    # with value ``None``), so normalize both shapes onto one derivation
    # path instead of testing key-presence.
    provider = body.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        body["provider"] = derive_model_provider(body.get("backends"))
    # Screen at CREATE time too, with the same helper the PUT/validate paths
    # use: a body carrying a ``defaults`` table or a tuning key is a 422 here
    # instead of a generic "invalid Model payload".
    drafter = _svc.screen_model_write(body, runner_images=_RUNNER_IMAGES)
    _svc.stamp_draft_fact(body, drafter)
    try:
        model = Model(**body)
    except (TypeError, ValueError) as exc:
        raise BadRequest(f"invalid Model payload: {exc}") from exc
    registry.add(model)

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "model.registered",
            "info",
            f"model:{model.id}",
            f"{model.id}: registered ({source})",
            data={
                "id": model.id,
                "backends": list(model.backends),
                "capabilities": list(model.capabilities),
                "source": str(source),
            },
        )
    return _model_to_dict(model)


@router.post("/validate")
async def validate_model_write(request: Request) -> dict[str, Any]:
    """Dry-run screen of a model create/edit body — no registry write (UI-API-1).

    The dashboard's Model drawer POSTs a candidate body here before saving so a
    violation is surfaced inline instead of only at the eventual save. Returns
    ``{"ok": true}`` on a clean body; a violation raises the SAME typed envelope
    (``422 model.defaults_removed`` / ``model.tune_key_removed`` /
    ``model.fact_invalid`` /
    ``model.provider_invalid`` / ``model.vision_requires_mmproj`` /
    ``model.mmproj_not_found``) the create and PUT paths raise, so the drawer
    renders one error path.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    # A dry run of a sparse EDIT needs the stored row for the same reason the PUT
    # does (#1393) — the drawer sends only changed keys, so a body that adds
    # the ``vision`` capability must be screened against the persisted ``mmproj``. ``id`` is
    # optional and unknown ids fall back to a create-shaped screen; the registry
    # is only READ here (this route never writes).
    existing: dict[str, Any] | None = None
    candidate_id = body.get("id")
    if isinstance(candidate_id, str) and candidate_id:
        with contextlib.suppress(Exception):
            existing = request.app.state.model_registry.get(candidate_id).model_dump(mode="python")
    _svc.screen_model_write(body, runner_images=_RUNNER_IMAGES, existing=existing)
    return {"ok": True}


@router.get("/pulls")
async def list_pulls(request: Request) -> list[dict[str, Any]]:
    """Return all pull jobs (active in-memory + persisted terminal from disk).

    Dedup: in-memory jobs win over persisted snapshots for the same model_id.
    Aggregation + enrichment + sort live in :func:`hal0.registry.pull_jobs.list_all`.
    """
    return _pull_jobs.list_all(
        request.app.state.model_pull_jobs,
        request.app.state.model_registry,
    )


# ── HF update check (models with newer bytes on the Hub) ─────────────────────
#
# NOTE: registered BEFORE the ``/{model_id}`` catch-all below — FastAPI
# matches in definition order, same reason ``/pulls`` sits above it.

_UPDATE_CHECK_TTL_S = 3600.0


@router.get("/updates/check")
async def check_model_updates(request: Request, refresh: bool = False) -> dict[str, Any]:
    """Probe HuggingFace for newer versions of installed HF-pulled models.

    Compares each registry row's recorded ``metadata.sha256`` against the
    repo's current LFS sha256 for the same ``hf_repo``/``hf_filename``
    (one tree fetch per unique repo). The result snapshot is cached on
    app state for an hour — ``?refresh=1`` forces a re-probe — and
    :func:`list_models` merges a per-row ``update_available`` flag from
    it so the catalog poll never touches huggingface.co.

    Fail-soft: an unreachable repo marks its models ``reason=
    "repo_unreachable"`` rather than failing the whole check; the route
    never 500s on upstream trouble.
    """
    state = request.app.state
    lock = getattr(state, "model_update_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        state.model_update_lock = lock
    async with lock:
        cached = getattr(state, "model_update_state", None)
        now = time.time()
        if (
            not refresh
            and isinstance(cached, dict)
            and now - cached.get("checked_at", 0) < _UPDATE_CHECK_TTL_S
        ):
            return cached

        registry = state.model_registry
        entries = [
            m
            for m in registry.list()
            if (m.hf_repo or "").strip() and (m.hf_filename or "").strip()
        ]
        hf_token = hf_token_from_env()
        repo_files = await fetch_remote_lfs_shas(
            {m.hf_repo.strip() for m in entries}, hf_token=hf_token
        )
        checks: dict[str, dict[str, Any]] = {}
        for m in entries:
            shard_shas = await asyncio.to_thread(load_shard_shas, registry, m.id)
            verdict = evaluate_model_update(m, repo_files, shard_shas)
            if verdict is not None:
                checks[m.id] = verdict
        payload: dict[str, Any] = {
            "checked_at": now,
            "checked": len(checks),
            "updates_available": sum(1 for v in checks.values() if v["update_available"]),
            "models": checks,
        }
        state.model_update_state = payload
        return payload


async def _update_source_file(model_id: str, hf_repo: str, hf_file: str) -> str:
    """The file an update of ``hf_file`` pulls from ``hf_repo``.

    Normally the row's own ``hf_filename``. A split GGUF whose upstream repo was
    re-split (``-of-00003`` replaced by ``-of-00004``) has lost that first part,
    and a pull of it can only fail with "split set is incomplete": the update
    starts from the new layout's first part instead and lands over the same
    model id. An unreachable repo leaves the name alone; the pull reports it.
    """
    if SHARD_RE.match(hf_file.rsplit("/", 1)[-1]) is None:
        return hf_file
    files = (await fetch_remote_lfs_shas({hf_repo}, hf_token=hf_token_from_env())).get(hf_repo)
    if files is None:
        return hf_file
    firsts = resplit_first_parts(hf_file, files)
    if len(firsts) > 1:
        raise PullInvalidSource(
            f"{hf_repo} now holds several other layouts of {hf_file!r} "
            f"({', '.join(firsts)}) — pull the one you want by its first part",
            details={"model_id": model_id, "hf_file": hf_file, "candidates": firsts},
        )
    if not firsts:
        return hf_file
    log.info(
        "model.update_resplit",
        extra={"model_id": model_id, "from_file": hf_file, "to_file": firsts[0]},
    )
    return firsts[0]


@router.post("/{model_id}/update", status_code=202)
async def update_model_from_hf(
    model_id: str,
    request: Request,
) -> dict[str, object]:
    """Re-pull a model's HF file over its installed bytes (in place).

    The pull streams to staging, verifies HF's advertised sha256, then
    atomically replaces the file at the registry row's EXISTING ``path``
    (``dest_override``) — deliberately not re-deriving the destination,
    which would relocate pre-capability-layout models and orphan their
    old bytes. Job tracking, SSE progress, and the downloads pane all
    reuse the standard pull machinery under the same ``model_id`` key.

    A split GGUF that upstream re-split into another number of parts is
    re-pulled from its new first part (:func:`_update_source_file`); the old
    set's rows and files go once the new set is in.

    Idempotent-ish like ``pull_model``: an in-flight job for the id is
    returned rather than duplicated.
    """
    registry = request.app.state.model_registry
    try:
        existing = registry.get(model_id)
    except Exception:
        raise NotFound(f"model {model_id!r} not found", code="model.not_found") from None
    hf_repo = (existing.hf_repo or "").strip()
    hf_file = (existing.hf_filename or "").strip()
    if not hf_repo or not hf_file:
        raise PullInvalidSource(
            f"model {model_id!r} has no hugging face source — set hf_repo + hf_filename",
            details={"model_id": model_id},
        )
    dest = (existing.path or "").strip()
    if not dest or Path(dest).is_dir():
        raise PullInvalidSource(
            f"model {model_id!r} has no single-file install path to update in place",
            details={"model_id": model_id, "path": dest},
        )
    hf_file = await _update_source_file(model_id, hf_repo, hf_file)

    # Job creation + queued-snapshot persist + emit + detached scheduling live in
    # ``pull_jobs.enqueue_update``; ``_run_pull_with_events`` is passed by module
    # binding to preserve the test-suite monkeypatch seam.
    return await _pull_jobs.enqueue_update(
        request,
        model_id=model_id,
        hf_repo=hf_repo,
        hf_file=hf_file,
        dest=dest,
        run_wrapper=_run_pull_with_events,
    )


@router.post("/feasibility")
async def models_feasibility(request: Request) -> dict[str, Any]:
    """Advisory GTT preflight for a batch of (model, ctx) picks.

    Registered ABOVE the ``/{model_id}`` catch-all below so the literal
    ``feasibility`` path never resolves as a model id (same reason
    ``/pulls`` and ``/updates/check`` sit above it).

    Never 404s, never blocks — an unknown model id or missing host GPU
    truth (no ``hardware_stats`` wired, or the sample failed) yields a
    ``verdict: "unknown"`` row rather than an error. A non-dict item in
    ``models`` also degrades to an ``"unknown"`` row in place rather than
    being dropped, so the response row count always matches the request
    row count (after the soft cap below). This is a batch advisory
    endpoint for the drawer's model picker, not a gate.

    Each row is ``{"model_id", "ctx"?, "profile"?}`` and names the window to
    test (ADR-0029 §6 — a model holds no context tune):

    * ``ctx`` — a positive integer, tested as given (``ctx_source:
      "request"``). Wins over ``profile`` when both are sent.
    * ``profile`` — a profile name, resolved for THIS model by the launch
      resolver (:func:`hal0.providers.container.profile_context`): the
      profile's ``ctx_size``, else the model's native window capped at 32768,
      else 8192 (``ctx_source`` ``profile`` / ``native`` / ``fallback``). An
      unknown profile degrades the row to ``"unknown"``.
    * ``slot`` — a slot name: the slot's window under its profile plus its
      ``[tune]`` override, applied to THIS model (``ctx_source`` ``slot`` when
      the override set it). Wins over ``profile``.
    * neither — the window a profile with no ``ctx_size`` would launch.

    Every result row carries ``ctx`` and ``ctx_source`` (both ``null`` on an
    ``"unknown"`` row).
    """
    from hal0.providers.container import (
        profile_context,
        resolve_named_profile,
        resolve_slot_profile,
    )
    from hal0.slots.tune import effective_tune

    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    items = body.get("models")
    if items is None:
        items = []
    elif not isinstance(items, list):
        raise BadRequest("'models' must be a list", code="models.feasibility_body_invalid")
    # Soft cap: this is an advisory batch endpoint for the drawer's model
    # picker, not a gate — an oversized batch is processed up to a sane
    # limit rather than rejected outright.
    items = items[:256]

    registry = request.app.state.model_registry
    stats = getattr(request.app.state, "hardware_stats", None)
    gpu = None
    if stats is not None:
        try:
            gpu = await asyncio.to_thread(stats.gpu_sample)
        except Exception:
            gpu = None
            log.warning("models.feasibility_gpu_sample_failed", exc_info=True)
    free = getattr(gpu, "gtt_free_mb", None)
    total = getattr(gpu, "gtt_total_mb", None)

    slot_cfgs: dict[str, dict[str, Any]] = {}
    if any(isinstance(i, dict) and i.get("slot") for i in items):
        sm = getattr(request.app.state, "slot_manager", None)
        try:
            slot_cfgs = {
                str(c.get("name")): c
                for c in (await sm.iter_configs() if sm is not None else [])
                if isinstance(c, dict) and c.get("name")
            }
        except Exception:
            slot_cfgs = {}
            log.warning("models.feasibility_slot_configs_failed", exc_info=True)

    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            results.append(
                {
                    "model_id": "",
                    "verdict": "unknown",
                    "needed_mb": 0.0,
                    "gtt_free_mb": free,
                    "gtt_total_mb": total,
                    "ctx": None,
                    "ctx_source": None,
                }
            )
            continue
        mid = str(item.get("model_id") or "")
        # The WHOLE per-row computation is guarded, not just the registry
        # lookup: a malformed stored row (bad size_bytes, unparseable
        # defaults, …) must degrade that one row to "unknown" rather than
        # 500 the entire batch — this endpoint never blocks, not even on
        # its own bugs.
        try:
            model = registry.get(mid)
            model_mb = float(model.size_bytes or 0) / (1024 * 1024)
            ctx_meta = {**model.model_dump(mode="json"), "_model_key": mid}
            req_ctx = item.get("ctx")
            profile_name = item.get("profile")
            if isinstance(req_ctx, int) and not isinstance(req_ctx, bool) and req_ctx > 0:
                ctx, ctx_source = req_ctx, "request"
            else:
                profile = (
                    resolve_named_profile({}, profile_name)
                    if isinstance(profile_name, str) and profile_name.strip()
                    else None
                )
                slot_name = item.get("slot")
                slot_cfg = (
                    slot_cfgs.get(slot_name) if isinstance(slot_name, str) and slot_name else None
                )
                if slot_cfg is not None:
                    # The slot's window (its profile plus its [tune]) for THIS model.
                    profile = effective_tune(slot_cfg, resolve_slot_profile(slot_cfg))
                ctx, ctx_source = profile_context(profile, ctx_meta)
            # The KV estimate reads the resolved window from ``ctx_tokens``.
            ctx_meta["ctx_tokens"] = ctx
            needed = estimate_file_size_kv_mb(model_mb, ctx_meta)
            verdict = gtt_feasibility_verdict(needed, gtt_free_mb=free, gtt_total_mb=total)
        except Exception:
            log.warning("models.feasibility_row_failed model_id=%s", mid, exc_info=True)
            results.append(
                {
                    "model_id": mid,
                    "verdict": "unknown",
                    "needed_mb": 0.0,
                    "gtt_free_mb": free,
                    "gtt_total_mb": total,
                    "ctx": None,
                    "ctx_source": None,
                }
            )
            continue
        results.append({"model_id": mid, **verdict, "ctx": ctx, "ctx_source": ctx_source})
    return {"results": results}


@router.post("/suggest-quant")
async def models_suggest_quant(request: Request) -> dict[str, Any]:
    """Suggest one quantisation for a model being added (#4562). Advisory.

    Body ``{"options": [{"quant", "size_bytes"}...], "ctx"?}``. The rule and its
    cut-offs live in :func:`hal0.slots.capacity.suggest_quantisation`; this only
    reads the memory pool the way ``/feasibility`` does. The dashboard, CLI and
    agents show the result and its ``reason``.
    """
    from hal0.slots.capacity import SUGGEST_DEFAULT_CTX, suggest_quantisation

    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    raw = body.get("options") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        raise BadRequest("'options' must be a list", code="models.suggest_quant_body_invalid")
    options: list[tuple[str, int]] = []
    for row in raw[:64]:
        size = row.get("size_bytes") if isinstance(row, dict) else None
        if isinstance(row, dict) and isinstance(size, int) and not isinstance(size, bool):
            options.append((str(row.get("quant") or ""), size))
    ctx = body.get("ctx")
    if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
        ctx = SUGGEST_DEFAULT_CTX
    stats = getattr(request.app.state, "hardware_stats", None)
    gpu = None
    if stats is not None:
        try:
            gpu = await asyncio.to_thread(stats.gpu_sample)
        except Exception:
            log.warning("models.suggest_quant_gpu_sample_failed", exc_info=True)
    return suggest_quantisation(
        options,
        gtt_free_mb=getattr(gpu, "gtt_free_mb", None),
        gtt_total_mb=getattr(gpu, "gtt_total_mb", None),
        ctx=ctx,
    )


@router.get("/feasibility")
async def models_feasibility_method_not_allowed() -> None:
    """``/feasibility`` is POST-only.

    A path-param route always fully matches GET on ANY single path
    segment (Starlette matches by path+method independently per route,
    not by "most specific literal wins"), so without this explicit
    literal GET registered above the ``/{model_id}`` catch-all, a stray
    GET here would silently resolve as model_id="feasibility" and 404
    with a misleading "model not found" instead of the correct 405.
    """
    raise HTTPException(status_code=405, detail="POST required")


@router.get("/{model_id}/files")
async def get_model_files(model_id: str, request: Request) -> dict[str, Any]:
    """Check a stored model's files: exists, size, format, quant (#4583). Read-only."""
    registry = request.app.state.model_registry
    if not registry.has(model_id):
        raise NotFound(
            f"model {model_id!r} not found in registry",
            details={"model_id": model_id},
            code="model.not_found",
        )
    return _svc.model_files(registry.get(model_id))


@router.get("/{model_id}")
async def get_model(model_id: str, request: Request) -> dict[str, Any]:
    """Return a single model by id, preferring the local registry then
    falling back to whichever upstream advertises it."""
    registry = request.app.state.model_registry
    if registry.has(model_id):
        return _model_to_dict(registry.get(model_id))
    listing = await _list_all_models(request)
    for m in listing["models"]:
        if m["id"] == model_id:
            return m
    raise NotFound(
        f"model {model_id!r} not found in registry or any upstream catalog",
        details={"model_id": model_id},
        code="model.not_found",
    )


@router.put("/{model_id}", dependencies=[Depends(holds_model_store)])
async def update_model(model_id: str, request: Request) -> dict[str, Any]:
    """Apply partial updates to a registered model's metadata.

    Body accepts any subset of: ``name``, ``capabilities``, ``provider``,
    the file facts ``chat_template`` / ``tokenizer_repo`` / ``mtp`` /
    ``jinja`` (ADR-0029 §6), plus the other fields
    (``license``, ``tags``, ``metadata`` …). Emits ``model.updated`` with
    ``changed_fields`` so the footer ticker can render a "you edited X" chip.

    ``backends`` is retired as an editable/authoritative surface (Task 3 of
    the slot/model drawer overhaul): a client-sent ``backends`` key is
    dropped silently before screening/update, logged as
    ``model.backends_write_ignored``. ``provider`` is the write path now —
    the stored tags keep existing as vestigial lane hints (a future column
    removal), but never change via this endpoint again. An explicit
    ``{"provider": null}`` (or a blank string) re-derives from the stored
    ``backends`` tags rather than persisting a permanent ``provider=None``
    row — the same "no provider supplied" convergence create applies (#2199).

    A fact is a plain top-level field: absent keeps the stored value, an
    explicit ``null`` clears it. ``capability_flags`` is the one table where
    "any subset" reaches INSIDE the object (#1413). Every other field —
    including ``metadata`` and the list-valued ``capabilities``/``tags`` —
    is a flat replace. See :func:`hal0.registry.store.merge_update`. Tunes
    live on profiles (ADR-0029).

    Errors:
      * ``422 model.defaults_removed`` — the body carries a ``defaults`` key;
        the facts are top-level fields.
      * ``422 model.tune_key_removed`` — the body carries a tuning key
        (``context_size``, ``extra_args``, ``profile``, ``enable_thinking``,
        ``vision``, …) that belongs on a profile.
      * ``400 model.fact_invalid`` — a fact whose value isn't parseable as
        its type (``{"mtp": "maybe"}``, #1414).
      * ``400 model.provider_invalid`` — ``provider`` not a
        ``hal0.model_meta.RUNTIME_FAMILIES`` member.
      * ``422 model.draft_not_found`` / ``model.draft_not_a_drafter`` /
        ``model.draft_mismatch`` — ``draft`` (a drafter GGUF path, ADR-0031) is
        missing, is not a drafter, or does not fit this model.
      * ``422 model.draft_kind_readonly`` — the body carries ``draft_kind``;
        it is classified from the file.
      * ``422 model.image_asset`` — ``path`` is inside ComfyUI's models tree,
        which the image catalog owns.
      * ``404 model.not_found`` — ``model_id`` not registered.
    """
    # The model store is being changed: its files are in flight (#3987).
    refuse_during_store_change("change the model")
    registry = request.app.state.model_registry
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    _refuse_comfyui_path(body)

    # Task 3: ``backends`` is retired as an editable/authoritative surface —
    # ``provider`` (screened below) is the write path now. A client-sent
    # ``backends`` is dropped silently (not rejected) rather than erroring,
    # since older dashboards/scripts may still send the field out of habit.
    if "backends" in body:
        log.info(
            "model.backends_write_ignored",
            extra={"model_id": model_id, "backends": body.get("backends")},
        )
        body.pop("backends", None)

    # Snapshot the pre-update model FIRST — it feeds two consumers: the
    # changed-fields diff below, and the write screen, which needs the stored row
    # to resolve a sparse body (#1393: a PUT that adds ``vision`` without
    # mentioning ``mmproj`` must be screened against the PERSISTED projector).
    try:
        before = registry.get(model_id).model_dump(mode="python")
    except Exception:
        before = {}

    # #2199: an explicit null/blank ``provider`` in a PUT body carries the
    # same "no provider supplied" intent as create's omitted-key case —
    # converge it onto the same derive-from-backends path (mirrors the
    # registration path's Task 3 rule) instead of persisting a permanent
    # ``provider=None`` row. ``backends`` is retired as a PUT input (popped
    # above), so the STORED row's tags are the only signal left to derive
    # from.
    if "provider" in body:
        provider = body.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            body["provider"] = derive_model_provider(before.get("backends"))

    # Validate the file facts + the vision↔mmproj pairing at SAVE
    # time (UI-API-1 items 1/2, #1393). Shared
    # with create + /validate so the three paths never drift; fails the write
    # with the same envelope the launch path raises.
    drafter = _svc.screen_model_write(body, runner_images=_RUNNER_IMAGES, existing=before)
    _svc.stamp_draft_fact(body, drafter, before.get("metadata"))
    _svc.settle_draft_tombstone(registry, model_id, before.get("draft"), body)

    model = registry.update(model_id, body)

    after = model.model_dump(mode="python")
    changed: list[str] = []
    for key in body:
        if key == "id":
            continue
        if before.get(key) != after.get(key):
            changed.append(key)

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "model.updated",
            "info",
            f"model:{model.id}",
            f"{model.id}: updated ({', '.join(changed) or 'no-op'})",
            data={"id": model.id, "changed_fields": changed},
        )
    return _model_to_dict(model)


@router.delete("/{model_id}/draft", dependencies=[Depends(holds_model_store)])
async def delete_model_draft(model_id: str, request: Request) -> dict[str, Any]:
    """Unpair a model's speculative-decoding drafter and delete the file.

    Clears ``draft`` / ``draft_kind`` / ``metadata.draft`` and removes the
    drafter file under the same guards a model delete uses (inside the model
    roots, not a file another model still uses). Unpairing without deleting is
    ``PUT {"draft": null}``. Response: ``{"model_id", "removed", "bytes_freed"}``.

    Errors: ``404 model.not_found`` (unknown model), ``404 model.draft_not_found``
    (no drafter paired).
    """
    # The model store is being changed: its files are in flight (#3987).
    refuse_during_store_change("remove the drafter")
    registry = request.app.state.model_registry
    async with record_action(
        request, category="model", action="model.draft_delete", target=model_id
    ) as rec:
        result = await _svc.remove_model_draft(registry, model_id)
        rec.after = result
    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "model.updated",
            "info",
            f"model:{model_id}",
            f"{model_id}: updated (draft)",
            data={"id": model_id, "changed_fields": ["draft", "draft_kind", "metadata"]},
        )
    return result


@router.post("/{model_id}/default")
async def set_model_default(model_id: str, request: Request) -> dict[str, Any]:
    """Promote or clear a model's per-type default marker.

    Body (optional)::

        {"default": true}    # promote — demotes the current holder of this type
        {"default": false}   # clear — the type is left with NO default

    ``default`` defaults to ``true`` when the body is empty/omitted, so a bare
    POST is "set as default". The single-holder invariant (at most one default
    model per dispatcher type) is enforced in ONE place —
    :func:`hal0.services.models_service.set_model_type_default` — which this
    route and the slot-create wiring both call. Promotion is atomic + idempotent
    (re-promoting the current holder is a no-op).

    Emits ``model.updated`` with ``changed_fields=["default"]`` for the target
    and each demoted peer so the footer ticker + Models poll refresh.

    Errors:
      * ``404 model.not_found`` — ``model_id`` not registered.
    """
    registry = request.app.state.model_registry
    # Body is optional — a bare POST means "set as default".
    default = True
    try:
        if int(request.headers.get("content-length") or 0) > 0:
            body = await request.json()
            if isinstance(body, dict) and "default" in body:
                # `_SetModelDefaultBody.default` is `Any` — this parse step
                # cannot itself raise ValidationError; it exists only to
                # keep the body-shape read on the house pattern. See the
                # model's docstring for why `default` isn't typed `bool`:
                # pydantic's bool coercion would parse the STRING "false"
                # as `False`, but the existing `bool(x)` below treats any
                # non-empty string as truthy — e.g. `{"default": "false"}`
                # stays `True`, same as today.
                parsed_body = _SetModelDefaultBody.model_validate(body)
                default = bool(parsed_body.default)
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc

    try:
        result = _svc.set_model_type_default(registry, model_id, default=default)
    except Exception as exc:  # ModelNotFound → typed 404 envelope
        from hal0.registry.store import ModelNotFound

        if isinstance(exc, ModelNotFound):
            raise NotFound(f"model {model_id!r} not found", code="model.not_found") from None
        raise

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None and result["changed"]:
        touched = [result["model_id"], *result["demoted"]]
        for mid in touched:
            await event_bus.emit(
                "model.updated",
                "info",
                f"model:{mid}",
                f"{mid}: updated (default)",
                data={"id": mid, "changed_fields": ["default"]},
            )
    return result


# ── DELETE + cascade ───────────────────────────────────────────────────────
#
# The slot-cascade mechanics (referencing-slot scan, TOML default-clear,
# unload, registry remove + snapshot GC) live in
# ``hal0.services.models_service``; this route keeps only the audit envelope,
# the 404/409 policy checks, and the terminal ``model.deleted`` emit.


@router.delete("/{model_id}", dependencies=[Depends(holds_model_store)])
async def delete_model(
    model_id: str,
    request: Request,
    force_cascade: bool = True,
    delete_files: bool = True,
) -> dict[str, object]:
    """Remove a model from the registry and, by default, its files on disk.

    Query param ``force_cascade`` (default ``true``) controls behaviour
    when at least one slot has this model as its ``[model].default``:

    * ``force_cascade=true`` (default): unload every running referrer,
      clear ``[model].default = ""`` in each slot's TOML, delete the
      registry row, then emit ``model.deleted`` *last* — so subscribers
      see the slot transitions before the model disappears.
    * ``force_cascade=false``: return 409 with the ``affected_slots`` list
      so the UI can render a confirm-cascade dialog.

    Query param ``delete_files`` (default ``true``, ADR-0026) controls the
    bytes: ``true`` removes the model's files (path, shards, mmproj sidecar,
    pulled fileset) after the row is gone, subject to the guards in
    :func:`hal0.services.models_service.delete_model_files_on_disk` — never
    outside the scan/store roots, never a file another model uses, never a
    directory. ``false`` leaves every file on disk and tombstones it so the
    discovery scan does not re-register it. Refused or failed files land in
    ``files_kept``; they never fail the request.

    Response: ``id``, ``deleted``, ``affected_slots``, plus
    ``files_removed`` (``[{path, size_bytes, hardlinks?}]``), ``files_kept``
    (``[{path, reason}]``), ``bytes_freed``, ``tombstoned`` and
    ``warnings``.
    """
    registry = request.app.state.model_registry
    # Wrap the whole resolve+cascade+remove so the durable audit row captures
    # BOTH the denied/unknown-id paths (404 / 409) and the successful delete
    # with a before/after summary. The EventBus ``model.deleted`` emit below is
    # a separate footer-ticker signal, not the audit record.
    async with record_action(
        request, category="model", action="model.delete", target=model_id
    ) as rec:
        # The store is being moved: its files are in flight (#3987). Inside the
        # audit block, so the refusal leaves an audit row like any other.
        refuse_during_store_change("delete the model")
        if not registry.has(model_id):
            # Mirror the registry's typed envelope. We don't raise ModelNotFound
            # directly to avoid importing it at module scope; the registry's
            # remove() returns False silently, so we need an explicit guard.
            from hal0.registry.store import ModelNotFound

            raise ModelNotFound(
                f"model {model_id!r} not in registry",
                details={"model_id": model_id},
            )

        affected = _svc.slots_referencing_model(model_id)
        affected_names = [entry["name"] for entry in affected]

        if affected and not force_cascade:
            from hal0.errors import Conflict

            raise Conflict(
                f"model {model_id!r} is referenced by {len(affected)} slot(s); "
                f"retry with force_cascade=true to cascade",
                code="model.in_use",
                details={"model_id": model_id, "affected_slots": affected_names},
            )

        # Cascade order is load-bearing for the footer's ticker UX (unload
        # referrers → clear [model].default → registry delete → snapshot GC);
        # the terminal model.deleted emit fires AFTER the audit context closes.
        slot_manager = getattr(request.app.state, "slot_manager", None)
        outcome = await _svc.cascade_delete_model(
            registry,
            slot_manager,
            model_id,
            affected,
            delete_files=delete_files,
            pull_jobs=getattr(request.app.state, "model_pull_jobs", None),
        )
        removed = bool(outcome.get("deleted"))
        files = {k: v for k, v in outcome.items() if k != "deleted"}
        rec.after = {
            "id": model_id,
            "deleted": removed,
            "cascaded_slots": affected_names,
            "delete_files": delete_files,
            **files,
        }

    event_bus = getattr(request.app.state, "events", None)
    if event_bus is not None:
        await event_bus.emit(
            "model.deleted",
            "info",
            f"model:{model_id}",
            f"{model_id}: deleted"
            + (f" (cascaded {len(affected_names)} slot(s))" if affected_names else ""),
            data={
                "id": model_id,
                "affected_slots": affected_names,
                "bytes_freed": files.get("bytes_freed", 0),
            },
        )
    return {
        "id": model_id,
        "deleted": removed,
        "affected_slots": affected_names,
        **files,
    }


@router.delete("/pulls/{model_id}", status_code=204)
async def delete_pull(model_id: str, request: Request):
    """Clear a terminal pull job from memory + disk.

    Returns 409 if the job is still active (queued/running). The active-guard +
    mem/disk removal live in :func:`hal0.registry.pull_jobs.delete`.
    """
    _pull_jobs.delete(model_id, request.app.state.model_pull_jobs)
    return Response(status_code=204)


@router.post("/{model_id}/pull", status_code=202)
async def pull_model(
    model_id: str,
    request: Request,
) -> dict[str, object]:
    """Start a background HuggingFace pull and return a job handle.

    Body (all fields optional)::

        {
          "hf_repo": "org/repo",              # add-by-HF-coords override
          "hf_filename": "model.gguf",        # required iff hf_repo is set
          "mmproj_filename": "mmproj.gguf",   # optional vision sidecar (WS-11)
          "labels": ["chat", "vision"],       # seeded onto the registry row
        }

    Resolution order:
      1. Body-supplied ``hf_repo`` + ``hf_filename`` (the Add-by-HF-coords
         modal path — seeds a registry row for ``model_id`` so the
         dashboard can show progress against a real entry, then pulls).
      2. Existing registry row's ``hf_repo`` + ``hf_filename`` (the
         ``pick-default`` path that ran already).
      3. The curated catalogue entry for ``model_id``.

    Idempotent-ish: if a pull for this model_id is already in
    ``queued``/``running`` state, the existing job's handle is returned
    rather than spawning a duplicate. A completed/failed/cancelled job
    is replaced.

    In-flight dedup, FLM dispatch, source/capability resolution, registry
    seeding, job creation + queued-snapshot persist, ``pull.queued`` emit and
    detached scheduling all live in :func:`hal0.registry.pull_jobs.enqueue`;
    ``_run_pull_with_events`` is passed by module binding to preserve the
    test-suite monkeypatch seam.
    """
    return await _pull_jobs.enqueue(request, model_id=model_id, run_wrapper=_run_pull_with_events)


@router.get("/{model_id}/pull/status")
async def pull_status(model_id: str, request: Request) -> dict[str, object]:
    """Return the current pull job for ``model_id``.

    Mirror of the updater route shape — `id`, `state`, `bytes_*`,
    `error*`, `path`, `sha256`. Polling at ~500ms is fine; for live
    progress prefer the SSE stream.

    Falls back to the on-disk store (#626) so a status poll still
    resolves after an ``hal0-api`` restart wiped the process-local dict.
    Snapshot + disk-fallback live in :func:`hal0.registry.pull_jobs.status`.
    """
    return _pull_jobs.status(
        model_id,
        request.app.state.model_pull_jobs,
        request.app.state.model_registry,
    )


@router.get("/{model_id}/pull/stream")
async def pull_stream(model_id: str, request: Request) -> StreamingResponse:
    """SSE stream of pull progress.

    Emits one ``data:`` frame at start, then one per ~256 KiB or every
    500ms (whichever is rarer), and a final frame on completion
    /failure/cancellation. Idempotent: subscribing after the job has
    finished yields one frame with the terminal state and closes.

    Falls back to the on-disk store (#626) when the in-memory job is
    absent (e.g. after an ``hal0-api`` restart): emits one terminal
    frame from the persisted snapshot and closes. The generator + disk
    fallback + shutdown short-circuit live in
    :func:`hal0.registry.pull_jobs.build_stream_response`.
    """
    return _pull_jobs.build_stream_response(model_id, request)


# ── HuggingFace inspect (POST /api/models/inspect) ────────────────────────────


# The repo-coordinate resolution + TTL cache + Hub fetch moved to
# ``hal0.services.models_service`` (P3-routers §J). The cache binding is
# re-exported so ``tests/api/test_models_routes.py`` can still reset it via
# ``routes.models._INSPECT_CACHE.clear()``.
_INSPECT_TTL_SECONDS = _svc.INSPECT_TTL_SECONDS
_INSPECT_CACHE = _svc.INSPECT_CACHE


@router.post("/inspect")
async def inspect_model(request: Request) -> dict[str, Any]:
    """Inspect a HuggingFace repo and return pullable variants + metadata.

    Body shape (either key accepted, ``hf_url`` is the dashboard's older
    alias)::

        {"hf_repo": "unsloth/Qwen3-8B-GGUF"}
        {"hf_url":  "https://huggingface.co/unsloth/Qwen3-8B-GGUF"}

    Response::

        {
          "repo": "...",
          "variants": [{"id": "qwen3-8b-q4_k_m.gguf", "size_bytes": ..., "info": "..."}],
          "tags": ["text-generation", ...],
          "metadata": {"license": "...", "readme_excerpt": "..."}
        }

    Cached for ~5 minutes per repo. HF unreachable / 5xx → ``502``
    with ``hf.unreachable`` / ``hf.upstream_error``. Repo missing →
    ``404`` with ``hf.repo_not_found``. Resolution + cache + fetch live in
    :func:`hal0.services.models_service.inspect_hf_repo`.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    return await _svc.inspect_hf_repo(body)


@router.post("/inspect-draft")
async def inspect_draft(request: Request) -> dict[str, Any]:
    """Check a speculative-decoding drafter against a target before download.

    Body: ``{"hf_repo", "hf_filename", "draft_repo", "draft_filename"}``.
    Reads both GGUF headers from the Hub by HTTP range (tens of MB) and
    returns ``{kind, variant, fit: {ok, reasons}, draft, target}``. A header
    that cannot be read is ``422 hf.header_unreadable``. Cached ~5 minutes per
    coordinate set. Logic lives in
    :func:`hal0.services.models_service.inspect_draft`.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise BadRequest("body must be valid JSON", details={"error": str(exc)}) from exc
    if not isinstance(body, dict):
        raise BadRequest("body must be a JSON object")
    return await _svc.inspect_draft(body)


@router.post("/{model_id}/pull/cancel")
async def pull_cancel(model_id: str, request: Request) -> dict[str, object]:
    """Request cancellation of an in-flight pull.

    Sets a cancel flag the background task observes on the next chunk
    boundary; the partial download is unlinked, the job transitions to
    ``cancelled``. Idempotent — cancelling a completed job is a no-op.
    The flag-set + not-found guard live in
    :func:`hal0.registry.pull_jobs.cancel`.
    """
    return _pull_jobs.cancel(model_id, request.app.state.model_pull_jobs)
