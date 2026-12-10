"""SqliteModelRegistry — the model catalog, stored in the shared ``hal0.db``.

Exposes the §0.2 interface every caller uses: ``list``/``get``/``has``/
``add``/``remove``/``update``/``route_for``/``reload``/``on_change``, plus
the three typed errors (``RegistryError``/``ModelNotFound``/
``ModelAlreadyExists``) defined in :mod:`hal0.registry.store`, which also
binds the public ``ModelRegistry`` name to this class.

Concurrency: ``BEGIN IMMEDIATE`` (see :func:`hal0.db.connection.tx`) gives
cross-process write serialization natively, and a fresh connection per call
keeps it thread-safe.

SQLite is the only store. Nothing reads or writes ``registry.toml`` here: a
file left over from the TOML era is backed up and renamed, never imported, by
:func:`hal0.registry.toml_retirement.retire_registry_toml`, which runs with
the post-activation migrations, so it is never read again.
Deleted models therefore stay deleted across restarts.

``registry_dir`` stays a constructor parameter because tests and setup code
pass it: it selects where this instance's SQLite file lives
(``registry_dir/hal0.db``) for test/dev isolation.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from hal0.config import paths
from hal0.db import repository
from hal0.db.connection import connect, tx
from hal0.db.migrate import migrate
from hal0.registry.model import Model
from hal0.registry.store import (
    ModelAlreadyExists,
    ModelNotFound,
    RegistryError,
    merge_update,
)

log = logging.getLogger(__name__)

_DB_FILENAME = "hal0.db"


class SqliteModelRegistry:
    """SQLite-backed model registry.

    Thread/process-safety: none of it is this class's job any more.
    :func:`hal0.db.connection.connect` opens a fresh connection per call
    (WAL-safe) and :func:`hal0.db.connection.tx` takes SQLite's own
    ``BEGIN IMMEDIATE`` write lock for the duration of each mutator —
    there is no in-process lock and no on-disk sidecar lockfile to reason
    about.
    """

    # Optional post-mutation callback: invoked after every successful
    # add/update/remove, best-effort (a raising hook is logged and
    # swallowed, never allowed to undo an already-committed write).
    on_change: Callable[[], None] | None = None

    def __init__(
        self,
        registry_dir: str | Path | None = None,
        *,
        db_path: str | Path | None = None,
    ) -> None:
        """Initialise the registry.

        Args:
            registry_dir: When given, this instance's SQLite file lives at
                ``registry_dir/hal0.db`` (test/dev isolation).
            db_path: Explicit override for the SQLite file location,
                taking precedence over ``registry_dir``.
        """
        self._registry_dir_override: Path | None = (
            Path(registry_dir) if registry_dir is not None else None
        )
        self._db_path_override: Path | None = Path(db_path) if db_path is not None else None
        self._migrated = False

    # ── path resolution ───────────────────────────────────────────────────

    @property
    def registry_dir(self) -> Path:
        """Resolved registry directory (override or paths.registry_dir())."""
        if self._registry_dir_override is not None:
            return self._registry_dir_override
        return paths.registry_dir()

    @property
    def db_path(self) -> Path:
        """Resolved SQLite database path for this instance."""
        if self._db_path_override is not None:
            return self._db_path_override
        if self._registry_dir_override is not None:
            return self._registry_dir_override / _DB_FILENAME
        return paths.db_path()

    def _connect(self):
        return connect(self.db_path)

    def _ensure_migrated(self, conn: sqlite3.Connection) -> None:
        """Run the schema migrator, once per instance.

        ``migrate()`` is idempotent (it checks ``schema_migrations``), so the
        per-instance ``self._migrated`` guard is purely an optimisation.
        """
        if self._migrated:
            return
        migrate(conn)
        self._migrated = True

    # ── row/model mapping ────────────────────────────────────────────────

    def _row_to_model(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Model:
        # ORDER BY rowid (insertion order), not `backend` alphabetically —
        # Model.backends is an ordered list (e.g. a preference order like
        # ["vulkan", "rocm", "cpu"]) and losslessness means preserving
        # that order, not just the set of values.
        backend_rows = conn.execute(
            "SELECT backend FROM model_backend WHERE model_id = ? ORDER BY rowid",
            (row["id"],),
        ).fetchall()
        return repository.row_to_model(row, backends=[r["backend"] for r in backend_rows])

    # ── public reads ──────────────────────────────────────────────────────

    def list(self) -> list[Model]:
        """Return all registered models, sorted by id."""
        with self._connect() as conn:
            self._ensure_migrated(conn)
            rows = conn.execute("SELECT * FROM model ORDER BY id").fetchall()
            return [self._row_to_model(conn, row) for row in rows]

    def created_times(self) -> dict[str, int]:
        """Stored ``created_at`` per model id, as unix seconds.

        A row whose stored time is missing or unparseable is left out, so the
        caller can tell "unknown" from a real time.
        """
        from datetime import UTC, datetime

        out: dict[str, int] = {}
        with self._connect() as conn:
            self._ensure_migrated(conn)
            for row in conn.execute("SELECT id, created_at FROM model"):
                raw = row["created_at"]
                if not raw:
                    continue
                try:
                    stamp = datetime.fromisoformat(str(raw))
                except ValueError:
                    continue
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=UTC)
                out[row["id"]] = int(stamp.timestamp())
        return out

    def get(self, model_id: str) -> Model:
        """Return a single model by id.

        Raises:
            ModelNotFound: If the model is not in the registry.
        """
        with self._connect() as conn:
            self._ensure_migrated(conn)
            row = conn.execute("SELECT * FROM model WHERE id = ?", (model_id,)).fetchone()
            if row is None:
                raise ModelNotFound(
                    f"model {model_id!r} not in registry",
                    details={"model_id": model_id},
                )
            return self._row_to_model(conn, row)

    def has(self, model_id: str) -> bool:
        """Return True if ``model_id`` is registered."""
        with self._connect() as conn:
            self._ensure_migrated(conn)
            row = conn.execute("SELECT 1 FROM model WHERE id = ? LIMIT 1", (model_id,)).fetchone()
            return row is not None

    # ── public writes ─────────────────────────────────────────────────────

    def _notify_change(self) -> None:
        """Invoke the post-mutation hook, if any. Best-effort: a raising
        hook is logged and swallowed."""
        cb = self.on_change
        if cb is None:
            return
        try:
            cb()
        except Exception:
            log.warning("registry.on_change_failed", exc_info=True)

    def add(self, model: Model) -> None:
        """Add a new model to the registry.

        Raises:
            ModelAlreadyExists: If the model id is already present.
        """
        with self._connect() as conn:
            self._ensure_migrated(conn)
            with tx(conn):
                row = repository.model_to_row(model)
                columns = ", ".join(row)
                placeholders = ", ".join("?" for _ in row)
                try:
                    conn.execute(
                        f"INSERT INTO model ({columns}) VALUES ({placeholders})",
                        list(row.values()),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ModelAlreadyExists(
                        f"model {model.id!r} already in registry",
                        details={"model_id": model.id},
                    ) from exc
                conn.executemany(
                    "INSERT INTO model_backend (model_id, backend) VALUES (?, ?)",
                    [(model.id, backend) for backend in model.backends],
                )
        self._notify_change()

    def remove(self, model_id: str) -> bool:
        """Remove a model from the registry.

        Returns:
            ``True`` if the model was present and removed, ``False`` if absent.

        ``model_file``/``model_backend`` rows for this id are removed by
        ``ON DELETE CASCADE`` (``foreign_keys=ON`` is set on every
        connection — see :func:`hal0.db.connection.connect`).
        """
        with self._connect() as conn:
            self._ensure_migrated(conn)
            with tx(conn):
                cur = conn.execute("DELETE FROM model WHERE id = ?", (model_id,))
                removed = cur.rowcount > 0
        if removed:
            self._notify_change()
        return removed

    def update(self, model_id: str, updates: dict[str, Any]) -> Model:
        """Partially update a model entry.

        ``updates`` is a flat field-level merge — see
        :func:`hal0.registry.store.merge_update`. The ``id`` field is never changeable through
        update (use remove + add).

        Raises:
            ModelNotFound: If the model is not in the registry.
            RegistryError: If ``updates`` produces an invalid Model.
        """
        if not isinstance(updates, dict):
            raise RegistryError(
                "updates must be a dict",
                details={"got": type(updates).__name__},
            )
        with self._connect() as conn:
            self._ensure_migrated(conn)
            with tx(conn):
                row = conn.execute("SELECT * FROM model WHERE id = ?", (model_id,)).fetchone()
                if row is None:
                    raise ModelNotFound(
                        f"model {model_id!r} not in registry",
                        details={"model_id": model_id},
                    )
                existing = self._row_to_model(conn, row)
                new_model = merge_update(existing, model_id, updates)

                new_row = repository.model_to_row(new_model, created_at=row["created_at"])
                assignments = ", ".join(f"{col} = ?" for col in new_row if col != "id")
                params: list[Any] = [v for k, v in new_row.items() if k != "id"]
                params.append(model_id)
                conn.execute(f"UPDATE model SET {assignments} WHERE id = ?", params)

                conn.execute("DELETE FROM model_backend WHERE model_id = ?", (model_id,))
                conn.executemany(
                    "INSERT INTO model_backend (model_id, backend) VALUES (?, ?)",
                    [(model_id, backend) for backend in new_model.backends],
                )
        self._notify_change()
        return new_model

    def file_records(self, model_id: str) -> list[dict[str, Any]]:
        """The per-file records a pull keeps for ``model_id`` (``dest``, ``size_bytes``, ``role``, …).

        Empty for a model registered from a file on disk, which has none.
        """
        with self._connect() as conn:
            self._ensure_migrated(conn)
            return [dict(r) for r in repository.list_model_files(conn, model_id)]

    def rebase_paths(
        self,
        moves: Sequence[tuple[str, str]],
        *,
        model_ids: set[str] | None = None,
        require_old_gone: bool = True,
    ) -> list[str]:
        """Re-point every registry path below a moved directory to where it now is (#4206).

        ``moves`` pairs a directory with the directory it was moved to. A path
        at or below an old directory is rewritten to the same place below the
        new one, and only when nothing is left at the old place and something
        is at the new one, so an entry that did not move keeps its path. Covers
        each model's ``path``, ``mmproj`` and ``draft``, a ``chat_template``
        given as a file path, the ``metadata["shards"]`` list, the per-file
        ``model_file`` records and the shared ``store_blob`` files, in one
        transaction. ``model_ids`` limits all of it to those models: their rows,
        their file records, and the blobs their file records name.
        ``require_old_gone=False`` re-points even while the old place still
        holds something: for entries a move just moved whole, whose old copy
        could not be removed. Returns the ids of the models whose paths
        changed.
        """
        pairs = _normalise_moves(moves)
        if not pairs:
            return []
        changed: list[str] = []
        with self._connect() as conn:
            self._ensure_migrated(conn)
            with tx(conn):
                for row in conn.execute("SELECT * FROM model ORDER BY id").fetchall():
                    if model_ids is not None and row["id"] not in model_ids:
                        continue
                    model = self._row_to_model(conn, row)
                    updates: dict[str, Any] = {}
                    for name in ("path", "mmproj", "draft", "chat_template"):
                        moved = _rebased(getattr(model, name, None), pairs, require_old_gone)
                        if moved is not None:
                            updates[name] = moved
                    shards = model.metadata.get("shards")
                    if isinstance(shards, list) and shards:
                        new_shards = [
                            (_rebased(s, pairs, require_old_gone) or s) if isinstance(s, str) else s
                            for s in shards
                        ]
                        if new_shards != shards:
                            updates["metadata"] = {**model.metadata, "shards": new_shards}
                    if updates:
                        new_model = merge_update(model, model.id, updates)
                        new_row = repository.model_to_row(new_model, created_at=row["created_at"])
                        assignments = ", ".join(f"{col} = ?" for col in new_row if col != "id")
                        params: list[Any] = [v for k, v in new_row.items() if k != "id"]
                        params.append(model.id)
                        conn.execute(f"UPDATE model SET {assignments} WHERE id = ?", params)
                        changed.append(model.id)
                for frow in conn.execute(
                    "SELECT model_id, rel, dest FROM model_file WHERE dest IS NOT NULL"
                ).fetchall():
                    if model_ids is not None and frow["model_id"] not in model_ids:
                        continue
                    moved = _rebased(frow["dest"], pairs, require_old_gone)
                    if moved is not None:
                        conn.execute(
                            "UPDATE model_file SET dest = ? WHERE model_id = ? AND rel = ?",
                            (moved, frow["model_id"], frow["rel"]),
                        )
                        if frow["model_id"] not in changed:
                            changed.append(frow["model_id"])
                own_blobs: set[str] | None = None
                if model_ids is not None:
                    own_blobs = set()
                    for model_id in model_ids:
                        own_blobs.update(
                            r["sha256"]
                            for r in conn.execute(
                                "SELECT sha256 FROM model_file WHERE model_id = ? "
                                "AND sha256 IS NOT NULL",
                                (model_id,),
                            ).fetchall()
                        )
                for brow in conn.execute("SELECT sha256, blob_path FROM store_blob").fetchall():
                    if own_blobs is not None and brow["sha256"] not in own_blobs:
                        continue
                    moved = _rebased(brow["blob_path"], pairs, require_old_gone)
                    if moved is not None:
                        conn.execute(
                            "UPDATE store_blob SET blob_path = ? WHERE sha256 = ?",
                            (moved, brow["sha256"]),
                        )
        if changed:
            self._notify_change()
        return sorted(changed)

    def route_for(self, model_id: str) -> str | None:
        """Return the upstream URL for a model, or ``None`` if not assigned.

        Wire format: ``metadata = {"upstream_url": "http://127.0.0.1:8081"}``.
        """
        try:
            model = self.get(model_id)
        except ModelNotFound:
            return None
        url = model.metadata.get("upstream_url")
        if isinstance(url, str) and url.strip():
            return url
        return None

    def reload(self) -> None:
        """No-op: SQLite has no cache to invalidate.

        Part of the §0.2 interface; callers invoke it defensively.
        """
        return None


def _normalise_moves(moves: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Each move as (old, new) absolute normalised paths, the old one also in its resolved form.

    A registry path may have been stored through a symlink or resolved, so
    both forms of the old directory are matched.
    """
    pairs: list[tuple[str, str]] = []
    for old, new in moves:
        if not old or not new or not os.path.isabs(old) or not os.path.isabs(new):
            continue
        target = os.path.normpath(new)
        for form in dict.fromkeys((os.path.normpath(old), os.path.realpath(old))):
            if form != target:
                pairs.append((form, target))
    return pairs


def _rebased(
    value: Any, pairs: Sequence[tuple[str, str]], require_old_gone: bool = True
) -> str | None:
    """``value`` re-pointed below the first move it falls under, or ``None``.

    ``None`` too when it falls under none, when something is still at the old
    place (a projector or drafter that did not move is never pointed at a
    same-named file elsewhere), or when nothing exists at the new place: a
    path is only ever pointed at a file that is there.
    """
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        return None
    path = os.path.normpath(value)
    for old, new in pairs:
        # The filesystem root is the one prefix that already ends in a separator.
        below = old if old.endswith(os.sep) else old + os.sep
        if path == old or path.startswith(below):
            if require_old_gone and os.path.lexists(path):
                return None
            rel = os.path.relpath(path, old)
            moved = new if rel == "." else os.path.join(new, rel)
            return moved if os.path.lexists(moved) else None
    return None


__all__ = ["SqliteModelRegistry"]
