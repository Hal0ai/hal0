"""The merge gate: how a run branch reaches the operator's branch.

Security boundary. Protected paths always escalate; only an operator call
(``operator_merge``/``undo_merge`` behind the operator-only routes) bypasses the
mode; every merge is preceded by a ``hal0/pre-merge/<run_id>`` tag and logged.
Only fast-forwards are applied, so a merge is exactly the reviewed run branch.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from hal0.projects.judge import Chat, judge
from hal0.projects.registry import Project, git, names
from hal0.projects.worktrees import run_branch, worktree_path

TestStatus = Literal["green", "red", "none"]
AuditSink = Callable[[str, str, str], Awaitable[Any]]  # (action, target, message)

PRE_MERGE_PREFIX = "hal0/pre-merge/"
TEST_TIMEOUT_S = 900


@dataclass(frozen=True)
class Merged:
    sha: str
    undo_tag: str
    mode: str


@dataclass(frozen=True)
class NeedsOperator:
    reason: str
    diff_stat: str
    tests: TestStatus


@dataclass(frozen=True)
class Denied:
    reason: str


MergeDecision = Merged | NeedsOperator | Denied


def store_sink(store: Any, actor: str = "hal0") -> AuditSink:
    """An :data:`AuditSink` that writes Activity rows through an ``AuditStore``."""

    async def sink(action: str, target: str, message: str) -> None:
        await store.record(
            kind="action", category="merge", action=action, target=target, actor=actor,
            outcome="ok", message=message,
        )  # fmt: skip

    return sink


def _glob_re(pattern: str) -> re.Pattern[str]:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def protected_hit(paths: list[str], patterns: tuple[str, ...]) -> str | None:
    compiled = [_glob_re(p) for p in patterns]
    for path in paths:
        if any(rx.match(path) for rx in compiled):
            return path
    return None


def _run_tests(project: Project, branch: str, run_id: str) -> TestStatus:
    if not project.test_command:
        return "none"
    scratch = worktree_path(project, f"_test-{run_id}")
    scratch.parent.mkdir(parents=True, exist_ok=True)
    git(project.path, "worktree", "add", "--detach", str(scratch), branch)
    try:
        try:
            done = subprocess.run(
                shlex.split(project.test_command), cwd=scratch, capture_output=True,
                stdin=subprocess.DEVNULL, timeout=TEST_TIMEOUT_S, check=False,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            return "red"
        return "green" if done.returncode == 0 else "red"
    finally:
        git(project.path, "worktree", "remove", "--force", str(scratch), check=False)
        shutil.rmtree(scratch, ignore_errors=True)
        git(project.path, "worktree", "prune")


def _advance(project: Project, branch: str, new: str, old: str, *, hard: bool = False) -> None:
    """Move ``branch`` from ``old`` to ``new`` (compare-and-swap)."""
    head = git(project.path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if head.returncode == 0 and head.stdout.strip() == branch:
        if git(project.path, "status", "--porcelain").stdout.strip():
            raise ValueError("the target checkout has uncommitted changes")
        if git(project.path, "rev-parse", "HEAD").stdout.strip() != old:
            raise ValueError("the target branch moved")
        if hard:
            git(project.path, "reset", "--hard", new)
        else:
            git(project.path, "merge", "--ff-only", new)
    else:
        git(project.path, "update-ref", f"refs/heads/{branch}", new, old)


def _tag_pre_merge(project: Project, run_id: str, target: str, old: str, merged: str) -> str:
    tag, n = f"{PRE_MERGE_PREFIX}{run_id}", 1
    while (
        git(
            project.path, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}", check=False
        ).returncode
        == 0
    ):
        n += 1
        tag = f"{PRE_MERGE_PREFIX}{run_id}-{n}"
    git(project.path, "tag", "-a", "-m", f"target {target} merged {merged}", tag, old)
    return tag


async def _merge(
    project: Project,
    run_id: str,
    target: str,
    mode: str,
    audit: AuditSink | None,
    *,
    tip: str | None = None,
    old: str | None = None,
) -> Merged:
    """Fast-forward ``target`` to the run branch. ``tip``/``old`` pin the reviewed shas."""
    branch = run_branch(run_id)
    now_old = git(project.path, "rev-parse", f"refs/heads/{target}").stdout.strip()
    now_tip = git(project.path, "rev-parse", f"refs/heads/{branch}^{{commit}}").stdout.strip()
    if tip is not None and now_tip != tip:
        raise ValueError("run branch moved since it was checked")
    if old is not None and now_old != old:
        raise ValueError("target branch moved since it was checked")
    if (
        git(project.path, "merge-base", "--is-ancestor", now_old, now_tip, check=False).returncode
        != 0
    ):
        raise ValueError("conflict")
    tag = _tag_pre_merge(project, run_id, target, now_old, now_tip)
    try:
        _advance(project, target, now_tip, now_old)
    except Exception:
        git(project.path, "tag", "-d", tag, check=False)
        raise
    if audit:
        await audit(f"merge.{mode}", f"{project.slug}:{run_id}", f"{branch} -> {target} ({tag})")
    return Merged(sha=now_tip, undo_tag=tag, mode=mode)


async def request_merge(
    project: Project,
    run_id: str,
    target: str,
    plan_memory_id: str | None,
    *,
    plan_text: str | None = None,
    chat: Chat | None = None,
    requesting_slot: str | None = None,
    audit: AuditSink | None = None,
) -> MergeDecision:
    """Decide, by the project's merge mode, whether the run branch reaches ``target``.

    ``plan_text`` is the plan memory's content (the caller reads it by
    ``plan_memory_id``); ``requesting_slot`` is the slot the requesting agent
    runs on, which may never judge its own work.
    """
    # Resolve both ends once; check, test, judge and merge exactly these shas.
    tip = git(
        project.path, "rev-parse", f"refs/heads/{run_branch(run_id)}^{{commit}}"
    ).stdout.strip()
    old = git(project.path, "rev-parse", f"refs/heads/{target}").stdout.strip()
    stat = git(project.path, "diff", "--stat", f"{old}...{tip}").stdout.strip()

    def escalate(reason: str, tests: TestStatus = "none") -> NeedsOperator:
        return NeedsOperator(reason, stat, tests)

    changed = names(git(project.path, "diff", "--name-only", "-z", f"{old}...{tip}").stdout)
    if (hit := protected_hit(changed, project.protected_paths)) is not None:
        return escalate(f"protected path: {hit}")
    if git(project.path, "merge-base", "--is-ancestor", old, tip, check=False).returncode != 0:
        return escalate("conflict")
    if project.merge_mode == "manual":
        return escalate("manual mode")
    tests = _run_tests(project, tip, run_id)
    if tests == "red":
        return escalate("tests red", tests)
    if tests == "none":
        return escalate("no test command", tests)
    mode = project.merge_mode
    if mode == "smart":
        slot = project.judge_slot
        if not slot or slot == requesting_slot or chat is None:
            return escalate("no judge slot", tests)
        diff = git(project.path, "diff", f"{old}...{tip}").stdout
        verdict = await judge(chat, slot, diff=diff, diff_stat=stat, plan=plan_text)
        if verdict == "DENY":
            return Denied("judge denied the merge")
        if verdict != "APPROVE":
            return escalate("judge escalated" if verdict else "judge reply unparseable", tests)
    try:
        return await _merge(project, run_id, target, mode, audit, tip=tip, old=old)
    except ValueError as exc:
        return escalate(str(exc), tests)


async def operator_merge(
    project: Project, run_id: str, target: str, *, audit: AuditSink | None = None
) -> Merged:
    """The operator's own decision to merge; callers must be operator-authenticated."""
    return await _merge(project, run_id, target, "manual", audit)


