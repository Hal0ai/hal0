"""Single-path model store — propagation + migration + suggestions.

The ``[models].store`` setting in hal0.toml is the one source of truth
for where hal0 reads and writes model files. This module turns that
abstract setting into concrete on-disk effects:

* :func:`describe_store_state` — probe one path for existence /
  writability / contents (file count, byte size, free space). Used by
  the GET endpoint and the dry-run path of the set endpoint.
* :func:`build_suggestions` — return a small list of common storage
  locations the firstrun + settings UIs render as preset chips, each
  with its current state probe.
* :func:`plan_migration` — compare the current effective store against
  a candidate target and return either ``MigrationPlan(needed=False, …)``
  (no move required) or ``MigrationPlan(needed=True, files_count, …)``.
* :func:`execute_migration` — move files from old → new with cross-fs
  fallback. Failure leaves both paths intact (no partial state).

All on-disk writes go through :func:`hal0.config.loader.write_toml_atomic`'s
tempfile + fsync + rename pattern so a crash mid-write never leaves a
half-written file on disk.
"""

from __future__ import annotations

import collections
import contextlib
import errno
import logging
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.errors import Conflict
from hal0.install.perms import ensure_shared_dir

log = logging.getLogger(__name__)


# and is owned by the ``hal0`` system user (per installer/install.sh).
# We use the same path resolution so HAL0_HOME-rooted dev installs
# write under their tree, not /var/lib/hal0.


# ── Probe one path ────────────────────────────────────────────────────────


@dataclass
class StoreStateProbe:
    """Snapshot of one filesystem path's suitability as a model store."""

    path: str
    exists: bool
    is_dir: bool
    readable: bool
    writable: bool
    files_count: int
    size_bytes: int
    free_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "exists": self.exists,
            "is_dir": self.is_dir,
            "readable": self.readable,
            "writable": self.writable,
            "files_count": self.files_count,
            "size_bytes": self.size_bytes,
            "free_bytes": self.free_bytes,
        }


def describe_store_state(path: str | Path) -> StoreStateProbe:
    """Inspect ``path`` and return a :class:`StoreStateProbe` snapshot.

    Probes are non-throwing — missing paths / unreadable directories
    return zero counts with the corresponding boolean flag cleared so
    the UI can render a coherent "this candidate is bad because X" line
    without the caller fanning out into per-error branches.
    """
    p = Path(path)
    state = StoreStateProbe(
        path=str(p),
        exists=False,
        is_dir=False,
        readable=False,
        writable=False,
        files_count=0,
        size_bytes=0,
        free_bytes=0,
    )
    try:
        state.exists = p.exists()
    except OSError:
        return state
    if not state.exists:
        # Free space still reports against the deepest existing ancestor
        # so the UI can render "if you create this dir, you'll have N
        # bytes free here" without a separate call.
        anc = p
        while anc != anc.parent and not anc.exists():
            anc = anc.parent
        if anc.exists():
            with contextlib.suppress(OSError):
                state.free_bytes = shutil.disk_usage(anc).free
        return state
    state.is_dir = p.is_dir()
    state.readable = os.access(p, os.R_OK)
    state.writable = os.access(p, os.W_OK)
    if state.is_dir:
        files, size = _walk_size(p)
        state.files_count = files
        state.size_bytes = size
        with contextlib.suppress(OSError):
            state.free_bytes = shutil.disk_usage(p).free
    return state


def _walk_size(p: Path) -> tuple[int, int]:
    """Recursively sum file count + bytes under ``p``."""
    files = 0
    size = 0
    try:
        for child in p.rglob("*"):
            try:
                if child.is_file():
                    files += 1
                    size += child.stat().st_size
            except OSError:
                continue
    except OSError:
        return files, size
    return files, size


# ── Suggestions ──────────────────────────────────────────────────────────


