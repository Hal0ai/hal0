"""What the Hermes plugin bundle reports back: its health and tool activity.

Both routes need an agent (an install key or a run token) and an agent may only
report for itself. Bodies are bounded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from hal0.api.routes.activity import ActivityUnavailable
from hal0.config.paths import plugin_health_path
from hal0.errors import Forbidden, NotFound, TooManyRequests
from hal0.identity.caller import Caller, require_agent, require_operator
from hal0.system.owner_fs import write_atomic

router = APIRouter(tags=["plugin-telemetry"])
log = logging.getLogger(__name__)

_Short = Field(default="", max_length=200)

#: Most agent names whose health is kept; a new name past this evicts the oldest.
MAX_HEALTH_AGENTS = 256
#: Activity events one agent may post: a burst, then a steady rate per second.
EVENT_BURST = 60
EVENT_RATE_PER_S = 20.0
#: Most agents with a bucket; the oldest bucket is dropped past this.
MAX_BUCKETS = 256


def _take_event_token(request: Request, agent: str) -> float | None:
    """Spend one token from the agent's bucket; return seconds to wait if none is left."""
    buckets: dict[str, tuple[float, float]] | None = getattr(
        request.app.state, "plugin_event_buckets", None
    )
    if buckets is None:
        buckets = {}
        request.app.state.plugin_event_buckets = buckets
    now = time.monotonic()
    tokens, last = buckets.pop(agent, (float(EVENT_BURST), now))
    tokens = min(float(EVENT_BURST), tokens + (now - last) * EVENT_RATE_PER_S)
    wait = None if tokens >= 1.0 else (1.0 - tokens) / EVENT_RATE_PER_S
    buckets[agent] = (tokens - 1.0 if wait is None else tokens, now)
    while len(buckets) > MAX_BUCKETS:
        del buckets[next(iter(buckets))]
    return wait


def _valid_report(report: object) -> bool:
    """True for a stored report with the shape :class:`HealthBody` writes."""
    return (
        isinstance(report, dict)
        and isinstance(report.get("pieces"), dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in report["pieces"].items())
    )


def _health_reports(request: Request) -> dict[str, Any]:
    """The last report per agent: memory first, loaded from disk the first time (#4639)."""
    reports: dict[str, Any] | None = getattr(request.app.state, "plugin_health", None)
    if reports is not None:
        return reports
    reports = {}
    try:
        stored = json.loads(plugin_health_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        stored = {}
    except (OSError, ValueError):
        log.warning("plugin health file unreadable; starting empty")
        stored = {}
    if isinstance(stored, dict):
        for name, report in list(stored.items())[-MAX_HEALTH_AGENTS:]:
            if isinstance(name, str) and _valid_report(report):
                reports[name] = report
    request.app.state.plugin_health = reports
    return reports


def _save_health(reports: dict[str, Any]) -> None:
    """Keep the reports on disk: piece names and states only, no secrets."""
    try:
        write_atomic(plugin_health_path(), json.dumps(reports, sort_keys=True).encode(), mode=0o640)
    except OSError:
        log.warning("plugin health could not be saved", exc_info=True)


class HealthBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hermes_plugin_api: str = Field(max_length=40)
    pieces: dict[str, str] = Field(max_length=16)
    degraded: list[str] = Field(default_factory=list, max_length=16)
    #: "listed", "not_listed" or "" (an older plugin that does not say).
    granted_tools: Literal["", "listed", "not_listed"] = ""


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
    reports = _health_reports(request)
    reports.pop(name, None)
    reports[name] = {**body.model_dump(), "at": datetime.now(UTC).isoformat()}
    while len(reports) > MAX_HEALTH_AGENTS:
        del reports[next(iter(reports))]
    await asyncio.to_thread(_save_health, dict(reports))
    return JSONResponse({"ok": True})


@router.get("/api/agents/{name}/plugin-health")
async def get_plugin_health(
    name: str, request: Request, _: Caller = Depends(require_operator)
) -> JSONResponse:
    """What the agent's plugin last reported: each piece ok or degraded. 404 until it reports."""
    report = _health_reports(request).get(name)
    if report is None:
        raise NotFound(f"no plugin health reported by {name}")
    pieces = {k: ("ok" if v == "loaded" else "degraded") for k, v in report["pieces"].items()}
    body: dict[str, Any] = {"agent": name, "pieces": pieces}
    if report.get("granted_tools"):
        body["granted_tools"] = report["granted_tools"]
    return JSONResponse(body)


@router.post("/api/activity/events", status_code=202)
async def post_activity_event(
    body: EventBody, request: Request, caller: Caller = Depends(require_agent)
) -> JSONResponse:
    audit = getattr(request.app.state, "audit", None)
    if audit is None:
        raise ActivityUnavailable("activity store unavailable")
    if caller.agent is not None:
        wait = _take_event_token(request, caller.agent.name)
        if wait is not None:
            raise TooManyRequests(
                "too many activity events from this agent; slow down and retry",
                code="activity.rate_limited",
                details={"retry_after_s": round(wait, 2)},
            )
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
