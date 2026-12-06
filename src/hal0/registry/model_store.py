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
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.errors import BadRequest, Conflict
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
_STORE_MOVING_SOURCE: str | None = None

# Requests that work in the store and are still running, by what they are
# (``DELETE /api/models/x``). A writer checks for a running change when it
# starts and may then await (read its body, take a lock, work on a thread), so
# a change that started meanwhile would move files under it. A writer is held
# from before its check to its end, and a change does not start while one is.
_STORE_WRITERS: collections.Counter[str] = collections.Counter()


def store_change_running() -> bool:
    """True while a change of ``[models].store`` runs in this process."""
    return bool(_STORE_CHANGE)


#: Every start and every end of a store change in this process, counted (#4296).
#: A reader that read store facts off the loop compares it before and after to
#: tell whether a change began or ended while it read.
_STORE_CHANGE_EVENTS = 0


def store_change_events() -> int:
    """How many store changes have started or ended in this process (#4296)."""
    return _STORE_CHANGE_EVENTS


def running_store_change() -> dict[str, str] | None:
    """The change of ``[models].store`` running now (``source``, ``target``), or ``None``."""
    return dict(_STORE_CHANGE) or None


def store_change_record_path() -> Path:
    """``/var/lib/hal0/state/model-store-change.json`` (sandboxed under ``HAL0_HOME``)."""
    return paths.var_lib() / "state" / "model-store-change.json"


def record_store_change(record: dict[str, Any]) -> bool:
    """Keep how the store change stands on disk, so it outlives hal0-api (#3987).

    Written when a change starts (``state: running``) and when it ends, with
    its outcome. Atomic, and best-effort: a failed write is logged, never
    fails the change, and is returned as ``False`` so the reply can say the
    outcome will not survive a restart.
    """
    target = store_change_record_path()
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, default=str), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        log.warning(
            "model_store.change_record_failed",
            extra={"path": str(target), "error": str(exc)},
        )
        return False
    return True


#: What a change cut off by a stop says: the instruction, not only the state.
INTERRUPTED_CHANGE = (
    "the change was cut off by a stop of hal0-api before it finished; "
    "run the same move again to finish it"
)