def build_suggestions(current: str | None = None) -> list[dict[str, Any]]:
    """Return a small list of candidate storage paths the UI can chip.

    Each entry is the path itself plus its current probe state so the UI
    can label chips with "exists · 4 models · 12 GB" or "empty · 412 GB
    free" without an extra round-trip per chip.

    Order is deliberately curated for the firstrun UX:
      1. ``/mnt/ai-models`` — the conventional external NFS / fast-disk
         mount most hal0 deployments target.
      2. ``paths.models_dir()`` — hal0's FHS default (per-install).
      3. ``~/.local/share/hal0/models`` — XDG-style per-user fallback
         when running as a non-root user.
      4. ``current`` — the currently-active store (if any), so the UI
         can show it as a "stay where you are" option even if it's not
         in the above list.
    Duplicates are dropped while preserving the first occurrence.
    """
    raw: list[str] = ["/mnt/ai-models", str(paths.models_dir())]
    # XDG-style per-user dir is meaningful when HOME exists.
    home = os.environ.get("HOME", "").strip()
    if home:
        raw.append(str(Path(home) / ".local" / "share" / "hal0" / "models"))
    if current:
        raw.append(current)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for path in raw:
        if path in seen:
            continue
        seen.add(path)
        state = describe_store_state(path)
        out.append(
            {
                "path": path,
                "is_current": current == path,
                **state.to_dict(),
            }
        )
    return out


# ── One store change at a time (#3987) ──────────────────────────────────

# Set while a change of ``[models].store`` runs in this hal0-api process, to the
# change's ``source`` and ``target``. The move runs off the event loop, so the
# API keeps serving during it; while it runs, nothing may start a second
# change, write ``[models]`` under it, delete or scan models in the store being
# moved, or start a download, which could land in the old store after the move
# had passed it. The settings routes set and clear it; every other writer asks
# :func:`refuse_during_store_change` first.
_STORE_CHANGE: dict[str, str] = {}

# Requests that work in the store and are still running, by what they are
# (``DELETE /api/models/x``). A writer checks for a running change when it
# starts and may then await (read its body, take a lock, work on a thread), so
# a change that started meanwhile would move files under it. A writer is held
# from before its check to its end, and a change does not start while one is.
_STORE_WRITERS: collections.Counter[str] = collections.Counter()


def store_change_running() -> bool:
    """True while a change of ``[models].store`` runs in this process."""
    return bool(_STORE_CHANGE)


def running_store_change() -> dict[str, str] | None:
    """The change of ``[models].store`` running now (``source``, ``target``), or ``None``."""
    return dict(_STORE_CHANGE) or None


def refuse_during_store_change(action: str) -> None:
    """Raise 409 ``models.store_migration_running`` while a store change runs.

    ``action`` completes the message ("start the download", ...): what to do
    once the change has finished.
    """
    if _STORE_CHANGE:
        raise Conflict(
            f"the model store is being changed; {action} once that has finished",
            code="models.store_migration_running",
            details=dict(_STORE_CHANGE),
        )


@contextlib.contextmanager
def hold_store(writer: str) -> Iterator[None]:
    """Keep a store change from starting while the block runs (#3987).

    ``writer`` names the holder in the refusal a change gets meanwhile. This
    does not refuse anything itself: the writer still calls
    :func:`refuse_during_store_change`, inside the block, for a change that
    was already running when it started.
    """
    _STORE_WRITERS[writer] += 1
    try:
        yield
    finally:
        _STORE_WRITERS[writer] -= 1
        if _STORE_WRITERS[writer] <= 0:
            del _STORE_WRITERS[writer]


def begin_store_change(*, source: str | None, target: str) -> None:
    """Claim the store for one change; 409 when another change or a writer holds it.

    Synchronous, so a caller that checks for downloads first and claims next
    has no await in between.
    """
    refuse_during_store_change("retry the change")
    if _STORE_WRITERS:
        writers = sorted(_STORE_WRITERS)
        raise Conflict(
            "the model store cannot be changed while a request that works in it is still "
            f"running ({', '.join(writers)}); retry once it has finished",
            code="models.store_busy",
            details={"requests": writers},
        )
    _STORE_CHANGE.update({"source": source or "", "target": target})


