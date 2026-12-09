"""Hardware probe + stats endpoints (mounted under /api)."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import Any

import structlog
from fastapi import APIRouter, Request
from pydantic import BaseModel

try:
    import psutil as _psutil

    # Prime the per-interval CPU counter so the *first* real poll returns
    # a meaningful value (psutil semantics: first call after import is 0.0).
    _psutil.cpu_percent(interval=None)
except Exception:  # ImportError or any platform failure
    _psutil = None  # type: ignore[assignment]

from hal0.api import memory_source
from hal0.config import paths
from hal0.config.loader import load_hardware_info
from hal0.hardware import gpu_view
from hal0.hardware import probe as hardware_probe
from hal0.hardware.gpu_name import gpu_display_name
from hal0.hardware.gpu_view import GPUMemorySample
from hal0.hardware.memory_budget import read_ram
from hal0.hardware.npu_residency import NpuResidencyMeter
from hal0.hardware.uptime import read_uptime_s
from hal0.providers import podman_introspect
from hal0.providers.podman_introspect import PodmanImagesResult

log = structlog.get_logger(__name__)

# See slots.py for the writer-gate rationale.

router = APIRouter()

# TTL (seconds) for the coalesced HardwareStats.snapshot() probe.
# Issue #428: the dashboard's ~4 concurrent clients poll /api/stats/
# hardware every 2.5 s. Bumping the TTL above the poll interval keeps
# the snapshot *fresh* in cache for at least one polling cycle so
# repeated polls don't even consider a refresh; the SWR logic in
# _cached_snapshot() handles the stale case by serving the cached
# value immediately and revalidating in the background.
_SNAPSHOT_TTL_S = 5.0

# Clock seam for the SWR cache. Tests drive the TTL deterministically by
# patching ``_now``; patching ``time.monotonic`` globally would also freeze
# asyncio's event-loop clock (``loop.time()`` reads it), which hangs every
# ``asyncio.sleep`` and deadlocks the background-revalidate path. Reading the
# clock through this indirection keeps the loop's timers on the real clock.
_now = time.monotonic

_PVE_CONFIGURE_HINT = "Configure /etc/hal0/proxmox.json to see host pressure."

# ── NPU active-residency util ─────────────────────────────────────────────────
# This route's own meter: the metrics sampler keeps a separate one, so neither
# shortens the other's interval. Tests swap it for a meter on a tmp dir.
_NPU_METER = NpuResidencyMeter()


def _npu_residency_util() -> float | None:
    """NPU duty cycle [0.0, 1.0] since this route's previous read, or None."""
    return _NPU_METER.read()


def _flatten_for_ui(info: dict[str, Any], gpu: GPUMemorySample | None = None) -> dict[str, Any]:
    """Project HardwareInfo into the fields the Vue Hardware view expects.

    The dashboard reads ``gpu_name``, ``vram_total_mb``, ``gtt_total_mb``,
    etc. — flat shapes from haloai's old stats dict.  We keep the full
    pydantic model under ``info`` so future views can opt into the richer
    schema without breaking the current view.

    ``gpu`` is the live :class:`GPUMemorySample` — the single home of the
    ``is_uma`` carve-out signature (issue #703; the old per-request
    ``vram > ram*0.5`` heuristic is gone). ``None`` (no stats singleton,
    pure-function tests) degrades to "not UMA".
    """
    gpus = info.get("gpus") or []
    primary_gpu = gpus[0] if gpus else {}
    vendor = primary_gpu.get("vendor", "")
    vram_mb = primary_gpu.get("vram_mb", 0)
    ram_mb = info.get("ram_mb", 0)
    unified_mb = info.get("unified_memory_mb", 0) or ram_mb
    # On AMD UMA the probe's GPUInfo.vram_mb is max(vram, gtt) — i.e. the GTT
    # pool. Surface it as gtt_total_mb; expose a separate dedicated_vram_mb
    # only for non-UMA. This stops the dashboard from treating GTT and VRAM
    # as independent buckets.
    is_uma = gpu.is_uma if gpu is not None else False
    # Prefer the LIVE sysfs GTT total over the cached probe's vram_mb. amdgpu
    # grows the GART limit dynamically, so the boot-time probe (max(vram,gtt)
    # frozen in hardware.json) goes stale — e.g. 80 GiB cached vs 96 GiB live.
    # The gpu sample is read fresh from mem_info_gtt_total each request; fall
    # back to the cached pool only when no live sample is available.
    live_gtt_total_mb = gpu.gtt_total_mb if (gpu is not None and gpu.gtt_total_mb) else None
    platform = info.get("platform", "unknown") or "unknown"
    # memory_kind tells the UI whether to label the pool "unified" or
    # "system". Only strix-halo is genuinely unified for our purposes;
    # everything else (including non-Halo AMD APUs the probe doesn't yet
    # classify) gets the safer "system" label.
    memory_kind = "unified" if (platform == "strix-halo" or is_uma) else "system"
    return {
        **info,
        "gpu_name": primary_gpu.get("name", ""),
        # The label to show; ``gpu_name`` stays the raw probe string.
        "gpu_display_name": gpu_display_name(
            primary_gpu.get("name", ""), cpu_model=info.get("cpu_model", "")
        ),
        "gpu_vendor": vendor,
        "vram_total_mb": 0 if is_uma else vram_mb,
        "gtt_total_mb": (live_gtt_total_mb or vram_mb) if is_uma else 0,
        # Live HOST-truth GTT occupancy (amdgpu mem_info_gtt_* sysfs — real
        # even inside an LXC container, where the cgroup-shaped meminfo lies
        # about what a GTT allocation can actually get). None = counter not
        # available on this host (non-AMD / no GPU), distinguishable from 0.
        "gtt_used_mb": gpu.gtt_used_mb if (gpu is not None and is_uma) else None,
        "gtt_free_mb": gpu.gtt_free_mb if (gpu is not None and is_uma) else None,
        "ram_total_mb": ram_mb,
        "ram_available_mb": info.get("ram_available_mb", 0),
        "unified_memory_mb": unified_mb,
        "is_uma": is_uma,
        "disk_free_mb": info.get("disk_free_mb", 0),
        "disk_total_mb": info.get("disk_total_mb", 0),
        "cpu_name": info.get("cpu_model", ""),
        "cpu_cores": info.get("cpu_cores", 0),
        "cpu_threads": info.get("cpu_threads", 0),
        "npu_present": (info.get("npu") or {}).get("present", False),
        "npu_name": (info.get("npu") or {}).get("name", ""),
        "platform": platform,
        "platform_label": _platform_label(platform, primary_gpu),
        "memory_kind": memory_kind,
        # cgroup memory cap (issue #372), as probed. ``None`` means nothing
        # on the cgroup chain limits memory. The dashboard does not read it:
        # its RAM limit and headroom come from the ``memory`` budget that
        # ``/api/stats/hardware`` serves (ADR-0039), built from the live
        # ``memory_budget.read_ram``.
        "cgroup_max_mb": info.get("cgroup_max_mb"),
    }


