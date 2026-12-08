"""2.0 projects and the merge gate.

Operators register projects, change merge policy and merge or undo by hand.
An agent or run may only *request* a merge, and the gate decides. Every route
authenticates in its own dependency (the 1.x gate cannot judge an install key).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hal0.api._audit import record_action
from hal0.errors import BadRequest, Conflict, NotFound
from hal0.identity.caller import Caller, require_agent, require_operator
from hal0.projects import Project, ProjectStore
from hal0.projects.merge_gate import (
    Denied,
    Merged,
    NeedsOperator,
    operator_merge,
    request_merge,
    store_sink,
    undo_merge,
)
from hal0.projects.worktrees import run_base

router = APIRouter(prefix="/api/projects", tags=["projects"])


class RegisterBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    merge_mode: Literal["manual", "smart", "auto"] | None = None
    judge_slot: str | None = None
    protected_paths: list[str] | None = None
    test_command: str | None = None
    network_lockdown: bool | None = None


class MergeRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1)
    plan_memory_id: str | None = None


class OperatorMergeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1)


class UndoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    undo_tag: str


def _store(request: Request) -> ProjectStore:
    store = getattr(request.app.state, "projects", None)
    if store is None:
        store = ProjectStore()
        request.app.state.projects = store
    return store


def _known(request: Request, slug: str) -> Project:
    project = _store(request).get(slug)
    if project is None:
        raise NotFound(f"no such project: {slug}", code="project.not_found")
    return project


def _json(p: Project) -> dict[str, Any]:
    return {
        "slug": p.slug,
        "path": str(p.path),
        "merge_mode": p.merge_mode,
        "judge_slot": p.judge_slot,
        "protected_paths": list(p.protected_paths),
        "test_command": p.test_command,
        "network_lockdown": p.network_lockdown,
    }


def _sink(request: Request):  # type: ignore[no-untyped-def]
    audit = getattr(request.app.state, "audit", None)
    return store_sink(audit) if audit is not None else None


def dispatcher_chat(request: Request):  # type: ignore[no-untyped-def]
    """``chat(slot, messages) -> str`` through the app's dispatcher, or ``None``."""
    from starlette.requests import Request as StarletteRequest

    dispatcher = getattr(request.app.state, "dispatcher", None)
    if dispatcher is None:
        return None

    async def chat(slot: str, messages: list[dict[str, str]]) -> str:
        import json

        scope = {**request.scope, "path": "/v1/chat/completions", "method": "POST"}
        inner = StarletteRequest(scope, request.receive)
        call = await dispatcher.dispatch(
            inner, body={"model": slot, "messages": messages, "stream": False, "max_tokens": 8}
        )
        response = await dispatcher.forward(call)
        data = json.loads(bytes(response.body))
        return str(data["choices"][0]["message"]["content"])

    return chat


@router.get("")
async def list_projects(request: Request, _: Caller = Depends(require_operator)) -> JSONResponse:
    return JSONResponse({"projects": [_json(p) for p in _store(request).list()]})


@router.post("", status_code=201)
async def register_project(
    body: RegisterBody, request: Request, _: Caller = Depends(require_operator)
) -> JSONResponse:
    async with record_action(
        request, category="project", action="project.register", target=body.path
    ):
        try:
            project = _store(request).register(Path(body.path))
        except ValueError as exc:
            raise BadRequest(str(exc), code="project.invalid") from exc
    return JSONResponse(_json(project), status_code=201)


@router.patch("/{slug}")
async def update_policy(
    slug: str, body: PolicyBody, request: Request, _: Caller = Depends(require_operator)
) -> JSONResponse:
    _known(request, slug)
    fields = body.model_dump(exclude_unset=True)
    async with record_action(request, category="project", action="project.policy", target=slug):
        try:
            project = _store(request).update(slug, **fields)
        except ValueError as exc:
            raise BadRequest(str(exc), code="project.invalid") from exc
    return JSONResponse(_json(project))


@router.post("/{slug}/runs/{run_id}/merge-request")
async def merge_request(
    slug: str,
    run_id: str,
    body: MergeRequestBody,
    request: Request,
    caller: Caller = Depends(require_agent),
) -> JSONResponse:
    project = _known(request, slug)
    if body.target != run_base(project, run_id):
        raise BadRequest(
            "target must be the branch the run was opened from", code="project.target_refused"
        )
    slot = caller.agent.grants.default_slot if caller.agent else None
    decision = await request_merge(
        project,
        run_id,
        body.target,
        body.plan_memory_id,
        chat=dispatcher_chat(request),
        requesting_slot=slot or None,
        audit=_sink(request),
    )
    match decision:
        case Merged(sha=sha, undo_tag=tag, mode=mode):
            return JSONResponse({"decision": "merged", "sha": sha, "undo_tag": tag, "mode": mode})
        case NeedsOperator(reason=reason, diff_stat=stat, tests=tests):
            return JSONResponse(
                {"decision": "needs_operator", "reason": reason, "diff_stat": stat, "tests": tests}
            )
        case Denied(reason=reason):
            return JSONResponse({"decision": "denied", "reason": reason})
    raise AssertionError("unreachable")


@router.post("/{slug}/runs/{run_id}/merge")
async def merge_by_operator(
    slug: str,
    run_id: str,
    body: OperatorMergeBody,
    request: Request,
    _: Caller = Depends(require_operator),
) -> JSONResponse:
    project = _known(request, slug)
    async with record_action(
        request, category="project", action="project.merge", target=f"{slug}:{run_id}"
    ):
        try:
            merged = await operator_merge(project, run_id, body.target, audit=_sink(request))
        except ValueError as exc:
            raise Conflict(str(exc), code="project.merge_conflict") from exc
    return JSONResponse({"sha": merged.sha, "undo_tag": merged.undo_tag, "mode": merged.mode})


@router.post("/{slug}/undo")
async def undo(
    slug: str, body: UndoBody, request: Request, _: Caller = Depends(require_operator)
) -> JSONResponse:
    project = _known(request, slug)
    async with record_action(
        request, category="project", action="project.undo", target=f"{slug}:{body.undo_tag}"
    ):
        try:
            await undo_merge(project, body.undo_tag, audit=_sink(request))
        except ValueError as exc:
            raise Conflict(str(exc), code="project.undo_refused") from exc
    return JSONResponse({"undone": body.undo_tag})