def end_store_change() -> None:
    """Release the claim :func:`begin_store_change` took."""
    _STORE_CHANGE.clear()


# ── Migration plan ──────────────────────────────────────────────────────


@dataclass
class MigrationPlan:
    """Result of comparing the current effective store to a target path.

    When ``needed`` is False, callers can propagate + persist directly.
    When ``needed`` is True, the caller renders a confirmation surface
    and resubmits with ``migrate=True`` to actually move the bytes.
    """

    needed: bool
    source: str | None
    target: str
    files_count: int = 0
    size_bytes: int = 0
    same_filesystem: bool = False
    reason: str = ""


def plan_migration(*, current: str | None, target: str) -> MigrationPlan:
    """Compute whether moving from ``current`` to ``target`` requires data move.

    A migration is **needed** when:

      * ``current`` is set and resolves to a different path than ``target``, AND
      * ``current`` exists with at least one regular file under it.

    A migration is **not** needed when:

      * ``current`` is None / unset (nothing to move from).
      * ``current == target`` (no-op).
      * ``current`` exists but is empty.
      * ``current`` does not exist.
    """
    if not current:
        return MigrationPlan(needed=False, source=None, target=target, reason="no_prior_store")
    src = Path(current)
    dst = Path(target)
    try:
        if src.resolve() == dst.resolve():
            return MigrationPlan(needed=False, source=str(src), target=target, reason="same_path")
    except OSError:
        if str(src) == str(dst):
            return MigrationPlan(needed=False, source=str(src), target=target, reason="same_path")
    if not src.exists():
        return MigrationPlan(needed=False, source=str(src), target=target, reason="source_missing")
    files, size = _walk_size(src)
    if files == 0:
        return MigrationPlan(needed=False, source=str(src), target=target, reason="source_empty")
    same_fs = False
    with contextlib.suppress(OSError):
        same_fs = src.stat().st_dev == (
            dst.stat().st_dev if dst.exists() else dst.parent.stat().st_dev
        )
    return MigrationPlan(
        needed=True,
        source=str(src),
        target=target,
        files_count=files,
        size_bytes=size,
        same_filesystem=same_fs,
        reason="has_data",
    )


# ── Migration apply ──────────────────────────────────────────────────────


@dataclass
class MigrationResult:
    """Outcome of :func:`execute_migration` — surfaces moved entries +
    any per-entry failures so the API can render an actionable response."""

    source: str
    target: str
    moved: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)


#: Suffix of the temporary name a cross-filesystem copy is written under, beside
#: its destination, until it is complete (#3987). A leading dot keeps the
#: partial copy out of model scans and moves; the next move removes a leftover.
MOVE_PARTIAL_SUFFIX = ".hal0-move-partial"

#: Suffix of the name a source entry is renamed to, beside itself, once its copy
#: is complete at the destination and before it is deleted (#3987). A stop while
#: a large folder is being deleted then leaves a dot-entry that scans and moves
#: skip, not a half-deleted folder under the model's name; the next move from
#: that store removes it.
MOVE_DONE_SUFFIX = ".hal0-move-done"


def _partial_name(dest: Path) -> Path:
    return dest.with_name(f".{dest.name}{MOVE_PARTIAL_SUFFIX}")


def _done_name(entry: Path) -> Path:
    return entry.with_name(f".{entry.name}{MOVE_DONE_SUFFIX}")


