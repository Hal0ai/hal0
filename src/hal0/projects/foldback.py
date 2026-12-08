"""Fold a child run's branch into its run branch, mechanically.

This module only merges and reports. On a conflict it aborts, leaves the run
branch untouched and names the files; the caller starts a coder run to resolve.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass

from hal0.projects.registry import Project, git
from hal0.projects.registry import names as _names
from hal0.projects.worktrees import child_branch, run_branch, worktree_path


@dataclass(frozen=True)
class Clean:
    sha: str


@dataclass(frozen=True)
class Conflict:
    files: list[str]
    ours: str
    theirs: str


FoldResult = Clean | Conflict


def fold_child(project: Project, run_id: str, child_run_id: str) -> FoldResult:
    """Merge ``child_run_id``'s branch into ``hal0/run-<run_id>``."""
    ours, theirs = run_branch(run_id), child_branch(run_id, child_run_id)
    scratch = worktree_path(project, f"_fold-{run_id}")
    scratch.parent.mkdir(parents=True, exist_ok=True)
    git(project.path, "worktree", "add", "--detach", str(scratch), ours)
    try:
        merged = git(
            scratch, "merge", "--no-ff", "-m", f"fold {child_run_id} into run {run_id}", theirs,
            check=False,
        )  # fmt: skip
        if merged.returncode != 0:
            files = _names(git(scratch, "diff", "--name-only", "-z", "--diff-filter=U").stdout)
            git(scratch, "merge", "--abort", check=False)
            if not files:
                raise RuntimeError(f"fold failed: {merged.stderr.strip() or merged.stdout.strip()}")
            return Conflict(files=sorted(files), ours=ours, theirs=theirs)
        sha = git(scratch, "rev-parse", "HEAD").stdout.strip()
        git(project.path, "update-ref", f"refs/heads/{ours}", sha)
        return Clean(sha=sha)
    finally:
        git(project.path, "worktree", "remove", "--force", str(scratch), check=False)
        shutil.rmtree(scratch, ignore_errors=True)
        git(project.path, "worktree", "prune")
