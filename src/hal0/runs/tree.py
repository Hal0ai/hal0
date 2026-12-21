"""The run tree, stored in hal0's database."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from hal0.db.connection import connect, tx
from hal0.db.migrate import migrate

RunState = Literal[
    "queued", "queued-for-swap", "running", "waiting-approval", "done", "failed", "cancelled"
]
TERMINAL: frozenset[str] = frozenset({"done", "failed", "cancelled"})
TOKEN_PREFIX = "h0r_"
#: Events kept per run; older ones are dropped as new ones arrive.
EVENT_KEEP = 5000


@dataclass(frozen=True)
class Run:
    id: str
    parent_id: str | None
    root_id: str
    agent: str
    install_id: str | None
    project: str | None
    slot: str
    task: str
    writes: bool
    state: RunState
    started_at: datetime
    ended_at: datetime | None = None
    worktree: Path | None = None
    base: str | None = None
    plan_memory_id: str | None = None
    hermes_run_id: str | None = None
    session_id: str | None = None
    queue_reason: str | None = None

    @property
    def over(self) -> bool:
        return self.state in TERMINAL


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _run(row: sqlite3.Row) -> Run:
    ended = row["ended_at"]
    return Run(
        id=row["id"],
        parent_id=row["parent_id"],
        root_id=row["root_id"],
        agent=row["agent"],
        install_id=row["install_id"],
        project=row["project"],
        slot=row["slot"],
        task=row["task"],
        writes=bool(row["writes"]),
        state=row["state"],
        started_at=datetime.fromisoformat(row["started_at"]),
        ended_at=datetime.fromisoformat(ended) if ended else None,
        worktree=Path(row["worktree"]) if row["worktree"] else None,
        base=row["base"],
        plan_memory_id=row["plan_memory_id"],
        hermes_run_id=row["hermes_run_id"],
        session_id=row["session_id"],
        queue_reason=row["queue_reason"],
    )


class RunStore:
    """Every call reads the database: a run that ends stops its token at once."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = path
        with connect(self._path) as conn:
            migrate(conn)

    def create(
        self,
        *,
        agent: str,
        task: str,
        parent_id: str | None = None,
        install_id: str | None = None,
        project: str | None = None,
        slot: str = "",
        writes: bool = False,
        base: str | None = None,
        plan_memory_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[Run, str]:
        """Insert a run; returns it with its one-time ``h0r_`` token."""
        rid = run_id or uuid.uuid4().hex[:12]
        root = rid
        if parent_id is not None:
            parent = self.get(parent_id)
            if parent is None:
                raise KeyError(parent_id)
            root = parent.root_id
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        started = datetime.now(UTC)
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "INSERT INTO run (id, parent_id, root_id, agent, install_id, project, slot, task,"
                " writes, base, plan_memory_id, token_hash, started_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, parent_id, root, agent, install_id, project, slot, task, int(writes),
                 base, plan_memory_id, hash_token(token), started.isoformat()),
            )  # fmt: skip
        run = self.get(rid)
        assert run is not None
        return run, token

    def get(self, run_id: str) -> Run | None:
        with connect(self._path) as conn:
            row = conn.execute("SELECT * FROM run WHERE id=?", (run_id,)).fetchone()
        return _run(row) if row else None

    def by_token(self, token: str) -> Run | None:
        with connect(self._path) as conn:
            row = conn.execute(
                "SELECT * FROM run WHERE token_hash=?", (hash_token(token),)
            ).fetchone()
        return _run(row) if row else None

    def children(self, run_id: str) -> list[Run]:
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT * FROM run WHERE parent_id=? ORDER BY started_at, id", (run_id,)
            ).fetchall()
        return [_run(r) for r in rows]

    def descendants(self, run_id: str) -> list[Run]:
        """Everything under ``run_id``, shallowest first."""
        out: list[Run] = []
        frontier = [run_id]
        while frontier:
            level = [c for rid in frontier for c in self.children(rid)]
            out.extend(level)
            frontier = [c.id for c in level]
        return out

    def depth(self, run_id: str) -> int:
        """0 for a root run, 1 for its child."""
        depth, run = 0, self.get(run_id)
        while run is not None and run.parent_id is not None:
            depth += 1
            run = self.get(run.parent_id)
        return depth

    def list_for(self, agent: str, *, limit: int = 50) -> list[Run]:
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT * FROM run WHERE agent=? ORDER BY started_at DESC, id LIMIT ?",
                (agent, limit),
            ).fetchall()
        return [_run(r) for r in rows]

    def list_filtered(
        self,
        *,
        agent: str | None = None,
        install_id: str | None = None,
        run_id: str | None = None,
        state: str | None = None,
        by_agent: str | None = None,
        project: str | None = None,
        limit: int = 100,
    ) -> list[Run]:
        """Newest first. ``agent``/``install_id``/``run_id`` narrow to what that caller owns
        (its agent, its install, or the run and its tree); with none of them every run
        matches. ``state``/``by_agent``/``project`` are plain filters. The limit applies last."""
        owner: list[str] = []
        args: list[Any] = []
        for col, val in (("agent", agent), ("install_id", install_id), ("id", run_id)):
            if val is not None:
                owner.append(f"{col}=?")
                args.append(val)
        if run_id is not None:
            owner.append("root_id=?")
            args.append(run_id)
        where = [f"({' OR '.join(owner)})"] if owner else []
        for col, val in (("state", state), ("agent", by_agent), ("project", project)):
            if val is not None:
                where.append(f"{col}=?")
                args.append(val)
        sql = "SELECT * FROM run"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with connect(self._path) as conn:
            rows = conn.execute(
                sql + " ORDER BY started_at DESC, id LIMIT ?", (*args, limit)
            ).fetchall()
        return [_run(r) for r in rows]

    # -- event history ---------------------------------------------------------

    def add_event(self, run_id: str, type_: str, data: str) -> int:
        """Append one event; returns its ``seq``. Keeps the newest ``EVENT_KEEP`` per run."""
        with connect(self._path) as conn, tx(conn):
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM run_event WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO run_event (run_id, seq, type, data, at) VALUES (?,?,?,?,?)",
                (run_id, seq, type_, data, datetime.now(UTC).isoformat()),
            )
            conn.execute(
                "DELETE FROM run_event WHERE run_id=? AND seq<=?", (run_id, seq - EVENT_KEEP)
            )
        return int(seq)

    def events_after(
        self, run_id: str, seq: int, *, limit: int = 500
    ) -> list[tuple[int, str, str]]:
        """``(seq, type, data)`` rows with ``seq`` greater than the given one, oldest first."""
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT seq, type, data FROM run_event WHERE run_id=? AND seq>? ORDER BY seq"
                " LIMIT ?",
                (run_id, seq, limit),
            ).fetchall()
        return [(r["seq"], r["type"], r["data"]) for r in rows]

    def last_event(self, run_id: str) -> tuple[int, str, str] | None:
        """``(seq, type, data)`` of the newest stored event, or None."""
        with connect(self._path) as conn:
            row = conn.execute(
                "SELECT seq, type, data FROM run_event WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return (row["seq"], row["type"], row["data"]) if row else None

    def pending_question(self, run_id: str) -> dict[str, Any] | None:
        """The run's open question, derived from its events; None when there is none.

        Open means the newest ``question.request`` has no ``question.answered`` after it.
        Returns the stored request data plus its ``seq``.
        """
        with connect(self._path) as conn:
            asked = conn.execute(
                "SELECT seq, data FROM run_event WHERE run_id=? AND type='question.request'"
                " ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if asked is None:
                return None
            closed = conn.execute(
                "SELECT 1 FROM run_event WHERE run_id=? AND type='question.answered' AND seq>?"
                " LIMIT 1",
                (run_id, asked["seq"]),
            ).fetchone()
        if closed is not None:
            return None
        try:
            data = json.loads(asked["data"])
        except ValueError:
            return None
        return {**data, "seq": asked["seq"]} if isinstance(data, dict) else None

    def live(self) -> list[Run]:
        """Runs that are not over and that Hermes has been given."""
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT * FROM run WHERE hermes_run_id IS NOT NULL"
                " AND state NOT IN ('done','failed','cancelled')"
            ).fetchall()
        return [_run(r) for r in rows]

    def active_on_slots(
        self, slots: Sequence[str], *, exclude_run_id: str | None = None
    ) -> list[Run]:
        """Running runs on any of ``slots``, oldest first.

        Excludes ``waiting-approval`` runs, which are paused on an operator decision
        rather than holding an in-flight inference request.
        """
        unique = list(dict.fromkeys(s for s in slots if s))
        if not unique:
            return []
        marks = ",".join("?" for _ in unique)
        sql = f"SELECT * FROM run WHERE slot IN ({marks}) AND state = 'running'"
        args: list[Any] = list(unique)
        if exclude_run_id is not None:
            sql += " AND id != ?"
            args.append(exclude_run_id)
        sql += " ORDER BY started_at ASC, id ASC"
        with connect(self._path) as conn:
            rows = conn.execute(sql, args).fetchall()
        return [_run(r) for r in rows]

    # -- merge state -----------------------------------------------------------

    def set_merge(self, run_id: str, view: dict[str, Any]) -> None:
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "INSERT INTO run_merge (run_id, view, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(run_id) DO UPDATE SET view=excluded.view,"
                " updated_at=excluded.updated_at",
                (run_id, json.dumps(view), datetime.now(UTC).isoformat()),
            )

    def get_merge(self, run_id: str) -> dict[str, Any] | None:
        with connect(self._path) as conn:
            row = conn.execute("SELECT view FROM run_merge WHERE run_id=?", (run_id,)).fetchone()
        return json.loads(row["view"]) if row else None

    def set_state(self, run_id: str, state: RunState, *, queue_reason: str | None = None) -> Run:
        """Change state. A run that is over stays over; ending it kills its token."""
        ended = datetime.now(UTC).isoformat() if state in TERMINAL else None
        reason = queue_reason if state in ("queued", "queued-for-swap") else None
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "UPDATE run SET state=?, ended_at=COALESCE(ended_at, ?), queue_reason=?"
                " WHERE id=? AND state NOT IN ('done','failed','cancelled')",
                (state, ended, reason, run_id),
            )
        run = self.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    def attach(
        self,
        run_id: str,
        *,
        hermes_run_id: str | None = None,
        worktree: Path | None = None,
        base: str | None = None,
        session_id: str | None = None,
    ) -> None:
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "UPDATE run SET hermes_run_id=COALESCE(?, hermes_run_id),"
                " worktree=COALESCE(?, worktree), base=COALESCE(base, ?),"
                " session_id=COALESCE(?, session_id) WHERE id=?",
                (hermes_run_id, str(worktree) if worktree else None, base, session_id, run_id),
            )


def run_view(r: Run) -> dict[str, Any]:
    """The JSON a run has on the wire: in the routes and in ``run.state`` events."""
    view: dict[str, Any] = {
        "id": r.id,
        "parent_id": r.parent_id,
        "root_id": r.root_id,
        "agent": r.agent,
        "project": r.project,
        "slot": r.slot,
        "task": r.task,
        "writes": r.writes,
        "state": r.state,
        "started_at": r.started_at.isoformat(),
        "ended_at": r.ended_at.isoformat() if r.ended_at else None,
        "session_id": r.session_id,
    }
    if r.queue_reason is not None:
        view["queue_reason"] = r.queue_reason
    return view
