"""Slot capacity snapshot.

CapacitySnapshot is the single-source view of available VRAM, system RAM, and
slot budget used by:
  - GET /api/slots/capacity
  - The hardware-aware slot config form in the dashboard (VRAM fit warnings)
  - SlotManager.spawn() pre-flight checks

Port target: haloai lib/capacity.py.

Tier 1 fixes baked in (PLAN.md §5):
  - No silent exception swallow.  Bad TOML / missing meminfo surface as
    typed SlotConfigError / SlotError, not a degraded ``"?"`` row.  Callers
    that *want* graceful degradation (e.g. the dashboard) catch at the
    boundary.
  - All memory units are MiB.  haloai mixed GiB and MiB across the same
    call graph; this module standardises and the dashboard divides by
    1024.0 at render time.

See PLAN.md §3 (module port plan).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Context-window fallbacks are imported from the launch path so the capacity
# estimator can never drift from what a slot will actually launch with
# (providers.container._resolve_context_size: explicit > min(native, dense
# cap) > safe fallback).  The names are underscore-private in container.py;
# importing them anyway is the lesser evil vs. a re-declared constant
# silently diverging again (container.py is owned by another workstream, so
# the constants cannot be moved to a neutral module from here).
from hal0.errors import Hal0Error
from hal0.providers.container import _CTX_DENSE_CAP
from hal0.slots.metrics_collect import systemd_props
from hal0.slots.naming import slot_container_name, slot_instance_token, slot_unit_name
from hal0.slots.state import SlotError

if TYPE_CHECKING:
    from hal0.hardware.probe import HardwareInfo

log = logging.getLogger(__name__)

# Container-name prefix matches the convention in providers/container.py:
# ``ExecStop = <runtime> stop -t 20 hal0-slot-<name>``.
_CONTAINER_NAME_PREFIX = "hal0-slot-"


# NOTE: We code against ``hal0.hardware.probe.HardwareInfo`` as the contract
# even though the probe itself is currently a stub (raises NotImplementedError).
# When the hardware/probe agent lands real detection, capacity becomes a
# read-only consumer with no API change required.


class CapacityProbeError(SlotError):
    """/proc/meminfo unreadable, or DRM sysfs not enumerable."""

    code = "slot.capacity_probe_failed"
    status = 500


def _read_meminfo() -> tuple[float, float]:
    """Return (total_mib, available_mib) from /proc/meminfo.

    Raises CapacityProbeError on any IO error — Tier 1 fix replaces
    haloai's silent ``except OSError: pass`` at lib/capacity.py:51.
    """
    total_kib = avail_kib = 0
    path = Path("/proc/meminfo")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CapacityProbeError(
            f"failed to read /proc/meminfo: {exc}",
            details={"path": str(path)},
        ) from exc

    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            try:
                total_kib = int(line.split()[1])
            except (IndexError, ValueError) as exc:
                raise CapacityProbeError(
                    f"malformed MemTotal line in /proc/meminfo: {line!r}",
                ) from exc
        elif line.startswith("MemAvailable:"):
            try:
                avail_kib = int(line.split()[1])
            except (IndexError, ValueError) as exc:
                raise CapacityProbeError(
                    f"malformed MemAvailable line in /proc/meminfo: {line!r}",
                ) from exc
    if total_kib == 0:
        raise CapacityProbeError("MemTotal missing from /proc/meminfo")
    # KiB → MiB (kernel reports kB but they are KiB by long-standing convention).
    return total_kib / 1024.0, avail_kib / 1024.0


# States in which a slot's weights are genuinely resident in GTT/VRAM.
# PULLING/STARTING haven't loaded; OFFLINE/UNLOADING/ERROR don't hold weights.
_RESIDENT_STATES = frozenset({"warming", "ready", "serving", "idle"})

# A slot that is about to load: not resident yet, but it will be, and anything
# deciding what still fits has to leave room for it. Opt-in via
# ``build_per_slot(include_starting=True)``.
_STARTING_STATE = "starting"

# Default context window assumed when neither the model nor the slot config
# pins one.  Sourced from the launch path (see the _CTX_DENSE_CAP import
# above): an unpinned slot actually launches at min(native, _CTX_DENSE_CAP)
# — never more — so the capacity estimate must budget the same ceiling.
# The previous private 65536 here disagreed with the launcher's 8192/32768
# fallbacks and over-reported KV for slots that launch at ≤32768.
_DEFAULT_CTX_TOKENS = _CTX_DENSE_CAP

# Coarse KV-cache footprint estimate: bytes per context token, summed across
# K and V. Real KV size depends on n_layers * n_kv_heads * head_dim * dtype,
# which we don't have without parsing GGUF metadata per slot. 0.5 MiB / 1k
# tokens is a deliberately conservative midpoint for a quantised mid-size
# model (e.g. ~14-25B at Q4/Q5) -- it keeps the reported resident figure in
# the right order of magnitude (tens of GB for a 25B model at 64k ctx)
# without claiming false precision. The model file size dominates the total.
_KV_MIB_PER_1K_TOKENS = 0.5

# systemd renders an unset/absent numeric property as UINT64_MAX on some
# versions. Treat anything at or above 2^63 as "not a measurement" — no real
# cgroup on a machine that exists reports 8 EiB resident.
_MEM_SENTINEL_FLOOR = 1 << 63


def _kv_estimate_mb(ctx_tokens: int) -> float:
    """Best-effort KV-cache size in MiB for a given context window."""
    if ctx_tokens <= 0:
        return 0.0
    return (ctx_tokens / 1000.0) * _KV_MIB_PER_1K_TOKENS


def estimate_file_size_kv_mb(
    model_mb: float,
    ctx_meta: dict[str, Any] | None,
) -> float:
    """Installed-bytes + KV-cache footprint estimate, in MiB.

    This is the same baseline/fallback formula :func:`build_per_slot` uses
    (its path 3, and the floor under path 2's cgroup probe): the model's
    installed size plus a coarse per-context-token KV estimate
    (:func:`_kv_estimate_mb` / :func:`_ctx_tokens_for`). Factored out so
    other callers that must size a model BEFORE it is resident — and
    therefore have no cgroup/FLM figure to read yet, e.g. pre-load eviction
    (:mod:`hal0.slots.preload_evict`) deciding whether an incoming load will
    fit — reuse exactly this estimator instead of a second, divergent one.

    ``model_mb`` is ``Model.size_bytes`` in MiB: every installed byte of the
    model, sidecars (mmproj, shards) included.
    """
    kv_mb = _kv_estimate_mb(_ctx_tokens_for(ctx_meta))
    return round(model_mb + kv_mb, 1)


# halogen (Flash-Next) resident memory: the checkpoint file, a KV pool sized in
# positions, a fixed block per KV slot, working memory that grows with the
# longest single request (MAX_TOK), an optional vision tower, and the prompt
# cache. The model file size does NOT dominate the way it does for llama.cpp
# (a 53.7 GiB checkpoint runs at ~72 GiB with the seed layout), so the generic
# file-size + KV share would under-book it by a quarter. Constants are the
# engine vendor's measurements (its host-setup guide, "If you must share it");
# ``test_capacity_halogen`` pins them against the vendor's published rows and
# the seed layout.
_MIB = 1024.0 * 1024.0
_HALOGEN_KV_BYTES = 29_500  # per KV position
_HALOGEN_KV8_BYTES = 16_712  # per KV position with the 8-bit KV cache
_HALOGEN_SLOT_BYTES = 120_586_240  # fixed state per KV slot
_HALOGEN_WORK_GIB_PER_32K = 8.8  # working memory per 32768 tokens of MAX_TOK ...
_HALOGEN_WORK_BASE_GIB = 3.8  # ... on top of this fixed share
_HALOGEN_TOWER_MB = 0.84 * 1024  # vision tower, when the vision sidecar loads
_HALOGEN_CACHE_ENTRY_MB = 115.0  # per prompt-cache entry

#: Prompt-cache entries the engine keeps when ``HALOGEN_CACHE_ENTRIES`` is unset.
HALOGEN_CACHE_ENTRIES_DEFAULT = 24

#: Page cache the engine's table files can fill. An advisory for the operator
#: (reclaimable, so not memory the box has to find): it is never added to the
#: resident figure.
HALOGEN_TABLE_CACHE_ADVISORY_MB = 10 * 1024


def halogen_footprint_mb(
    *,
    checkpoint_bytes: int,
    pool_positions: int,
    kv_slots: int,
    max_tok: int,
    kv8: bool,
    vision: bool,
    cache_entries: int = HALOGEN_CACHE_ENTRIES_DEFAULT,
) -> float:
    """Resident memory (MiB) a halogen engine holds once loaded.

    The one owner of halogen's memory arithmetic (ADR-0039); the provider's
    ``footprint_mb`` hook only gathers its arguments from the slot's tune.

    ``pool_positions`` is taken as given: callers pass ``max(pool, ctx)``, the
    larger of the profile's KV pool and the context window the slot is booked
    for, so a small pool setting never books less than the window needs.
    ``checkpoint_bytes`` is the checkpoint file alone; the vision tower is what
    ``vision`` adds. ``kv8`` selects the 8-bit KV cache's smaller per-position
    cost. Excludes :data:`HALOGEN_TABLE_CACHE_ADVISORY_MB`.
    """
    kv_bytes = _HALOGEN_KV8_BYTES if kv8 else _HALOGEN_KV_BYTES
    resident_mb = (
        checkpoint_bytes / _MIB
        + pool_positions * kv_bytes / _MIB
        + kv_slots * _HALOGEN_SLOT_BYTES / _MIB
        + (_HALOGEN_WORK_GIB_PER_32K * max_tok / 32768 + _HALOGEN_WORK_BASE_GIB) * 1024.0
        + cache_entries * _HALOGEN_CACHE_ENTRY_MB
    )
    if vision:
        resident_mb += _HALOGEN_TOWER_MB
    return resident_mb


def provider_footprint_mb(
    slot_cfg: Mapping[str, Any],
    model_info: Mapping[str, Any],
    *,
    profile: Any = None,
) -> float | None:
    """The slot's provider's own footprint (MiB) for ``model_info``, else ``None``.

    The shared first step of the two sizing call sites — pre-load eviction
    (:func:`hal0.slots.preload_evict._estimate_incoming_footprint_mb`) and
    :func:`build_per_slot`. A supplied ``profile`` is used for a preview; otherwise
    the profile is resolved from the slot config. ``None`` sends the caller to
    :func:`estimate_file_size_kv_mb`: no provider (the llama default), a
    provider without the hook or with no figure, a figure that is not a
    positive number, or any failure asking. Sizing must never raise.

    A :class:`~hal0.errors.Hal0Error` is an expected refusal (a profile the
    catalog lacks, an unknown runtime family) that the launch path reports, so
    it logs at debug. Any other exception is a defect in a provider's override
    and logs a warning with the traceback: it drops every slot of that runtime
    to the generic estimate, which books a halogen engine about a quarter low,
    on every admission and capacity poll.
    """
    provider: Any = None
    try:
        from hal0.providers.container import _spec_provider_for, resolve_slot_profile

        provider = _spec_provider_for(dict(slot_cfg))
        hook = getattr(provider, "footprint_mb", None)
        if hook is None:
            return None
        mb = hook(
            model_info, slot_cfg, profile if profile is not None else resolve_slot_profile(slot_cfg)
        )
    except Hal0Error as exc:
        log.debug("capacity.provider_footprint_refused: %s", exc)
        return None
    except Exception as exc:
        log.warning(
            "capacity.provider_footprint_failed: %s",
            exc,
            exc_info=True,
            extra={"provider": type(provider).__name__ if provider is not None else "unresolved"},
        )
        return None
    if not isinstance(mb, (int, float)) or isinstance(mb, bool) or mb <= 0:
        return None
    return round(float(mb), 1)


def gtt_fit_warning(
    needed_mb: float,
    *,
    gtt_free_mb: float | None,
    gtt_total_mb: float | None,
) -> str | None:
    """WARN-only GTT feasibility check: does ``needed_mb`` fit in free GTT?

    Pure function — no I/O. Returns a human-readable warning string when the
    incoming model's weights (``needed_mb``, MiB) exceed the free GTT pool
    (``gtt_total - gtt_used`` from the amdgpu ``mem_info_gtt_*`` sysfs
    counters, see :attr:`hal0.hardware.gpu_view.GPUMemorySample.gtt_free_mb`),
    ``None`` otherwise.

    Why this exists (field finding, LXC on a UMA Proxmox host): GTT
    allocations draw from the HOST's free RAM, so the container's
    lxcfs-shaped ``/proc/meminfo`` can show tens of GiB "available" while
    the actual weight allocation fails with ``cudaMalloc failed: out of
    memory``. The amdgpu sysfs counters are host truth and readable inside
    the container, so a pre-load comparison against free GTT catches the
    clearly-infeasible case the cgroup view lies about.

    Deliberately NEVER blocks — the GTT counters can lag (amdgpu grows the
    GART limit dynamically, evictions land asynchronously), so this is an
    operator signal, not an admission gate. The blocking admission path
    stays :mod:`hal0.slots.preload_evict`.

    ``None`` is also returned when either counter is missing (non-AMD /
    no-GPU host — fail-soft, matching the sample's own contract) or when
    ``needed_mb`` is not a positive number ("unknown size" never warns).
    """
    if gtt_free_mb is None or gtt_total_mb is None:
        return None
    if not needed_mb or needed_mb <= 0:
        return None
    if needed_mb <= gtt_free_mb:
        return None
    return (
        f"model needs ~{needed_mb / 1024.0:.1f} GiB but only "
        f"{gtt_free_mb / 1024.0:.1f} GiB of the {gtt_total_mb / 1024.0:.1f} GiB "
        f"GTT pool is free on the host — the load will likely fail to "
        f"allocate; free host memory or evict a resident model first"
    )


_TIGHT_FRACTION = 0.9  # within 10% of free = load may succeed with swap pressure


def gtt_feasibility_verdict(
    needed_mb: float,
    *,
    gtt_free_mb: float | None,
    gtt_total_mb: float | None,
    state: str | None = None,
) -> dict[str, Any]:
    """Advisory GTT verdict for a projected footprint. Never blocks.

    "unknown" when host truth is unavailable (None counters) or the
    projection is empty — the caller renders NO hint for unknown, never
    a fake verdict.

    ``state`` is the slot's lifecycle state when the footprint is a slot's
    own. A slot in a resident state (:data:`_RESIDENT_STATES`) already holds
    that memory, so it is out of the free pool and the check would count the
    slot against itself: it reads ``"loaded"`` whatever the pool says (even an
    unreadable one), with the figures echoed as given. Any other state, or
    ``None``, is the fit check before a load.
    """
    needed = round(float(needed_mb), 1)
    out: dict[str, Any] = {
        "needed_mb": needed,
        "gtt_free_mb": gtt_free_mb,
        "gtt_total_mb": gtt_total_mb,
    }
    if needed > 0 and str(state or "").lower() in _RESIDENT_STATES:
        out["verdict"] = "loaded"
        return out
    if gtt_free_mb is None or gtt_total_mb is None or needed <= 0:
        out["verdict"] = "unknown"
        return out
    if needed > gtt_total_mb:
        out["verdict"] = "exceeds_total"
    elif needed > gtt_free_mb:
        out["verdict"] = "exceeds"
    elif needed > _TIGHT_FRACTION * gtt_free_mb:
        out["verdict"] = "tight"
    else:
        out["verdict"] = "fits"
    return out


#: Quantisation suggestion (#4562). The cut-offs are a model's share of the
#: memory pool and are starting values, kept here so they can be tuned: Q8_0 up
#: to ``SUGGEST_Q8_MAX_SHARE``, Q6_K (or Q5_K_M) up to ``SUGGEST_Q6_MAX_SHARE``,
#: otherwise Q4_K_M.
SUGGEST_Q8_MAX_SHARE = 0.08
SUGGEST_Q6_MAX_SHARE = 0.20
#: Window assumed for the KV part of a candidate's cost when the caller sends none.
SUGGEST_DEFAULT_CTX = 8192
_SUGGEST_LADDER: tuple[tuple[tuple[str, ...], float | None], ...] = (
    (("Q8_0",), SUGGEST_Q8_MAX_SHARE),
    (("Q6_K", "Q5_K_M"), SUGGEST_Q6_MAX_SHARE),
    (("Q4_K_M",), None),
)


def suggest_quantisation(
    options: list[tuple[str, int]],
    *,
    gtt_free_mb: float | None,
    gtt_total_mb: float | None,
    ctx: int = SUGGEST_DEFAULT_CTX,
) -> dict[str, Any]:
    """Suggest one quantisation from ``(name, size_bytes)`` options. Never blocks.

    Cost is the file plus a KV estimate at ``ctx`` (:func:`estimate_file_size_kv_mb`),
    taken against the memory pool. The ladder is walked top-down; the first
    quantisation within its cut-off that also fits the free pool now wins. If the
    ladder names nothing that fits, the largest option that fits now is taken, and
    only when none fits is the smallest returned, with ``fits_now`` false.
    Returns ``{"quant", "size_bytes", "needed_mb", "fits_now", "reason", "pool_mb",
    "free_mb"}``; ``quant`` is ``None`` for an empty option list.
    """
    out: dict[str, Any] = {
        "quant": None,
        "size_bytes": None,
        "needed_mb": None,
        "fits_now": None,
        "reason": "no quantisations to choose from",
        "pool_mb": gtt_total_mb,
        "free_mb": gtt_free_mb,
    }
    sized: dict[str, tuple[int, float]] = {}
    for name, size in options:
        key = str(name or "").strip().upper()
        if not key or size <= 0:
            continue
        mb = float(size) / (1024 * 1024)
        sized[key] = (int(size), estimate_file_size_kv_mb(mb, {"ctx_tokens": ctx}))
    if not sized:
        return out

    def pick(name: str, reason: str) -> dict[str, Any]:
        size, needed = sized[name]
        fits = None if gtt_free_mb is None else needed <= gtt_free_mb
        return {
            **out,
            "quant": name,
            "size_bytes": size,
            "needed_mb": needed,
            "fits_now": fits,
            "reason": reason,
        }

    if gtt_free_mb is None or not gtt_total_mb:
        # Memory unreadable: no fit claim; the smallest is the safe lean.
        name = min(sized, key=lambda k: sized[k][1])
        return pick(name, "memory could not be read, so the smallest is suggested")

    for names, share in _SUGGEST_LADDER:
        for name in names:
            if name not in sized:
                continue
            needed = sized[name][1]
            if needed > gtt_free_mb:
                continue
            if share is None or needed <= share * gtt_total_mb:
                pct = round(needed / gtt_total_mb * 100)
                return pick(name, f"{name} takes about {pct}% of this box's memory and fits now")
    fitting = [k for k in sized if sized[k][1] <= gtt_free_mb]
    if fitting:
        name = max(fitting, key=lambda k: sized[k][1])
        return pick(name, f"{name} is the largest that fits the free memory now")
    name = min(sized, key=lambda k: sized[k][1])
    return pick(name, f"nothing fits the free memory now; {name} is the smallest")


async def halogen_footprint_readout(
    host: Any,
    slot_cfg: dict[str, Any],
    *,
    state: str | Callable[[], str | None] | None,
    model_registry: Any = None,
    sample_gpu: Callable[[], Awaitable[Any]] | None = None,
    profile: Any = None,
) -> dict[str, Any] | None:
    """The slot drawer's memory readout for a halogen slot, else ``None``.

    ``{"resident_mb", "advisory_cache_mb", "host_free_mb", "verdict"}``, the one
    owner of every figure in it (ADR-0039): ``resident_mb`` is the provider's own
    :meth:`~hal0.providers.base.Provider.footprint_mb` for the slot's bound model
    at the window the slot is booked for (:func:`provider_footprint_mb`);
    ``advisory_cache_mb`` is :data:`HALOGEN_TABLE_CACHE_ADVISORY_MB`, the page
    cache the operator is advised to leave free and never part of the resident
    figure; ``host_free_mb`` and ``verdict`` are :func:`gtt_feasibility_verdict`
    of the one against the host's pool, with ``state`` so a loaded slot reads
    ``"loaded"`` rather than judging its own resident memory as unavailable.

    ``host`` is the slot manager (it resolves the model's facts); ``profile`` may
    supply an alternate resolved profile for a client-side preview; ``state`` is the
    slot's state or a callable giving it, called only once a figure exists, so a
    slot with no readout never reads one; ``sample_gpu`` is an async callable
    returning the host's GPU memory sample, awaited at the same point, so a slot
    with no readout costs no sampling. An
    unreadable pool leaves ``host_free_mb`` ``None`` and the verdict ``"unknown"``
    (``"loaded"`` for a resident slot) with the figure kept.

    ``None`` is "no readout", not a failure: a slot on another runtime, a slot
    with no model bound, or a runtime with no figure. Never raises.
    """
    try:
        from hal0.providers.container import _is_halogen_slot, slot_effective_context

        if not _is_halogen_slot(slot_cfg):
            return None
        model_table = slot_cfg.get("model")
        model_id = model_table.get("default") if isinstance(model_table, dict) else model_table
        if not model_id:
            return None
        from hal0.slots.config_write import _cfg_effective_provider

        info = await host._resolve_model_info(
            str(model_id), provider=_cfg_effective_provider(slot_cfg)
        )
        # The window the slot is booked for, handed to the hook as ``ctx_tokens``
        # as every sizing path does. A hook may size from the slot's effective
        # tune instead (halogen's does) and ignore it.
        ctx, _source = slot_effective_context(slot_cfg, model_registry)
        if ctx:
            info = {**info, "ctx_tokens": ctx}
        resident_mb = provider_footprint_mb(slot_cfg, info, profile=profile)
    except Exception:
        log.warning("capacity.halogen_footprint_failed", exc_info=True)
        return None
    if resident_mb is None:
        return None

    if callable(state):
        try:
            state = state()
        except Exception:
            log.warning("capacity.halogen_footprint_state_failed", exc_info=True)
            state = None

    gpu: Any = None
    if sample_gpu is not None:
        try:
            gpu = await sample_gpu()
        except Exception:
            log.warning("capacity.halogen_footprint_gpu_sample_failed", exc_info=True)
    verdict = gtt_feasibility_verdict(
        resident_mb,
        gtt_free_mb=getattr(gpu, "gtt_free_mb", None),
        gtt_total_mb=getattr(gpu, "gtt_total_mb", None),
        state=state,
    )
    return {
        "resident_mb": resident_mb,
        "advisory_cache_mb": HALOGEN_TABLE_CACHE_ADVISORY_MB,
        "host_free_mb": verdict["gtt_free_mb"],
        "verdict": verdict["verdict"],
    }


def _slot_cfg_for(slot: Any) -> dict[str, Any] | None:
    """The slot's own flattened TOML (id- or name-keyed), else ``None``."""
    try:
        from hal0.config import paths
        from hal0.config.loader import _flatten_slot_toml, _read_toml
        from hal0.slots.layout import slot_toml_path

        name = str(getattr(slot, "name", "") or "")
        key = getattr(slot, "slot_id", None) or name
        if not key:
            return None
        raw = _read_toml(slot_toml_path(paths.slots_config_dir(), key))
        return _flatten_slot_toml(raw, slot_name=name)
    except Exception:
        return None


def _cfg_ctx_tokens(slot_cfg: dict[str, Any] | None, registry: Any) -> int | None:
    """The window a slot runs with: its profile's (ADR-0029), else ``None``.

    Resolves ``slot_cfg`` through
    :func:`hal0.providers.container.slot_effective_context`, the resolver the
    launch path uses, so the KV estimate sizes the context actually served.
    """
    if slot_cfg is None:
        return None
    try:
        from hal0.providers.container import slot_effective_context

        ctx, _source = slot_effective_context(slot_cfg, registry)
    except Exception:
        return None
    return int(ctx) if ctx else None


def _ctx_tokens_for(model_meta: dict[str, Any] | None) -> int:
    """Resolve the effective context window (tokens) for a model.

    Reads, in priority order: ``ctx_tokens`` (a window the caller already
    resolved — the slot profile's, or a feasibility row's), then
    ``metadata.context_length`` (GGUF arch max), falling back to
    :data:`_DEFAULT_CTX_TOKENS`.
    """
    if not isinstance(model_meta, dict):
        return _DEFAULT_CTX_TOKENS
    explicit = model_meta.get("ctx_tokens")
    if isinstance(explicit, (int, float)) and explicit > 0:
        return int(explicit)
    meta = model_meta.get("metadata")
    meta = meta if isinstance(meta, dict) else model_meta
    cl = meta.get("context_length")
    if isinstance(cl, (int, float)) and cl > 0:
        return int(cl)
    return _DEFAULT_CTX_TOKENS


async def _container_cgroup_mem_bytes(slot_name: str) -> int:
    """Cgroup-wide ``memory.current`` for the container/unit backing *slot_name*.

    Two probes, tried in order:

      1. :func:`_runtime_inspect_mem_bytes` — ``<runtime> inspect`` the
         podman/docker container directly (highest fidelity: reads the
         *container's* cgroup, not the systemd unit's).
      2. :func:`_systemd_unit_mem_bytes` — the slot's own
         ``hal0-slot@<name>.service`` unit's ``MemoryCurrent`` property,
         read via ``systemctl show``.

    Why two: on a standard install ``hal0-api`` runs unprivileged
    (``User=hal0``, P3-perms) while slot containers are ROOTFUL podman
    (Quadlet-launched, root's container store). ``podman inspect`` issued
    from the API process is therefore permission-denied against root's
    store and probe 1 silently returns 0 on *every* standard install, not
    just when the container is absent (#1839). ``systemctl show`` has no
    such problem — systemd (running as root) tracks each unit's cgroup
    memory accounting as a property that any user can read, which is also
    why ``/api/slots/metrics`` (:func:`hal0.slots.metrics_collect.collect_local`,
    which already leans on this exact fallback) reports accurate RSS while
    this probe used to silently under-report.

    Returns 0 only when BOTH probes come up empty (container absent AND
    the unit itself isn't loaded / has no cgroup) — not exceptional, it
    just means the slot isn't backed by a live container/unit.

    The returned value includes model weights + KV-cache + runtime
    overhead as measured by the cgroup; callers MUST NOT add an
    additional KV estimate on top.
    """
    mem_bytes = await _runtime_inspect_mem_bytes(slot_name)
    if mem_bytes > 0:
        return mem_bytes
    return await _systemd_unit_mem_bytes(slot_name)


async def _runtime_inspect_mem_bytes(slot_name: str) -> int:
    """Cgroup-wide ``memory.current`` for the podman/docker container backing *slot_name*.

    Container name convention: ``hal0-slot-<slot_name>`` (matches the
    ``ExecStop`` line written by :mod:`hal0.providers.container`).

    Resolution path:
      1. Detect runtime (podman → docker) via the same logic as
         :func:`hal0.providers.container._container_runtime`.
      2. Run ``<runtime> inspect -f {{.State.Pid}} hal0-slot-<name>``
         to get the container init PID.
      3. Read ``/proc/<pid>/cgroup`` for the cgroupv2 unified path.
      4. Read ``/sys/fs/cgroup/<path>/memory.current``.

    Returns 0 on any error (including permission denied — a rootless
    caller inspecting a rootful container) so the caller
    (:func:`_container_cgroup_mem_bytes`) can fall back to the systemd
    unit's own ``MemoryCurrent``.
    """
    cg_rel = await _runtime_cgroup_rel(slot_name)
    if cg_rel is None:
        return 0
    return _read_cgroup_file_int(cg_rel, "memory.current")


async def _runtime_cgroup_rel(slot_name: str) -> str | None:
    """The cgroupv2 path of the podman/docker container backing *slot_name*; None on any error."""
    import shutil

    # Resolve the container runtime binary (podman preferred over docker).
    runtime = None
    for candidate in ("podman", "docker"):
        found = shutil.which(candidate)
        if found:
            runtime = found
            break
    if runtime is None:
        return None

    try:
        container_name = slot_container_name(_instance_token(slot_name))
    except Hal0Error:
        return None  # a token that is not one path component names no container
    try:
        proc = await asyncio.create_subprocess_exec(
            runtime,
            "inspect",
            "-f",
            "{{.State.Pid}}",
            container_name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=1.5)
    except (TimeoutError, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        pid = int(out.decode("utf-8", errors="replace").strip() or 0)
    except ValueError:
        pid = 0
    if pid <= 0:
        return None
    return _cgroup_rel_of_pid(pid)


def _cgroup_rel_of_pid(pid: int) -> str | None:
    """The cgroupv2 path (relative to ``/sys/fs/cgroup``) of *pid*; None when unreadable."""
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as f:
            cg_line = f.readline().strip()
    except OSError:
        return None
    # cgroupv2 unified hierarchy line: "0::/system.slice/podman-<id>.scope"
    if "::" not in cg_line:
        return None
    return cg_line.split("::", 1)[1].lstrip("/")


def _read_cgroup_file_int(cg_rel: str, name: str) -> int:
    try:
        with open(f"/sys/fs/cgroup/{cg_rel}/{name}", encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _cgroup_anon_bytes(cg_rel: str) -> int:
    """``anon`` from the cgroup's ``memory.stat``: the memory only this slot holds.

    ``memory.current`` also counts file pages (the mmapped model), which the host's
    ``MemAvailable`` already reports as free; only anon comes back when the slot unloads (#4600).
    0 when the file or the key is unreadable.
    """
    try:
        with open(f"/sys/fs/cgroup/{cg_rel}/memory.stat", encoding="utf-8") as f:
            for line in f:
                key, _, value = line.partition(" ")
                if key == "anon":
                    return max(0, int(value.strip() or 0))
    except (OSError, ValueError):
        return 0
    return 0


async def _container_cgroup_anon_bytes(slot_name: str) -> int:
    """Anonymous memory (``memory.stat`` ``anon``) of the cgroup backing *slot_name*; 0 if unread.

    Same two probes as :func:`_container_cgroup_mem_bytes`: the runtime container's cgroup,
    then the slot unit's ``ControlGroup`` (readable without privilege, #1839).
    """
    pid_cg = await _runtime_cgroup_rel(slot_name)
    if pid_cg is not None:
        anon = _cgroup_anon_bytes(pid_cg)
        if anon > 0:
            return anon
    try:
        unit = slot_unit_name(_instance_token(slot_name))
    except Hal0Error:
        return 0
    props = await systemd_props(unit, "ControlGroup")
    cg = (props.get("ControlGroup") or "").lstrip("/")
    return _cgroup_anon_bytes(cg) if cg else 0


def _instance_token(slot_name: str) -> str:
    """The slot's runtime instance token: its ``id`` when id-keyed, else its name.

    The unit and the container are named from the token
    (:func:`hal0.slots.naming.slot_instance_token`), not the display name, so
    a probe that used the name would miss an id-keyed slot. Falls back to
    the name when the slot's config cannot be read.
    """
    from hal0.config import paths
    from hal0.config.loader import _flatten_slot_toml, _read_toml
    from hal0.slots.layout import resolve_slot_stem, slot_toml_path

    try:
        base = paths.slots_config_dir()
        stem = resolve_slot_stem(base, slot_name)
        if stem is None:
            return slot_name
        cfg = _flatten_slot_toml(_read_toml(slot_toml_path(base, stem)), slot_name=slot_name)
        return slot_instance_token(cfg) or slot_name
    except Exception:
        return slot_name


async def _systemd_unit_mem_bytes(slot_name: str) -> int:
    """``MemoryCurrent`` of the slot's own ``hal0-slot@<name>.service`` unit.

    Read via ``systemctl show -p MemoryCurrent`` (:func:`hal0.slots.metrics_collect.systemd_props`)
    — a plain systemd property query, not a container-runtime inspect, so it
    needs no elevated privilege even when the container itself is ROOTFUL
    podman (#1839). Quadlet places the container's workload cgroup under the
    generated unit, so ``MemoryCurrent`` tracks the same memory the runtime
    probe above tries (and often fails) to read directly.

    Returns 0 when the unit isn't loaded, accounting is disabled
    (``MemoryCurrent=[not set]``), or ``systemctl`` itself is unavailable —
    same fail-soft contract as :func:`_runtime_inspect_mem_bytes`.

    Sentinel guard: some systemd versions render an unset / no-cgroup
    ``MemoryCurrent`` as ``18446744073709551615`` (UINT64_MAX) instead of
    ``[not set]``. That parses cleanly, and because the caller takes
    ``max(cgroup_mb, estimate_mb)`` it would render ~16 EiB of resident
    memory. Anything at or above 2^63 is a sentinel, not a measurement.
    """
    try:
        unit = slot_unit_name(_instance_token(slot_name))
    except Hal0Error:
        return 0  # a token that is not one path component names no unit
    props = await systemd_props(unit, "MemoryCurrent")
    try:
        mem = int(props.get("MemoryCurrent", "") or 0)
    except (TypeError, ValueError):
        return 0
    if mem >= _MEM_SENTINEL_FLOOR:
        return 0
    return mem if mem > 0 else 0


def _artefact_token(slot: Any) -> str:
    """The token a slot's on-disk artefacts are actually named after.

    ``hal0-slot-<token>`` (container) / ``hal0-slot@<token>.service`` (unit)
    are named after the slot's *display name* on every install, and after the
    durable ``slot_id`` only on a box the operator has explicitly migrated
    with ``hal0 slot migrate-id-keying``.

    ``slot.slot_id`` alone is NOT that signal (#1839 follow-up):
    :meth:`hal0.slots.manager.SlotManager.fold_identity` runs on every boot
    and stamps an identity row — hence a ``slot_id`` — on every slot WITHOUT
    renaming a single artefact or unit, and ``_stamp_id`` then copies it onto
    every ``Slot`` returned by ``list()``/``status()``. Keying the cgroup
    probe off ``slot_id`` alone therefore probes ``hal0-slot-1`` /
    ``hal0-slot@1.service`` on a standard install where the real artefacts are
    ``hal0-slot-brain`` / ``hal0-slot@brain.service``: both probes miss, the
    cgroup read collapses to 0, and the resident figure silently degrades to
    the coarse file-size estimate.

    The authoritative predicate is the physical marker used by
    :meth:`SlotManager._slot_id_if_id_keyed` — an ``<id>.toml`` in the slot
    config dir, which only the migration writes. Mirrored here (as a plain
    filesystem check) because capacity has no manager handle. Any error
    reading the config dir degrades to the name, which is the pre-migration
    shape and the overwhelmingly common one.
    """
    name = str(getattr(slot, "name", "") or "")
    raw_id = getattr(slot, "slot_id", None)
    try:
        slot_id = int(raw_id) if raw_id is not None else 0
    except (TypeError, ValueError):
        return name
    # Slot ids are SQLite AUTOINCREMENT (start at 1); <1 is a surrogate.
    if slot_id < 1:
        return name
    try:
        from hal0.config import paths

        if paths.slot_config_file(str(slot_id)).exists():
            return str(slot_id)
    except Exception:  # pragma: no cover - defensive
        return name
    return name


def _host_has_capable_gpu() -> bool:
    """True if this box has at least one usable GPU right now.

    "Usable" means Vulkan- or compute- (ROCm/CUDA) capable — the same
    ``vulkan_capable`` / ``compute_capable`` signal #1799 added to
    :class:`~hal0.config.schema.GPUInfo` and that :mod:`hal0.hardware.recommend`
    already gates device recommendations on.

    Reads through :func:`hal0.hardware.freshness.resolve_fresh_hardware_info`
    rather than the cached ``/etc/hal0/hardware.json`` directly (#1862): a
    missing cache used to degrade straight to ``HardwareInfo(gpus=[])`` —
    "no capable GPU" — on any install where ``hal0 config hardware --refresh`` had not run yet,
    and a cache that predated a kernel upgrade/reboot or the #1799 capability
    fields was trusted forever. Both booked a real GPU box's resident memory
    as RAM instead of VRAM. The freshness resolver falls back to a live probe
    exactly in those cases; a missing probe binary or a probe that itself
    fails still degrades to the (possibly stale) cached answer, so this
    keeps the original conservative contract: an unprovable case reads as
    "no capable GPU" rather than inventing one.

    Never raises: any error probing/loading hardware state degrades to
    ``False``.
    """
    try:
        from hal0.hardware.freshness import resolve_fresh_hardware_info

        info, _stale_reason = resolve_fresh_hardware_info()
    except Exception:
        return False
    return any(g.vulkan_capable or g.compute_capable for g in info.gpus)


async def build_per_slot(
    slots: list[Any],
    *,
    registry: Any | None = None,
    flm_catalog: dict[str, dict[str, Any]] | None = None,
    gpu_capable: bool | None = None,
    include_starting: bool = False,
) -> dict[str, dict[str, Any]]:
    """Build the ``per_slot`` memory map for loaded slots.

    For every slot in a resident state (:data:`_RESIDENT_STATES`) with a
    model assigned, returns a row::

        {slot_name: {"vram_mb", "ram_mb", "mem_mb", "rss_mb", "state", "model_id"}}

    where ``mem_mb`` (== ``vram_mb`` on UMA) is the best-estimate resident
    footprint.  Three attribution paths, in priority order:

    1. **NPU / FLM slots**: FLM catalog footprint_gb (includes runtime + KV).
    2. **Container slots** (podman ``hal0-slot-<name>``): ``max`` of the
       live cgroup ``memory.current`` and the registry file-size + KV
       estimate.  The ``max`` guards against Strix Halo (UMA) under-report:
       model weights live in GTT (system RAM via amdgpu/TTM) and are often
       NOT charged to the process cgroup, so a live container can report a
       cgroup of only ~2 GB while holding a ~22 GB model.  When the cgroup
       *does* account for weights it wins (≥ estimate); when it doesn't, the
       estimate wins — so the figure never under-reports.
    3. **File-size estimate** (fallback): model file size from the
       registry plus a coarse KV-cache estimate scaled by context window —
       covers slots whose container is down or unnamed.

    The cgroup probe is attempted for every non-NPU slot and naturally
    returns 0 when no matching container exists, so the container →
    file-size fallback is automatic — no explicit runtime-type detection
    required.

    Non-resident slots are omitted so the caller can render them as
    holding no memory. Never raises: a registry miss yields a 0-size row
    (still keyed, so the slot shows as loaded-but-unsized rather than
    vanishing).

    ``include_starting`` (default off) also returns the slots whose state is
    ``"starting"``, with ``state: "starting"``. They are about to load, so a
    caller sizing what still fits (the memory budget, ADR-0039) must count
    them; they are not resident yet, so the live figure is not theirs to
    report. Their footprint is path 3, the file-size estimate, and the cgroup
    probe is skipped: a container that is still coming up reports a small
    cgroup, and the estimate is what it will hold. The other non-resident
    states stay omitted.

    ``flm_catalog`` (``{tag: entry}``) may be supplied by the caller to
    avoid re-probing FLM; when omitted it is built lazily on first NPU
    slot encountered.

    ``gpu_capable`` (#1839) gates the VRAM/RAM split: even a slot
    *configured* for a GPU backend (``vulkan``/``rocm``/``cuda``) has no
    discrete VRAM pool to charge on a box with no usable GPU — the shipped
    static seeds hardcode ``device = "gpu-vulkan"`` regardless of
    hardware, so a GPU-less install (``HAL0_ALLOW_CPU_ONLY=1``) would
    otherwise book resident memory as VRAM purely from the configured
    token, never consulting whether a GPU actually exists. When ``None``
    (the default) this is resolved once via :func:`_host_has_capable_gpu`,
    which reads the cached hardware probe (``vulkan_capable`` /
    ``compute_capable`` on any detected GPU, #1799's signal). Callers that
    already have a fresher :class:`~hal0.config.schema.HardwareInfo` may
    pass the resolved bool directly to skip the re-read.
    """
    if gpu_capable is None:
        gpu_capable = _host_has_capable_gpu()
    out: dict[str, dict[str, Any]] = {}
    counted_states = _RESIDENT_STATES | {_STARTING_STATE} if include_starting else _RESIDENT_STATES
    for s in slots:
        state = str(getattr(s, "state", "") or "").lower()
        if state not in counted_states:
            continue
        model_id = getattr(s, "model_id", None)
        if not model_id:
            continue
        meta = getattr(s, "metadata", None) or {}
        provider = str(meta.get("provider") or "").lower()
        backend = str(getattr(s, "backend", None) or meta.get("backend") or "").lower()
        is_npu = provider == "flm" or backend in ("flm", "npu")

        model_mb = 0.0
        ctx_meta: dict[str, Any] | None = None
        if is_npu:
            if flm_catalog is None:
                try:
                    from hal0.providers.flm import flm_served_models_async

                    # Off the event loop on a cold cache (#2334).
                    flm_catalog = {e["tag"]: e for e in await flm_served_models_async()}
                except Exception:
                    flm_catalog = {}
            entry = flm_catalog.get(model_id)
            if entry:
                footprint_gb = entry.get("footprint_gb") or 0.0
                if footprint_gb > 0:
                    # FLM footprint already includes runtime + KV; use as-is.
                    out[s.name] = {
                        "vram_mb": round(footprint_gb * 1024, 1),
                        "ram_mb": 0.0,
                        "mem_mb": round(footprint_gb * 1024, 1),
                        "state": state,
                        "model_id": model_id,
                    }
                    continue
                model_mb = (entry.get("size_bytes") or 0) / (1024 * 1024)
        # ── Registry file-size + KV estimate (baseline for ALL non-NPU) ────
        # Compute the model-file-size + KV estimate up front so it can serve
        # as a floor for the container cgroup probe below (see path 2).
        if model_mb <= 0 and registry is not None:
            try:
                m = registry.get(model_id)
                model_mb = (getattr(m, "size_bytes", 0) or 0) / (1024 * 1024)
                ctx_meta = m.model_dump() if hasattr(m, "model_dump") else None
            except Exception:
                model_mb = 0.0
        slot_cfg = _slot_cfg_for(s)
        slot_ctx = _cfg_ctx_tokens(slot_cfg, registry)
        if slot_ctx:
            ctx_meta = {**(ctx_meta or {}), "ctx_tokens": slot_ctx}
        # A runtime whose memory is not weights + a per-token KV share (halogen)
        # sizes itself through its provider; everything else, and any provider
        # with no figure, takes the generic file-size + KV estimate.
        provider_mb: float | None = None
        if slot_cfg is not None and model_mb > 0:
            provider_info = {**(ctx_meta or {}), "size_bytes": int(model_mb * _MIB)}
            provider_mb = provider_footprint_mb(slot_cfg, provider_info)
        estimate_mb = (
            provider_mb if provider_mb is not None else estimate_file_size_kv_mb(model_mb, ctx_meta)
        )

        # ── Container cgroup probe (path 2) ────────────────────────────────
        # Probe the live podman/docker cgroup.  Returns 0 when no container
        # named hal0-slot-<name> exists (container down/absent), so the
        # fall-through to the file-size estimate is automatic.
        #
        # CRITICAL (#672 review): on Strix Halo (UMA) the model WEIGHTS live
        # in GTT (system RAM via amdgpu/TTM) and are often NOT charged to the
        # process memory cgroup.  A live container can therefore report a
        # cgroup of only ~2 GB (runtime/buffers) while holding a ~22 GB model.
        # Using the cgroup unconditionally would UNDER-report.  So we take the
        # MAX of the cgroup and the registry estimate:
        #   • cgroup accurately includes weights → cgroup ≥ estimate → wins.
        #   • GTT not charged (cgroup too low)   → estimate wins → no under-report.
        #
        # Probe by the token the artefacts are ACTUALLY named after — the
        # display name on every standard install, the durable id only on a
        # box migrated with ``hal0 slot migrate-id-keying``. See
        # :func:`_artefact_token`: a set ``slot_id`` is not that signal,
        # because ``fold_identity()`` stamps one on every boot without
        # renaming anything.
        rss_mb = 0.0  # the cgroup's anon memory; 0 when none was read (a starting slot, no probe)
        if state == _STARTING_STATE:
            # Still coming up (include_starting): the container's cgroup is far
            # below what it is about to hold, so the estimate is the footprint.
            resident_mb = estimate_mb
        else:
            artefact_token = _artefact_token(s)
            cgroup_bytes = await _container_cgroup_mem_bytes(artefact_token)
            cgroup_mb = round(cgroup_bytes / (1024.0 * 1024.0), 1)
            resident_mb = max(cgroup_mb, estimate_mb)
            # Only anon comes back on unload; the cgroup total also holds the mmapped
            # model's page cache, which the host's MemAvailable already counts free (#4600).
            rss_mb = round(
                await _container_cgroup_anon_bytes(artefact_token) / (1024.0 * 1024.0), 1
            )

        # ── VRAM vs. RAM attribution (#1796, #1839) ─────────────────────
        # ``backend`` here is the normalized effective-backend token from
        # ``_cfg_effective_backend`` ("rocm" | "vulkan" | "cuda" | "cpu" |
        # "flm"), NOT the raw slot.backend passed straight through — it is
        # the single source the dashboard's own backend chip trusts. A
        # ``cpu`` slot has no discrete VRAM pool to charge: its weights are
        # resident in system RAM, so booking them under vram_mb reads as
        # phantom GPU usage on a GPU-less box (RAM MB 0.0 alongside a
        # nonzero VRAM MB). Attribute to ram_mb instead; every GPU backend
        # (and the flm/NPU fallback above, which shares this UMA-style
        # accounting) keeps the historical vram_mb attribution.
        #
        # #1839: ``backend`` is the *configured* device token — it says
        # nothing about whether a usable GPU actually exists. The shipped
        # static seeds hardcode ``device = "gpu-vulkan"`` regardless of
        # hardware, so a GPU-declared slot on a GPU-less box (no
        # vulkan/compute-capable GPU probed) must ALSO book to ram_mb —
        # otherwise a CPU-only install shows phantom VRAM usage even
        # though ``backend`` never says "cpu". ``is_npu`` slots are
        # EXCLUDED from this gate: an FLM slot that fell through to this
        # common path (catalog miss / zero ``footprint_gb``) still uses the
        # NPU's own UMA-style vram_mb accounting regardless of classic GPU
        # capability — an NPU-only host has ``gpu_capable=False`` but its
        # NPU slots never held phantom *GPU* VRAM in the first place, so
        # the #1839 gate does not apply to them.
        if backend == "cpu" or (not is_npu and not gpu_capable):
            vram_mb, ram_mb = 0.0, resident_mb
        else:
            vram_mb, ram_mb = resident_mb, 0.0

        out[s.name] = {
            "vram_mb": vram_mb,
            "ram_mb": ram_mb,
            "mem_mb": resident_mb,
            "rss_mb": rss_mb,
            "state": state,
            "model_id": model_id,
        }
    return out


@dataclass
class CapacitySnapshot:
    """Point-in-time view of system and slot capacity.

    All memory values are in mebibytes (MiB) to match the sysfs and DRM
    fdinfo units used during probe.  Callers converting to GiB for display
    should divide by 1024.0.
    """

    free_vram_mb: float
    """VRAM / GTT available for new model loads, in MiB.

    On Strix Halo (UMA), this reflects the GTT pool minus current slot
    allocations (as reported by DRM fdinfo).  On NVIDIA, reads from NVML.
    """

    free_ram_mb: float
    """System RAM available (MemAvailable from /proc/meminfo), in MiB.

    Useful for CPU-fallback slots and context buffers.
    """

    total_ram_mb: float
    """Total system RAM (MemTotal from /proc/meminfo), in MiB."""

    total_vram_mb: float
    """Total VRAM / GTT, in MiB.  On UMA, equal to total_ram_mb."""

    used_slots: int
    """Number of slots currently in a non-offline state."""

    max_slots: int
    """Maximum number of concurrent slots permitted by hal0.toml
    [slots].max_slots.  0 means unconfigured / unlimited.
    """

    per_slot: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Per-slot breakdown: {slot_name: {vram_mb, ram_mb, state, model_id}}."""

    def fits(self, required_vram_mb: float, required_ram_mb: float = 0.0) -> bool:
        """Return True if the requested memory would fit within current headroom.

        Does not account for fragmentation.  On UMA hardware, free_ram_mb
        and free_vram_mb are linked — over-allocating one starves the
        other.  The dashboard's slot form is responsible for surfacing
        that subtlety.
        """
        # TIER1: No silent return — explicit comparison so the caller can
        # rely on a bool, not a maybe-truthy dict.
        if required_vram_mb < 0 or required_ram_mb < 0:
            raise CapacityProbeError(
                "fits() requirements must be non-negative",
                details={
                    "required_vram_mb": required_vram_mb,
                    "required_ram_mb": required_ram_mb,
                },
            )
        if required_vram_mb > self.free_vram_mb:
            return False
        if required_ram_mb > self.free_ram_mb:
            return False
        return not (self.max_slots and self.used_slots >= self.max_slots)

    @classmethod
    async def probe(
        cls,
        *,
        hardware_info: HardwareInfo | None = None,
        per_slot: dict[str, dict[str, Any]] | None = None,
        max_slots: int = 0,
    ) -> CapacitySnapshot:
        """Read current system state and return a fresh snapshot.

        Args:
            hardware_info: Optional pre-probed HardwareInfo.  When None, we
                read /proc/meminfo only and treat VRAM == total RAM (the
                UMA fallback used on Strix Halo when the hardware probe
                hasn't completed yet).
            per_slot: Optional pre-collected per-slot metrics.  When None,
                returns an empty mapping (the slot manager populates this).
            max_slots: hal0.toml [slots].max_slots, 0 means unlimited.

        Reads /proc/meminfo synchronously inside ``run_in_executor`` so it
        does not block the event loop.
        """
        loop = asyncio.get_running_loop()
        total_ram_mb, avail_ram_mb = await loop.run_in_executor(None, _read_meminfo)

        # Resolve VRAM / GTT.  We code against the HardwareInfo schema but
        # gracefully degrade to RAM-as-VRAM when the probe hasn't run yet —
        # PLAN.md notes UMA hardware (Strix Halo) reports the same number.
        if hardware_info is not None and hardware_info.gpus:
            total_vram_mb = float(hardware_info.gpus[0].vram_mb) or total_ram_mb
        else:
            total_vram_mb = total_ram_mb

        per_slot_map = per_slot or {}
        # free_vram_mb = total_vram_mb - sum(per-slot vram).  Clamped at 0.
        used_vram_mb = 0.0
        used_slots = 0
        for entry in per_slot_map.values():
            try:
                used_vram_mb += float(entry.get("vram_mb", 0) or 0)
            except (TypeError, ValueError) as exc:
                raise CapacityProbeError(
                    "per-slot vram_mb is not numeric",
                    details={"entry": entry},
                ) from exc
            if entry.get("state") and entry.get("state") != "offline":
                used_slots += 1
        free_vram_mb = max(total_vram_mb - used_vram_mb, 0.0)

        return cls(
            free_vram_mb=round(free_vram_mb, 1),
            free_ram_mb=round(avail_ram_mb, 1),
            total_ram_mb=round(total_ram_mb, 1),
            total_vram_mb=round(total_vram_mb, 1),
            used_slots=used_slots,
            max_slots=max_slots,
            per_slot=per_slot_map,
        )

    def as_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-safe dict for API responses."""
        return {
            "free_vram_mb": self.free_vram_mb,
            "free_ram_mb": self.free_ram_mb,
            "total_ram_mb": self.total_ram_mb,
            "total_vram_mb": self.total_vram_mb,
            "used_slots": self.used_slots,
            "max_slots": self.max_slots,
            "per_slot": self.per_slot,
        }


__all__ = [
    "CapacityProbeError",
    "CapacitySnapshot",
    "_container_cgroup_anon_bytes",
    "_container_cgroup_mem_bytes",
    "_host_has_capable_gpu",
    "build_per_slot",
    "estimate_file_size_kv_mb",
    "gtt_feasibility_verdict",
    "gtt_fit_warning",
]