_PLATFORM_LABELS = {
    "strix-halo": "Strix Halo (unified memory)",
    "wsl2": "WSL 2",
    "proxmox-kvm": "Proxmox VM (KVM)",
    "kvm": "KVM virtual machine",
    "lxc": "Linux container (LXC)",
    "bare-metal-amd-gpu": "Bare metal — AMD GPU",
    "bare-metal-nvidia-gpu": "Bare metal — NVIDIA GPU",
    "bare-metal-intel-igpu": "Bare metal — Intel iGPU",
    "bare-metal-cpu-only": "Bare metal — CPU only",
    "unknown": "Unknown platform",
}


def _platform_label(platform: str, primary_gpu: dict[str, Any]) -> str:
    """Pretty label for the probed platform string.

    Promotes the GPU model into the label for bare-metal hosts so the UI
    can show "Bare metal — NVIDIA GeForce RTX 4080" without re-deriving
    the brand on the client.
    """
    base = _PLATFORM_LABELS.get(platform, _PLATFORM_LABELS["unknown"])
    name = (primary_gpu or {}).get("name") or ""
    if platform.startswith("bare-metal-") and name and "GPU" in base:
        # Drop the generic "GPU" suffix and substitute the actual name.
        prefix = base.split(" — ")[0]
        return f"{prefix} — {name}"
    return base


async def _gpu_sample(request: Request) -> GPUMemorySample | None:
    """Take a live GPU sample off the event loop (issue #703).

    Prefers the HardwareStats singleton (memoised vendor/drm detection);
    falls back to a standalone gpu_view.sample() when no singleton is
    wired. Never raises — flatten degrades to "not UMA" on None.
    """
    stats = getattr(request.app.state, "hardware_stats", None)
    try:
        if stats is not None and hasattr(stats, "gpu_sample"):
            return await asyncio.to_thread(stats.gpu_sample)
        return await asyncio.to_thread(gpu_view.sample)
    except Exception:
        log.warning("hardware.gpu_sample_failed", exc_info=True)
        return None


def _with_live_uptime(flat: dict[str, Any]) -> dict[str, Any]:
    """Overwrite ``uptime_s`` with a fresh ``/proc/uptime`` read.

    #1905: ``hardware.json``'s ``uptime_s`` is frozen at the last ``hal0
    probe`` write — on a box that's never re-probed since an upgrade it
    can be off by weeks (under- or over-reporting). The dashboard renders
    this as if it were live, so every serve of this shape must recompute
    it. The read is a cheap sysfs stat (not the heavy subprocess-fanout
    probe), so doing it on every request is fine. If /proc/uptime is
    unreadable (``read_uptime_s`` returns 0), keep the cached value —
    stale-but-plausible degrades better than a hard 0.
    """
    flat["uptime_s"] = read_uptime_s() or flat.get("uptime_s", 0)
    return flat


def _with_live_ram(flat: dict[str, Any]) -> dict[str, Any]:
    """Read the RAM figure the dashboard calls "available" live (#4580).

    ``ram_available_mb`` came from the last ``hal0 probe`` and was frozen at
    that moment (16158 MB on a box with 4.2 GB free). It is now this box's
    free RAM from the single owner of that figure (ADR-0039,
    :func:`hal0.hardware.memory_budget.read_ram`): ``MemAvailable``, with the
    container limit applied. A failed read keeps the stored figure.
    """
    try:
        ram = read_ram()
    except Exception:
        return flat
    if ram.limit_gb > 0:
        flat["ram_available_mb"] = round(ram.free_gb * 1024)
    return flat


def _with_live_disk(flat: dict[str, Any]) -> dict[str, Any]:
    """Read the models disk live: free and total.

    A stored probe written before ``disk_total_mb`` existed answers 0 for it,
    and its free figure is as old as the last probe. One statvfs call is cheap.
    A failed read keeps the stored figures.
    """
    try:
        free, total = hardware_probe.disk_usage_mb(paths.var_lib())
    except Exception:
        return flat
    if total > 0:
        flat["disk_free_mb"] = free
        flat["disk_total_mb"] = total
    return flat


