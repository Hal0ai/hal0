"""Agent and install records over the hal0 SQLite database.

An *agent* is a named set of grants. An *install* is one key for one place the
agent runs; every install of an agent shares the agent's grants (no per-key
narrowing). Keys are high-entropy random strings, so a plain SHA-256 is enough
and the raw key is never stored: ``add_install`` and ``rotate_install`` return
it once.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from hal0.db.connection import connect, tx
from hal0.db.migrate import migrate

AgentKind = Literal["hermes-profile", "claude-code", "codex", "oh-my-pi", "generic-mcp"]
AGENT_KINDS: frozenset[str] = frozenset(
    {"hermes-profile", "claude-code", "codex", "oh-my-pi", "generic-mcp"}
)

KEY_PREFIX = "h0k_"
MODEL_KEY_PREFIX = "h0m_"
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
#: Words other records use for "who asked" or "whose memory" when it is not an
#: agent. A NEW agent cannot take one, so a name never stands in for a caller
#: kind or for a namespace memory treats specially: ``shared`` is the shared
#: bank and document owner, ``unresolved`` the placeholder project, ``anonymous``
#: and ``unknown`` the identity of a caller with none, ``admin`` the operator's
#: own credential. ``hermes`` stays allowed: it is the default agent's name.
RESERVED_AGENT_NAMES: frozenset[str] = frozenset(
    {"operator", "unknown", "admin", "anonymous", "shared", "unresolved"}
)
#: Names starting with one of these are hal0's own (``hal0``, ``hal0-cli``) or a
#: Hermes profile's namespace (``hermes__<profile>``).
RESERVED_AGENT_PREFIXES: tuple[str, ...] = ("hal0", "hermes__")
_SHARED_LEVELS = ("none", "read", "write")


@dataclass(frozen=True)
class Grants:
    slots: tuple[str, ...] = ()
    default_slot: str = ""
    shared: Literal["none", "read", "write"] = "none"
    private_read: bool = False
    private_write: bool = False
    tools: tuple[str, ...] = ()
    may_run: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.shared not in _SHARED_LEVELS:
            raise ValueError(f"shared must be one of {_SHARED_LEVELS}, got {self.shared!r}")

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> Grants:
        known = {
            "slots", "default_slot", "shared", "private_read", "private_write",
            "tools", "may_run",
        }  # fmt: skip
        extra = set(data) - known
        if extra:
            raise ValueError(f"unknown grant fields: {sorted(extra)}")
        kwargs: dict[str, object] = dict(data)
        for key in ("slots", "tools", "may_run"):
            if key in kwargs:
                kwargs[key] = tuple(kwargs[key])  # type: ignore[arg-type]
        return cls(**kwargs)  # type: ignore[arg-type]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class Agent:
    name: str
    kind: AgentKind
    grants: Grants
    created_at: datetime


@dataclass(frozen=True)
class Install:
    id: str
    agent: str
    label: str
    key_hash: str
    model_key_hash: str | None
    created_at: datetime
    last_seen: datetime | None
    revoked_at: datetime | None
    memory_mode: Literal["hooks", "tools-only"]


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def is_reserved_agent_name(name: str) -> bool:
    """True when ``name`` is one no new agent may take. Loading a stored agent
    never asks: an agent made before a name was reserved keeps working."""
    return name in RESERVED_AGENT_NAMES or name.startswith(RESERVED_AGENT_PREFIXES)


def _agent(row: sqlite3.Row) -> Agent:
    return Agent(
        name=row["name"],
        kind=row["kind"],
        grants=Grants.from_dict(json.loads(row["grants"])),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def _install(row: sqlite3.Row) -> Install:
    return Install(
        id=row["id"],
        agent=row["agent"],
        label=row["label"],
        key_hash=row["key_hash"],
        model_key_hash=row["model_key_hash"],
        created_at=datetime.fromisoformat(row["created_at"]),
        last_seen=_dt(row["last_seen"]),
        revoked_at=_dt(row["revoked_at"]),
        memory_mode=row["memory_mode"],
    )


def _new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


class IdentityStore:
    """Agents and installs. Every call reads the database: nothing is cached,
    so a revoke takes effect on the very next request."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = path
        with connect(self._path) as conn:
            migrate(conn)

    # -- agents ---------------------------------------------------------

    def create_agent(self, name: str, kind: AgentKind, grants: Grants) -> Agent:
        if not _NAME_RE.match(name):
            raise ValueError(f"agent name must match {_NAME_RE.pattern}: {name!r}")
        if is_reserved_agent_name(name):
            raise ValueError(f"agent name {name!r} is reserved")
        if kind not in AGENT_KINDS:
            raise ValueError(f"unknown agent kind: {kind!r}")
        created = _now()
        with connect(self._path) as conn, tx(conn):
            try:
                conn.execute(
                    "INSERT INTO identity_agent (name, kind, grants, created_at) VALUES (?,?,?,?)",
                    (name, kind, json.dumps(grants.to_dict()), created.isoformat()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"agent already exists: {name}") from exc
        return Agent(name, kind, grants, created)

    def get_agent(self, name: str) -> Agent | None:
        with connect(self._path) as conn:
            row = conn.execute("SELECT * FROM identity_agent WHERE name = ?", (name,)).fetchone()
        return _agent(row) if row else None

    def list_agents(self) -> list[Agent]:
        with connect(self._path) as conn:
            rows = conn.execute("SELECT * FROM identity_agent ORDER BY name").fetchall()
        return [_agent(r) for r in rows]

    def delete_agent(self, name: str) -> bool:
        """Remove an agent and its installs. ``False`` when there was no such agent."""
        with connect(self._path) as conn, tx(conn):
            conn.execute("DELETE FROM identity_install WHERE agent = ?", (name,))
            cur = conn.execute("DELETE FROM identity_agent WHERE name = ?", (name,))
        return cur.rowcount > 0

    def update_grants(self, name: str, grants: Grants) -> Agent:
        with connect(self._path) as conn, tx(conn):
            cur = conn.execute(
                "UPDATE identity_agent SET grants = ? WHERE name = ?",
                (json.dumps(grants.to_dict()), name),
            )
            if cur.rowcount == 0:
                raise KeyError(name)
        agent = self.get_agent(name)
        assert agent is not None
        return agent

    # -- installs -------------------------------------------------------

    def add_install(
        self,
        agent: str,
        label: str,
        memory_mode: Literal["hooks", "tools-only"] = "hooks",
    ) -> tuple[Install, str]:
        """Create an install. Returns it with the raw key, which is not kept."""
        label = label.strip()
        if not label or len(label) > 64:
            raise ValueError("label must be 1 to 64 characters")
        if memory_mode not in ("hooks", "tools-only"):
            raise ValueError(f"unknown memory mode: {memory_mode!r}")
        if self.get_agent(agent) is None:
            raise KeyError(agent)
        raw = _new_key()
        install_id = uuid.uuid4().hex
        created = _now()
        with connect(self._path) as conn, tx(conn):
            try:
                conn.execute(
                    "INSERT INTO identity_install "
                    "(id, agent, label, key_hash, created_at, memory_mode) VALUES (?,?,?,?,?,?)",
                    (install_id, agent, label, hash_key(raw), created.isoformat(), memory_mode),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"install label already in use for {agent}: {label}") from exc
        install = Install(
            install_id, agent, label, hash_key(raw), None, created, None, None, memory_mode
        )
        return install, raw

    def get_install(self, install_id: str) -> Install | None:
        with connect(self._path) as conn:
            row = conn.execute(
                "SELECT * FROM identity_install WHERE id = ?", (install_id,)
            ).fetchone()
        return _install(row) if row else None

    def list_installs(self, agent: str) -> list[Install]:
        with connect(self._path) as conn:
            rows = conn.execute(
                "SELECT * FROM identity_install WHERE agent = ? ORDER BY created_at, id", (agent,)
            ).fetchall()
        return [_install(r) for r in rows]

    def find_install_by_key(self, raw: str) -> Install | None:
        """The install a raw key belongs to, revoked or not; ``None`` if unknown."""
        if not raw.startswith(KEY_PREFIX):
            return None
        with connect(self._path) as conn:
            row = conn.execute(
                "SELECT * FROM identity_install WHERE key_hash = ?", (hash_key(raw),)
            ).fetchone()
        return _install(row) if row else None

    def find_install_by_model_key(self, raw: str) -> Install | None:
        """The install a raw model key belongs to, revoked or not; ``None`` if unknown."""
        if not raw.startswith(MODEL_KEY_PREFIX):
            return None
        with connect(self._path) as conn:
            row = conn.execute(
                "SELECT * FROM identity_install WHERE model_key_hash = ?", (hash_key(raw),)
            ).fetchone()
        return _install(row) if row else None

    def revoke_install(self, install_id: str) -> None:
        with connect(self._path) as conn, tx(conn):
            cur = conn.execute(
                "UPDATE identity_install SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
                (_now().isoformat(), install_id),
            )
            if cur.rowcount == 0:
                raise KeyError(install_id)

    def rotate_install(self, install_id: str) -> str:
        """Replace an install's key. The old key stops working; returns the new one."""
        raw = _new_key()
        with connect(self._path) as conn, tx(conn):
            cur = conn.execute(
                "UPDATE identity_install SET key_hash = ? WHERE id = ? AND revoked_at IS NULL",
                (hash_key(raw), install_id),
            )
            if cur.rowcount == 0:
                if conn.execute(
                    "SELECT 1 FROM identity_install WHERE id = ?", (install_id,)
                ).fetchone():
                    raise ValueError("install is revoked")
                raise KeyError(install_id)
        return raw

    def mint_model_key(self, install_id: str) -> str:
        """Give an install a model key. Returns it once; only its hash is kept."""
        raw = MODEL_KEY_PREFIX + secrets.token_urlsafe(32)
        with connect(self._path) as conn, tx(conn):
            cur = conn.execute(
                "UPDATE identity_install SET model_key_hash = ? "
                "WHERE id = ? AND revoked_at IS NULL",
                (hash_key(raw), install_id),
            )
            if cur.rowcount == 0:
                raise KeyError(install_id)
        return raw

    def touch(self, install_id: str) -> None:
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "UPDATE identity_install SET last_seen = ? WHERE id = ?",
                (_now().isoformat(), install_id),
            )
