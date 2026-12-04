"""In-process orchestration for first-run setup (design D3, spec §6.6).

Lifted out of the ``POST /api/install/apply`` route so the same algorithm
runs in-process at install time (api not up yet) and behind the HTTP route
post-install. Deps are injected so there is no hidden ``app.state`` coupling.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hal0.capabilities import catalog as capability_catalog
from hal0.comfyui.catalog import get_model as get_image_model
from hal0.config import paths
from hal0.config.schema import HardwareInfo
from hal0.install.profile_derive import derive_device, derive_profile
from hal0.registry.curated import get_curated
from hal0.registry.pull import get_job, make_job
from hal0.slots.state import SlotNotFound

log = logging.getLogger(__name__)

# Mirrors ``cli.setup_plan.MIN_FREE_GIB`` — duplicated (not imported) so this
# install-time validation path stays independent of the CLI module (isolation
# guardrail: setup_plan.py is owned by a sibling workstream).
MIN_FREE_GIB = 10.0


@dataclass(frozen=True)
class SlotSelection:
    """One slot the user chose to provision.

    ``model_id`` may be ``None`` (or empty) to provision an *empty scaffold*
    slot: the device/profile/port structure is created but ``model.default`` is
    left unset for the operator to fill in later (pick-free — we never choose a
    model for them). A falsy ``model_id`` means no curated lookup and no pull.
    """

    capability: str  # "chat" | "coder" | "embed" | "rerank" | "stt" | "tts" | "vision" | "img"
    slot_name: str
    port: int
    model_id: str | None = None  # None/"" → scaffold an empty (modelless) slot
    device: str | None = None  # explicit override; None → derive from hw
    profile: str | None = None  # explicit override; None → derive from device


@dataclass(frozen=True)
class Selections:
    """The full set of first-run choices to apply."""

    storage_dir: str
    slots: list[SlotSelection]
    extensions: dict[str, bool]  # extension id -> enabled
    npu_opt_in: bool = False
    # Image-catalog ids (hal0.comfyui.catalog) a headless or guided run installs. Not
    # part of apply_setup: the downloads run after it, from hal0.cli.setup_command.
    image_models: tuple[str, ...] = ()


@dataclass
class SlotOutcome:
    slot: str
    model_id: str
    created: bool = False
    device: str | None = None
    profile: str | None = None
    pull_job_id: str | None = None
    skipped: str | None = None
    error: str | None = None
    #: True when the slot already existed on disk and was REUSED instead of
    #: created (#4424) — the installer seeded a model-less slot (the shipped
    #: ``agent`` seed), and the operator's bundle selected that same slot. The
    #: slot keeps its own identity and settings; only its ``[model].default``
    #: is bound, and only after the pull succeeds.
    reused: bool = False


@dataclass
class ExtensionOutcome:
    ext_id: str
    installed: bool = False
    skipped: str | None = None
    error: str | None = None


@dataclass
class PullPlan:
    """A registered-but-not-yet-run pull. The caller decides how to run it
    (``background.add_task`` for the route; ``await`` with progress for the TUI).

    ``slot_names`` are the slots created MODEL-LESS for this model (WS-E,
    #1108). The caller MUST drive each plan through
    :func:`run_pull_and_activate` so ``model.default`` is stamped only after the
    bytes land — never before the model exists on disk (the start-before-model
    race). Since model-presence IS activation (#1369), withholding the id is the
    gate itself rather than a flag shadowing it. A FAILED pull leaves the
    slot(s) model-less (and logs it), so a half-provisioned box parks the slot
    instead of crash-looping a container against a missing model. The failure
    is not written into the slot file: a pull outcome is machine state, and
    ``SlotConfig`` forbids keys nothing reads.
    """

    model_id: str
    job: Any  # registry.pull.PullJob
    kwargs: dict[str, Any]
    slot_names: list[str] = field(default_factory=list)
    #: The slots in ``slot_names`` that already existed on disk and were
    #: REUSED (#4424). A reused slot keeps the operator's settings, so its
    #: ``[model].default`` may only be bound if the slot is STILL model-less
    #: when the pull lands — the check is atomic (inside the slot-config
    #: write lock), not a read-then-write. A slot this plan CREATED is
    #: model-less by construction, so it is stamped unconditionally.
    reused_slot_names: list[str] = field(default_factory=list)


@dataclass
class SetupResult:
    slots: list[SlotOutcome]
    extensions: list[ExtensionOutcome]
    model_ids: list[str]
    pulls: list[PullPlan] = field(default_factory=list)
    # Image-catalog ids (hal0.comfyui.catalog) the caller starts a catalog install for, with
    # ``hal0.api.routes.comfyui.start_image_install``. They are not in ``model_ids`` or
    # ``pulls``: an image model is not a registry model, and its job runs on
    # ``/api/comfyui/jobs``, not ``/api/models/{id}/pull/stream``.
    image_installs: list[str] = field(default_factory=list)


# ── Helpers ────────────────────────────────────────────────────────────────────


def _build_slot_cfg(*, slot, model_id, device, profile, port):
    """Podman-aware slot config dict (device+profile, NOT backend — #807).

    Born MODEL-LESS (WS-E, #1108): callers pass ``model_id=""`` for the guided
    apply path, which creates the slot, THEN queues the pull, and stamps
    ``model.default`` only once the pull completes
    (:func:`run_pull_and_activate`). Because model-presence is the activation
    signal (#1369), stamping the id up front is exactly what would let the slot
    start before its model exists on disk — there is no separate flag left to
    hold it back. The context window is the profile's ``ctx_size`` (ADR-0029),
    never a slot key; :func:`_budgeted_profile` swaps in a clamped clone of the
    profile when the box cannot afford its window.
    """
    return {
        "name": slot,
        "port": port,
        "device": device,
        "profile": profile,
        "model": {"default": model_id},
    }


# ── Context budget (WS-E / #1108) ───────────────────────────────────────────────

# Conservative KV-cache cost per context token (bytes): fp16 K+V for a mid-size
# dense GGUF (~32 layers, GQA 8 kv-heads, head_dim 128):
#   2 (K+V) * 32 * 8 * 128 * 2 bytes ≈ 128 KiB / token.
# Over-estimating KV clamps HARDER → strictly safer against first-warm OOM. MoE/
# MTP primaries have a far smaller hybrid KV, so this only ever under-fits (more
# headroom), never OOMs.
_KV_BYTES_PER_TOKEN = 128 * 1024
# Server + activation/compute-buffer headroom held back off the memory pool
# before any of it funds KV cache.
_RUNTIME_RESERVE_GB = 1.0
# Never clamp below this — a sub-2K window slot is useless.
_MIN_CONTEXT = 2048
# Round the derived budget down to a whole multiple of this (llama.cpp likes
# power-of-two-ish windows; keeps the number legible in the TOML).
_CTX_ALIGN = 1024
_BYTES_PER_GB = 1024**3


def _memory_budget_gb(hw: HardwareInfo) -> float:
    """GB of host memory available to load a model (weights + KV).

    Derived from the authoritative ``hardware.json`` facts (#1097), NOT a Strix
    constant. Mirrors ``hardware.recommend._vram_budget_gb`` but ALSO honours a
    cgroup memory cap (#372) so an LXC/container-capped host — the box that
    produced the ``oom`` artifact — clamps against its real ceiling:

      * AMD UMA (Strix Halo): the model pool is host RAM shared via GTT, so a
        cgroup cap binds it. Half the pool — leave RAM for the OS + the rest of
        the stack (OpenWebUI, FastAPI, ...).
      * discrete GPU: dedicated VRAM, which a host cgroup does not cap.
      * CPU-only / GPU with no usable VRAM: half of MemAvailable, itself capped
        by any cgroup limit.
    """
    if hw.gpus:
        g = hw.gpus[0]
        if g.vendor == "amd" and hw.unified_memory_mb >= hw.ram_mb * 0.95:
            pool_gb = hw.unified_memory_mb / 1024
            if hw.cgroup_max_mb:
                pool_gb = min(pool_gb, hw.cgroup_max_mb / 1024)
            return max(pool_gb * 0.5, 0.0)
        if g.vram_mb > 0:
            return g.vram_mb / 1024
    avail_gb = max(hw.ram_available_mb / 1024, 1.0)
    if hw.cgroup_max_mb:
        avail_gb = min(avail_gb, hw.cgroup_max_mb / 1024)
    return max(avail_gb * 0.5, 0.0)


def _clamp_context_size(requested: int, hw: HardwareInfo, *, weights_gb: float = 0.0) -> int:
    """Clamp a requested context window to what host memory can actually fund.

    Model weights + a runtime reserve come off the memory budget first; the
    remainder funds the KV cache at a conservative bytes-per-token rate. Returns
    ``min(requested, budget)`` floored at ``_MIN_CONTEXT``. A falsy/zero
    ``requested`` means "use the whole budget". This replaces blindly trusting
    ``curated.context_length`` (which is the model's *native* window, not a
    hardware budget — the first-warm OOM, #1108).
    """
    budget_gb = _memory_budget_gb(hw)
    kv_gb = budget_gb - max(weights_gb, 0.0) - _RUNTIME_RESERVE_GB
    if kv_gb <= 0:
        return _MIN_CONTEXT
    budget_tokens = int(kv_gb * _BYTES_PER_GB / _KV_BYTES_PER_TOKEN)
    budget_tokens = (budget_tokens // _CTX_ALIGN) * _CTX_ALIGN
    budget_tokens = max(budget_tokens, _MIN_CONTEXT)
    if not requested or requested <= 0:
        return budget_tokens
    return max(min(int(requested), budget_tokens), _MIN_CONTEXT)


#: The window a profile without ``ctx_size`` runs: the model's native window
#: capped here, or ``_UNKNOWN_NATIVE_WINDOW`` when the native window is unknown.
_DENSE_WINDOW_CAP = 32768
_UNKNOWN_NATIVE_WINDOW = 8192


def _budgeted_profile(
    profile: str, *, native_ctx: int, hardware: HardwareInfo, weights_gb: float
) -> str:
    """The profile a freshly provisioned slot should run, given this box's memory.

    ADR-0029: a slot's window is its profile's ``ctx_size``. When the memory
    budget (:func:`_clamp_context_size`) cannot fund that window, return the
    name of a custom clone ``<profile>-ctx<N>`` with ``ctx_size`` lowered to
    what fits (created on demand, see
    :func:`hal0.install.static_seeds.ensure_clamped_profile`); otherwise return
    ``profile`` unchanged. The clamp only ever lowers a window, and it never
    raises or aborts provisioning: an unreadable catalog keeps the profile.
    """
    from hal0.config.loader import load_profiles_config
    from hal0.install.static_seeds import ensure_clamped_profile

    try:
        cfg = load_profiles_config().profile.get(profile)
    except Exception as exc:
        log.warning("install.profile_catalog_unreadable profile=%s error=%s", profile, exc)
        return profile
    if cfg is None:
        return profile
    if cfg.ctx_size:
        window = cfg.ctx_size
    elif native_ctx > 0:
        window = min(native_ctx, _DENSE_WINDOW_CAP)
    else:
        window = _UNKNOWN_NATIVE_WINDOW
    clamped = _clamp_context_size(window, hardware, weights_gb=weights_gb)
    if clamped >= window:
        return profile
    try:
        return ensure_clamped_profile(profile, clamped)
    except Exception as exc:
        log.warning("install.context_clamp_profile_failed profile=%s error=%s", profile, exc)
        return profile


# ── Activate-on-pull-success (WS-E / #1108) ─────────────────────────────────────


async def _activate_slot_model(
    slot_manager, slot_name: str, model_id: str | None, *, reused: bool = False
) -> None:
    """Best-effort stamp of a slot's ``model.default`` after its pull settles.

    ``model_id`` is the id to bind on success, or ``None`` to leave the slot
    model-less (the failure path) — model-presence is the activation signal
    (#1369), so writing nothing IS leaving the slot parked. A failed pull is
    logged, never written into the slot file (it used to stamp
    ``[meta].pull_failed``: nothing read it, nothing cleared it, and
    ``SlotConfig`` forbids keys it does not declare).

    *reused* marks a slot that already existed on disk and was REUSED
    (#4424). Such a slot may carry an OPERATOR's pick that landed while the
    pull was in flight, so its ``[model].default`` is bound only if it is
    STILL model-less — and the check is atomic (inside the shared
    slot-config write lock), not a read-then-write that could race.

    Non-aborting by design: a failed config rewrite must not crash the pull
    driver.
    """
    if not model_id:
        log.warning("install.slot_left_model_less slot=%s", slot_name)
        return
    if reused:
        # The operator's pick wins if it landed in the meantime; the atomic
        # bind reports what the slot names afterwards.
        bound = await _bind_reused_slot_model(slot_manager, slot_name, model_id)
        if bound != model_id:
            log.info(
                "install.slot_bind_skipped slot=%s wanted=%s bound=%s",
                slot_name,
                model_id,
                bound or "",
            )
        return
    # Activation is best-effort — the model still downloaded; the operator can
    # bind it by hand. Never let this abort the pull driver.
    with contextlib.suppress(Exception):
        await slot_manager.update_config(slot_name, {"model": {"default": model_id}})


async def run_pull_and_activate(plan: PullPlan, *, slot_manager) -> None:
    """Run one planned pull, then activate its slot(s) — WS-E (#1108).

    On SUCCESS: stamp ``model.default = plan.model_id`` on every
    ``plan.slot_names`` slot (the model now exists on disk, so a start is
    safe). On FAILURE (``run_pull`` raised, or the job settled
    ``state == "failed"``): leave the slot(s) model-less, so nothing
    crash-loops against a missing model.

    A REUSED slot (``plan.reused_slot_names``) is bound only if it is still
    model-less at that moment (#4424) — a failed or cancelled pull leaves it
    exactly as it was, and an operator's pick that landed mid-pull is never
    overwritten.

    Re-raises the original exception after parking, so callers that inspect
    ``gather(..., return_exceptions=True)`` results still see the failure.
    """
    from hal0.registry.pull import run_pull

    reused = set(plan.reused_slot_names)

    def _is_reused(name: str) -> bool:
        return name in reused

    try:
        await run_pull(plan.job, **plan.kwargs)
    except BaseException:
        for name in plan.slot_names:
            await _activate_slot_model(slot_manager, name, None)
        raise
    if getattr(plan.job, "state", None) == "failed":
        for name in plan.slot_names:
            await _activate_slot_model(slot_manager, name, None)
        return
    for name in plan.slot_names:
        await _activate_slot_model(slot_manager, name, plan.model_id, reused=_is_reused(name))


def _ensure_registry_entry(registry, model_id) -> None:
    """No-op shim if the registry already knows the id; create a stub otherwise.

    Mirrors installer.py's ``_ensure_registry_entry``; the real registry object
    exposes the same surface. A plain dict (tests) is tolerated.
    """
    if hasattr(registry, "ensure"):
        registry.ensure(model_id)


def _sentinel_path() -> Path:
    """`/var/lib/hal0/.first_run_done` — identical to installer.py's sentinel."""
    return paths.var_lib() / ".first_run_done"


def mark_first_run_done() -> None:
    """Write the first-run sentinel. Best-effort, like ``_persist_store_dir``
    and the other setup-walk helpers: a non-root interactive ``hal0 setup``
    run (e.g. while troubleshooting a down hal0-api, which routes ``apply_setup``
    through the in-process path instead of the root-owned API) can't write
    under ``/var/lib/hal0`` and would otherwise blow up with an unguarded
    ``PermissionError`` after already creating/skipping every slot — the
    operator needs the setup summary, not a raw traceback."""
    p = _sentinel_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text("")
        tmp.replace(p)  # atomic
    except OSError as exc:
        log.warning(
            "could not write first-run sentinel %s (%s) — re-run the installer "
            "with sudo/root, or ignore if hal0-api is already up and tracking "
            "first-run state itself",
            p,
            exc,
        )


def _nearest_existing_ancestor(path: str) -> Path | None:
    """Walk up from *path* to the nearest ancestor that actually exists.

    A chosen store dir usually doesn't exist yet at persist time, so free-space
    and writability checks need to land on the mount it *will* be created on.
    Mirrors the ancestor-walk in ``cli.setup_plan._free_space_gib``. Returns
    ``None`` if no ancestor can be resolved (e.g. a bare relative fragment).
    """
    p = Path(path)
    seen: set[Path] = set()
    while p not in seen:
        seen.add(p)
        if p.exists():
            return p
        if p.parent == p:
            return None
        p = p.parent
    return None


def _free_space_gib(path: str) -> float | None:
    """Available GiB on the mount containing *path*.

    Duplicated from (not imported off) ``cli.setup_plan._free_space_gib`` per
    the isolation guardrail that keeps this install-time path independent of
    the CLI module. Returns ``None`` if no ancestor can be stat'd.
    """
    ancestor = _nearest_existing_ancestor(path)
    if ancestor is None:
        return None
    try:
        return shutil.disk_usage(ancestor).free / (1024**3)
    except OSError:
        return None


def _is_root_fs(ancestor: Path) -> bool:
    """True if *ancestor* lives on the same filesystem as ``/``.

    Compares ``st_dev`` (same pattern as ``registry.model_store``'s same-fs
    bind-mount check) rather than string-prefix matching ``/`` so bind mounts
    and nested mount points are handled correctly. Fails closed (``False``) on
    a stat error — a validation warning is best-effort, never fatal.
    """
    try:
        return ancestor.stat().st_dev == Path("/").stat().st_dev
    except OSError:
        return False


def _is_writable(ancestor: Path) -> bool:
    return os.access(ancestor, os.W_OK)


def _validate_store_mount(storage_dir: str) -> None:
    """Best-effort writability + free-space check on the chosen store mount.

    Warns (logs only — never raises) when the mount is unwritable, sits on
    the root filesystem, or is short on space (issue #1100 / decision Q4).
    Non-fatal: a bad pick is surfaced to the operator via logs/``hal0
    doctor`` rather than aborting the setup walk.
    """
    ancestor = _nearest_existing_ancestor(storage_dir)
    if ancestor is None:
        log.warning(
            "model store %s: could not resolve an existing ancestor to validate", storage_dir
        )
        return

    if not _is_writable(ancestor):
        log.warning("model store %s is not writable (checked %s)", storage_dir, ancestor)

    if _is_root_fs(ancestor):
        log.warning(
            "model store %s is on the root filesystem — model + FLM/NPU weights "
            "will consume root-FS space; consider a dedicated mount",
            storage_dir,
        )

    free_gib = _free_space_gib(storage_dir)
    if free_gib is None:
        log.warning("model store %s: could not determine free space", storage_dir)
    elif free_gib < MIN_FREE_GIB:
        log.warning(
            "model store %s has only %.1f GiB free (< %.0f GiB threshold)",
            storage_dir,
            free_gib,
            MIN_FREE_GIB,
        )


def _colocated_flm_store(store_dir: str) -> str:
    """Compute the FLM (NPU) store path co-located under the chosen model store.

    Mirrors the convention documented on ``ModelsConfig.flm_store`` and used by
    ``installer/install.sh`` (``<store>/flm/models``) so NPU weights land on
    the same mount as the rest of the model store rather than stranding on the
    root FS.
    """
    return str(Path(store_dir) / "flm" / "models")


def _persist_store_dir(storage_dir: str) -> None:
    """Persist a chosen model-store directory to ``[models].store`` AND
    co-locate ``[models].flm_store`` alongside it in hal0.toml (issue #1100,
    decision Q4 — extends #1095's WS-A store threading).

    ``Selections.storage_dir`` (WS-A, issue #1095) is the operator's pull
    destination pick from ``/apply``, ``/apply-selections`` and
    ``hal0 setup --storage-dir``. The pull engine resolves its destination from
    ``[models].store`` *lazily at pull time*
    (``registry.pull._pull_root`` → ``ModelsConfig.effective_store``), so
    writing the pick here — before the planned pulls run — is what makes a
    custom store actually land pulls in that directory rather than silently
    no-op'ing the field. ``[models].flm_store`` is resolved the same way
    (``config.paths.flm_models_dir``), so NPU weights need the same treatment
    or they strand under the default ``/var/lib/hal0`` cache on the root FS.

    Also runs a non-fatal writability + free-space check on the chosen mount
    (``_validate_store_mount``), warning on an unwritable dir, a root-FS pick,
    or low free space — never blocking the walk.

    Best-effort: an empty or relative value is ignored (the pull
    engine keeps its default store), and a config-write failure is swallowed so
    a bad storage pick never aborts the slot/extension walk. Idempotent —
    skips the rewrite when both ``[models].store`` and ``[models].flm_store``
    already point at the chosen (co-located) paths.
    """
    s = (storage_dir or "").strip()
    if not s or not Path(s).is_absolute():
        return

    _validate_store_mount(s)
    flm_target = _colocated_flm_store(s)

    try:
        from hal0.config.loader import (
            hal0_config_file_lock,
            load_hal0_config,
            save_hal0_config,
        )

        # Cross-process serialization (#1721): the installer is a separate
        # process from hal0-api and can run against a live daemon, so this
        # read-modify-write takes the same ``hal0.toml.lock`` the API's
        # ``hal0_config_txn`` holds — otherwise it can persist its pre-read
        # snapshot over a concurrent settings write.
        with hal0_config_file_lock() as toml_path:
            cfg = load_hal0_config(toml_path)
            store_ok = (cfg.models.store or "").strip() == s
            flm_ok = (cfg.models.flm_store or "").strip() == flm_target
            if store_ok and flm_ok:
                return
            cfg.models.store = s
            cfg.models.flm_store = flm_target
            save_hal0_config(cfg, toml_path)
    except Exception:
        # Config persistence is best-effort: pulls fall back to the default
        # store and the rest of setup must proceed regardless.
        pass


async def _persist_store_dir_shielded(storage_dir: str) -> None:
    """Run :func:`_persist_store_dir` off-loop, safe against cancellation.

    ``asyncio.to_thread`` cancels only the awaiter, never the worker. If the
    installer request is cancelled (shutdown, request-timeout middleware) while
    that worker is blocked on ``hal0.toml.lock``, the orphan can acquire the
    lock afterwards and persist the CANCELLED request's storage choice — over a
    newer setup request, and without provisioning the slots that were supposed
    to accompany it (#1721 review round 4).

    Same shape as ``routes/memory.py``'s ``_propagate_shielded``: shield the
    wait, and if the caller is cancelled anyway, wait the worker out in a
    shielded loop so a second cancellation cannot exit early either.
    """
    task = asyncio.ensure_future(asyncio.to_thread(_persist_store_dir, storage_dir))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        raise


def install_extension(ext_id: str) -> ExtensionOutcome:
    """Install + wire one extension. Delegates to extensions.install_extension
    (Task 1.2); imported lazily to avoid a cycle."""
    from hal0.install.extensions import install_extension as _do

    return _do(ext_id)


def _install_extensions(extensions: dict) -> list[ExtensionOutcome]:
    outs: list[ExtensionOutcome] = []
    for ext_id, enabled in extensions.items():
        if not enabled:
            continue
        try:
            outs.append(install_extension(ext_id))
        except Exception as exc:  # best-effort
            outs.append(ExtensionOutcome(ext_id=ext_id, error=str(exc)))
    return outs


async def _create_img_slot(
    slot_manager, rec: SlotOutcome, s: SlotSelection, *, device: str, profile: str
) -> None:
    """Create the ``img`` slot model-less, or leave the one already there; failure goes in ``rec.error``.

    The installer seeds ``img`` on every box, so an existing slot is the normal case, not a
    failure: ``rec.created`` stays False, no error is recorded, and the caller still queues
    the model's install.
    """
    cfg = _build_slot_cfg(
        slot=s.slot_name, model_id="", device=device, profile=profile, port=s.port
    )
    try:
        try:
            await slot_manager.get_config(s.slot_name)
        except SlotNotFound:
            await slot_manager.create(s.slot_name, cfg)
            rec.created = True
    except Exception as exc:  # best-effort
        rec.error = str(exc)


# ── Core orchestration ─────────────────────────────────────────────────────────


async def _existing_slot_binding(slot_manager, slot_name: str) -> str | None:
    """What the slot's ``[model].default`` names, or ``None`` if there is no
    readable slot with that name (#4424).

    One read, three answers:

      * a model id — the slot exists and carries an OPERATOR's pick. It is
        not reusable: the pick wins (#2131), and the apply must not queue a
        pull that would bind over it.
      * ``""`` — the slot exists and is MODEL-LESS. That is the shipped
        seed state (#1369), so the slot IS reusable: its identity and
        settings stay, the requested model is queued for it, and its
        ``[model].default`` is bound only after the pull succeeds.
      * ``None`` — there is no readable slot with that name. The caller
        creates it (the pre-#4424 behaviour).

    A slot manager with no read surface answers ``None``, so the caller
    creates the slot as before.
    """
    getter = getattr(slot_manager, "get_config", None)
    if getter is None:
        return None
    try:
        cfg = await getter(slot_name)
    except Exception:
        # Absent (SlotNotFound) or unreadable (a malformed TOML) — either
        # way there is no binding to read, and the caller creates the slot
        # (create() refuses a file that is already there, which is the
        # pre-#4424 behaviour for that case).
        return None
    try:
        from hal0.slots._cfg_helpers import _model_default

        return _model_default(cfg)
    except Exception:  # pragma: no cover — defensive
        return None


async def _bind_reused_slot_model(slot_manager, slot_name: str, model_id: str) -> str:
    """Bind *model_id* to a REUSED slot, only if it is still model-less.

    The atomic check-and-bind lives on the slot manager
    (:meth:`hal0.slots.manager.SlotManager.bind_model_default_if_modelless`),
    which does it inside the shared slot-config write lock — a
    check-then-write outside that lock would race an operator's edit that
    lands while the pull is in flight.

    Falls back to the plain ``update_config`` stamp when the slot manager
    has no atomic helper (a test double, or an older surface): the
    operator-pick protection then comes from the model-less check this
    function does first.
    """
    binder = getattr(slot_manager, "bind_model_default_if_modelless", None)
    if binder is not None:
        return await binder(slot_name, model_id)
    getter = getattr(slot_manager, "get_config", None)
    if getter is not None:
        try:
            cfg = await getter(slot_name)
        except Exception:
            return ""
        try:
            from hal0.slots._cfg_helpers import _model_default

            if _model_default(cfg):
                return ""
        except Exception:  # pragma: no cover — defensive
            pass
    try:
        await slot_manager.update_config(slot_name, {"model": {"default": model_id}})
    except Exception as exc:
        log.warning("install.slot_bind_failed slot=%s id=%s err=%s", slot_name, model_id, exc)
        return ""
    return model_id


async def apply_setup(
    selections: Selections,
    *,
    hardware: HardwareInfo,
    slot_manager,
    registry,
    jobs: dict,
    hf_token: str | None = None,
    write_sentinel: bool = True,
) -> SetupResult:
    """Create the chosen slots OFFLINE, plan their pulls, install extensions,
    and (optionally) write the first-run sentinel. Best-effort, non-aborting
    per item: a bad row is reported with ``skipped``/``error`` and
    the walk continues. Does NOT run pulls — see ``SetupResult.pulls``."""
    slot_outcomes: list[SlotOutcome] = []
    model_ids: list[str] = []
    pulls: list[PullPlan] = []
    image_installs: list[str] = []
    # WS-E (#1108): map model_id → the plan WE created this run, so two slots
    # sharing one model_id (e.g. chat + coder on the same pick) both get
    # activated off the single pull rather than the second slot being stranded
    # model-less.
    plans_by_model: dict[str, PullPlan] = {}

    # Honour the operator's chosen store BEFORE planning pulls: the pull engine
    # reads ``[models].store`` lazily at pull time, so persisting it here is
    # what threads ``storage_dir`` all the way to the pull destination (#1095).
    # Off-loop (#1721 review): ``apply_setup`` is awaited by
    # ``POST /api/installer/apply*`` on the API event loop, and
    # ``_persist_store_dir`` takes the BLOCKING hal0.toml advisory lock. Run on
    # the loop it would freeze the whole daemon while any peer holds that lock
    # (and deadlock outright behind a txn on the same loop).
    await _persist_store_dir_shielded(selections.storage_dir)

    for s in selections.slots:
        rec = SlotOutcome(slot=s.slot_name, model_id=s.model_id or "")
        device = s.device or derive_device(s.capability, hardware, npu_opt_in=selections.npu_opt_in)
        if device is None:
            rec.skipped = "not_applicable_on_this_hardware"
            slot_outcomes.append(rec)
            continue
        profile = s.profile or derive_profile(s.capability, device)
        rec.device, rec.profile = device, profile

        # Empty scaffold: create the slot structure with no model default and
        # no pull. The operator assigns a model later (pick-free).
        if not s.model_id:
            cfg = _build_slot_cfg(
                slot=s.slot_name,
                model_id="",
                device=device,
                profile=profile,
                port=s.port,
            )
            try:
                await slot_manager.create(s.slot_name, cfg)
                rec.created = True
            except Exception as exc:  # best-effort
                rec.error = str(exc)
            slot_outcomes.append(rec)
            continue

        # An image model is in the ComfyUI image catalog, not the registry, so this branch
        # must run before ``get_curated``. The slot is born model-less like every other; the
        # install is the caller's (``SetupResult.image_installs``), and an unknown id is
        # reported rather than routed upstream.
        if s.capability == "img":
            if not capability_catalog.comfyui_backends():
                rec.skipped = "image_engine_unavailable"
            elif get_image_model(s.model_id) is None:
                rec.skipped = "image_model_unknown"
            else:
                await _create_img_slot(slot_manager, rec, s, device=device, profile=profile)
                if rec.error is None and s.model_id not in image_installs:
                    image_installs.append(s.model_id)
            slot_outcomes.append(rec)
            continue

        curated = get_curated(s.model_id)
        if curated is None:
            rec.skipped = "needs_upstream_routing"
            slot_outcomes.append(rec)
            continue

        _ensure_registry_entry(registry, s.model_id)
        # WS-E (#1108): clamp the window to a VRAM/RAM-aware budget derived
        # from hardware.json (#1097), not the raw curated.context_length that
        # produced the first-warm ``oom``. Model weights come off the budget
        # first; the remainder funds the KV cache. The window is the profile's
        # ``ctx_size``, so a box that cannot afford it gets a clamped clone of
        # the profile (ADR-0029), never a per-slot ceiling.
        profile = await asyncio.to_thread(
            _budgeted_profile,
            profile,
            native_ctx=int(curated.context_length or 0),
            hardware=hardware,
            weights_gb=float(getattr(curated, "size_gb", 0.0) or 0.0),
        )
        rec.profile = profile
        # Born MODEL-LESS — the id is stamped only after the pull completes
        # (#1369: the withheld model.default IS the start gate). The plan below
        # carries ``s.model_id`` forward to the activation write.
        cfg = _build_slot_cfg(
            slot=s.slot_name,
            model_id="",
            device=device,
            profile=profile,
            port=s.port,
        )
        # #4424: an existing slot is not a failure here. A fresh install
        # seeds a MODEL-LESS `agent` slot, and the operator's bundle selects
        # that same slot — so the slot the operator asked for is ALREADY on
        # disk. Reuse it: its identity and settings stay untouched, the
        # requested model is queued for it, and the bind happens only after
        # the pull succeeds (and only if the slot is still model-less then).
        #
        # A slot that already names a model is an OPERATOR's pick (#2131):
        # it is NOT reused, and no pull is queued for it.
        bound = await _existing_slot_binding(slot_manager, s.slot_name)
        if bound is None:
            try:
                await slot_manager.create(s.slot_name, cfg)
                rec.created = True
            except Exception as exc:  # best-effort
                rec.error = str(exc)
                slot_outcomes.append(rec)
                continue
        elif bound:
            log.info(
                "install.slot_model_bound_not_reused slot=%s bound=%s",
                s.slot_name,
                bound,
            )
            rec.error = f"slot {s.slot_name!r} already exists and names a model"
            slot_outcomes.append(rec)
            continue
        else:
            # Model-less: REUSE the seeded slot as it is.
            rec.reused = True

        existing = get_job(jobs, s.model_id)
        own_plan = plans_by_model.get(s.model_id)
        if own_plan is not None:
            # Second slot for a model WE already planned this run — ride the
            # same pull so it, too, gets its model stamped on success.
            own_plan.slot_names.append(s.slot_name)
            if rec.reused:
                own_plan.reused_slot_names.append(s.slot_name)
            job = own_plan.job
        elif existing is not None and getattr(existing, "state", None) in ("queued", "running"):
            # A pull for this model is already in flight from elsewhere; don't
            # double-run it. The slot stays model-less (safer than the old
            # model-stamped-before-download default) for the operator to bind
            # once the in-flight pull lands.
            job = existing
        else:
            job = make_job(s.model_id)
            jobs[s.model_id] = job
            plan = PullPlan(
                model_id=s.model_id,
                job=job,
                kwargs=dict(
                    hf_repo=curated.hf_repo,
                    hf_file=curated.hf_file,
                    registry=registry,
                    hf_token=hf_token,
                    capability=s.capability,
                ),
                slot_names=[s.slot_name],
                reused_slot_names=[s.slot_name] if rec.reused else [],
            )
            plans_by_model[s.model_id] = plan
            pulls.append(plan)
        rec.pull_job_id = job.job_id
        model_ids.append(s.model_id)
        slot_outcomes.append(rec)

    ext_outcomes = _install_extensions(selections.extensions)

    if write_sentinel:
        mark_first_run_done()

    return SetupResult(
        slots=slot_outcomes,
        extensions=ext_outcomes,
        model_ids=model_ids,
        pulls=pulls,
        image_installs=image_installs,
    )