@router.get("/hardware")
async def get_hardware(request: Request) -> dict[str, Any]:
    """Return cached /etc/hal0/hardware.json, falling back to a fresh probe.

    The probe is heavy enough (subprocess fanout) that we prefer the
    cached snapshot; ``POST /api/hardware/probe`` forces a re-run.
    ``uptime_s`` is always re-read live (#1905) regardless of cache state.
    """
    gpu = await _gpu_sample(request)
    target = paths.hardware_json()
    if target.exists():
        try:
            info = load_hardware_info().model_dump(mode="python")
            return _with_live_disk(_with_live_ram(_with_live_uptime(_flatten_for_ui(info, gpu))))
        except Exception:
            pass
    # Cache miss → probe now.
    probe = request.app.state.hardware_probe
    info = (await probe.probe_async()).model_dump(mode="python")
    return _with_live_disk(_with_live_ram(_with_live_uptime(_flatten_for_ui(info, gpu))))


@router.post("/hardware/probe")
async def reprobe_hardware(request: Request) -> dict[str, Any]:
    """Re-run the hardware probe and persist to /etc/hal0/hardware.json."""
    probe = request.app.state.hardware_probe
    info = await probe.probe_async()
    probe.write(info)
    return _flatten_for_ui(info.model_dump(mode="python"), await _gpu_sample(request))


async def _proxy_upstream_endpoint(
    request: Request, suffix: str, timeout_s: float = 3.0
) -> dict[str, dict[str, Any]]:
    """Fan out ``suffix`` (e.g. ``/api/stats/hardware``) to every hal0 **peer**
    upstream's base host and return ``{upstream_name: payload}``.

    ``suffix`` is a hal0-internal API path, so the only upstream that can
    answer it is another hal0 (the haloai-style fanout this feature exists
    for). Eligibility is decided by :func:`hal0.upstreams.peers.is_hal0_peer`
    and the URL by :func:`hal0.upstreams.peers.peer_api_url` — see that
    module for the full rationale. Two classes of upstream are excluded:

      * **Third-party OpenAI-compatible providers** (openrouter.ai,
        api.minimax.io, api.openai.com, …). They have no ``/api/...``
        surface; asking them is guaranteed-404 traffic that leaks hal0's
        internal path structure to a third party and burns provider rate
        limit (issue #1425 measured ~20 such requests/minute).
      * **``kind == "slot"`` upstreams**, whose base URL points back at
        *this* hal0-api host:port. Proxying ``suffix`` to them is a
        self-call that, under the single-worker async server, recurses
        until every request in the chain hits its timeout — hanging
        ``/api/stats/hardware`` and ``/api/slots/metrics`` for tens of
        seconds and returning an empty body. Slot upstreams have no
        separate dashboard API anyway; the local probe +
        ``_local_slot_metrics`` already cover them.

    Peers are probed **concurrently**: this runs inside the ``GET
    /api/slots`` aggregation, where a serial walk made every unreachable
    peer add a full ``timeout_s`` to the page (issue #1427). Failures are
    recorded as ``None`` so callers can render "offline" tiles.
    """
    import httpx

    from hal0.upstreams.peers import hal0_peer_upstreams, peer_api_url

    peers = hal0_peer_upstreams(request.app.state.upstreams)
    if not peers:
        return {}

    out: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=timeout_s) as client:

        async def _one(u: Any) -> tuple[str, Any]:
            try:
                resp = await client.get(peer_api_url(u.url, suffix))
                return u.name, resp.json() if resp.status_code == 200 else None
            except Exception:
                return u.name, None

        for item in await asyncio.gather(*(_one(u) for u in peers), return_exceptions=True):
            if isinstance(item, BaseException):
                continue
            name, payload = item
            out[name] = payload
    return out


async def _npu_status(request: Request) -> dict[str, Any] | None:
    """Build the ``npu_status`` block the dashboard's memory bar reads.

    Shape matches haloai's ``lib.hardware._npu_status``: ``{ok, model_mb}``.

      - ``ok``        — XDNA driver is loaded (taken from the cached probe;
                        no subprocess work happens here).
      - ``model_mb``  — sum of the model file sizes for any slot whose
                        provider is FLM. Read from the model registry so
                        we don't shell out per stats poll. Zero when no
                        FLM slot is loaded — the UI hides the segment.

    Returns ``None`` if no NPU is present so the field stays absent and
    the UI's NPU pill / segment collapse cleanly.
    """
    try:
        info = load_hardware_info().model_dump(mode="python")
    except Exception:
        return None
    npu = info.get("npu") or {}
    if not npu.get("present"):
        return None

    model_mb = 0.0
    slot_manager = getattr(request.app.state, "slot_manager", None)
    registry = getattr(request.app.state, "model_registry", None)
    if slot_manager is not None:
        # Only states where the model is actually resident on the NPU.
        # PULLING/STARTING haven't loaded yet; OFFLINE/UNLOADING/ERROR
        # don't hold weights in GTT.
        live_states = {"warming", "ready", "serving", "idle"}
        try:
            slots = await slot_manager.list()
        except Exception:
            slots = []
        # Build the FLM catalog lookup lazily — only when we actually have
        # an FLM slot live. flm_served_models() is cached, so repeated
        # calls are O(1) after the first probe.
        flm_catalog: dict[str, dict[str, Any]] | None = None
        for s in slots:
            state = str(getattr(s, "state", "") or "").lower()
            if state not in live_states:
                continue
            meta = getattr(s, "metadata", None) or {}
            provider = (meta.get("provider") or "").lower()
            backend = str(getattr(s, "backend", None) or meta.get("backend") or "").lower()
            if provider != "flm" and backend not in ("flm", "npu"):
                continue
            mid = getattr(s, "model_id", None)
            if not mid:
                continue
            # FLM tags ("name:tag") live in their own namespace — they are
            # not in the hal0 model registry. Prefer FLM's own footprint
            # estimate (runtime memory, includes KV cache) over file size.
            sz_mb = 0.0
            if flm_catalog is None:
                try:
                    from hal0.providers.flm import flm_served_models_async

                    # Off the event loop on a cold cache (#2334).
                    flm_catalog = {e["tag"]: e for e in await flm_served_models_async()}
                except Exception:
                    flm_catalog = {}
            flm_entry = flm_catalog.get(mid)
            if flm_entry:
                footprint_gb = flm_entry.get("footprint_gb") or 0.0
                if footprint_gb > 0:
                    sz_mb = footprint_gb * 1024
                else:
                    sz_mb = (flm_entry.get("size_bytes") or 0) / (1024 * 1024)
            elif registry is not None:
                # Non-FLM-tag model id (rare for npu slots, but possible
                # if someone wires a llamacpp-shaped GGUF through FLM).
                try:
                    m = registry.get(mid)
                    sz_mb = (getattr(m, "size_bytes", 0) or 0) / (1024 * 1024)
                except Exception:
                    sz_mb = 0.0
            model_mb += sz_mb

    return {"ok": True, "model_mb": round(model_mb, 1)}


