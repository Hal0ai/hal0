"""Delegated runs: start, steer, wait, stop, fold back."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hal0.errors import BadRequest, Forbidden, NotFound
from hal0.errors import Conflict as ConflictError
from hal0.identity.caller import Caller
from hal0.identity.records import Agent, IdentityStore
from hal0.projects import Project, ProjectStore
from hal0.projects.files import resolve_project_files
from hal0.projects.foldback import Clean, Conflict, FoldResult, fold_child
from hal0.projects.registry import git
from hal0.projects.worktrees import (
    add_child_worktree,
    open_run_branch,
    remove_child_worktree,
    run_branch,
)
from hal0.runs.scheduler import Now, Queued, QueuedForSwap, Scheduler
from hal0.runs.tree import TERMINAL, Run, RunState, RunStore

#: Root lead plus its children: a child may not delegate further.
MAX_DEPTH = 1
CODER = "coder"
#: The event types the UI reducer reads; anything else is refused at the door.
EVENT_TYPES = frozenset(
    {
        "text.delta", "tool.started", "tool.completed", "memory.recalled", "memory.saved",
        "memory.save_blocked", "approval.request", "approval.decided", "run.state",
        "image.generated", "merge.changed", "run.completed", "question.request",
        "question.answered",
    }
)  # fmt: skip
MAX_EVENT_BYTES = 16 * 1024


class Launcher(Protocol):
    """The agent runtime a run executes in (Hermes). Returns its own run id."""

    async def start(self, run: Run, cwd: Path | None) -> str: ...
    async def steer(self, run: Run, text: str) -> None: ...
    async def stop(self, run: Run) -> None: ...
    def session_id(self, run: Run) -> str | None: ...
    async def approval(self, run: Run, request_id: str, generation: int, choice: str) -> None: ...
    async def clarify(self, run: Run, request_id: str, generation: int, answer: str) -> None: ...


def owns_run(caller: Caller, run: Run) -> bool:
    """The run's own agent or its own run token: no lead, no install that only started it."""
    if caller.kind == "run":
        return caller.run_id == run.id
    return caller.kind == "agent" and caller.agent is not None and caller.agent.name == run.agent


class Follower(Protocol):
    def follow(self, run: Run) -> None: ...


