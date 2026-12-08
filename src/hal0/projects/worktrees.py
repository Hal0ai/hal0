"""One git worktree per writing run, on its own branch.

A run opens ``hal0/run-<run_id>`` off a base; each child of that run gets
``hal0/child-<run_id>-<child_run_id>`` in its own worktree under the state
directory, so two concurrent writers never see each other's files. (Git cannot
hold ``hal0/run-<id>`` and ``hal0/run-<id>/<child>`` together: a ref cannot be
both a file and a directory.) Read-only runs use ``project.path`` and need no
worktree.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from hal0.config import paths
from hal0.projects.registry import Project, git


def run_branch(run_id: str) -> str:
    return f"hal0/run-{run_id}"


def child_branch(run_id: str, child_run_id: str) -> str:
    return f"hal0/child-{run_id}-{child_run_id}"


def worktree_path(project: Project, child_run_id: str) -> Path:
    return paths.var_lib() / "worktrees" / project.slug / child_run_id


def open_run_branch(project: Project, run_id: str, base: str) -> str:
    """Create ``hal0/run-<run_id>`` from ``base`` and return its name."""
    name = run_branch(run_id)
    git(project.path, "branch", name, base)
    git(project.path, "config", "--local", f"branch.{name}.hal0base", base)
    return name


def run_base(project: Project, run_id: str) -> str | None:
    """The branch the run was opened from, or ``None`` when unknown."""
    got = git(
        project.path, "config", "--local", "--get", f"branch.{run_branch(run_id)}.hal0base",
        check=False,
    )  # fmt: skip
    return got.stdout.strip() or None


def add_child_worktree(project: Project, run_id: str, child_run_id: str) -> Path:
    """Worktree for ``child_run_id`` on a branch off the run branch."""
    path = worktree_path(project, child_run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(
        project.path,
        "worktree",
        "add",
        "-b",
        child_branch(run_id, child_run_id),
        str(path),
        run_branch(run_id),
    )
    return path


def remove_child_worktree(project: Project, child_run_id: str) -> None:
    """Remove the worktree; its branch stays so the work can still be folded."""
    path = worktree_path(project, child_run_id)
    git(project.path, "worktree", "remove", "--force", str(path), check=False)
    shutil.rmtree(path, ignore_errors=True)
    git(project.path, "worktree", "prune")
