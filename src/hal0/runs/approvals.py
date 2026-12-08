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
    request_id: str = field(repr=False, default="")
    generation: int = field(repr=False, default=0)


class Approvals:
    def __init__(
        self,
        runs: RunStore,
        forward: Forward,
        on_decided: Callable[[ApprovalRequest, str], None] | None = None,
    ) -> None:
        self._runs = runs
        self._forward = forward
        #: Told ``(item, "approved" | "denied")`` after the operator's choice reached Hermes.
        self.on_decided = on_decided
        self._open: dict[str, ApprovalRequest] = {}

    @staticmethod
    def view(
        item: ApprovalRequest,
        state: str = "pending",
        decided_by: str | None = None,
        decided_at: datetime | None = None,
    ) -> dict[str, Any]:
        """The approval as the UI reads it (no Hermes request id or generation).

        ``decided_by`` is ``operator`` (answered in hal0) or ``hermes`` (answered where the
        agent runs); both it and ``decided_at`` stay ``None`` while the question is pending.
        """
        return {
            "id": item.id,
            "run_id": item.run_id,
            "root_run_id": item.root_run_id,
            "agent": item.agent,
            "summary": item.summary,
            "tool": item.tool,
            "created_at": item.created_at.isoformat(),
            "state": state,
            "decided_by": decided_by,
            "decided_at": decided_at.isoformat() if decided_at else None,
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

    def drop_run(self, run_id: str) -> None:
        """A run is over: nothing of it can still be decided."""
        for key in [k for k, v in self._open.items() if v.run_id == run_id]:
            del self._open[key]

    def holds(self, run_id: str) -> bool:
        return any(i.run_id == run_id for i in self._open.values())

    def record(self, run_id: str, event: dict[str, Any]) -> ApprovalRequest:
        """File a Hermes ``approval.request`` event under the run's root."""
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        item = ApprovalRequest(
            id=uuid.uuid4().hex[:12],
            run_id=run.id,
            root_run_id=run.root_id,
            agent=run.agent,
            summary=str(event.get("summary") or event.get("command") or "approval requested"),
            created_at=datetime.now(UTC),
            tool=str(event.get("tool") or ""),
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

    async def decide(self, caller: Caller, approval_id: str, choice: Choice) -> None:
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
            self.on_decided(item, "approved" if choice == "approve" else "denied")
