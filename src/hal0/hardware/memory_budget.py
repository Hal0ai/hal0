"""Memory budget model — the single owner of the dashboard's memory figures.

ADR-0039: every memory figure the dashboard shows comes from one
:class:`MemoryBudget`, built here and nowhere else. A route serves it, the UI
renders it; neither re-derives a number. Before this module the GPU pool, the
per-slot attribution, ComfyUI's own figure and the box's RAM were combined in
several places, so the same pool read three different ways.

The budget has two halves, which are different resources and are never
summed together:

* **The GPU pool** (:class:`GpuBudget`). On a UMA part (Strix Halo et al.)
  the model-loading pool is GTT, shared with the host and with every other
  guest; on a discrete GPU it is dedicated VRAM. The pool total and usage are
  read live from the sample (``gtt_*`` when shared, ``vram_*`` when dedicated
  -- never the max-pooled ``total_mb``, which can pick the wrong counter).
  Usage is then *attributed*: slots on this box, the image engine, and
  whatever is left over, which belongs to other guests on the shared pool.
* **This box's RAM** (:class:`RamBudget`), passed in by the caller, already
  resolved to the container cgroup limit or the system total.

The two meet in one place: ``render_ram_free_gb``, the RAM a render's load can use
once image mode has unloaded this box's slots. On a bare-metal unified-memory host
the GTT those slots hold comes out of system RAM, so the switch gives it back; that
credit is the only figure that reads one budget into the other (#3072).

:func:`build_memory_budget` is pure -- no I/O, no clock, no logging. Callers
gather the inputs (the GPU sample, ``build_per_slot`` rows, ComfyUI's memory
view, the RAM reading) and hand them to it. The only I/O in this module is the
RAM reading itself, :func:`read_ram` and :func:`cgroup_limit_mb`; both take a
filesystem ``root`` so tests can build a fake ``/proc`` and ``/sys``.

Units: "GB" here is MiB / 1024, and every GB field is rounded to one decimal
when the dataclass is built. Derived values (``other_guests_gb``,
``attribution_excess_gb``, ``free_gb``, ``render_free_gb``) are computed from
the unrounded MiB first and rounded once at the end, so rounding error never
accumulates through the subtraction chain.
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from hal0.system.box import in_box as _in_box

if TYPE_CHECKING:
    # Annotation only. A runtime import would close a cycle: gpu_view imports
    # probe, and probe's cgroup reader delegates to this module.
    from hal0.hardware.gpu_view import GPUMemorySample

# Headroom kept back from a render's budget for the driver, the compositor and
# allocator slop. Subtracted once, from the pool, in ``render_free_gb``. The idle image
# engine's own footprint can exceed it (#3071).
RENDER_MARGIN_GB = 2.0

_STARTING = "starting"

# A cgroup limit at or above this is the kernel's spelling of "no limit": v1
# reports 9223372036854771712 (LONG_MAX rounded to a page), and 2^60 bytes is an
# exbibyte -- no box has that much memory to be limited to.
_CGROUP_UNLIMITED_BYTES = 2**60


@dataclass(frozen=True, slots=True)
class RamBudget:
    """This box's RAM: the container's cgroup limit, or the system total."""

    limit_gb: float
    used_gb: float
    free_gb: float
    source: Literal["container", "system"]


@dataclass(frozen=True, slots=True)
class SlotShare:
    """One slot's attributed share of the GPU pool."""

    slot: str
    gb: float
    state: str


@dataclass(frozen=True, slots=True)
class GpuBudget:
    """The GPU pool, split into who holds it.

    ``used_gb`` is the live pool usage. It is split into ``this_box`` (the
    other GPU slots on this box), ``image_engine_gb`` (ComfyUI) and
    ``other_guests_gb`` (the unattributed remainder: other guests sharing the
    pool). ``attribution_excess_gb`` is the opposite remainder -- how far the
    attributed footprints overshoot the live usage (estimates, not readings).

    ``image_engine_slot`` names the slot that hosts the image engine (``None``
    when the box has no img slot), so no consumer has to guess it from the slot
    list. ``image_engine_estimated`` is true when the engine's figure is that
    slot's own attribution standing in for a ComfyUI reading that was missing,
    or not usable on this pool.
    """

    kind: Literal["shared", "dedicated"]
    total_gb: float
    used_gb: float
    this_box: tuple[SlotShare, ...]
    image_engine_gb: float
    image_engine_slot: str | None
    image_engine_estimated: bool
    other_guests_gb: float
    attribution_excess_gb: float
    free_gb: float


