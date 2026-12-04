"""First-run wizard backend endpoints (mounted under /api/install).

These are the *server* contract that the FirstRun wizard UI (Team B/E)
consumes; the wizard itself is a separate Vue view.

Endpoints:
    GET  /api/install/state    — surface first-run + has-models +
                                 has-default-slot + openwebui-running
                                 flags so the dashboard can decide
                                 whether to route to FirstRun.
    POST /api/install/probe    — re-run the hardware probe and write
                                 ``/etc/hal0/hardware.json`` atomically.
    POST /api/install/complete — marker call after the wizard finishes;
                                 writes ``/var/lib/hal0/.first_run_done``
                                 so subsequent boots skip the wizard.

The curated-models picker feeds into POST /apply and POST /apply-selections
for multi-slot orchestrated install (design D3/D6). Both converge on the
same :func:`_apply_selections_core` provisioning path and both write the
first-run sentinel on success (WS-I, issue #1101) — a UI or answer-file
install no longer depends on an explicit ``POST /complete`` to flip
``first_run``.

All provisioning endpoints (POST /apply, POST /apply-selections, POST /complete)
are idempotent and can be re-run at any time. ``GET /state`` stays readable
forever so the dashboard can always confirm ``first_run: false``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Request

from hal0.api.deps import holds_model_store
from hal0.api.middleware.error_codes import BadRequest, Hal0Error
from hal0.api.routes.comfyui import start_image_install
from hal0.bundles import tiers as bundle_tiers
from hal0.config import paths
from hal0.hardware.probe import HardwareProbe
from hal0.install.orchestrate import (
    Selections,
    SlotSelection,
    apply_setup,
    run_pull_and_activate,
)
from hal0.registry.curated import CURATED_MODELS
from hal0.registry.model_store import refuse_during_store_change
from hal0.services.public_url import declared_public_url
from hal0.slot_config import write_slot_toml
from hal0.slots.config_write import check_model_registered
from hal0.upstreams.huggingface import hf_token_from_env

# Auth was removed by design. All endpoints are open on the local
# network; the first-run wizard runs without any credential.

router = APIRouter()
log = logging.getLogger(__name__)


class PickDefaultError(Hal0Error):
    """Validation errors for install orchestration endpoints."""

    code = "install.pick_default_failed"
    status = 400


class CuratedModelNotFound(PickDefaultError):
    """404 — caller asked for a curated id that's not in the catalogue."""

    code = "install.curated_not_found"
    status = 404


class SlotTomlNotFound(Hal0Error):
    """404 — PUT /install/slots/{name}/model refused: TOML does not exist.

    The endpoint only updates existing slots; it never synthesises a new
    TOML from scratch so that legacy profile-less files can't be created
    by accident. Callers that need to create a new slot should use the
    ``POST /api/slots`` or ``POST /api/backends/npu/load`` paths which
    write the full canonical config.
    """

    code = "install.slot_toml_not_found"
    status = 404


_DEFAULT_SLOT = "agent"


def _first_run_sentinel() -> Path:
    """Path to the marker file written after the FirstRun wizard finishes."""
    return paths.var_lib() / ".first_run_done"


def _models_dir_populated() -> bool:
    """True if ``/var/lib/hal0/models/`` exists and contains at least one file."""
    d = paths.models_dir()
    if not d.exists():
        return False
    try:
        for entry in d.iterdir():
            # A nested directory or a model file both count as "populated"
            # — fresh installs have the directory missing or empty.
            if entry.name.startswith("."):
                continue
            return True
    except OSError:
        return False
    return False


def _has_default_slot() -> bool:
    """True if the canonical agent slot TOML exists.

    Per ADR-0023 the default anchor slot is ``agent`` (SEED_STACKS bind
    ``slot=agent``).
    """
    return (paths.slots_config_dir() / "agent.toml").exists()


async def _openwebui_running() -> bool:
    """Best-effort: ask systemd whether hal0-openwebui.service is active.

    Returns False on hosts without systemctl (CI, mac dev boxes) and on
    any subprocess failure — this flag drives a UI hint, not a hard gate,
    so we tolerate missing infra.
    """
    if shutil.which("systemctl") is None:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "is-active",
            "hal0-openwebui.service",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
    except (TimeoutError, OSError):
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()  # type: ignore[has-type]
        return False
    return stdout.decode("utf-8", errors="replace").strip() == "active"


