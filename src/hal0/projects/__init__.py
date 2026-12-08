"""2.0 projects: registered folders, run worktrees and the merge gate."""

from __future__ import annotations

from hal0.projects.registry import (
    DEFAULT_PROTECTED_PATHS,
    MergeMode,
    Project,
    ProjectStore,
)

__all__ = ["DEFAULT_PROTECTED_PATHS", "MergeMode", "Project", "ProjectStore"]
