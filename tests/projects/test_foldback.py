from __future__ import annotations

from hal0.projects import Project
from hal0.projects.foldback import Clean, Conflict, fold_child
from hal0.projects.worktrees import add_child_worktree, open_run_branch
from tests.projects.conftest import commit_file, run_git


def test_non_overlapping_edits_fold_clean(project: Project) -> None:
    open_run_branch(project, "r", "main")
    one = add_child_worktree(project, "r", "c1")
    two = add_child_worktree(project, "r", "c2")
    commit_file(one, "b.txt", "b\n")
    commit_file(two, "c.txt", "c\n")
    first = fold_child(project, "r", "c1")
    second = fold_child(project, "r", "c2")
    assert isinstance(first, Clean) and isinstance(second, Clean)
    assert run_git(project.path, "rev-parse", "hal0/run-r") == second.sha
    files = run_git(project.path, "ls-tree", "-r", "--name-only", "hal0/run-r").split()
    assert {"a.txt", "b.txt", "c.txt"} <= set(files)


def test_same_line_conflict_leaves_run_branch_unchanged(project: Project) -> None:
    open_run_branch(project, "r", "main")
    one = add_child_worktree(project, "r", "c1")
    two = add_child_worktree(project, "r", "c2")
    commit_file(one, "a.txt", "one\nLEFT\nthree\n")
    commit_file(two, "a.txt", "one\nRIGHT\nthree\n")
    assert isinstance(fold_child(project, "r", "c1"), Clean)
    before = run_git(project.path, "rev-parse", "hal0/run-r")
    result = fold_child(project, "r", "c2")
    assert isinstance(result, Conflict)
    assert result.files == ["a.txt"]
    assert result.ours == "hal0/run-r"
    assert run_git(project.path, "rev-parse", "hal0/run-r") == before
    assert "_fold-" not in run_git(project.path, "worktree", "list")
