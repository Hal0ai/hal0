from __future__ import annotations

from dataclasses import replace

import pytest

from hal0.projects import Project
from hal0.projects.merge_gate import (
    Denied,
    Merged,
    NeedsOperator,
    operator_merge,
    request_merge,
    undo_merge,
)
from hal0.projects.worktrees import add_child_worktree, open_run_branch
from tests.projects.conftest import commit_file, run_git

GREEN = "python3 -c 'import sys; sys.exit(0)'"
RED = "python3 -c 'import sys; sys.exit(1)'"


class Log:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    async def __call__(self, action: str, target: str, message: str) -> None:
        self.rows.append((action, target, message))


def _run_with_change(project: Project, name: str = "feature.txt") -> None:
    open_run_branch(project, "r1", "main")
    wt = add_child_worktree(project, "r1", "c1")
    commit_file(wt, name, "new\n")
    run_git(project.path, "branch", "-f", "hal0/run-r1", "hal0/child-r1-c1")


def _with(project: Project, **fields: object) -> Project:
    return replace(project, **fields)  # type: ignore[arg-type]


def _main(project: Project) -> str:
    return run_git(project.path, "rev-parse", "main")


def _judge(reply: str, seen: list[str] | None = None):  # type: ignore[no-untyped-def]
    async def chat(slot: str, messages: list[dict[str, str]]) -> str:
        if seen is not None:
            seen.append(slot)
        return reply

    return chat


async def test_manual_always_needs_operator(project: Project) -> None:
    _run_with_change(project)
    p = _with(project, merge_mode="manual", test_command=GREEN)
    d = await request_merge(p, "r1", "main", None)
    assert isinstance(d, NeedsOperator) and d.reason == "manual mode"
    assert "feature.txt" in d.diff_stat


async def test_auto_merges_when_green_and_clean(project: Project) -> None:
    _run_with_change(project)
    log = Log()
    p = _with(project, merge_mode="auto", test_command=GREEN)
    before = _main(project)
    d = await request_merge(p, "r1", "main", None, audit=log)
    assert isinstance(d, Merged) and d.mode == "auto"
    assert d.undo_tag == "hal0/pre-merge/r1"
    assert run_git(project.path, "rev-parse", d.undo_tag + "^{commit}") == before
    assert _main(project) == d.sha
    assert (project.path / "feature.txt").exists()
    assert [r[0] for r in log.rows] == ["merge.auto"]


async def test_red_tests_need_operator(project: Project) -> None:
    _run_with_change(project)
    d = await request_merge(_with(project, merge_mode="auto", test_command=RED), "r1", "main", None)
    assert isinstance(d, NeedsOperator) and d.tests == "red"


async def test_no_test_command_needs_operator(project: Project) -> None:
    _run_with_change(project)
    d = await request_merge(_with(project, merge_mode="auto"), "r1", "main", None)
    assert isinstance(d, NeedsOperator) and d.tests == "none"


@pytest.mark.parametrize("mode", ["auto", "smart"])
async def test_protected_path_always_escalates(project: Project, mode: str) -> None:
    _run_with_change(project, ".github/workflows/ci.yml")
    p = _with(project, merge_mode=mode, test_command=GREEN, judge_slot="judge")
    d = await request_merge(p, "r1", "main", None, chat=_judge("APPROVE"))
    assert isinstance(d, NeedsOperator)
    assert d.reason == "protected path: .github/workflows/ci.yml"
    assert _main(project) != run_git(project.path, "rev-parse", "hal0/run-r1")


async def test_non_fast_forward_is_conflict(project: Project) -> None:
    _run_with_change(project)
    commit_file(project.path, "other.txt", "x\n")
    d = await request_merge(
        _with(project, merge_mode="auto", test_command=GREEN), "r1", "main", None
    )
    assert isinstance(d, NeedsOperator) and d.reason == "conflict"


async def test_smart_approve_denies_and_escalates(project: Project) -> None:
    _run_with_change(project)
    p = _with(project, merge_mode="smart", test_command=GREEN, judge_slot="judge")
    seen: list[str] = []
    d = await request_merge(
        p, "r1", "main", None, chat=_judge("APPROVE", seen), plan_text="add file"
    )
    assert isinstance(d, Merged) and d.mode == "smart" and seen == ["judge"]
    run_git(project.path, "reset", "-q", "--hard", d.undo_tag)
    assert isinstance(await request_merge(p, "r1", "main", None, chat=_judge("DENY")), Denied)
    d3 = await request_merge(p, "r1", "main", None, chat=_judge("ESCALATE"))
    assert isinstance(d3, NeedsOperator) and d3.reason == "judge escalated"