class RunService:
    def __init__(
        self,
        runs: RunStore,
        identity: IdentityStore,
        projects: ProjectStore,
        scheduler: Scheduler,
        launcher: Launcher,
        *,
        fold: Callable[[Project, str, str], FoldResult] = fold_child,
    ) -> None:
        self.runs, self._identity, self._projects = runs, identity, projects
        self._sched, self._launcher, self._fold = scheduler, launcher, fold
        #: Set by whoever builds the service; it reads the started run's events back.
        self.follower: Follower | None = None
        self._answer_locks: dict[str, asyncio.Lock] = {}

    # -- who may touch a run -------------------------------------------------

    def owns(self, caller: Caller, run: Run, *, children: bool = True) -> bool:
        """The run's own agent, install or run token (and, optionally, its lead)."""
        if caller.kind == "operator":
            return True
        if caller.kind == "run":
            if caller.run_id == run.id:
                return True
            return children and caller.run_id is not None and run.root_id == caller.run_id
        agent, install = caller.agent, caller.install
        return bool(
            (agent and run.agent == agent.name) or (install and run.install_id == install.id)
        )

    def may_answer(self, caller: Caller, run: Run) -> bool:
        """Who answers a run's question: the operator, or the run's parent.

        The parent is the run token of ``parent_id``, or, for a top-level run, the
        install that started it. The run itself and unrelated agents may not.
        """
        if caller.kind == "operator":
            return True
        if caller.kind == "run":
            return run.parent_id is not None and caller.run_id == run.parent_id
        return bool(
            run.parent_id is None
            and caller.install is not None
            and run.install_id == caller.install.id
        )

    def pending_question(self, run: Run) -> dict[str, Any] | None:
        """``{text, asked_at}`` while a running run waits for an answer, else None."""
        if run.over:
            return None
        found = self.runs.pending_question(run.id)
        if found is None:
            return None
        return {"text": found.get("text", ""), "asked_at": found.get("asked_at")}

    def queue_reason(self, run: Run, caller: Caller | None = None) -> str | None:
        """Why ``run`` is waiting for a slot, scoped to runs ``caller`` may see."""
        if run.state == "queued":
            live = self._live_queue_reason(run, caller=caller)
            if live is not None:
                return live
            if caller is None or caller.kind == "operator":
                return run.queue_reason
            return f"the {run.slot} slot is busy" if run.slot else "waiting for a slot"
        if run.state == "queued-for-swap":
            if caller is not None and caller.kind != "operator":
                return self._swap_reason(run.slot, None)
            return run.queue_reason or self._swap_reason(run.slot, None)
        return None

    def _live_queue_reason(self, run: Run, *, caller: Caller | None = None) -> str | None:
        def may_name(target: Run) -> bool:
            return caller is None or self.owns(caller, target)

        busy = self._sched.busy_slots()
        if busy:
            slot_order = (
                [run.slot, *(s for s in busy if s != run.slot)]
                if run.slot and run.slot in busy
                else busy
            )
            active = self.runs.active_on_slots(slot_order, exclude_run_id=run.id)
            for slot in slot_order:
                on_slot = [r for r in active if r.slot == slot]
                if not on_slot:
                    continue
                if len(on_slot) == 1 and may_name(on_slot[0]):
                    holder = on_slot[0]
                    return f"the {slot} slot is busy with {holder.agent} ({holder.id})"
                return f"the {slot} slot is busy"
        prev_id = self._sched.ahead(run.slot, run.id)
        if prev_id is not None:
            prev = self.runs.get(prev_id)
            if prev is not None and not prev.over and may_name(prev):
                if busy:
                    return f"the {busy[0]} slot is busy; queued behind {prev.agent} ({prev.id})"
                return f"queued behind {prev.agent} ({prev.id})"
        if busy:
            return f"the {busy[0]} slot is busy"
        if run.slot:
            same_slot = self.runs.active_on_slots([run.slot], exclude_run_id=run.id)
            if len(same_slot) == 1 and may_name(same_slot[0]):
                holder = same_slot[0]
                return f"the {holder.slot} slot is busy with {holder.agent} ({holder.id})"
            if same_slot:
                return f"the {run.slot} slot is busy"
        return None

    @staticmethod
    def _swap_reason(slot: str, evict: str | None) -> str:
        if slot and evict:
            return f"the {slot} slot is swapping in (evicting {evict})"
        if slot:
            return f"the {slot} slot is switching its model"
        return "switching slot model"

    def get_owned(self, caller: Caller, run_id: str) -> Run:
        run = self.runs.get(run_id)
        if run is None or not self.owns(caller, run):
            raise NotFound(f"no such run: {run_id}", code="run.not_found")
        return run

    # -- start ---------------------------------------------------------------

    async def start(
        self,
        caller: Caller,
        agent: str,
        task: str,
        *,
        project: str | None = None,
        writes: bool = False,
        plan_memory_id: str | None = None,
        continues: str | None = None,
        slot: str | None = None,
        files: list[str] | None = None,
    ) -> Run:
        before = self._continued(caller, agent, continues)
        # may_run and the depth cap bind every agent caller, run tokens included.
        # The operator starts any agent: the dashboard's chat is the operator's run.
        if caller.kind != "operator" and (
            caller.agent is None or agent not in caller.agent.grants.may_run
        ):
            raise Forbidden(f"not allowed to run {agent}", {"agent": agent}, code="grant.may_run")
        parent: Run | None = None
        if caller.kind == "run":
            parent = self.runs.get(caller.run_id or "")
            if parent is None or parent.over:
                raise Forbidden("this run is over", code="auth.forbidden")
            if self.runs.depth(parent.id) >= MAX_DEPTH:
                raise Forbidden("a child run cannot start runs", code="run.depth")
        target = self._identity.get_agent(agent)
        if target is None:
            raise NotFound(f"no such agent: {agent}", code="agent.not_found")
        chosen = self._slot(target, slot)
        proj = self._project(project, parent, writes)
        if files:
            if proj is None:
                raise BadRequest("files need a project", code="run.files_project")
            names = resolve_project_files(proj.path, files)
            task = task + "\n\nFiles:\n" + "\n".join(f"- {n}" for n in names)
        run, _token = self.runs.create(
            agent=agent,
            task=task,
            parent_id=parent.id if parent else None,
            install_id=caller.install.id if caller.install else None,
            project=proj.slug if proj else None,
            slot=chosen,
            writes=writes,
            plan_memory_id=plan_memory_id or (parent.plan_memory_id if parent else None),
        )
        if before is not None and before.session_id:
            # The same Hermes conversation: the new run is started under the earlier run's key.
            self.runs.attach(run.id, session_id=before.session_id)
            run = self.runs.get(run.id) or run
        try:
            cwd = self._prepare_worktree(run, proj, parent)
        except Exception:
            self.runs.set_state(run.id, "failed")
            raise
        return await self._admit_and_start(run, cwd, caller=caller)

    @staticmethod
    def _slot(target: Agent, slot: str | None) -> str:
        """The slot a run uses: the agent's default, or one of the slots it is granted."""
        default = target.grants.default_slot or ""
        if slot is None or slot == default:
            return default
        if slot not in target.grants.slots:
            raise BadRequest(
                f"{target.name} is not granted slot {slot}", code="run.slot_not_granted"
            )
        return slot

    def _continued(self, caller: Caller, agent: str, run_id: str | None) -> Run | None:
        """The finished root run of the same agent that a follow-up message continues."""
        if run_id is None:
            return None
        if caller.kind != "operator":
            raise Forbidden("only the operator continues a run", code="run.continues_forbidden")
        before = self.runs.get(run_id)
        if before is None:
            raise NotFound(f"no such run: {run_id}", code="run.continues_not_found")
        if before.parent_id is not None:
            raise BadRequest("a child run cannot be continued", code="run.continues_child")
        if not before.over:
            raise BadRequest("that run is not over yet", code="run.continues_live")
        if before.agent != agent:
            raise BadRequest("that run belongs to another agent", code="run.continues_agent")
        return before

    def _project(self, slug: str | None, parent: Run | None, writes: bool) -> Project | None:
        if parent is not None and writes:
            if not parent.writes or parent.project is None:
                raise BadRequest("a writing child needs a writing parent", code="run.no_worktree")
            if slug not in (None, parent.project):
                raise BadRequest("a child works in its parent's project", code="run.project")
            slug = parent.project
        if slug is None:
            if writes:
                raise BadRequest("a writing run names a project", code="run.project_required")
            return None
        project = self._projects.get(slug)
        if project is None:
            raise NotFound(f"no such project: {slug}", code="project.not_found")
        return project

    def _prepare_worktree(
        self, run: Run, project: Project | None, parent: Run | None
    ) -> Path | None:
        if not run.writes or project is None:
            return project.path if project else None
        if parent is None:
            head = git(project.path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
            base = head.stdout.strip()
            if not base:
                raise BadRequest("the project has no checked-out branch", code="run.no_base")
            open_run_branch(project, run.id, base)
            self.runs.attach(run.id, base=base)
            return project.path
        path = add_child_worktree(project, parent.id, run.id)
        self.runs.attach(run.id, worktree=path, base=run_branch(parent.id))
        return path

    async def _admit_and_start(
        self, run: Run, cwd: Path | None, *, caller: Caller | None = None
    ) -> Run:
        admission = self._sched.admit(run.slot)
        if isinstance(admission, Now):
            return await self._launch(run, cwd)
        if isinstance(admission, QueuedForSwap):
            evict = admission.evict if caller is None or caller.kind == "operator" else None
            self.runs.set_state(
                run.id,
                "queued-for-swap",
                queue_reason=self._swap_reason(run.slot, evict),
            )
            return await self._launch(run, cwd)
        assert isinstance(admission, Queued)
        self._sched.enqueue(run.slot, run.id)
        reason = self._live_queue_reason(run, caller=caller) or admission.reason
        return self.runs.set_state(run.id, "queued", queue_reason=reason)

    async def _launch(self, run: Run, cwd: Path | None) -> Run:
        try:
            hermes_id = await self._launcher.start(run, cwd)
        except Exception:
            self.runs.set_state(run.id, "failed")
            raise
        self.runs.attach(run.id, hermes_run_id=hermes_id, session_id=self._launcher.session_id(run))
        running = self.runs.set_state(run.id, "running")
        if self.follower is not None:
            self.follower.follow(running)
        return running

    async def drain(self, slot: str) -> None:
        """A slot went idle: start whatever the queue now admits."""
        for run_id in self._sched.on_slot_idle(slot):
            run = self.runs.get(run_id)
            if run is not None and not run.over:
                admission = self._sched.admit(run.slot)
                if isinstance(admission, QueuedForSwap):
                    self.runs.set_state(
                        run.id,
                        "queued-for-swap",
                        queue_reason=self._swap_reason(run.slot, admission.evict),
                    )
                await self._launch(run, run.worktree)

    # -- reads -----------------------------------------------------------------

    def visible(
        self,
        caller: Caller,
        *,
        state: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        limit: int = 100,
    ) -> list[Run]:
        """Newest first: every run for the operator, else what the caller owns (as ``owns``)."""
        who: dict[str, str | None] = {}
        if caller.kind == "run":
            who = {"run_id": caller.run_id}
        elif caller.kind != "operator":
            who = {
                "agent": caller.agent.name if caller.agent else None,
                "install_id": caller.install.id if caller.install else None,
            }
            if not any(who.values()):
                return []
        return self.runs.list_filtered(
            **who, state=state, by_agent=agent, project=project, limit=limit
        )

    def tree(self, caller: Caller, run_id: str) -> tuple[Run, list[Run]]:
        """A run the caller owns and everything under it, shallowest first."""
        run = self.get_owned(caller, run_id)
        return run, self.runs.descendants(run.id)

    def record_event(self, run_id: str, type_: str, data: dict[str, Any]) -> int:
        """Store one event a run produced; returns its ``seq`` (counted from 0 per run)."""
        if type_ not in EVENT_TYPES:
            raise BadRequest(f"unknown event type: {type_}", code="run.event_type")
        if self.runs.get(run_id) is None:
            raise NotFound(f"no such run: {run_id}", code="run.not_found")
        body = json.dumps(data, separators=(",", ":"))
        if len(body.encode()) > MAX_EVENT_BYTES:
            raise BadRequest("event too large", code="run.event_too_large")
        return self.runs.add_event(run_id, type_, body)

    # -- steer, wait, stop ---------------------------------------------------

    async def steer(self, caller: Caller, run_id: str, text: str) -> None:
        run = self.get_owned(caller, run_id)
        if run.state != "running":
            raise BadRequest("only a running run takes guidance", code="run.not_running")
        await self._launcher.steer(run, text)

    async def answer(
        self, caller: Caller, run_id: str, text: str, request_id: str | None = None
    ) -> None:
        """Answer the run's open question; one answer per question."""
        run = self.runs.get(run_id)
        if run is None:
            raise NotFound(f"no such run: {run_id}", code="run.not_found")
        if not self.may_answer(caller, run):
            raise Forbidden(
                "only the operator or the run's parent answers its question",
                code="run.answer_forbidden",
            )
        lock = self._answer_locks.setdefault(run.id, asyncio.Lock())
        async with lock:
            run = self.runs.get(run_id) or run
            asked = None if run.over else self.runs.pending_question(run.id)
            if asked is None or (request_id and asked.get("request_id") != request_id):
                raise ConflictError(
                    "this run has no question waiting for an answer", code="run.no_pending_question"
                )
            await self._launcher.clarify(
                run, str(asked.get("request_id", "")), int(asked.get("generation") or 0), text
            )
            who = "operator" if caller.kind == "operator" else "parent"
            self.record_event(
                run.id,
                "question.answered",
                {
                    "request_id": asked.get("request_id", ""),
                    "answered_by": who,
                    "answered_at": datetime.now(UTC).isoformat(),
                },
            )

    async def stop(self, caller: Caller, run_id: str) -> Run:
        run = self.get_owned(caller, run_id)
        self._sched.dequeue(run.slot, run.id)
        if not run.over:
            await self._launcher.stop(run)
        return self.runs.set_state(run.id, "cancelled")

    async def wait(self, caller: Caller, run_id: str, timeout_s: float = 30.0) -> Run:
        run = self.get_owned(caller, run_id)
        deadline = time.monotonic() + timeout_s
        while (
            run.state not in TERMINAL
            and run.state != "waiting-approval"
            and self.runs.pending_question(run.id) is None
        ):
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
            run = self.runs.get(run_id) or run
        return run

    # -- finish and fold back ------------------------------------------------

    async def finish(self, run_id: str, state: RunState) -> FoldResult | None:
        """Record the end of a run; a writing child that is done folds into its lead."""
        run = self.runs.set_state(run_id, state)
        if not (state == "done" and run.writes and run.parent_id and run.project):
            return None
        project, parent = self._projects.get(run.project), self.runs.get(run.parent_id)
        if project is None or parent is None:
            return None
        result = self._fold(project, parent.id, run.id)
        if isinstance(result, Clean):
            remove_child_worktree(project, run.id)
            return result
        await self._start_coder(parent, project, run, result)
        return result

    async def _start_coder(
        self, parent: Run, project: Project, run: Run, conflict: Conflict
    ) -> None:
        lead = self._identity.get_agent(parent.agent)
        if lead is None or CODER not in lead.grants.may_run:
            return
        task = (
            f"Fold conflict: merge {conflict.theirs} into {conflict.ours} in project "
            f"{project.slug}. Conflicting files: {', '.join(conflict.files)}."
        )
        coder = self._identity.get_agent(CODER)
        if coder is None:
            return
        child, _ = self.runs.create(
            agent=CODER, task=task, parent_id=parent.id, project=project.slug,
            slot=coder.grants.default_slot or "", writes=True,
            plan_memory_id=parent.plan_memory_id,
        )  # fmt: skip
        cwd = self._prepare_worktree(child, project, parent)
        await self._admit_and_start(child, cwd)
