"""2.0 delegated runs: start, read, steer, wait, stop; approvals (operator only).

Every route authenticates in its own dependency, like ``projects2``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from hal0.errors import Unauthorized
from hal0.identity.caller import Caller, require_agent, require_operator, resolve_caller
from hal0.runs import RunStore, RunTokens
from hal0.runs.approvals import Approvals
from hal0.runs.follower import RunFollower
from hal0.runs.launcher import HermesLauncher
from hal0.runs.scheduler import Scheduler
from hal0.runs.service import RunService
from hal0.runs.tree import Run, run_view

router = APIRouter(prefix="/api/runs", tags=["runs"])


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    task: str = Field(min_length=1)
    project: str | None = None
    writes: bool = False
    plan_memory_id: str | None = None
    continues: str | None = None
    #: One of the agent's granted slots to run on, instead of its default.
    slot: str | None = None
    #: Project-relative files the message points at; needs a project.
    files: list[str] | None = None


class TextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)


class DecideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Literal["approve", "deny"]
    #: Set by the dashboard's auto-approve switch, so history can say the answer was automatic.
    auto: StrictBool = False


def require_caller(request: Request) -> Caller:
    """Any valid credential: the operator, an install key or a run token."""
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    return caller


def build_runs(app: Any) -> tuple[RunService, Approvals, RunFollower | None]:
    """The run service, its approvals and its follower; each built once per app."""
    svc = getattr(app.state, "run_service", None)
    if svc is None:
        from hal0.identity import IdentityStore
        from hal0.projects import ProjectStore
        from hal0.runs.scheduler import AlwaysFits

        residency = getattr(app.state, "residency", None) or AlwaysFits()
        svc = RunService(
            RunStore(), IdentityStore(), ProjectStore(), Scheduler(residency), HermesLauncher()
        )
        app.state.run_service = svc
    held = getattr(app.state, "run_approvals", None)
    launcher = svc._launcher
    if held is None:
        held = Approvals(svc.runs, launcher.approval)
        app.state.run_approvals = held
    follower = getattr(app.state, "run_follower", None)
    if follower is None and isinstance(launcher, HermesLauncher):
        follower = RunFollower(svc, launcher, held)
        held.on_decided = follower.approval_decided
        svc.follower = follower
        app.state.run_follower = follower
    return svc, held, follower


def run_service(request: Request) -> RunService:
    return build_runs(request.app)[0]


def approvals(request: Request) -> Approvals:
    return build_runs(request.app)[1]


def install_run_tokens(app: Any) -> None:
    """Set the resolver :func:`~hal0.identity.caller.resolve_caller` consults."""
    app.state.run_tokens = RunTokens()


_json = run_view


def _view(svc: RunService, run: Run, caller: Caller) -> dict[str, Any]:
    """A run on the wire plus derived ``pending_question`` and caller-scoped ``queue_reason``."""
    data = {**run_view(run), "pending_question": svc.pending_question(run)}
    reason = svc.queue_reason(run, caller)
    if reason is not None:
        data["queue_reason"] = reason
    else:
        data.pop("queue_reason", None)
    return data


class AnswerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    request_id: str | None = None


@router.post("", status_code=201)
async def start_run(
    body: StartBody, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    svc = run_service(request)
    run = await svc.start(
        caller,
        body.agent,
        body.task,
        project=body.project,
        writes=body.writes,
        plan_memory_id=body.plan_memory_id,
        continues=body.continues,
        slot=body.slot,
        files=body.files,
    )
    data = _json(run)
    reason = svc.queue_reason(run, caller)
    if reason is not None:
        data["queue_reason"] = reason
    else:
        data.pop("queue_reason", None)
    return JSONResponse(data, status_code=201)


@router.get("")
async def list_runs(
    request: Request,
    state: str | None = None,
    agent: str | None = None,
    project: str | None = None,
    limit: int = 100,
    caller: Caller = Depends(require_caller),
) -> JSONResponse:
    """Newest first. The operator sees every run; any other caller sees what it owns."""
    svc = run_service(request)
    runs = svc.visible(
        caller, state=state, agent=agent, project=project, limit=min(max(limit, 1), 500)
    )
    return JSONResponse({"runs": [_view(svc, r, caller) for r in runs]})


@router.get("/{run_id}")
async def get_run(
    run_id: str, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    svc = run_service(request)
    run = svc.get_owned(caller, run_id)
    return JSONResponse(
        {
            **_view(svc, run, caller),
            "children": [_view(svc, c, caller) for c in svc.runs.children(run.id)],
        }
    )


@router.get("/{run_id}/tree")
async def run_tree(
    run_id: str, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    """The run and every run under it; ``children`` lists them shallowest first."""
    svc = run_service(request)
    run, below = svc.tree(caller, run_id)
    return JSONResponse(
        {**_view(svc, run, caller), "children": [_view(svc, c, caller) for c in below]}
    )


def _frame(seq: int, type_: str, run_id: str, data: str) -> str:
    body = {**json.loads(data), "seq": seq, "type": type_, "run_id": run_id}
    return f"id: {seq}\nevent: {type_}\ndata: {json.dumps(body)}\n\n"


async def _events(request: Request, svc: RunService, run_id: str, last: int) -> AsyncIterator[str]:
    """Replay what is stored after ``last``, then follow until the run is over and drained."""
    idle = 0
    while not await request.is_disconnected():
        rows = svc.runs.events_after(run_id, last)
        for seq, type_, data in rows:
            last = seq
            yield _frame(seq, type_, run_id, data)
        if rows:
            idle = 0
            continue
        run = svc.runs.get(run_id)
        if run is None or run.over:
            return
        idle += 1
        if idle % 30 == 0:
            yield ": keep-alive\n\n"
        await asyncio.sleep(0.5)


@router.get("/{run_id}/events")
async def run_events(
    run_id: str,
    request: Request,
    since: int = -1,
    last_event_id: str | None = Header(default=None),
    caller: Caller = Depends(require_caller),
) -> StreamingResponse:
    """Server-sent events of one run: stored history after ``since``, then live.

    A reconnecting reader passes the last ``seq`` it saw as ``since`` (a browser's
    ``Last-Event-ID`` header does the same); each event carries its ``seq``.
    """
    svc = run_service(request)
    svc.get_owned(caller, run_id)
    if last_event_id is not None and last_event_id.lstrip("-").isdigit():
        since = max(since, int(last_event_id))
    return StreamingResponse(
        _events(request, svc, run_id, since),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{run_id}/steer")
async def steer_run(
    run_id: str, body: TextBody, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    await run_service(request).steer(caller, run_id, body.text)
    return JSONResponse({"ok": True})


@router.post("/{run_id}/answer")
async def answer_run(
    run_id: str, body: AnswerBody, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    """Answer the question a run is waiting on: the operator or the run's parent, once."""
    await run_service(request).answer(caller, run_id, body.text, body.request_id)
    return JSONResponse({"ok": True})


@router.post("/{run_id}/stop")
async def stop_run(
    run_id: str, request: Request, caller: Caller = Depends(require_caller)
) -> JSONResponse:
    return JSONResponse(_json(await run_service(request).stop(caller, run_id)))


@router.get("/{run_id}/wait")
async def wait_run(
    run_id: str, request: Request, timeout_s: float = 30.0, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    run = await run_service(request).wait(caller, run_id, min(max(timeout_s, 0.0), 120.0))
    return JSONResponse(_json(run))


@router.get("/{run_id}/approvals")
async def run_approvals(
    run_id: str, request: Request, _: Caller = Depends(require_operator)
) -> JSONResponse:
    items = approvals(request).pending(run_id)
    return JSONResponse({"approvals": [Approvals.view(a, "pending", None, None) for a in items]})


@router.post("/approvals/{approval_id}")
async def decide_approval(approval_id: str, body: DecideBody, request: Request) -> JSONResponse:
    # Any credential reaches decide(), which refuses all but the operator with 403.
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    await approvals(request).decide(caller, approval_id, body.choice, auto=body.auto)
    return JSONResponse({"ok": True})
