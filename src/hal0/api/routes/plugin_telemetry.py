"""What the Hermes plugin bundle reports back: its health and tool activity.

Both routes need an agent (an install key or a run token) and an agent may only
report for itself. Bodies are bounded.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hal0.api.routes.activity import ActivityUnavailable
from hal0.errors import Forbidden
from hal0.identity.caller import Caller, require_agent

router = APIRouter(tags=["plugin-telemetry"])

_Short = Field(default="", max_length=200)


class HealthBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hermes_plugin_api: str = Field(max_length=40)
    pieces: dict[str, str] = Field(max_length=16)
    degraded: list[str] = Field(default_factory=list, max_length=16)


class EventBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["tool.started", "tool.completed", "subagent.started", "subagent.stopped"]
    tool: str = _Short
    tool_call_id: str = _Short
    session_id: str = _Short
    run_id: str | None = Field(default=None, max_length=64)
    status: str = Field(default="", max_length=40)
    duration_ms: int | None = Field(default=None, ge=0)
    parent_session_id: str = _Short
    child_session_id: str = _Short
    child_role: str = _Short
    same_slot: bool = False


@router.post("/api/agents/{name}/plugin-health")
async def post_plugin_health(
    name: str, body: HealthBody, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    if caller.agent is None or caller.agent.name != name:
        raise Forbidden("an agent can report only its own plugin health")
    reports: dict[str, Any] = request.app.state.__dict__.setdefault("plugin_health", {})
    reports[name] = {**body.model_dump(), "at": datetime.now(UTC).isoformat()}
    return JSONResponse({"ok": True})


@router.post("/api/activity/events", status_code=202)
async def post_activity_event(
    body: EventBody, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    audit = getattr(request.app.state, "audit", None)
    if audit is None:
        raise ActivityUnavailable("activity store unavailable")
    detail = body.model_dump(exclude={"kind", "duration_ms"}, exclude_defaults=True)
    # A run token names its own run; a claimed run id is only a claim.
    if caller.run_id:
        detail["run_id"] = caller.run_id
    await audit.record(
        kind="event",
        category="agent",
        action=body.kind,
        target=body.tool or body.child_role or None,
        actor=caller.agent.name if caller.agent else None,
        severity="warn" if body.status == "error" else "info",
        outcome="error" if body.status == "error" else "ok",
        duration_ms=body.duration_ms,
        after=detail,
    )
    return JSONResponse({"ok": True}, status_code=202)
