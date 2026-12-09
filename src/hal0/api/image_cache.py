"""On-disk PNG cache for ``/v1/images/generations`` URL responses.

When the OpenAI body asks for ``response_format: "url"``, the
``/v1/images/generations`` route saves the generated PNG under
``/var/lib/hal0/images/cache/<uuid>.png`` and hands the client back a
hal0-hosted URL like ``/api/images/cache/<uuid>.png``. This module owns
the read/write/eviction surface for that cache.

LRU eviction policy:
    * Keep at most ``MAX_ENTRIES`` files (default 100).
    * Keep at most ``MAX_TOTAL_BYTES`` total (default 1 GB).
    * Whichever ceiling is hit first triggers eviction. Eviction
      removes the oldest files (by ``st_mtime``) until both ceilings
      are satisfied with margin.
    * Evictions run synchronously inside ``write_png`` — image gen is
      already a high-latency operation; an extra few ms of cleanup
      doesn't matter.

# NOTE: The cache directory is intentionally NOT cleared at install or
# uninstall time. Operators may want to retrieve recently-generated
# images after a hal0 update; the cache is small enough that "1 GB
# of disk forever" is a reasonable default. ``hal0 cache clear``
# (Phase 2) will give them a manual purge path.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.install.perms import ensure_shared_dir

log = logging.getLogger(__name__)


# ── Tunables ──────────────────────────────────────────────────────────────────
# Generous defaults — image-gen workflows produce 1-4 MB PNGs, so 100 files
# at ~3 MB each is ~300 MB of disk for a comfortable history buffer.
MAX_ENTRIES: int = 100
MAX_TOTAL_BYTES: int = 1 * 1024 * 1024 * 1024  # 1 GB

#: Who asked, when the caller could not be told.
UNKNOWN_ASKER = "unknown"
#: Who asked, for the operator.
OPERATOR_ASKER = "operator"
#: Asker kind for an agent install or run.
AGENT_ASKER = "agent"
DEFAULT_PAGE = 50
MAX_PAGE = 200

# Filename safety: we generate UUIDs ourselves, but the read path accepts
# the same regex so a path-traversal attempt (``..`` or absolute) bounces
# at the API boundary instead of inside Path resolution.
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{8,40}$")


# ── Path helpers ──────────────────────────────────────────────────────────────


def cache_dir() -> Path:
    """Return ``/var/lib/hal0/images/cache``, creating it on demand."""
    p = paths.var_lib() / "images" / "cache"
    # images/cache/ is declared 2775; a bare mkdir under the daemon's
    # UMask=0022 births 2755 and re-drifts `doctor perms` after every image
    # generation (#1896 class, precedent: registry/pull.py persist_pull_job).
    ensure_shared_dir(p)
    return p


def _png_path(name: str) -> Path | None:
    """Resolve a cache name to a path, or None if the name is unsafe."""
    stem = name[:-4] if name.endswith(".png") else name
    if not _UUID_RE.match(stem):
        return None
    return cache_dir() / f"{stem}.png"


def _record_path(png: Path) -> Path:
    """The record file that sits beside ``png``."""
    return png.with_suffix(".json")


# ── Eviction ──────────────────────────────────────────────────────────────────


def _evict_if_over_budget() -> None:
    """Drop oldest PNGs until under both ceilings.

    Uses ``st_mtime`` as the LRU proxy. We touch each file on read in
    ``read_png`` so a recently-served image survives even if the cache
    has been around for a while.
    """
    d = cache_dir()
    try:
        entries = sorted(
            (p for p in d.glob("*.png") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError as exc:
        log.warning("image_cache.list_failed", extra={"error": str(exc)})
        return

    total = sum(p.stat().st_size for p in entries if p.exists())
    over_count = len(entries) > MAX_ENTRIES
    over_size = total > MAX_TOTAL_BYTES
    if not (over_count or over_size):
        return

    # Evict oldest first until both budgets satisfied.
    removed = 0
    for victim in entries:
        if not (over_count or over_size):
            break
        try:
            size = victim.stat().st_size
            victim.unlink()
            _record_path(victim).unlink(missing_ok=True)
            removed += 1
            total -= size
        except OSError as exc:
            log.debug(
                "image_cache.evict_failed",
                extra={"path": str(victim), "error": str(exc)},
            )
            continue
        over_count = (len(entries) - removed) > MAX_ENTRIES
        over_size = total > MAX_TOTAL_BYTES
    if removed:
        log.info(
            "image_cache.evicted",
            extra={"removed": removed, "remaining": len(entries) - removed, "bytes": total},
        )


# ── Public API ────────────────────────────────────────────────────────────────


def write_png(png_bytes: bytes, record: dict[str, Any] | None = None) -> str:
    """Write ``png_bytes`` to the cache, return the bare uuid stem.

    Caller assembles the final URL (``/api/images/cache/<stem>.png``) — the
    route prefix isn't this module's concern.

    ``record`` is what the caller knows about the image (prompt, model, size,
    seed, steps, who asked). It is saved beside the PNG together with the
    time made and the file size. An image written without one has no record,
    so the list and delete routes never see it.
    """
    name = uuid.uuid4().hex
    out = cache_dir() / f"{name}.png"
    # Atomic write so a crash mid-flight can't leave a half-PNG that
    # serves as a black box later.
    tmp = out.with_suffix(".png.part")
    try:
        with open(tmp, "wb") as f:
            f.write(png_bytes)
        os.replace(tmp, out)
    except OSError:
        # Best-effort cleanup of the .part file; re-raise the original.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    if record is not None:
        _write_record(out, name, len(png_bytes), record)
    _evict_if_over_budget()
    return name


def _write_record(png: Path, name: str, size_bytes: int, record: dict[str, Any]) -> None:
    """Save the record beside ``png``; an image without one is still served."""
    full = {
        "name": name,
        "prompt": record.get("prompt"),
        "model": record.get("model"),
        "size": record.get("size"),
        "seed": record.get("seed"),
        "steps": record.get("steps"),
        "created": time.time(),
        "agent": record.get("agent") or UNKNOWN_ASKER,
        # Which kind of asker the name above is. An agent may be called "operator" or
        # "unknown", so scoping must go by this field, never by the name alone.
        "asker_kind": record.get("asker_kind") or UNKNOWN_ASKER,
        "bytes": size_bytes,
    }
    target = _record_path(png)
    tmp = target.with_suffix(".json.part")
    try:
        tmp.write_text(json.dumps(full), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        log.warning("image_cache.record_failed", extra={"name": name, "error": str(exc)})
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("created"), (int, float)):
        return None
    # Records written before asker_kind existed belong to nobody but the operator.
    if data.get("asker_kind") not in {AGENT_ASKER, OPERATOR_ASKER}:
        data["asker_kind"] = UNKNOWN_ASKER
    return data


def list_records(
    *,
    agent: str | None = None,
    model: str | None = None,
    limit: int = DEFAULT_PAGE,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Records for cached images, newest first, plus the total before paging.

    Only images that still exist and have a record are listed. ``agent`` and
    ``model`` filter on an exact match. ``limit`` is held to ``1..MAX_PAGE``.
    """
    d = cache_dir()
    found: list[dict[str, Any]] = []
    try:
        candidates = list(d.glob("*.json"))
    except OSError as exc:
        log.warning("image_cache.list_failed", extra={"error": str(exc)})
        return [], 0
    for rec_path in candidates:
        png = rec_path.with_suffix(".png")
        if not _UUID_RE.match(rec_path.stem) or not png.is_file():
            continue
        rec = _read_record(rec_path)
        if rec is None or rec.get("name") != rec_path.stem:
            continue
        if agent is not None and (rec["asker_kind"] != AGENT_ASKER or rec.get("agent") != agent):
            continue
        if model is not None and rec.get("model") != model:
            continue
        found.append(rec)
    found.sort(key=lambda r: (r["created"], r["name"]), reverse=True)
    limit = max(1, min(int(limit), MAX_PAGE))
    offset = max(0, int(offset))
    return found[offset : offset + limit], len(found)