async def undo_merge(project: Project, undo_tag: str, *, audit: AuditSink | None = None) -> None:
    """Reset the merged target back to its pre-merge tag."""
    if not undo_tag.startswith(PRE_MERGE_PREFIX):
        raise ValueError("not a pre-merge tag")
    tag = f"refs/tags/{undo_tag}"
    message = git(
        project.path, "tag", "-l", "--format=%(contents:subject)", undo_tag
    ).stdout.strip()
    match = re.fullmatch(r"target (\S.*) merged ([0-9a-f]{40,64})", message)
    if match is None:
        raise ValueError("unknown undo tag")
    target, merged = match.group(1), match.group(2)
    pre = git(project.path, "rev-parse", f"{tag}^{{commit}}").stdout.strip()
    current = git(project.path, "rev-parse", f"refs/heads/{target}").stdout.strip()
    if current != merged:
        extra = git(
            project.path, "log", "--oneline", f"{merged}..{current}", check=False
        ).stdout.strip()
        raise ValueError(
            f"{target} no longer points at the merge; undoing would discard: {extra or '(diverged)'}"
        )
    _advance(project, target, pre, current, hard=True)
    if audit:
        await audit("merge.undo", f"{project.slug}:{undo_tag}", f"{target} reset to {undo_tag}")