@dataclass(frozen=True, slots=True)
class MemoryBudget:
    """The whole budget: the GPU pool (``None`` without a GPU lane) and RAM.

    ``render_free_gb`` is how much pool a render can use once image mode has
    unloaded this box's resident GPU slots; ``None`` exactly when ``gpu`` is. It is
    ``max(0, total - other guests - starting slots - RENDER_MARGIN_GB)``: the image
    engine's own allocation is room for its render, not a cost against it (see
    :func:`build_memory_budget`).

    ``render_ram_free_gb`` is the RAM a render's load can use once image mode has
    unloaded those slots: ``ram.free_gb`` plus what the unload gives back to the
    RAM reading, never past ``ram.limit_gb``. The credit is non-zero only on a
    shared pool read through the host's own RAM (see :func:`build_memory_budget`);
    everywhere else this equals ``ram.free_gb``.
    """

    gpu: GpuBudget | None
    ram: RamBudget
    render_free_gb: float | None
    render_ram_free_gb: float

    def as_dict(self) -> dict[str, Any]:
        """JSON-native form; keys are the dataclass field names, nested too."""
        out = dataclasses.asdict(self)
        gpu = out["gpu"]
        if gpu is not None:
            gpu["this_box"] = list(gpu["this_box"])
        return out


def _gb(mb: float) -> float:
    return round(mb / 1024.0, 1)


def _mb(value: Any) -> float:
    """A MiB reading as a non-negative float; missing or unparseable is 0."""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _state(row: Mapping[str, Any]) -> str:
    return str(row.get("state") or "").lower()