def _remove_tree_or_file(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _remove_leftovers(directory: Path, suffix: str) -> None:
    """Remove the dot-entries a cut-off move left in ``directory`` under ``suffix``."""
    try:
        leftovers = [
            e for e in directory.iterdir() if e.name.startswith(".") and e.name.endswith(suffix)
        ]
    except OSError:
        return
    for leftover in leftovers:
        try:
            _remove_tree_or_file(leftover)
        except OSError as exc:
            log.warning(
                "model_store.migrate_leftover_kept",
                extra={"path": str(leftover), "error": str(exc)},
            )


def _move_entry(entry: Path, dest: Path) -> None:
    """Move one top-level store entry to ``dest``, never leaving a partial copy under its name.

    On one filesystem this is a rename. Across filesystems the entry is copied
    to a temporary name beside ``dest`` and renamed into place only once the
    copy is complete; only then is the source renamed aside and deleted. A copy
    that fails, or one a stopped hal0-api left behind, is never mistaken for
    the entry: this run removes a failed copy, and the next run removes a
    leftover before it copies again (#3987).

    One gap stays: a process killed between the rename into place and the
    rename aside leaves the entry whole in both stores, and the next move
    reports it as ``target_exists`` rather than guess which copy to keep.
    """
    try:
        os.rename(entry, dest)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    partial = _partial_name(dest)
    if partial.exists() or partial.is_symlink():
        _remove_tree_or_file(partial)  # a leftover of an interrupted run
    try:
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, partial, symlinks=True)
        else:
            shutil.copy2(entry, partial, follow_symlinks=False)
        os.rename(partial, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_tree_or_file(partial)
        raise
    # The copy is complete at its final name, so the source is a duplicate.
    # Rename it aside before deleting it: deleting a large folder takes a while.
    done = _done_name(entry)
    try:
        if done.exists() or done.is_symlink():
            _remove_tree_or_file(done)
        os.rename(entry, done)
        _remove_tree_or_file(done)
    except OSError as exc:
        log.warning(
            "model_store.migrate_source_kept",
            extra={"entry": entry.name, "src": str(entry), "error": str(exc)},
        )


def execute_migration(plan: MigrationPlan) -> MigrationResult:
    """Move every top-level child of ``plan.source`` into ``plan.target``.

    On a per-entry failure we record the offender in ``failed`` and
    continue with the rest — surfacing the whole picture lets the UI
    decide whether to retry just the bad entries or back out wholesale.
    Failures DO NOT remove the source entry; the operator can re-run
    after fixing whatever blocked the move (permissions, disk full).

    Each entry moves through :func:`_move_entry`: a rename on one
    filesystem, else a copy under a temporary name that is renamed into
    place when complete. A copy that fails half-way (disk full, a stopped
    hal0-api) therefore never sits under the entry's name, and running the
    change again copies that entry afresh. We don't pre-flight free space,
    because a cross-filesystem copy can fail half-way regardless.
    """
    if not plan.needed:
        return MigrationResult(source=plan.source or "", target=plan.target, moved=[], failed=[])

    src = Path(plan.source or "")
    dst = Path(plan.target)
    ensure_shared_dir(dst)  # 2775, umask-proof (#1896)
    result = MigrationResult(source=str(src), target=str(dst))
    # What a move cut off part-way left behind: copies that never completed at
    # the target, and source entries whose copy had completed (#3987).
    _remove_leftovers(dst, MOVE_PARTIAL_SUFFIX)
    _remove_leftovers(src, MOVE_DONE_SUFFIX)

    for entry in sorted(src.iterdir()):
        # Skip dot-entries — they're hal0 internals (``.tmp`` staging,
        # registry sqlite WAL, etc.) and never user-visible models.
        if entry.name.startswith("."):
            continue
        dest_path = dst / entry.name
        if dest_path.exists():
            result.failed.append(
                {
                    "name": entry.name,
                    "reason": "target_exists",
                    "target": str(dest_path),
                }
            )
            continue
        try:
            _move_entry(entry, dest_path)
            result.moved.append(entry.name)
        except OSError as exc:
            result.failed.append({"name": entry.name, "reason": str(exc)})
            log.warning(
                "model_store.migrate_failed",
                extra={"entry": entry.name, "src": str(entry), "error": str(exc)},
            )

    return result


__all__ = [
    "MigrationPlan",
    "MigrationResult",
    "StoreStateProbe",
    "begin_store_change",
    "build_suggestions",
    "describe_store_state",
    "end_store_change",
    "execute_migration",
    "hold_store",
    "plan_migration",
    "refuse_during_store_change",
    "running_store_change",
    "store_change_running",
]
