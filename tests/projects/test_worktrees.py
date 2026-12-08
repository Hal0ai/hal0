from __future__ import annotations

from hal0.projects import Project
from hal0.projects.worktrees import (
    add_child_worktree,
    open_run_branch,
    remove_child_worktree,
)
from tests.projects.conftest import run_git


def test_open_run_branch(project: Project) -> None:
    assert open_run_branch(project, "r1", "main") == "hal0/run-r1"
    assert run_git(project.path, "rev-parse", "hal0/run-r1") == run_git(
        project.path, "rev-parse", "main"
    )


def test_children_are_isolated(project: Project) -> None:
    open_run_branch(project, "r1", "main")
    one = add_child_worktree(project, "r1", "c1")
    two = add_child_worktree(project, "r1", "c2")
    assert one != two
    assert run_git(one, "branch", "--show-current") == "hal0/child-r1-c1"
    assert run_git(two, "branch", "--show-current") == "hal0/child-r1-c2"
    (one / "only-in-one.txt").write_text("x")
    assert not (two / "only-in-one.txt").exists()
    assert not (project.path / "only-in-one.txt").exists()


def test_remove_leaves_branch(project: Project) -> None:
    open_run_branch(project, "r1", "main")
    path = add_child_worktree(project, "r1", "c1")
    remove_child_worktree(project, "c1")
    assert not path.exists()
    assert run_git(project.path, "rev-parse", "--verify", "hal0/child-r1-c1")