@router.get("/state")
async def install_state(request: Request) -> dict[str, Any]:
    """Return the dashboard's first-run gating state.

    Shape::

        {
            "first_run": true,
            "has_models": false,
            "has_default_slot": false,
            "openwebui_running": false,
            "sentinel_path": "/var/lib/hal0/.first_run_done"
        }

    ``first_run`` is true when ``/var/lib/hal0/models/`` is empty AND the
    sentinel hasn't been written. Either condition flipping false hides
    the FirstRun wizard.
    """
    has_models = _models_dir_populated()
    sentinel = _first_run_sentinel()
    sentinel_present = sentinel.exists()
    has_default = _has_default_slot()
    openwebui = await _openwebui_running()
    first_run = (not has_models) and (not sentinel_present)
    return {
        "first_run": first_run,
        "has_models": has_models,
        "has_default_slot": has_default,
        "openwebui_running": openwebui,
        "sentinel_path": str(sentinel),
    }


@router.post("/probe")
async def install_probe(request: Request) -> dict[str, Any]:
    """Re-run the hardware probe and rewrite ``/etc/hal0/hardware.json``.

    Returns the freshly-probed HardwareInfo as JSON. Uses the existing
    ``HardwareProbe.write()`` which already does atomic tempfile+replace.
    """
    probe: HardwareProbe = getattr(request.app.state, "hardware_probe", None) or HardwareProbe()
    info = await probe.probe_async()
    # ``write()`` raises HardwareProbeError on disk failures, which is a
    # Hal0Error subclass — let the envelope middleware surface it.
    target = probe.write(info)
    # Cache on app.state so subsequent /api/hardware reads can skip the
    # re-probe round-trip.
    request.app.state.hardware_info = info
    return {
        "hardware": info.model_dump(mode="json"),
        "path": str(target),
    }