def get_record(name: str) -> dict[str, Any] | None:
    """The record for ``name``, or ``None`` when the name is unsafe, unknown or unrecorded."""
    png = _png_path(name)
    if png is None or not png.is_file():
        return None
    return _read_record(_record_path(png))


def delete_image(name: str) -> bool:
    """Remove a recorded image and its record. ``False`` when there is nothing recorded."""
    png = _png_path(name)
    if png is None or get_record(name) is None:
        return False
    with contextlib.suppress(OSError):
        png.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        _record_path(png).unlink(missing_ok=True)
    return True


def read_png(name: str) -> bytes | None:
    """Read a cached PNG by name (with or without .png suffix).

    Returns None if the name doesn't pass safety check or the file isn't
    on disk. Touches ``st_mtime`` so this entry counts as "recently used"
    for the next eviction pass.
    """
    p = _png_path(name)
    if p is None or not p.exists():
        return None
    try:
        # Bump mtime so LRU treats this as recently-used.
        os.utime(p, None)
        return p.read_bytes()
    except OSError as exc:
        log.warning("image_cache.read_failed", extra={"path": str(p), "error": str(exc)})
        return None


__all__ = [
    "AGENT_ASKER",
    "DEFAULT_PAGE",
    "MAX_ENTRIES",
    "MAX_PAGE",
    "MAX_TOTAL_BYTES",
    "OPERATOR_ASKER",
    "UNKNOWN_ASKER",
    "cache_dir",
    "delete_image",
    "get_record",
    "list_records",
    "read_png",
    "write_png",
]