def build_memory_budget(
    *,
    sample: GPUMemorySample | None,
    gpu_capable: bool,
    per_slot: Mapping[str, Mapping[str, Any]],
    gpu_slots: frozenset[str],
    img_slot: str | None,
    image_engine_mb: float | None,
    ram: RamBudget,
    unload_slots: frozenset[str] | None = None,
) -> MemoryBudget:
    """Combine the live readings into one :class:`MemoryBudget`.

    ``per_slot`` is ``build_per_slot`` output (``{slot: {"vram_mb", "ram_mb",
    "mem_mb", "state", "model_id"}}``); a row without ``vram_mb`` counts as 0.
    ``gpu_slots`` names the slots that draw on the GPU pool -- an NPU slot's row
    is ignored. ``img_slot`` is the image-engine slot. ``image_engine_mb`` is
    ComfyUI's own view of its usage; on a shared pool it wins when present (even
    at 0), and the img slot's row stands in for it only when it is ``None``.
    On a dedicated card ComfyUI's view is ignored: ``vram_total - vram_free`` is
    device-wide there, so it already contains every other slot's weights and the
    other guests' memory, and taking it as the engine would book them twice.
    The img slot's row is the engine's figure on a dedicated card, always.

    ``gpu`` and ``render_free_gb`` are ``None`` when the box has no GPU lane, no
    sample was read, or the sample lacks the total or the used counter for its
    pool. A missing counter is never read as 0: that would publish a headroom
    figure nothing measured.

    ``this_box`` lists the other GPU slots that hold a row, ordered by slot name.
    A slot still ``"starting"`` is listed, but it is not yet a resident
    footprint: it is left out of the attribution sums (so its usage reads as
    ``other_guests`` rather than as an overshoot) and subtracted from
    ``render_free_gb`` instead, because it finishes loading onto the pool
    (#3056).

    ``render_free_gb`` does not subtract the image engine. The catalog's
    ``gpu_peak_gb`` is measured as the rise above an idle engine and includes
    loading the weights, and the render runs inside the engine's own allocation:
    it reuses a resident model, or frees its cached one before loading another.
    So the engine's memory (a model still resident from the last render included)
    is room for the render. Subtracting it as well counted a warm engine's
    weights twice and refused renders that succeed. The engine still counts as
    attributed (``other_guests_gb`` is ``used - resident - engine``), so it is
    never booked as another guest. The idle engine's own footprint is in neither
    the need nor the room, and can exceed :data:`RENDER_MARGIN_GB`, so the room
    reads high by the difference while the engine is idle or down (#3071).

    ``render_ram_free_gb`` also credits, in a container (``ram.source == "container"``),
    the measured RSS (``per_slot`` ``rss_mb``, the slot container's own cgroup reading, the
    figure :mod:`hal0.slots.metrics_collect` calls ``mem_rss_mb``) of
    the slots in ``unload_slots``, the ones image mode will unload (#4600). A container's
    cgroup does not charge GTT, so the pool rule below never applies there, yet the slots'
    own RAM does come back. ``None`` (the arbiter's set not known yet), a slot that is
    still starting, and a missing or unreadable ``rss_mb`` credit nothing.

    ``render_ram_free_gb`` credits RAM for the same unload on a bare-metal pool, and only where the
    pool is charged to the RAM reading: a shared pool with ``ram.source ==
    "system"``, the host's own ``/proc/meminfo``. GTT pages come out of system
    RAM there, so ``MemAvailable`` is low by everything the slots hold in the
    pool. The credit is the resident slots' pool attribution, capped at the pool
    used outside the image engine, because the attribution can be an estimate
    and no more can come back than the pool holds. A starting slot is not
    credited: the switch does not unload it. The GTT rule credits nothing in a container:
    an LXC guest's GTT is not charged to its RAM. A container instead credits its unloaded
    slots' own RAM (``unload_slots``, #4600). The cgroup reading it uses includes page
    cache, which ``MemAvailable`` already counts as free, so the credit can read high by
    that much (``ram.limit_gb`` still caps the sum).
    """
    if not gpu_capable or sample is None:
        return _without_a_pool(ram)

    shared = sample.is_uma
    total_mb = sample.gtt_total_mb if shared else sample.vram_total_mb
    used_raw = sample.gtt_used_mb if shared else sample.vram_used_mb
    if total_mb is None or used_raw is None:
        return _without_a_pool(ram)
    used_mb = _mb(used_raw)

    shares: list[tuple[str, float, str]] = []
    for name in sorted(gpu_slots):
        row = per_slot.get(name)
        if name == img_slot or row is None:
            continue
        shares.append((name, _mb(row.get("vram_mb")), _state(row)))

    img_row = per_slot.get(img_slot) if img_slot is not None else None
    if shared and image_engine_mb is not None:
        engine_mb = _mb(image_engine_mb)
        engine_estimated = False
    elif img_row is not None:
        engine_mb = _mb(img_row.get("vram_mb"))
        engine_estimated = True
    else:
        engine_mb = 0.0
        engine_estimated = False

    resident_mb = sum(mb for _, mb, state in shares if state != _STARTING)
    starting_mb = sum(mb for _, mb, state in shares if state == _STARTING)

    other_guests_mb = max(0.0, used_mb - resident_mb - engine_mb)
    excess_mb = max(0.0, resident_mb + engine_mb - used_mb)
    free_mb = max(0.0, total_mb - used_mb)
    # The engine is not subtracted: it renders inside its own allocation (see the docstring).
    render_free_mb = max(
        0.0,
        total_mb - other_guests_mb - starting_mb - RENDER_MARGIN_GB * 1024.0,
    )
    # The unload gives RAM back only where the pool is charged to it (see the docstring).
    credit_mb = 0.0
    if shared and ram.source == "system":
        credit_mb = min(resident_mb, max(0.0, used_mb - engine_mb))

    if ram.source == "container":
        credit_mb += _unload_rss_mb(per_slot, unload_slots)

    gpu = GpuBudget(
        kind="shared" if shared else "dedicated",
        total_gb=_gb(total_mb),
        used_gb=_gb(used_mb),
        this_box=tuple(SlotShare(slot=n, gb=_gb(mb), state=st) for n, mb, st in shares),
        image_engine_gb=_gb(engine_mb),
        image_engine_slot=img_slot,
        image_engine_estimated=engine_estimated,
        other_guests_gb=_gb(other_guests_mb),
        attribution_excess_gb=_gb(excess_mb),
        free_gb=_gb(free_mb),
    )
    return MemoryBudget(
        gpu=gpu,
        ram=ram,
        render_free_gb=_gb(render_free_mb),
        render_ram_free_gb=round(min(ram.limit_gb, ram.free_gb + credit_mb / 1024.0), 1),
    )