@router.post("/complete")
async def install_complete(request: Request) -> dict[str, Any]:
    """Mark the FirstRun wizard as complete by writing the sentinel.

    Atomic: tempfile + os.replace in the parent directory so a partial
    write can't leave a half-written marker.  Idempotent — re-running
    after setup overwrites the sentinel cleanly.
    """
    sentinel = _first_run_sentinel()
    sentinel.parent.mkdir(parents=True, exist_ok=True)

    payload = "first_run_done\n"
    tmp_path: Path | None = None
    try:
        fd, tmp_str = tempfile.mkstemp(
            prefix=f".{sentinel.name}.",
            suffix=".tmp",
            dir=sentinel.parent,
        )
        tmp_path = Path(tmp_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        os.replace(tmp_path, sentinel)
        tmp_path = None
    except OSError as exc:
        raise Hal0Error(
            f"could not write first-run sentinel: {exc}",
            details={"path": str(sentinel), "error": str(exc)},
        ) from exc
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    return {"first_run": False, "sentinel_path": str(sentinel)}


@router.get("/curated-models")
async def curated_models() -> dict[str, Any]:
    """Return the curated chat-model catalogue the FirstRun wizard renders.

    Shape::

        {
            "models": [{...CuratedModel...}, ...],
            "custom_allowed": true
        }

    Filtered to ``recommended_slot == "chat"`` — image models and any
    future non-chat picks live in the same source list but have their own
    placement in the wizard (step 4 capability pickers). Leaving them in
    the chat picker would let an operator install Flux as their "chat
    model", which is meaningless and previously confused users. Sourcing
    capability picks happens through ``/api/capabilities``.
    """
    chat_picks = [
        m for m in CURATED_MODELS if m.recommended_slot in ("chat", "primary") and not m.bundle_only
    ]
    return {
        "models": [m.model_dump(mode="json") for m in chat_picks],
        "custom_allowed": True,
    }


# ── FirstRun v2: orchestrated multi-slot install (design D3) ────────────────


#: Map a manifest ``ModelEntry.slot`` → (capability, slot_name, port). The
#: capability drives both the on-disk store group (design D2) and the
#: device/profile derivation (design D4).
#:
#: A manifest names a slot by the slot's own name (#4349): ADR-0023 retired
#: ``chat``/``primary`` as slot names and no install has created them since,
#: so the key IS the slot the picker fills. The tuple still says which
#: capability drives the slot's device/profile and which port it gets.
_SLOT_META: dict[str, tuple[str, str, int]] = {
    # The chat capability's slot is NAMED `agent` (ADR-0023 LLM anchor) —
    # mirrors setup_command._SETUP_SLOTS so both first-run paths agree.
    "agent": ("chat", "agent", 8081),
    "coder": ("coder", "coder", 8082),
    "embed": ("embed", "embed", 8083),
    "stt": ("stt", "stt", 8084),
    "tts": ("tts", "tts", 8085),
    # 8086 is the rerank slot's port everywhere else: the rerank seed
    # (installer/etc-hal0/slots/rerank.toml) and setup_command._SETUP_SLOTS.
    # Without this row the two tiers that name a rerank slot fell through to
    # the table's default port and landed on 8090 instead.
    "rerank": ("rerank", "rerank", 8086),
    # 8188 is ComfyUI's canonical port: the img.toml seed, the slot
    # port-range special case (schema.py), and the /services repair
    # mapping below all assume the img slot owns :8188.
    "img": ("img", "img", 8188),
}


def _resolve_tier(name: str) -> str:
    """Map a tier name (any case) to its canonical key, or raise 404.

    Accepts both the canonical name (``hal0-Pro``) and the bare display
    suffix the FirstRun picker sends (``Pro``) — ``firstrun.jsx`` POSTs
    ``tierObj.name`` (e.g. ``"Pro"``), not the ``hal0-`` prefixed slug.
    Matching is case-insensitive on both forms.
    """
    if name in bundle_tiers.BUNDLES:
        return name
    lower = name.lower()
    for canonical in bundle_tiers.BUNDLES:
        clower = canonical.lower()
        if lower in (clower, clower.removeprefix("hal0-")):
            return canonical
    raise CuratedModelNotFound(
        f"unknown tier {name!r}",
        details={"tier": name, "valid": list(bundle_tiers.BUNDLES)},
    )


def _bundle_to_selections(bundle, overrides, npu_opt_in, *, storage_dir):
    slots = []
    for entry in [e for e in (bundle.primary, bundle.coder, *bundle.aux) if e]:
        cap, slot_name, port = _SLOT_META.get(entry.slot, (entry.slot, entry.slot, 8090))
        ov = overrides.get(slot_name) if isinstance(overrides.get(slot_name), dict) else {}
        slots.append(
            SlotSelection(
                capability=cap,
                slot_name=slot_name,
                port=port,
                model_id=ov.get("model_id") or entry.model_name,
                device=ov.get("device"),
                profile=ov.get("profile"),
            )
        )
    return Selections(
        storage_dir=storage_dir,
        slots=slots,
        extensions={},
        npu_opt_in=npu_opt_in,
    )


async def _start_image_installs(app: FastAPI, model_ids: list[str]) -> list[dict[str, Any]]:
    """Start the catalog install of each ``img`` selection; one row per id, in order.

    Same job ``POST /api/comfyui/models/{id}/install`` starts, so it runs on
    ``/api/comfyui/jobs`` (not ``/api/models/{id}/pull/stream``). A row is
    ``{"model_id", "job_id"}``, or ``{"model_id", "job_id": None, "skipped": <code>}`` when
    the catalog refuses (already installing or installed, disk short, models tree not
    writable) or the start itself breaks (``comfyui.install_start_failed``, for an error that is
    not the catalog's, such as an I/O error from a network-backed store): that is logged and
    never fails the apply: the slots and the sentinel are written and the LLM pulls queued.
    """
    rows: list[dict[str, Any]] = []
    for model_id in model_ids:
        try:
            job = await start_image_install(app, model_id)
        except Hal0Error as exc:
            log.warning(
                "installer.image_install_skipped",
                extra={"model_id": model_id, "code": exc.code, "error": str(exc)},
            )
            rows.append({"model_id": model_id, "job_id": None, "skipped": exc.code})
        except Exception as exc:
            log.exception(
                "installer.image_install_failed",
                extra={"model_id": model_id, "error": str(exc)},
            )
            rows.append(
                {"model_id": model_id, "job_id": None, "skipped": "comfyui.install_start_failed"}
            )
        else:
            rows.append({"model_id": model_id, "job_id": job.job_id})
    return rows


async def _apply_selections_core(
    selections: Selections,
    *,
    request: Request,
    background: BackgroundTasks,
):
    """Shared provisioning core for both apply endpoints (WS-I, issue #1101).

    ``/apply`` (tier manifest) and ``/apply-selections`` (raw selections) both
    reduce to a :class:`~hal0.install.orchestrate.Selections` and funnel
    through here — one slot-provisioning path, no duplicated logic between
    the two routes. Returns ``(result, image_installs)``: the setup result, and the
    started image-model installs (:func:`_start_image_installs`), which the registry
    pulls in ``result.pulls`` do not cover.

    Writes the first-run sentinel on success (``write_sentinel=True``) so an
    API-driven install (UI wizard *or* ``hal0 setup --answers`` over a live
    service) converges with the CLI in-process path, which has always written
    it directly. Previously only ``/apply-selections`` deferred to the
    dashboard's explicit ``POST /complete``, which left ``first_run``
    oscillating on the ``has_models`` heuristic alone for any client that
    never called ``/complete``. ``mark_first_run_done`` is idempotent, so a
    later ``/complete`` call (the wizard still makes one) is a harmless no-op.
    """
    # Setup writes [models].store and flm_store and starts downloads: none of
    # that may happen while a model store change runs (#3987).
    refuse_during_store_change("run the setup")
    hf_token = hf_token_from_env()
    result = await apply_setup(
        selections,
        hardware=request.app.state.hardware_probe.probe(),
        slot_manager=request.app.state.slot_manager,
        registry=request.app.state.model_registry,
        jobs=request.app.state.model_pull_jobs,
        hf_token=hf_token,
        write_sentinel=True,
    )
    # WS-E (#1108): drive each pull through run_pull_and_activate so the slot,
    # created DISABLED, flips enabled=True only after its bytes land (and a
    # failed pull leaves a marked, disabled slot instead of a crash-loop).
    slot_manager = request.app.state.slot_manager
    for plan in result.pulls:
        background.add_task(run_pull_and_activate, plan, slot_manager=slot_manager)
    image_installs = await _start_image_installs(request.app, result.image_installs)
    return result, image_installs


@router.post("/apply", dependencies=[Depends(holds_model_store)])
async def install_apply(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    """Orchestrated FirstRun install (design D3).

    Body::

        { "tier": "hal0-Default", "storage_dir": "/srv/models",
          "npu_opt_in": false, "overrides": { "<slot>": {model_id, profile, ...} } }

    Thin tier→selections adapter: builds a
    :class:`~hal0.install.orchestrate.Selections` from the tier manifest via
    :func:`_bundle_to_selections`, then delegates to the same
    :func:`_apply_selections_core` that ``/apply-selections`` uses — one
    shared provisioning path (WS-I, issue #1101). Best-effort, non-aborting
    per row. The UI reattaches per model via the existing
    ``/api/models/{id}/pull/stream`` SSE. The response's ``image_installs`` lists the
    ``img`` selections' installs (``{"model_id", "job_id"}``): image models are not registry
    models, so those jobs are followed on ``/api/comfyui/jobs``.

    A slot the installer already SEEDED is REUSED rather than refused
    (#4424): a fresh box ships a model-less ``agent`` slot, and this bundle
    selects that same slot. The slot keeps its own identity and settings,
    the requested model is queued for it, and ``[model].default`` is bound
    only after the pull succeeds — and only if the slot is still model-less
    then, so an operator's pick that landed in the meantime is never
    overwritten. The response's per-slot ``reused`` flag says which slots
    were reused; ``created`` stays false for them.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise PickDefaultError(f"body must be valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise PickDefaultError("body must be a JSON object")
    tier = body.get("tier")
    if not isinstance(tier, str) or not tier.strip():
        raise PickDefaultError("body.tier is required (non-empty string)")
    npu_opt_in = bool(body.get("npu_opt_in", False))
    overrides = body.get("overrides") or {}
    if not isinstance(overrides, dict):
        raise PickDefaultError("body.overrides must be an object")

    canonical = _resolve_tier(tier.strip())
    bundle = bundle_tiers.load_bundle(canonical).bundle

    selections = _bundle_to_selections(
        bundle,
        overrides,
        npu_opt_in,
        storage_dir=body.get("storage_dir") or "",
    )
    result, image_installs = await _apply_selections_core(
        selections, request=request, background=background
    )

    return {
        "tier": canonical,
        "model_ids": result.model_ids,
        "image_installs": image_installs,
        "slots": [vars(s) for s in result.slots],
        "next": (
            "reattach /api/models/{id}/pull/stream per model_id; "
            "follow image_installs on /api/comfyui/jobs"
        ),
    }


@router.post("/apply-selections", dependencies=[Depends(holds_model_store)])
async def install_apply_selections(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    """Tier-less orchestrated install: accepts a Selections JSON directly and
    provisions exactly the chosen slots (no tier manifest expansion). Used by
    the `hal0 setup` TUI's API-up branch (roster coherence — the running
    service registers the slots itself) and by ``/apply``'s tier adapter,
    via the shared :func:`_apply_selections_core`.
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise PickDefaultError(f"body must be valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise PickDefaultError("body must be a JSON object")
    raw_slots = body.get("slots") or []
    if not isinstance(raw_slots, list):
        raise PickDefaultError("body.slots must be a list")
    selections = Selections(
        storage_dir=body.get("storage_dir") or "",
        slots=[
            SlotSelection(
                capability=s["capability"],
                slot_name=s["slot_name"],
                port=int(s["port"]),
                model_id=s["model_id"],
                device=s.get("device"),
                profile=s.get("profile"),
            )
            for s in raw_slots
        ],
        extensions=body.get("extensions") or {},
        npu_opt_in=bool(body.get("npu_opt_in", False)),
    )
    result, image_installs = await _apply_selections_core(
        selections, request=request, background=background
    )
    return {
        "model_ids": result.model_ids,
        "image_installs": image_installs,
        "slots": [vars(s) for s in result.slots],
    }


# ── Slot model-default update ─────────────────────────────────────────────────


@router.put("/slots/{name}/model")
async def update_slot_model(name: str, request: Request) -> dict[str, Any]:
    """Update the default model for an existing slot TOML.

    Body: ``{"model_id": "<model-tag>"}``.

    Reads the existing ``/etc/hal0/slots/{name}.toml`` and rewrites it
    through :func:`hal0.slot_config.write_slot_toml` (the canonical
    slots/*.toml write path) with ``model.default`` updated to the new
    value.  Returns a typed 404 (:class:`SlotTomlNotFound`) when the
    slot TOML does not exist — this endpoint never synthesises a
    profile-less slot from scratch.

    ``model_id`` must resolve like on the slot create/edit routes
    (:func:`hal0.slots.config_write.check_model_registered`): a registry
    row, a curated catalogue id (``load`` pulls it), or — on NPU/FLM,
    ComfyUI and self-managed-provider slots — the slot's own engine tag.
    Re-sending the id the slot already carries is also accepted. The
    endpoint still does not pull or validate the model itself.
    """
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

    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        raise BadRequest(
            "'model_id' is required (non-empty string)",
            code="install.model_id_required",
        )
    model_id = model_id.strip()

    slot_path = paths.slot_config_file(name)
    if not slot_path.exists():
        raise SlotTomlNotFound(
            f"slot TOML for {name!r} does not exist; create the slot first",
            details={"slot": name, "path": str(slot_path)},
        )

    try:
        with slot_path.open("rb") as fh:
            cfg = tomllib.load(fh)
    except Exception as exc:
        raise Hal0Error(
            f"failed to read slot TOML for {name!r}: {exc}",
            details={"slot": name, "error": str(exc)},
        ) from exc

    # Deep-merge: preserve any sibling keys under [model] (e.g. context_size)
    # while updating only model.default — matches update_config semantics.
    existing_model = cfg.get("model")
    current_model_id = existing_model.get("default") if isinstance(existing_model, dict) else None
    if isinstance(existing_model, dict):
        cfg["model"] = {**existing_model, "default": model_id}
    else:
        cfg["model"] = {"default": model_id}

    # Same gate as the slot create/edit routes (#2668): refuse an id the
    # model registry cannot resolve before the file is touched. cfg is the
    # config AS IT WILL BE written, so the provider exemptions judge the
    # final state.
    registry = getattr(request.app.state, "model_registry", None)
    await asyncio.to_thread(
        check_model_registered,
        name,
        cfg,
        model_id,
        registry,
        current_model_id=current_model_id if isinstance(current_model_id, str) else None,
    )

    try:
        write_slot_toml(slot_path, cfg)
    except OSError as exc:
        raise Hal0Error(
            f"failed to write slot TOML for {name!r}: {exc}",
            details={"slot": name, "error": str(exc)},
        ) from exc

    return {"slot": name, "model_id": model_id, "path": str(slot_path)}


# ── FirstRun v2: services step — verify + one-click repair (design D5) ───────

#: Units the repair button is allowed to restart. Kept to a known allowlist so
#: a crafted ``{unit}`` can't restart arbitrary system services.
_REPAIRABLE_UNITS = {
    "hal0-openwebui.service",
    "hal0-api.service",
    "hindsight-api.service",
    "hal0-agent@hermes.service",
    "hal0-slot@img.service",
}
_COMFYUI_SLOT_UNIT = "hal0-slot@img.service"


def _seam_restart(unit: str) -> subprocess.CompletedProcess[str]:
    """Restart a unit through the hal0-systemctl seam.

    hal0-api runs as ``User=hal0`` (P3-perms), so a bare ``systemctl restart``
    dies on polkit's "Interactive authentication required" — which the
    dashboard surfaces as a permission-denied toast on every repair/restart
    button. :meth:`SystemCtlSeam.systemctl` routes hal0-managed units
    (``hal0-slot@*``, ``hal0-agent@*``, and the companion map that covers
    hindsight + openwebui) through the sudo wrapper, and still passes straight
    through for root/dev/CI where the wrapper isn't needed.
    """
    from hal0.system.seam import SystemCtlSeam

    return SystemCtlSeam().systemctl("systemctl", "restart", unit, timeout=60)


def _unit_active(unit: str) -> bool:
    """True when ``systemctl is-active <unit>`` reports ``active``."""
    try:
        out = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def _container_active() -> bool:
    """True when the ComfyUI container is running under podman or docker."""
    if _unit_active(_COMFYUI_SLOT_UNIT):
        return True
    for runtime in ("podman", "docker"):
        exe = shutil.which(runtime)
        if exe is None:
            continue
        try:
            out = subprocess.run(
                [exe, "inspect", "--format", "{{.State.Running}}", "comfyui"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip().lower() == "true":
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


@router.get("/services")
async def install_services() -> dict[str, Any]:
    """Verify post-install services for the FirstRun services step (design D5).

    Reports Hermes + OpenWebUI + ComfyUI health so the wizard can show honest
    dots and offer the one-click repair below when a unit is down.
    """
    owui = "hal0-openwebui.service"
    hermes_active = bool(declared_public_url("hermes")) or _unit_active("hal0-agent@hermes.service")
    services = [
        {
            "unit": owui,
            "label": "OpenWebUI",
            "active": _unit_active(owui),
            "repairable": owui in _REPAIRABLE_UNITS,
        },
        {
            "unit": "hal0-agent@hermes.service",
            "label": "Hermes agent",
            "active": hermes_active,
            "repairable": True,
        },
        # ComfyUI is slot-managed by hal0-slot@img.service.
        {
            "unit": "comfyui",
            "label": "ComfyUI",
            "active": _container_active(),
            "repairable": True,
        },
    ]
    return {"services": services}


@router.post("/services/{unit}/repair")
async def service_repair(unit: str) -> dict[str, Any]:
    """Restart a known unit (design D5 one-click repair).

    Restricted to :data:`_REPAIRABLE_UNITS` (systemd) or the special-cased
    ``comfyui`` service id so the ``{unit}`` path segment can't be used to
    restart arbitrary system services.

    NOTE: ComfyUI is exposed to the UI as ``comfyui`` but the single lifecycle
    owner is the seeded img slot unit (the standalone ``comfy-*.sh`` docker
    scripts were retired in #984).
    """
    # Special case: public service id maps to the slot unit that owns :8188.
    if unit == "comfyui":
        try:
            await asyncio.to_thread(_seam_restart, _COMFYUI_SLOT_UNIT)
        except (OSError, subprocess.SubprocessError) as exc:
            raise PickDefaultError(
                f"comfyui restart failed: {exc}", details={"unit": unit}
            ) from exc
        return {"unit": unit, "active": _container_active()}

    if unit not in _REPAIRABLE_UNITS:
        raise BadRequest(
            f"unit {unit!r} is not repairable",
            details={"unit": unit, "allowed": sorted(_REPAIRABLE_UNITS)},
            code="install.unit_not_repairable",
        )
    if unit == "hal0-api.service":
        # Self-restart: a synchronous ``systemctl restart`` of our own unit
        # deadlocks — systemd SIGTERMs this process while the blocking
        # subprocess call holds the event loop, so neither the restart nor
        # the HTTP response can complete until a timeout kills one of them.
        # Mirror the updater's pattern instead (updater._try_restart_hal0_api):
        # flush the response first, then fail-soft restart off-loop via the
        # seam's ``restart-self`` arm (queued with --no-block, #1540).
        # Callers should poll /api/health for recovery.
        async def _bounce_self() -> None:
            await asyncio.sleep(0.5)  # let the response flush
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                from hal0.system.seam import SystemCtlSeam

                await asyncio.to_thread(SystemCtlSeam().restart_self)

        asyncio.get_running_loop().create_task(_bounce_self())
        return {"unit": unit, "active": True, "deferred": True}
    try:
        await asyncio.to_thread(_seam_restart, unit)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PickDefaultError(f"restart failed: {exc}", details={"unit": unit}) from exc
    return {"unit": unit, "active": _unit_active(unit)}
