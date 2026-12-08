"""Project registry: a folder on the box, registered with its merge policy.

Extends the ADR-0069 section 6 project (name, folder, instructions) with the
merge gate's policy fields. There is one registry, this one.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from hal0.db.connection import connect, tx
from hal0.db.migrate import migrate
from hal0.project_slug import normalise_slug

MergeMode = Literal["manual", "smart", "auto"]
MERGE_MODES: frozenset[str] = frozenset({"manual", "smart", "auto"})

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    ".github/**",
    "**/.env*",
    "**/*credentials*",
    "**/package-lock.json",
    "**/uv.lock",
    "**/pnpm-lock.yaml",
    "**/yarn.lock",
)

_UPDATABLE = frozenset(
    {"merge_mode", "judge_slot", "protected_paths", "test_command", "network_lockdown"}
)
_REMOTE_NAME_RE = re.compile(r"([^/:]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class Project:
    slug: str
    path: Path
    merge_mode: MergeMode = "smart"
    judge_slot: str | None = None
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    test_command: str | None = None
    network_lockdown: bool = False


def git(path: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run git in ``path``; the one subprocess seam for this package."""
    return subprocess.run(
        ["git", "-C", str(path), "-c", "tag.gpgSign=false", "-c", "commit.gpgSign=false", *args],
        capture_output=True,
        text=True,
        check=check,
        stdin=subprocess.DEVNULL,
    )


def names(z_output: str) -> list[str]:
    """File names from ``git ... -z`` output (NUL-separated, never quoted)."""
    return [n for n in z_output.split("\0") if n]


def _slug_for(path: Path) -> str:
    remote = git(path, "remote", "get-url", "origin", check=False)
    if remote.returncode == 0:
        match = _REMOTE_NAME_RE.search(remote.stdout.strip())
        slug = normalise_slug(match.group(1)) if match else None
        if slug:
            return slug
    slug = normalise_slug(path.name)
    if not slug:
        raise ValueError(f"cannot derive a project slug from {path}")
    return slug


def _project(row: sqlite3.Row) -> Project:
    return Project(
        slug=row["slug"],
        path=Path(row["path"]),
        merge_mode=row["merge_mode"],
        judge_slot=row["judge_slot"],
        protected_paths=tuple(json.loads(row["protected_paths"])),
        test_command=row["test_command"],
        network_lockdown=bool(row["network_lockdown"]),
    )


class ProjectStore:
    """Registered projects. Every call reads the database."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = path
        with connect(self._path) as conn:
            migrate(conn)

    def register(self, path: Path | str) -> Project:
        folder = Path(path).resolve()
        top = git(folder, "rev-parse", "--show-toplevel", check=False)
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != folder:
            raise ValueError("not a git repository")
        project = Project(slug=_slug_for(folder), path=folder)
        created = datetime.now(UTC).isoformat()
        with connect(self._path) as conn, tx(conn):
            try:
                conn.execute(
                    "INSERT INTO project (slug, path, merge_mode, judge_slot, protected_paths,"
                    " test_command, network_lockdown, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        project.slug,
                        str(project.path),
                        project.merge_mode,
                        project.judge_slot,
                        json.dumps(list(project.protected_paths)),
                        project.test_command,
                        int(project.network_lockdown),
                        created,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"project already registered: {project.slug}") from exc
        return project

    def get(self, slug: str) -> Project | None:
        with connect(self._path) as conn:
            row = conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()
        return _project(row) if row else None

    def unregister(self, slug: str) -> bool:
        """Forget a project. The folder on disk is never touched; only the row goes.

        True when a project was registered under that slug. No other table holds a foreign key to
        it: a run keeps its project name as plain text.
        """
        with connect(self._path) as conn, tx(conn):
            gone = conn.execute("DELETE FROM project WHERE slug = ?", (slug,)).rowcount
        return gone > 0

    def list(self) -> list[Project]:
        with connect(self._path) as conn:
            rows = conn.execute("SELECT * FROM project ORDER BY slug").fetchall()
        return [_project(r) for r in rows]

    def update(self, slug: str, **fields: Any) -> Project:
        """Change policy fields. Operator-only: the route layer enforces it."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"cannot update: {', '.join(sorted(unknown))}")
        current = self.get(slug)
        if current is None:
            raise KeyError(slug)
        if "merge_mode" in fields and fields["merge_mode"] not in MERGE_MODES:
            raise ValueError(f"unknown merge mode: {fields['merge_mode']!r}")
        if "protected_paths" in fields:
            fields["protected_paths"] = tuple(fields["protected_paths"])
        updated = replace(current, **fields)
        with connect(self._path) as conn, tx(conn):
            conn.execute(
                "UPDATE project SET merge_mode=?, judge_slot=?, protected_paths=?,"
                " test_command=?, network_lockdown=? WHERE slug=?",
                (
                    updated.merge_mode,
                    updated.judge_slot,
                    json.dumps(list(updated.protected_paths)),
                    updated.test_command,
                    int(updated.network_lockdown),
                    slug,
                ),
            )
        return updated
