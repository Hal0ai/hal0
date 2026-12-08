"""2.0 delegated runs: start, read, steer, wait, stop; approvals (operator only).

Every route authenticates in its own dependency, like ``projects2``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hal0.errors import Unauthorized
from hal0.identity.caller import Caller, require_agent, require_operator, resolve_caller
from hal0.runs import Run, RunStore, RunTokens
from hal0.runs.approvals import Approvals
from hal0.runs.launcher import HermesLauncher
from hal0.runs.scheduler import Scheduler
from hal0.runs.service import RunService

router = APIRouter(prefix="/api/runs", tags=["runs"])


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    task: str = Field(min_length=1)
    project: str | None = None
    writes: bool = False
    plan_memory_id: str | None = None


class TextBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)


class DecideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Literal["approve", "deny"]


def run_service(request: Request) -> RunService:
    svc = getattr(request.app.state, "run_service", None)
    if svc is None:
        from hal0.identity import IdentityStore
        from hal0.projects import ProjectStore
        from hal0.runs.scheduler import AlwaysFits

        residency = getattr(request.app.state, "residency", None) or AlwaysFits()
        svc = RunService(
            RunStore(), IdentityStore(), ProjectStore(), Scheduler(residency), HermesLauncher()
        )
        request.app.state.run_service = svc
    return svc


def approvals(request: Request) -> Approvals:
    held = getattr(request.app.state, "run_approvals", None)
    if held is None:
        launcher = HermesLauncher()
        held = Approvals(run_service(request).runs, launcher.approval)
        request.app.state.run_approvals = held
    return held


def install_run_tokens(app: Any) -> None:
    """Set the resolver :func:`~hal0.identity.caller.resolve_caller` consults."""
    app.state.run_tokens = RunTokens()


def _json(r: Run) -> dict[str, Any]:
    return {
        "id": r.id,
        "parent_id": r.parent_id,
        "root_id": r.root_id,
        "agent": r.agent,
        "project": r.project,
        "slot": r.slot,
        "task": r.task,
        "writes": r.writes,
        "state": r.state,
        "started_at": r.started_at.isoformat(),
        "ended_at": r.ended_at.isoformat() if r.ended_at else None,
    }


@router.post("", status_code=201)
async def start_run(
    body: StartBody, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    run = await run_service(request).start(
        caller,
        body.agent,
        body.task,
        project=body.project,
        writes=body.writes,
        plan_memory_id=body.plan_memory_id,
    )
    return JSONResponse(_json(run), status_code=201)


@router.get("/{run_id}")
async def get_run(
    run_id: str, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    svc = run_service(request)
    run = svc.get_owned(caller, run_id)
    return JSONResponse({**_json(run), "children": [_json(c) for c in svc.runs.children(run.id)]})


@router.post("/{run_id}/steer")
async def steer_run(
    run_id: str, body: TextBody, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    await run_service(request).steer(caller, run_id, body.text)
    return JSONResponse({"ok": True})


@router.post("/{run_id}/stop")
async def stop_run(
    run_id: str, request: Request, caller: Caller = Depends(require_agent)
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
    return JSONResponse(
        {
            "approvals": [
                {"id": a.id, "run_id": a.run_id, "agent": a.agent, "summary": a.summary}
                for a in items
            ]
        }
    )


@router.post("/approvals/{approval_id}")
async def decide_approval(approval_id: str, body: DecideBody, request: Request) -> JSONResponse:
    # Any credential reaches decide(), which refuses all but the operator with 403.
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    await approvals(request).decide(caller, approval_id, body.choice)
    return JSONResponse({"ok": True})