def _unload_rss_mb(
    per_slot: Mapping[str, Mapping[str, Any]], unload_slots: frozenset[str] | None
) -> float:
    """The measured RSS of the resident slots image mode unloads; 0 for anything unread."""
    total = 0.0
    for name in unload_slots or ():
        row = per_slot.get(name)
        if row is not None and _state(row) != _STARTING:
            total += _mb(row.get("rss_mb"))
    return total


def _without_a_pool(ram: RamBudget) -> MemoryBudget:
    """The budget of a box whose pool was not read: RAM as it is, nothing to credit."""
    return MemoryBudget(gpu=None, ram=ram, render_free_gb=None, render_ram_free_gb=ram.free_gb)


def _read(path: Path) -> str | None:
    """File text, or None when it cannot be read as text. Never raises."""
    try:
        return path.read_text()
    except (OSError, ValueError):  # ValueError covers UnicodeDecodeError
        return None


def _cgroup_paths(root: Path) -> tuple[str | None, str | None]:
    """The process's v2 and v1 memory cgroup paths from ``<root>/proc/self/cgroup``.

    Lines read ``hierarchy-id:controllers:path``. The v2 line is ``0::<path>``;
    a v1 line is the one whose comma-separated controller list has ``memory``.
    A missing listing yields ``(None, None)``.
    """
    v2: str | None = None
    v1: str | None = None
    for line in (_read(root / "proc/self/cgroup") or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, path = parts
        if hierarchy == "0" and not controllers:
            v2 = path
        elif "memory" in controllers.split(","):
            v1 = path
    return v2, v1


def _chain_limit_bytes(base: Path, cgroup_path: str, filename: str) -> int | None:
    """The tightest finite limit in ``filename`` from ``base/<cgroup_path>`` up to ``base``.

    ``max``, empty, unreadable, non-numeric, negative and >= 2^60 values are
    skipped. ``.`` and ``..`` components are dropped, so a path read from
    ``/proc`` can never point outside ``base``.
    """
    parts = [p for p in cgroup_path.split("/") if p not in ("", ".", "..")]
    tightest: int | None = None
    for depth in range(len(parts), -1, -1):
        raw = _read(base.joinpath(*parts[:depth]) / filename)
        if raw is None:
            continue
        text = raw.strip()
        if not text or text == "max":
            continue
        try:
            value = int(text)
        except ValueError:
            continue
        if value < 0 or value >= _CGROUP_UNLIMITED_BYTES:
            continue
        tightest = value if tightest is None else min(tightest, value)
    return tightest


def cgroup_limit_mb(root: Path = Path("/")) -> float | None:
    """The tightest finite cgroup memory limit on the process's chain, in MiB.

    Walks from the process's own cgroup (``<root>/proc/self/cgroup``) up to
    ``<root>/sys/fs/cgroup``, reading ``memory.max`` (v2) or
    ``memory/memory.limit_in_bytes`` (v1) at every level; the smallest finite
    value wins. ``None`` means nothing on the chain limits memory.

    Reading the leaf alone is not enough: a service in ``system.slice`` has its
    limit on the slice, not on itself. Inside an LXC guest every visible file
    reads ``max`` (the guest limit sits above the namespace root), and the limit
    shows up only in lxcfs's ``MemTotal`` -- see :func:`read_ram`.

    With no cgroup listing, only the root-level files are read. Never raises.
    """
    v2_path, v1_path = _cgroup_paths(root)
    if v2_path is None and v1_path is None:
        v2_path = v1_path = "/"
    base = root / "sys/fs/cgroup"
    found = [
        limit
        for limit in (
            _chain_limit_bytes(base, v2_path, "memory.max") if v2_path is not None else None,
            _chain_limit_bytes(base / "memory", v1_path, "memory.limit_in_bytes")
            if v1_path is not None
            else None,
        )
        if limit is not None
    ]
    return min(found) / (1024.0 * 1024.0) if found else None


def _meminfo_mb(root: Path) -> tuple[float, float]:
    """``(MemTotal, MemAvailable)`` from ``<root>/proc/meminfo`` in MiB; zeros on failure."""
    values = {"MemTotal": 0.0, "MemAvailable": 0.0}
    for line in (_read(root / "proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        if key in values:
            with contextlib.suppress(IndexError, ValueError):
                values[key] = float(rest.split()[0]) / 1024.0  # kB -> MiB
    return values["MemTotal"], values["MemAvailable"]


def _meminfo_is_mounted_over(root: Path) -> bool:
    """True when something is mounted on ``/proc/meminfo`` in ``<root>/proc/self/mounts``.

    That is lxcfs in an LXC guest: its ``MemTotal`` is the guest's limit, not the
    host's RAM. A missing listing reads as no mount.
    """
    for line in (_read(root / "proc/self/mounts") or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "/proc/meminfo":
            return True
    return False


def read_ram(root: Path = Path("/")) -> RamBudget:
    """This box's RAM, read live from ``root`` (``/`` in production).

    ``used`` is ``MemTotal - MemAvailable``. ``limit`` is ``MemTotal`` unless a
    cgroup on the process's chain (:func:`cgroup_limit_mb`) is tighter: that is
    a systemd slice or a plain container. An LXC guest needs no cgroup, because
    lxcfs already reports the guest limit as ``MemTotal``. ``free`` is
    ``max(0, limit - used)``.

    Inside a rootless podman box (:func:`hal0.system.box.in_box`) the container
    marker is ignored: with no real cgroup limit the reading is the host's and
    ``source`` stays ``"system"``; a finite cgroup limit still reports
    ``"container"``. A box nested in an LXC sees the physical host's
    ``MemTotal`` (a fresh procfs, no lxcfs) and not the LXC's limit, so the
    launcher (``installer/box/box.sh``) creates it with ``--memory`` set to the
    LXC's ``MemTotal``; that limit is the finite cgroup limit read here.

    ``source`` is ``"container"`` when ``<root>/run/systemd/container`` exists,
    something (lxcfs) is mounted over ``/proc/meminfo``, or the chain carried a
    finite limit, otherwise ``"system"``. ``"system"`` therefore means the
    reading is the host's own RAM, which the memory budget relies on to credit
    unloaded GTT (#3072). A missing ``/proc/meminfo`` reads as zeros. Never raises.
    """
    total_mb, available_mb = _meminfo_mb(root)
    chain_mb = cgroup_limit_mb(root)
    limit_mb = total_mb if chain_mb is None else min(total_mb, chain_mb)
    used_mb = max(0.0, total_mb - available_mb)
    try:
        marked = (root / "run/systemd/container").exists()
    except OSError:
        marked = False
    marked = marked or _meminfo_is_mounted_over(root)
    if _in_box(root) and chain_mb is None:
        # A podman box shares the host kernel's memory view: no lxcfs, and the
        # systemd marker only says "container". Without a real cgroup limit
        # this is the host budget, so GTT crediting (#3072) must keep working.
        marked = False
    return RamBudget(
        limit_gb=_gb(limit_mb),
        used_gb=_gb(used_mb),
        free_gb=_gb(max(0.0, limit_mb - used_mb)),
        source="container" if marked or chain_mb is not None else "system",
    )
