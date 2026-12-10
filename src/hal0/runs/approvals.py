"""Approvals raised by any run in a tree surface on its root run.

Only the operator decides. A child's run token and every agent key are refused,
so an agent cannot approve its own (or a sibling's) tool call.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from hal0.errors import Forbidden, NotFound
from hal0.identity.caller import Caller
from hal0.runs.tree import Run, RunStore

Choice = Literal["approve", "deny"]
#: ``forward(run, request_id, execution_generation, choice)`` answers Hermes.
Forward = Callable[[Run, str, int, str], Awaitable[object]]


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    run_id: str
    root_run_id: str
    agent: str
    summary: str
    created_at: datetime
    tool: str = ""
    #: What the call will run, so the operator sees it whole and not only the summary.
    args: dict[str, Any] = field(default_factory=dict)
    #: The argument names that pick what the call acts on; the card shows them first.
    target_args: tuple[str, ...] = ()
    #: ``{"identity", "private"}`` for a memory call that says who it runs as; else None.
    runs_as: dict[str, Any] | None = None
    request_id: str = field(repr=False, default="")
    generation: int = field(repr=False, default=0)


def _args_of(event: dict[str, Any]) -> dict[str, Any]:
    """What the call will run, as an object: Hermes' own ``args``, else its ``command``."""
    raw = event.get("args")
    if isinstance(raw, dict):
        return dict(raw)
    command = event.get("command")
    return {"command": command} if isinstance(command, str) and command else {}


def _targets_of(event: dict[str, Any], args: dict[str, Any]) -> tuple[str, ...]:
    """The argument names to show first and in full; only names the call carries."""
    named = event.get("target_args")
    names = [n for n in named if isinstance(n, str)] if isinstance(named, list) else []
    if "command" in args:
        names.append("command")
    return tuple(n for n in dict.fromkeys(names) if n in args)


def _runs_as_of(event: dict[str, Any]) -> dict[str, Any] | None:
    raw = event.get("runs_as")
    if isinstance(raw, dict) and isinstance(raw.get("identity"), str):
        return {"identity": raw["identity"], "private": bool(raw.get("private"))}
    return None


class Approvals:
    def __init__(
        self,
        runs: RunStore,
        forward: Forward,
        on_decided: Callable[[ApprovalRequest, str, bool], None] | None = None,
    ) -> None:
        self._runs = runs
        self._forward = forward
        #: Told ``(item, "approved" | "denied", auto)`` after the operator's choice reached Hermes;
        #: ``auto`` is true when the dashboard's auto-approve switch sent it.
        self.on_decided = on_decided
        self._open: dict[str, ApprovalRequest] = {}
        #: Approved calls whose tool result has not arrived: run id -> (item, by, decided_at).
        self._awaiting: dict[str, list[tuple[ApprovalRequest, str, datetime]]] = {}

    @staticmethod
    def view(
        item: ApprovalRequest,
        state: str = "pending",
        decided_by: str | None = None,
        decided_at: datetime | None = None,
        outcome: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """The approval as the UI reads it (no Hermes request id or generation).

        ``decided_by`` is ``operator`` (answered in hal0), ``auto`` (answered by the dashboard's
        auto-approve switch) or ``hermes`` (answered where the
        agent runs); both it and ``decided_at`` stay ``None`` while the question is pending.
        ``outcome`` is ``executed`` or ``failed`` once an approved call reported its result (with
        ``error`` for a failure), and ``None`` until then or when the call was denied.
        """
        return {
            "id": item.id,
            "run_id": item.run_id,
            "root_run_id": item.root_run_id,
            "agent": item.agent,
            "summary": item.summary,
            "tool": item.tool,
            "args": item.args,
            "target_args": list(item.target_args),
            "runs_as": item.runs_as,
            "created_at": item.created_at.isoformat(),
            "state": state,
            "decided_by": decided_by,
            "decided_at": decided_at.isoformat() if decided_at else None,
            "outcome": outcome,
            "error": error,
        }

    def settle(self, run_id: str, request_id: str) -> ApprovalRequest | None:
        """Drop the open approval Hermes settled on its own; None when none matches."""
        for key, item in self._open.items():
            if item.run_id == run_id and item.request_id == request_id:
                del self._open[key]
                run = self._runs.get(run_id)
                if run is not None and not run.over:
                    self._runs.set_state(run_id, "running")
                return item
        return None

    def expect_result(
        self, item: ApprovalRequest, decided_by: str, decided_at: datetime
    ) -> None:
        """An approved call is running; its tool result will say how it went."""
        self._awaiting.setdefault(item.run_id, []).append((item, decided_by, decided_at))

    def result(
        self, run_id: str, tool: str, ok: bool, error: str | None
    ) -> dict[str, Any] | None:
        """The approval view for the oldest approved ``tool`` call of the run, now with its outcome."""
        waiting = self._awaiting.get(run_id, [])
        at = next((i for i, (item, _, _) in enumerate(waiting) if item.tool == tool), None)
        if at is None:
            return None
        item, by, when = waiting.pop(at)
        if not waiting:
            self._awaiting.pop(run_id, None)
        return self.view(
            item,
            "approved",
            by,
            when,
            "executed" if ok else "failed",
            None if ok else (error or None),
        )

    def drop_run(self, run_id: str) -> None:
        """A run is over: nothing of it can still be decided."""
        self._awaiting.pop(run_id, None)
        for key in [k for k, v in self._open.items() if v.run_id == run_id]:
            del self._open[key]

    def holds(self, run_id: str) -> bool:
        return any(i.run_id == run_id for i in self._open.values())

    def record(self, run_id: str, event: dict[str, Any]) -> ApprovalRequest:
        """File a Hermes ``approval.request`` event under the run's root."""
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        args = _args_of(event)
        item = ApprovalRequest(
            id=uuid.uuid4().hex[:12],
            run_id=run.id,
            root_run_id=run.root_id,
            agent=run.agent,
            summary=str(event.get("summary") or event.get("command") or "approval requested"),
            created_at=datetime.now(UTC),
            tool=str(event.get("tool") or ""),
            args=args,
            target_args=_targets_of(event, args),
            runs_as=_runs_as_of(event),
            request_id=str(event.get("request_id", "")),
            generation=int(event.get("execution_generation") or 0),
        )
        self._open[item.id] = item
        self._runs.set_state(run.id, "waiting-approval")
        return item

    def pending(self, root_run_id: str) -> list[ApprovalRequest]:
        return sorted(
            (a for a in self._open.values() if a.root_run_id == root_run_id),
            key=lambda a: a.created_at,
        )

    async def decide(
        self, caller: Caller, approval_id: str, choice: Choice, *, auto: bool = False
    ) -> None:
        if caller.kind != "operator":
            raise Forbidden("only the operator decides approvals", code="approval.operator_only")
        item = self._open.get(approval_id)
        run = self._runs.get(item.run_id) if item else None
        if item is None or run is None:
            raise NotFound(f"no such approval: {approval_id}", code="approval.not_found")
        await self._forward(run, item.request_id, item.generation, choice)
        del self._open[approval_id]
        if not run.over:
            self._runs.set_state(run.id, "running")
        if self.on_decided is not None:
            self.on_decided(item, "approved" if choice == "approve" else "denied", auto)