def _snapshot_lock(stats: Any) -> asyncio.Lock:
    """Return the asyncio.Lock guarding the synchronous snapshot() call,
    creating it lazily on the stats instance."""
    lock = getattr(stats, "_snapshot_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        stats._snapshot_lock = lock
    return lock


async def _refresh_snapshot_cache(stats: Any) -> dict[str, Any]:
    """Run HardwareStats.snapshot() in a worker thread and write the
    result into the cache, guarded by the single-flight lock.

    Used for both cold-cache bootstrap (where the caller awaits the
    result) and background revalidation (fire-and-forget).
    """
    lock = _snapshot_lock(stats)
    async with lock:
        # Re-check under the lock — a concurrent refresh may have just
        # written the cache while we were waiting on the lock.
        cached = getattr(stats, "_snapshot_cache", None)
        cached_at = getattr(stats, "_snapshot_cache_at", 0.0)
        if cached is not None and (_now() - cached_at) < _SNAPSHOT_TTL_S:
            return cached
        try:
            snap = await asyncio.to_thread(stats.snapshot)
        except Exception:
            snap = {}
        stats._snapshot_cache = snap
        stats._snapshot_cache_at = _now()
        return snap


async def _background_revalidate(stats: Any) -> None:
    """Run a snapshot probe off the event loop and update the cache.

    Failures are swallowed — the previous cached value (stale or not)
    remains in place. The single-flight in-flight flag is cleared by
    the caller's done_callback, not here, so the flag is also cleared
    if the task is cancelled mid-probe.
    """
    try:
        await _refresh_snapshot_cache(stats)
    except Exception:
        log.warning("hardware.snapshot.background_revalidate_failed", exc_info=True)


def _clear_in_flight(stats: Any):
    """Return a done_callback that clears the single-flight flag."""

    def _cb(_task: asyncio.Task[None]) -> None:
        stats._refresh_in_flight = False

    return _cb


async def _cached_snapshot(request: Request) -> dict[str, Any]:
    """Stale-while-revalidate snapshot cache (issue #428).

    Contract:
      * Cold cache  → synchronously fetch the first snapshot (lock +
        double-check, so concurrent cold calls coalesce to ONE probe).
      * Fresh cache → return cached value, no work.
      * Stale cache → return the STALE cached value immediately
        (NEVER block on a refresh) and schedule a single background
        revalidation. The in-flight flag prevents a poll burst from
        spawning N parallel probes.

    The cache lives on the shared HardwareStats singleton
    (app.state.hardware_stats) as ``_snapshot_cache`` + ``_snapshot_cache_at``.
    """
    stats = getattr(request.app.state, "hardware_stats", None)
    if stats is None:
        return {}

    cached = getattr(stats, "_snapshot_cache", None)
    cached_at = getattr(stats, "_snapshot_cache_at", 0.0)
    now = _now()
    age = (now - cached_at) if cached is not None else float("inf")

    # Fast path — fresh cache, no refresh needed.
    if cached is not None and age < _SNAPSHOT_TTL_S:
        return cached

    if cached is not None:
        # Stale — serve cached immediately, schedule background revalidation.
        if not getattr(stats, "_refresh_in_flight", False):
            stats._refresh_in_flight = True
            task = asyncio.create_task(_background_revalidate(stats))
            # Always clear the flag when the task finishes (success,
            # exception, or cancellation). Using done_callback instead
            # of relying on the task body's try/finally is more robust
            # against the event loop being torn down mid-probe.
            task.add_done_callback(_clear_in_flight(stats))
        return cached

    # Cold cache — synchronously fetch (bootstrap). The lock inside
    # _refresh_snapshot_cache coalesces concurrent cold callers to ONE
    # probe. The caller MUST wait for the first value, so the dashboard
    # can render something rather than an empty dict.
    return await _refresh_snapshot_cache(stats)


async def _local_live_stats(request: Request) -> dict[str, Any]:
    """Read live counters from this process's HardwareStats.

    Maps the snapshot() fields onto the names the dashboard expects:
    ``ram_used_mb``, ``ram_used_gb``, ``gtt_used_mb``, ``vram_used_mb``,
    plus a ``gpu_util`` fraction and an ``npu_status`` block. Returned
    values may be ``None`` when a counter isn't available on this host
    (e.g. no AMD/NVIDIA GPU).
    """

    stats = getattr(request.app.state, "hardware_stats", None)
    if stats is None:
        return {}
    # snapshot() is synchronous and (pre-FIX-A) shells out — run it in a
    # thread behind the SWR cache in _cached_snapshot() so concurrent
    # dashboard polls coalesce onto one probe, and a stale poll NEVER
    # blocks on a fresh probe (issue #428).
    snap = await _cached_snapshot(request)
    if not snap:
        return {}

    # The GTT/VRAM split + forced-high flag come typed off the
    # GPUMemorySample that HardwareStats.snapshot() embeds (issue #703) —
    # no per-request sysfs re-reads or private probe imports here.
    ram_used_gb = snap.get("ram_used_gb") or 0.0
    out: dict[str, Any] = {
        "ram_used_gb": ram_used_gb,
        "ram_used_mb": int(ram_used_gb * 1024),
        "ram_available_gb": snap.get("ram_available_gb"),
        "gtt_used_mb": snap.get("gtt_used_mb"),
        "vram_used_mb": snap.get("vram_used_mb"),
        "gpu_util": snap.get("gpu_util"),
        "gpu_vram_used_mb": snap.get("gpu_vram_used_mb"),
        "gpu_vram_total_mb": snap.get("gpu_vram_total_mb"),
        # Live iGPU clock (MHz) + temperature (°C) for the dashboard's
        # GPU usage gauge; None when the host exposes no such counter.
        "gpu_clock_mhz": snap.get("gpu_clock_mhz"),
        "gpu_temp_c": snap.get("gpu_temp_c"),
        # gpu_util stays RAW; this flag tells the dashboard the counter is
        # pinned by a forced performance level (gpu-compute.service) and
        # should be captioned, not trusted as load.
        "util_is_forced_high": snap.get("util_is_forced_high"),
        # NPU power mode (str) and fabric clock (int MHz) for the NPU tab's
        # status line and the GGML lane's non-turbo banner (#3655). None
        # when xrt-smi / the fclk sysfs file is absent.
        "npu_pmode": snap.get("npu_pmode"),
        "npu_fclk": snap.get("npu_fclk"),
    }
    # cpu_util: non-blocking psutil poll (interval=None reads the running
    # per-interval accumulator seeded at import time). Result is clamped to
    # [0.0, 1.0]. None when psutil is unavailable or raises — the caller
    # skips None fields rather than propagating a bogus value.
    cpu_util: float | None = None
    if _psutil is not None:
        try:
            raw = _psutil.cpu_percent(interval=None)
            cpu_util = max(0.0, min(1.0, raw / 100.0))
        except Exception:
            cpu_util = None
    out["cpu_util"] = cpu_util
    npu_status = await _npu_status(request)
    if npu_status is not None:
        out["npu_status"] = npu_status
    npu_util = await asyncio.to_thread(_npu_residency_util)
    if npu_util is not None:
        out["npu_util"] = npu_util
    return out


async def _per_slot_memory(
    request: Request, *, include_starting: bool = False, gpu_capable: bool | None = None
) -> dict[str, dict[str, Any]]:
    """Per-loaded-slot resident memory map for the dashboard memory bar.

    Delegates to :func:`hal0.slots.capacity.build_per_slot`, which returns
    ``{slot_name: {vram_mb, ram_mb, mem_mb, state, model_id}}`` for every
    slot whose weights are resident (model file size + KV-cache estimate).
    ``include_starting`` also returns the slots that are about to load, with
    ``state: "starting"`` (the memory budget counts them; the public map does not).
    ``gpu_capable`` is the caller's already-resolved GPU check, so it is not run
    again here (it is resolved by ``build_per_slot`` when ``None``).
    Returns ``{}`` when no slot manager is wired or no slot is loaded so
    the caller can omit the block cleanly.
    """
    slot_manager = getattr(request.app.state, "slot_manager", None)
    if slot_manager is None:
        return {}
    try:
        slots = await slot_manager.list()
    except Exception:
        return {}
    if not slots:
        return {}
    registry = getattr(request.app.state, "model_registry", None)
    from hal0.slots.capacity import build_per_slot

    try:
        return await build_per_slot(
            slots, registry=registry, gpu_capable=gpu_capable, include_starting=include_starting
        )
    except Exception:
        return {}


@router.get("/stats/hardware")
async def stats_hardware(request: Request) -> dict[str, Any]:
    """Aggregate runtime hardware stats across upstreams + local probe.

    Each remote upstream that exposes ``/api/stats/hardware`` contributes
    its snapshot; the response carries both a flattened "primary" view
    (first non-empty upstream wins, for the legacy single-host dashboard
    code) and a ``per_upstream`` map for multi-host visualisations.

    Always merges in this process's live counters so the dashboard's
    unified-memory bar fills in even when no upstream answers /api/stats/
    hardware (which is the single-LXC, slot-only deployment shape).
    """
    per_upstream = await _proxy_upstream_endpoint(request, "/api/stats/hardware")
    # Pydantic v2 flags repeated object ids as circular even when no real
    # cycle exists — so we shallow-copy the chosen payload before stamping
    # the per_upstream map onto it.
    primary: dict[str, Any] = {}
    for payload in per_upstream.values():
        if payload:
            primary = dict(payload)
            break

    if not primary:
        primary = dict(await get_hardware(request))

    # Live counters from this process — overwrite any zero/missing values
    # in the upstream payload (which often has only the static probe shape).
    local = await _local_live_stats(request)
    for key, val in local.items():
        if val is None:
            continue
        if primary.get(key) in (None, 0, 0.0):
            primary[key] = val

    # Proxmox host status (when /etc/hal0/proxmox.json is configured).
    # The merge above already lets an upstream's ``host`` field win if
    # one was reported; for the common single-LXC deployment we attach
    # this process's own pve probe. ``configured: false`` keeps the
    # dashboard quiet on non-Proxmox installs.
    #
    # The payload here is the *slim* projection (no tenants[]) because
    # the dashboard polls /api/stats/hardware every 2.5 s. The Settings
    # card consumes the full shape via /api/settings/proxmox instead.
    from hal0.hardware import pve

    if "host" not in primary or not isinstance(primary.get("host"), dict):
        full = await pve.pve_status()
        transition = pve.pop_transition(full)
        if transition is not None:
            event_bus = getattr(request.app.state, "events", None)
            if event_bus is not None:
                if transition == "became_broken":
                    await event_bus.emit(
                        "system.proxmox_unreachable",
                        "warn",
                        "system",
                        f"Proxmox host integration unreachable: {full.get('error', 'unknown error')}",
                        data={"error": full.get("error")},
                    )
                else:  # recovered
                    await event_bus.emit(
                        "system.proxmox_recovered",
                        "info",
                        "system",
                        f"Proxmox host integration recovered ({full.get('node', '?')})",
                        data={"node": full.get("node")},
                    )
        slim = pve.project_slim(full)
        # When unconfigured, also fold in best-effort detection so the
        # dashboard can render a "Configure Proxmox →" nudge.
        if not slim.get("configured"):
            state = pve.detect_proxmox_host()
            nudge = state in (
                pve.PveDetectionState.DETECTED,
                pve.PveDetectionState.UNCERTAIN,
            )
            host_block: dict[str, Any] = {"configured": False, "detected": nudge}
            if nudge:
                host_block["detection"] = state.value
                host_block["hint"] = _PVE_CONFIGURE_HINT
            primary["host"] = host_block
        else:
            primary["host"] = slim

    primary["per_upstream"] = per_upstream
    primary["upstream_names"] = list(per_upstream.keys())

    # Per-loaded-slot resident memory (model bytes + KV estimate) so the
    # dashboard memory map can attribute GTT to individual slots. FE-MEM
    # reads ``per_slot[<slot>].mem_mb``. Empty when no slot is loaded.
    #
    # One ``build_per_slot`` pass feeds both: the budget also counts the slots
    # that are still starting, the public map does not. The GPU capability check
    # reads the hardware cache and can fall back to a live probe, so it runs once
    # here, off the event loop, and both the rows and the budget take its answer.
    from hal0.slots import capacity

    gpu_capable = await asyncio.to_thread(capacity._host_has_capable_gpu)
    rows = await _per_slot_memory(request, include_starting=True, gpu_capable=gpu_capable)
    primary["per_slot"] = {
        name: row for name, row in rows.items() if row.get("state") != "starting"
    }

    # The memory budget (ADR-0039): the one place the dashboard's memory figures
    # come from. Always this process's own, so it replaces whatever an upstream
    # payload carried for ``memory`` rather than merging with it; when it cannot
    # be built the key is left out (never another box's budget, never a 500).
    try:
        budget = await memory_source.collect_memory_budget(
            request.app, per_slot=rows, gpu_capable=gpu_capable
        )
        primary["memory"] = budget.as_dict()
    except Exception:
        log.warning("hardware.memory_budget_failed", exc_info=True)
        primary.pop("memory", None)
    return primary


@router.get("/stats/slots")
async def stats_slots(request: Request) -> dict[str, Any]:
    """Per-slot runtime metrics.  Aggregates ``/api/slots/metrics`` across
    upstreams; merges into a single dict keyed by slot name (last upstream
    wins on collision — fine for the single-host dev case)."""
    per_upstream = await _proxy_upstream_endpoint(request, "/api/slots/metrics")
    merged: dict[str, dict[str, Any]] = {}
    for payload in per_upstream.values():
        if isinstance(payload, dict):
            for name, m in payload.items():
                if isinstance(m, dict):
                    merged[name] = m
    return merged


# ── OBS-1 (§13 / §21.3) read API ──────────────────────────────────────────
#
# Thin reads over the metrics tables (``hal0.metrics.read``) rather than a
# live sysfs/cgroup/httpx scrape per request — the SQLite-backed sampler
# (T2) and request seam (T1) already did that work off the hot path. Each
# function below degrades to an empty/zeroed shape when the metrics DB
# hasn't been migrated yet or ``[metrics].enabled = false`` — never a 500.


@router.get("/stats")
async def stats_endpoint(
    request: Request,
    window: str = "1h",
    model_id: str | None = None,
    runner: str | None = None,
) -> dict[str, Any]:
    """``GET /api/stats`` — rollup over ``request_metric`` + bench baselines.

    Query params: ``window`` (``1h``|``24h``|``7d``, default ``1h``),
    optional ``model_id``/``runner`` filters.
    """
    from hal0.metrics import read as metrics_read

    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    return await asyncio.to_thread(
        metrics_read.stats_summary, path, window=window, model_id=model_id, runner=runner
    )


class RequestsEndpointCount(BaseModel):
    path: str
    count: int


class RequestsRollup(BaseModel):
    """``GET /api/stats/requests`` -- frozen client shape, see
    ``ui/src/api/hooks/useRequestsRollup.ts``."""

    window_s: int
    req_per_min: float | None
    p50_ms: float | None
    p95_ms: float | None
    endpoints: list[RequestsEndpointCount]
    errors: int | None
    dedupe: bool = False


@router.get("/stats/requests", response_model=RequestsRollup)
async def stats_requests_endpoint(request: Request, window_s: int = 60) -> RequestsRollup:
    """``GET /api/stats/requests`` -- dispatcher-side rollup over the last
    ``window_s`` seconds (default 60, matching the dashboard's "requests &
    latency" card -- see ``useRequestsRollup.ts``).
    """
    from hal0.metrics import read as metrics_read

    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    payload = await asyncio.to_thread(metrics_read.requests_rollup, path, window_s=window_s)

    # Single-flight dedupe signal (Tier 3 coalescing) -- best-effort: any key
    # currently in-flight on the dispatcher's coalescing group. Optional in
    # the frozen client shape; absence of a dispatcher just reads as False.
    dispatcher = getattr(request.app.state, "dispatcher", None)
    single_flight = getattr(dispatcher, "_single_flight", None) if dispatcher is not None else None
    if single_flight is not None:
        payload["dedupe"] = bool(single_flight.in_flight_keys())

    return RequestsRollup(**payload)


@router.get("/stats/usage")
async def stats_usage_endpoint(request: Request, window: str = "24h") -> dict[str, Any]:
    """``GET /api/stats/usage`` -- tokens, speed, latency and errors over ``window``
    (``1h``|``24h``|``7d``|``30d``|``90d``, default ``24h``), per slot and per model,
    with the tokens of each bucket per slot. See :func:`hal0.metrics.read.usage_rollup`.
    """
    from hal0.metrics import read as metrics_read

    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    return await asyncio.to_thread(metrics_read.usage_rollup, path, window=window)


@router.get("/stats/activity")
async def stats_activity_endpoint(request: Request, window: str = "15m") -> dict[str, Any]:
    """``GET /api/stats/activity`` -- per-slot token rate, requests and TTFT
    plus fleet GPU/NPU duty, 60 buckets over ``window`` (``5m``|``15m``|``1h``,
    default ``15m``). See :func:`hal0.metrics.read.slot_activity`.
    """
    from hal0.metrics import read as metrics_read

    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    return await asyncio.to_thread(metrics_read.slot_activity, path, window=window)


@router.get("/system-stats")
async def system_stats_endpoint(request: Request) -> dict[str, Any]:
    """``GET /api/system-stats`` — latest fleet + per-slot sample snapshot."""
    from hal0.metrics import read as metrics_read

    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    return await asyncio.to_thread(metrics_read.system_stats, path)


@router.get("/models/health")
async def models_health_endpoint(request: Request) -> dict[str, Any]:
    """``GET /api/models/health`` — per-slot checkpoint/health snapshot.

    Reads ``SlotManager.list()`` for the live slot set plus the 24h
    TTFT/decode-tps rollup from ``request_metric``.
    """
    from hal0.metrics import read as metrics_read

    sm = getattr(request.app.state, "slot_manager", None)
    if sm is None:
        return {"models": []}
    try:
        slots = await sm.list()
    except Exception:
        return {"models": []}
    service = getattr(request.app.state, "metrics_service", None)
    path = service.writer.db_path if service is not None else None
    return await asyncio.to_thread(metrics_read.models_health, slots, db_path=path)


# ── GET /api/system-info (§21.3) ────────────────────────────────────────────
#
# One consolidated read surface folding /api/hardware + /api/features +
# per-runner local backend-lifecycle state, per hal0-rework-plan.md §21.3:
# "one consolidated endpoint ... rather than three overlapping surfaces.
# Feeds a future setup-wizard 'install this backend' action." ADMIN-vs-CLIENT
# exposure: classified CLIENT in security/exposure.py (pre-existing rule,
# landed with the OBS-1 /api/system-stats classification — this route just
# fills in the handler the rule was already anticipating).


def _image_repo(ref: str) -> str:
    """Strip the tag/digest → the bare ``registry/repo`` of an image ref.

    Mirrors ``hal0.cli.doctor_commands._image_repo`` — kept as a tiny local
    copy rather than an api->cli import (wrong dependency direction for a
    two-line helper).
    """
    body = ref.split("@", 1)[0]
    head, _, tail = body.rpartition("/")
    tail = tail.split(":", 1)[0]
    return f"{head}/{tail}" if head else tail


def _local_image_repos() -> PodmanImagesResult | None:
    """``podman images`` → the local ``registry/repo`` set + which store it
    came from (O12: slots run ROOTFUL podman; hal0-api runs as the
    unprivileged ``hal0`` user, whose OWN podman calls hit a different,
    rootless store — see :mod:`hal0.providers.podman_introspect`).

    Returns ``None`` when podman is unreachable in EITHER context so every
    backend degrades to ``"unavailable"`` rather than a false "installable"
    — this dev sandbox (no podman) is exactly that case, per §21.4 HARD
    REQUIREMENT #5 (graceful degrade, never crash).
    """
    return podman_introspect.images()


def _backend_state(image: str | None, local_repos: set[str] | None) -> str:
    """``"installed"`` / ``"installable"`` / ``"unavailable"`` for one runner.

    Local-only: this endpoint reports what's already on disk, not remote
    reachability or digest drift — ``hal0 doctor toolbox-pull`` already owns
    the ghcr.io reachability + pinned-digest-drift check (§21.4
    ``HAL0-TOOLBOX-IMAGE-*``); duplicating a remote registry probe on every
    dashboard poll would be needless network chatter. ``update_available``/
    ``update_required`` (the plan's §21.6 SHOULD-tier states) are therefore
    NOT surfaced here — a deliberate, documented scope trim.
    """
    if local_repos is None or not image:
        return "unavailable"
    return "installed" if _image_repo(image) in local_repos else "installable"


@router.get("/system-info")
async def system_info_endpoint(request: Request) -> dict[str, Any]:
    """``GET /api/system-info`` — hardware + feature flags + backend state.

    Consolidates ``GET /api/hardware`` + ``GET /api/features`` + one
    ``installed``/``installable``/``unavailable`` state per
    ``hal0.runners.RUNNER_IMAGES`` entry (computed from local ``podman
    images`` presence only — see :func:`_backend_state`), so a future setup
    wizard has one place to ask "what can this box run right now". Never
    raises: hardware/features reuse the already-tolerant handlers above, and
    a podman-less box degrades every backend to ``"unavailable"``.

    ``podman_context`` (O12) tells the caller/UI which store the backend
    ``state`` values actually came from: ``"rootful"`` (root's store — the
    one slots actually use, reached via the ``hal0-podman-ro`` sudo -n seam)
    is authoritative; ``"rootless"`` means the seam wasn't usable (dev box,
    missing grant) and the read fell back to hal0-api's OWN store, which may
    disagree with what's actually installed for slots; ``"unavailable"``
    means neither context could reach podman at all.
    """
    from hal0.api.routes.health import list_features
    from hal0.runners import RUNNER_IMAGES, resolve_runner_image
    from hal0.runners.knobs import ENGINE_KNOBS, runner_knob_denied

    hardware = await get_hardware(request)
    features = await list_features(request)
    images_result = await asyncio.to_thread(_local_image_repos)
    local_repos = images_result.repos if images_result is not None else None
    podman_context = images_result.context if images_result is not None else "unavailable"

    # Build provenance for each runner's EFFECTIVE image (h0/runner-provenance):
    # the effective ref comes from the runner-image routes' defaults map (the
    # override tier included — what a slot actually launches), and provenance
    # is looked up in the SYNC-CACHED catalogue only. No live registry call on
    # this request path: an unsynced tag degrades to provenance=None, and any
    # failure here degrades the whole lookup the same way (never a 500 —
    # provenance is display metadata).
    effective_defaults: dict[str, tuple[str, str]] = {}
    catalogue: list[Any] = []
    try:
        from hal0.api.routes.runner_images import _effective_defaults

        effective_defaults = _effective_defaults()
        catalogue = request.app.state.runner_image_registry.list()
    except Exception:
        log.warning("system_info.provenance_context_failed", exc_info=True)

    backends: dict[str, Any] = {}
    for key, runner in RUNNER_IMAGES.items():
        try:
            image: str | None = resolve_runner_image(runner)
        except Exception:
            log.warning("system_info.runner_image_unresolved", key=key, exc_info=True)
            image = None
        provenance = None
        try:
            from hal0.api.routes.runner_images import provenance_for_ref

            eff = effective_defaults.get(key)
            ref = eff[0] if eff else image
            provenance = provenance_for_ref(ref, catalogue) if ref else None
        except Exception:
            log.warning("system_info.provenance_lookup_failed", key=key, exc_info=True)
        backends[key] = {
            "image": image,
            "runtime_family": runner.runtime_family,
            "device_class": runner.device_class,
            "backend": runner.backend,
            "title": runner.title,
            "blurb": runner.blurb,
            # ADR-0027: the runtime tier ("default" | "optional"), read
            # straight off the registry — the one owner the Runner Images
            # page grouping reads too. Pickers sort by it.
            "tier": runner.tier,
            # Fit-check metadata (spec-hw-slot-ownership §4): the backends this
            # runner image can serve + the model format it accepts, so the UI
            # slot-HW-grid fit-check (device.backend ∈ supported_backends) and
            # the Runtimes panel read the registry truth.
            "supported_backends": list(runner.supported_backends),
            "format_arch": runner.format_arch,
            # Per-runner capability metadata (UI-API-1 item 2 / spec §7): expose
            # what the runner registry actually knows so the model drawer can
            # filter its runner-override dropdown to COMPATIBLE runners. Only
            # the typed launch-capability gates exist today
            # (hal0.runners.RunnerSupports).
            "supports": {
                "mtp": runner.supports.mtp,
                "jinja": runner.supports.jinja,
                "mmproj": runner.supports.mmproj,
                "draft_kinds": sorted(runner.supports.draft_kinds),
            },
            # llama.cpp build provenance of the runner's effective image
            # ({"source_repo", "revision", "patch_count"} | null) — see the
            # provenance block above. The slot drawer's Runner select and
            # RunnerCard render it; null renders nothing.
            "provenance": provenance,
            # Engine knobs the dashboard renders as typed controls, and the
            # flag names a profile may not set (hal0.runners.knobs); empty for
            # every runner but halogen.
            "knobs": [dataclasses.asdict(k) for k in ENGINE_KNOBS.get(key, ())],
            "knob_denied": runner_knob_denied(key),
            "state": _backend_state(image, local_repos),
        }

    return {
        "hardware": hardware,
        "features": features,
        "backends": backends,
        "podman_context": podman_context,
    }