def recorded_store_change() -> dict[str, Any] | None:
    """The store change on record, or ``None`` when there is none or it cannot be read.

    A record still ``running`` when this process runs no change was cut off
    by a stop of hal0-api that left no time to record its end: it reads
    ``interrupted``, and running the change again finishes it.
    """
    try:
        raw = json.loads(store_change_record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("state") == "running":
        if _STORE_CHANGE:
            return None  # the change this process is running, not a past one
        return {**raw, "state": "interrupted", "error": INTERRUPTED_CHANGE}
    return raw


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
    hold = StoreHold()
    hold.take(writer)
    try:
        yield
    finally:
        hold.release()


class StoreHold:
    """A hold on the store taken at one point and released at a later one (#3987).

    For a writer whose work in the store starts after its check and ends
    before its block does: an image-editor load holds the store from its check
    until its slot reports ``starting``, an image install from its last file
    until its follow-up steps end. :meth:`take` and :meth:`release` are
    idempotent, and :func:`deferred_store_hold` releases on every exit.
    """

    def __init__(self) -> None:
        self._writer: str | None = None

    def take(self, writer: str) -> None:
        if self._writer is None:
            _STORE_WRITERS[writer] += 1
            self._writer = writer

    def release(self) -> None:
        writer, self._writer = self._writer, None
        if writer is None:
            return
        _STORE_WRITERS[writer] -= 1
        if _STORE_WRITERS[writer] <= 0:
            del _STORE_WRITERS[writer]


@contextlib.asynccontextmanager
async def deferred_store_hold() -> AsyncIterator[StoreHold]:
    """A :class:`StoreHold` the block takes when it needs to, released when the block ends."""
    hold = StoreHold()
    try:
        yield hold
    finally:
        hold.release()


def begin_store_change(
    *, source: str | None, target: str, flm_store: str | None = None, move_files: bool = False
) -> None:
    """Claim the store for one change; 409 when another change or a writer holds it.

    Synchronous, so a caller that checks for downloads first and claims next
    has no await in between. ``flm_store`` names the FLM store the change
    carries with it (:func:`plan_flm_store_move`), so an NPU slot start can
    refuse while it moves (#4174).
    """
    global _STORE_MOVING_SOURCE, _STORE_CHANGE_EVENTS
    refuse_during_store_change("retry the change")
    if _STORE_WRITERS:
        writers = sorted(_STORE_WRITERS)
        raise Conflict(
            "the model store cannot be changed while something that works in it is still "
            f"running ({', '.join(writers)}); retry once it has finished",
            code="models.store_busy",
            details={"writers": writers},
        )
    _STORE_CHANGE.update({"source": source or "", "target": target})
    _STORE_MOVING_SOURCE = source if move_files else None
    if flm_store:
        _STORE_CHANGE["flm_store"] = flm_store
    _STORE_CHANGE_EVENTS += 1


def end_store_change() -> None:
    """Release the claim :func:`begin_store_change` took."""
    global _STORE_MOVING_SOURCE, _STORE_CHANGE_EVENTS
    if _STORE_CHANGE:
        _STORE_CHANGE_EVENTS += 1
    _STORE_CHANGE.clear()
    _STORE_MOVING_SOURCE = None


def flm_store_moving() -> str | None:
    """The FLM store the running change carries with it, or ``None`` (#4174)."""
    return _STORE_CHANGE.get("flm_store") or None


# ── The FLM (NPU) store in a store change (#4174) ───────────────────────


@dataclass(frozen=True)
class FlmStorePlan:
    """What a change of ``[models].store`` does with the FLM store.

    ``state``:

    * ``moves``: the FLM store lies below the store being moved, so its files
      move with it, and the switch rewrites ``[models].flm_store`` to
      ``target``, the same place below the new store;
    * ``left_alone``: it lies elsewhere (``reason`` ``outside_the_store``),
      or ``HAL0_FLM_MODELS_DIR`` sets it outside the store (``environment``);
      nothing of it is touched;
    * ``pinned``: ``HAL0_FLM_MODELS_DIR`` sets it below the store. hal0
      cannot rewrite an environment variable, so a move that would carry it
      is refused;
    * ``not_in_store``: ``[models].flm_store`` is not set, so FLM keeps its
      own cache under the hal0 home.

    ``entry`` is the top-level store entry that holds it (``""`` when the FLM
    store is the store itself).
    """

    state: str
    current: str
    target: str | None = None
    entry: str | None = None
    reason: str | None = None


def _below(path: str, root: str) -> str | None:
    """``path`` relative to ``root`` when it is ``root`` or below it, else ``None``."""
    path_n, root_n = os.path.normpath(path), os.path.normpath(root)
    if path_n == root_n:
        return "."
    if path_n.startswith(root_n.rstrip(os.sep) + os.sep):
        return os.path.relpath(path_n, root_n)
    return None


def plan_flm_store_move(
    flm_store: str, *, environment: str, default: str, source: str | None, target: str
) -> FlmStorePlan:
    """Whether a change from ``source`` to ``target`` carries the FLM store (#4174).

    ``flm_store`` is ``[models].flm_store`` as written, ``environment`` the
    ``HAL0_FLM_MODELS_DIR`` value (it wins over the key, as in
    :func:`hal0.config.paths.flm_models_dir`), ``default`` FLM's own cache.
    Paths are compared as written and resolved, so a store reached through a
    link still counts as below it.
    """

    def below_source(path: str) -> str | None:
        if not source:
            return None
        rel = _below(path, source)
        if rel is None:
            with contextlib.suppress(OSError):
                rel = _below(os.path.realpath(path), os.path.realpath(source))
        return rel

    if environment:
        state = "pinned" if below_source(environment) is not None else "left_alone"
        return FlmStorePlan(state, environment, reason="environment")
    if not flm_store:
        return FlmStorePlan("not_in_store", default)
    rel = below_source(flm_store)
    if rel is None:
        return FlmStorePlan("left_alone", flm_store, reason="outside_the_store")
    moved_to = target if rel == "." else os.path.join(target, rel)
    entry = "" if rel == "." else rel.split(os.sep, 1)[0]
    return FlmStorePlan("moves", flm_store, target=moved_to, entry=entry)


def flm_store_inside_model_store(mounted: str) -> bool:
    """Whether the mounted FLM store is inside the current model store."""
    try:
        from hal0.config.loader import load_hal0_config

        store = load_hal0_config().models.effective_store()
    except Exception:
        return False
    return flm_store_is_carried(mounted, store)


def flm_store_is_carried(mounted: str, source: str | None) -> bool:
    return (
        plan_flm_store_move(
            mounted, environment="", default="", source=source, target=source or ""
        ).state
        == "moves"
    )


def moving_store_for_flm_mount(mounted: str | None) -> str | None:
    """Identify a file move that would affect this FLM mount, if any."""
    shared = flm_store_moving()
    if shared and (mounted is None or same_flm_store(shared, mounted)):
        return shared
    if mounted is not None and flm_store_is_carried(mounted, _STORE_MOVING_SOURCE):
        return mounted
    return None


#: How a change ended that may not have switched the setting: cut off by a
#: kill (``interrupted``), or stopped by a shutdown or an error (``failed``).
NOT_FINISHED = ("interrupted", "failed")


def same_flm_store(a: str, b: str) -> bool:
    """Whether two FLM store paths name the same place, as written or resolved (#4174).

    A setting rewritten to the same place through another path (around or
    through a link) is the same store. ``realpath`` resolves what exists of a
    path, so a store that is gone still compares by the links above it.
    """
    if os.path.normpath(a) == os.path.normpath(b):
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def _holds_model_folders(path: str) -> bool:
    """Whether ``path`` holds a model folder, counted as #4217's comparison counts one.

    Hidden entries, partial downloads, ``lost+found`` and plain files are not
    model folders (:func:`hal0.providers.flm._model_folders`). ``False`` when
    it cannot be read.
    """
    try:
        from hal0.providers.flm import _model_folders

        folders, _ignored = _model_folders(Path(path))
    except Exception:
        return False
    return bool(folders)


def flm_store_moved_away(mounted: str | None = None) -> dict[str, str] | None:
    """The facts when a change that never switched took away the FLM store a slot mounts (#4174).

    Decided from what is true now, not from how the change ended: the last
    change did not finish (killed, stopped by a shutdown, or failed, for
    instance on its config write; a worker thread a stop cannot cancel may
    still have finished moving the folder), the FLM store the slot mounts
    (``mounted``: its own ``[_paths].flm_models``, else the setting) is the
    one that change was moving, as written or resolved, that place is gone,
    and the place it was moving it to holds a model folder. An NPU slot
    started then would re-create an empty folder where it points and mount
    it. A setting changed since (a later switch, or an operator who set the
    key by hand), a slot whose own override points elsewhere, or a target
    holding no model folder is no such case.

    Returns ``{"source", "target", "from", "to"}``, else ``None``.
    """
    record = recorded_store_change()
    if not record or record.get("state") not in NOT_FINISHED:
        return None
    flm = record.get("flm_store")
    if not isinstance(flm, dict):
        return None
    old, new = flm.get("from"), flm.get("to")
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
        return None
    if not same_flm_store(mounted if mounted is not None else paths.flm_models_dir(), old):
        return None
    if os.path.lexists(old) or not os.path.isdir(new) or not _holds_model_folders(new):
        return None
    return {
        "source": str(record.get("source") or ""),
        "target": str(record.get("target") or ""),
        "from": old,
        "to": new,
    }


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
    # One directory reached by two paths that resolve apart (a second mount or
    # bind of it): every entry would be found "at the target" by being itself,
    # and nothing can move into the place it already is.
    same_directory = False
    with contextlib.suppress(OSError):
        same_directory = src.is_dir() and dst.is_dir() and os.path.samefile(src, dst)
    if same_directory:
        raise BadRequest(
            f"the store path {target} and the current store {current} are one directory "
            "reached by two paths (a second mount or bind of it); there is nothing to move",
            code="models.store_same_directory",
            details={"source": str(src), "target": target},
        )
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
    #: Entries that moved whole but whose old copy could not be removed
    #: (``name``, ``path``, ``error``); they are also in ``moved``. A rerun
    #: finds them whole in both stores and drops the old copy then (#3987).
    left_behind: list[dict[str, str]] = field(default_factory=list)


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


def _move_entry(entry: Path, dest: Path) -> str | None:
    """Move one top-level store entry to ``dest``, never leaving a partial copy under its name.

    On one filesystem this is a rename. Across filesystems the entry is copied
    to a temporary name beside ``dest`` and renamed into place only once the
    copy is complete; only then is the source renamed aside and deleted. A copy
    that fails, or one a stopped hal0-api left behind, is never mistaken for
    the entry: this run removes a failed copy, and the next run removes a
    leftover before it copies again (#3987).

    A process killed between the rename into place and the rename aside
    leaves the entry whole in both stores; the next move finds the same copy
    at the target (:func:`_same_copy`) and drops the source.
    """
    try:
        os.rename(entry, dest)
        return None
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
    return _drop_source(entry)


def _drop_source(entry: Path) -> str | None:
    """Delete a source entry whose whole copy is at the target, renaming it aside first.

    Deleting a large folder takes a while; renamed aside first, a stop part-way
    leaves a dot-entry the next move removes, not a half-deleted folder under
    the model's name. Returns ``None`` once the source is gone, else why it
    stayed: the caller reports it as left behind.
    """
    done = _done_name(entry)
    try:
        if done.exists() or done.is_symlink():
            _remove_tree_or_file(done)
        os.rename(entry, done)
    except OSError as exc:
        log.warning(
            "model_store.migrate_source_kept",
            extra={"entry": entry.name, "src": str(entry), "error": str(exc)},
        )
        return str(exc)
    try:
        _remove_tree_or_file(done)
    except OSError as exc:
        # Renamed aside already: no longer under the model's name; the next
        # move removes the leftover.
        log.warning(
            "model_store.migrate_source_kept",
            extra={"entry": entry.name, "src": str(done), "error": str(exc)},
        )
    return None


#: How far apart two modification times may be and still count as the same
#: file's: a copy keeps the time, but some filesystems store it coarsely.
_MTIME_SLACK_S = 2.0

#: Bytes read at a time from each file when two are compared.
_COMPARE_CHUNK = 1 << 20


def _same_file(source: Path, target: Path) -> bool:
    """Whether ``target`` is a separate copy of ``source`` holding the same bytes (#4286).

    Two names of one file are not a copy: a hard link in the other store, or
    the same file reached through a second mount, compares equal because it is
    the same bytes, and dropping the "source" would delete the only copy.
    Nothing was copied, so the answer is no and both names stay. The size and
    modification time are a cheap first test only: two different files can
    share both, so a match is then confirmed by reading the two files side by
    side to the end. Any difference, or a file that cannot be read, is not the
    same copy.
    """
    a, b = source.stat(), target.stat()
    if os.path.samestat(a, b):
        return False
    if a.st_size != b.st_size or abs(a.st_mtime - b.st_mtime) > _MTIME_SLACK_S:
        return False
    with open(source, "rb") as left, open(target, "rb") as right:
        while True:
            chunk = left.read(_COMPARE_CHUNK)
            if chunk != right.read(_COMPARE_CHUNK):
                return False
            if not chunk:
                return True


def _same_copy(source: Path, target: Path) -> bool:
    """Whether ``target`` is a whole copy of ``source``, as this module's copy makes one.

    Files: a separate file (not another name of the same one) with the same
    size and modification time (a copy keeps the time) and the same bytes,
    read to the end (#4286). Symlinks: the same link text. Folders: a separate
    folder with the same names all the way down, each the same as its
    counterpart. Anything else, or an unreadable tree, is not the same copy,
    and the caller keeps both.
    """
    try:
        if source.is_symlink() or target.is_symlink():
            return (
                source.is_symlink()
                and target.is_symlink()
                and os.readlink(source) == os.readlink(target)
            )
        if source.is_file() and target.is_file():
            return _same_file(source, target)
        if not (source.is_dir() and target.is_dir()):
            return False
        if os.path.samestat(source.stat(), target.stat()):
            # One folder reached by two paths, not a copy of it.
            return False
        names = sorted(os.listdir(source))
        if names != sorted(os.listdir(target)):
            return False
        return all(_same_copy(source / name, target / name) for name in names)
    except OSError:
        return False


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
        if dest_path.exists() or dest_path.is_symlink():
            if _same_copy(entry, dest_path):
                # A whole copy is already at the target, as a run killed between
                # its rename into place and its rename aside leaves one: drop the
                # source copy and count the entry as moved, so a rerun finishes.
                # Only after the target was read and found to hold the same
                # bytes (#4286); anything less keeps both as ``target_exists``.
                kept = _drop_source(entry)
                result.moved.append(entry.name)
                if kept is not None:
                    result.left_behind.append(
                        {"name": entry.name, "path": str(entry), "error": kept}
                    )
                log.info("model_store.migrate_copy_already_there", extra={"entry": entry.name})
                continue
            result.failed.append(
                {
                    "name": entry.name,
                    "reason": "target_exists",
                    "target": str(dest_path),
                }
            )
            continue
        try:
            kept = _move_entry(entry, dest_path)
            result.moved.append(entry.name)
            if kept is not None:
                result.left_behind.append({"name": entry.name, "path": str(entry), "error": kept})
        except OSError as exc:
            result.failed.append({"name": entry.name, "reason": str(exc)})
            log.warning(
                "model_store.migrate_failed",
                extra={"entry": entry.name, "src": str(entry), "error": str(exc)},
            )

    return result


__all__ = [
    "INTERRUPTED_CHANGE",
    "MigrationPlan",
    "MigrationResult",
    "StoreHold",
    "StoreStateProbe",
    "begin_store_change",
    "build_suggestions",
    "deferred_store_hold",
    "describe_store_state",
    "end_store_change",
    "execute_migration",
    "hold_store",
    "plan_migration",
    "record_store_change",
    "recorded_store_change",
    "refuse_during_store_change",
    "running_store_change",
    "store_change_record_path",
    "store_change_running",
]