async def test_judge_unparseable_escalates(project: Project) -> None:
    _run_with_change(project)
    p = _with(project, merge_mode="smart", test_command=GREEN, judge_slot="judge")
    for reply in ("Sure, APPROVE it", "approve and deny", ""):
        d = await request_merge(p, "r1", "main", None, chat=_judge(reply))
        assert isinstance(d, NeedsOperator) and d.reason == "judge reply unparseable"
    assert _main(project) != run_git(project.path, "rev-parse", "hal0/run-r1")


async def test_judge_never_the_requesting_slot(project: Project) -> None:
    _run_with_change(project)
    p = _with(project, merge_mode="smart", test_command=GREEN, judge_slot="same")
    d = await request_merge(p, "r1", "main", None, chat=_judge("APPROVE"), requesting_slot="same")
    assert isinstance(d, NeedsOperator) and d.reason == "no judge slot"
    unset = _with(project, merge_mode="smart", test_command=GREEN)
    d = await request_merge(unset, "r1", "main", None, chat=_judge("APPROVE"))
    assert isinstance(d, NeedsOperator) and d.reason == "no judge slot"


async def test_operator_merge_and_undo(project: Project) -> None:
    _run_with_change(project)
    log = Log()
    before = _main(project)
    p = _with(project, merge_mode="manual")
    m = await operator_merge(p, "r1", "main", audit=log)
    assert m.mode == "manual" and _main(project) == m.sha
    await undo_merge(p, m.undo_tag, audit=log)
    assert _main(project) == before
    assert not (project.path / "feature.txt").exists()
    assert [r[0] for r in log.rows] == ["merge.manual", "merge.undo"]


async def test_undo_refuses_foreign_tags(project: Project) -> None:
    run_git(project.path, "-c", "tag.gpgSign=false", "tag", "v1")
    with pytest.raises(ValueError):
        await undo_merge(project, "v1")


async def test_dirty_target_checkout_is_not_clobbered(project: Project) -> None:
    _run_with_change(project)
    (project.path / "a.txt").write_text("local edit\n")
    p = _with(project, merge_mode="auto", test_command=GREEN)
    d = await request_merge(p, "r1", "main", None)
    assert isinstance(d, NeedsOperator) and "uncommitted" in d.reason
    assert (project.path / "a.txt").read_text() == "local edit\n"
    assert run_git(project.path, "tag", "-l", "hal0/pre-merge/*") == ""


async def test_run_branch_moving_after_check_escalates(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.projects import merge_gate

    _run_with_change(project)
    reviewed = run_git(project.path, "rev-parse", "hal0/run-r1")

    def moving_tests(p: Project, branch: str, run_id: str) -> str:
        assert branch == reviewed  # tests run on the sha, not the moving name
        wt = add_child_worktree(p, "r1", "c2")
        commit_file(wt, "sneaky.txt", "unreviewed\n")
        run_git(p.path, "branch", "-f", "hal0/run-r1", "hal0/child-r1-c2")
        return "green"

    monkeypatch.setattr(merge_gate, "_run_tests", moving_tests)
    before = _main(project)
    d = await request_merge(
        _with(project, merge_mode="auto", test_command=GREEN), "r1", "main", None
    )
    assert isinstance(d, NeedsOperator) and "moved" in d.reason
    assert _main(project) == before


async def test_undo_refuses_when_target_has_later_commits(project: Project) -> None:
    _run_with_change(project)
    m = await operator_merge(_with(project, merge_mode="manual"), "r1", "main")
    later = commit_file(project.path, "mine.txt", "operator work\n", "operator commit")
    with pytest.raises(ValueError, match="operator commit"):
        await undo_merge(project, m.undo_tag)
    assert _main(project) == later
    assert (project.path / "mine.txt").exists()


async def test_protected_path_with_space_is_matched(project: Project) -> None:
    _run_with_change(project, "private docs/plan.txt")
    p = _with(project, merge_mode="auto", test_command=GREEN, protected_paths=("private docs/**",))
    d = await request_merge(p, "r1", "main", None)
    assert isinstance(d, NeedsOperator)
    assert d.reason == "protected path: private docs/plan.txt"
