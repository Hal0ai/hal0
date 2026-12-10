"""Approval inbox REST routes (mounted under ``/api/agent/approvals``).

The hal0 admin MCP server puts every gated tool call into
an in-process :class:`hal0.mcp.approval_queue.ApprovalQueue`. The
dashboard's bell + inbox modal reads that queue through
these routes, and the owner approves / denies inline.

Endpoints
---------

::

    GET    /api/agent/approvals            — list_pending
    POST   /api/agent/approvals/{id}/approve  — approve + execute
    POST   /api/agent/approvals/{id}/deny     — deny (no exec)
    GET    /api/agent/approvals/events     — SSE; backfill+live tail

The SSE stream replays the current pending set on subscribe (so a tab
reopened mid-flight sees the same inbox the dashboard does), plus the calls
that failed after approval in the last hour, then emits
``enqueued / approved / denied / executed / failed`` frames as the
queue mutates.

Auth
----

Enforcement is central, not per-route: this module declares no auth
dependency itself, and every route here classifies ``ADMIN`` in
:mod:`hal0.security.exposure` (the ``"agent approvals"`` prefix rule). An
approval's ``approve`` executes whatever gated tool call it wraps
(``model_pull``, ``slot_delete``, ``config_write``, ...), so it carries the
same posture as any other mutating route: with ``require_auth`` off on a
loopback-bound box it rides through unauthenticated (dev-open, by design),
but on a LAN-reachable box with an admin key configured,
:mod:`hal0.api.auth`'s posture-coupled gate (#1822) requires an admin
session/key for any caller that didn't arrive over loopback, even though
the ``require_auth`` toggle itself is still off.

Approve and deny ask for more (ADR-0048): the ADMIN tier does not say whether a
person is deciding, and the bundled agent holds a copy of the admin key. Both
routes run :func:`hal0.api.auth.approval_decision_refusal`, which refuses a key
of any tier. The root CLI decides over its own socket instead
(:mod:`hal0.mcp.approval_socket`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from hal0.api._audit import record_action
from hal0.api.auth import approval_decision_refusal
from hal0.api.middleware.error_codes import Hal0Error
from hal0.errors import Forbidden, Unauthorized
from hal0.mcp.approval_queue import ApprovalQueue

router = APIRouter()

# ADMIN-classified (exposure.py), like every other route in this module — see
# the module docstring for the posture-coupled gate that now covers this
# prefix even while ``require_auth`` is off.


# SSE keep-alive cadence — matches /api/events to keep the proxy
# config story uniform.
_KEEPALIVE_S: float = 15.0

#: How far back a new subscriber is told of failed calls.
_FAILED_BACKFILL_S: float = 3600.0


class ApprovalQueueUnavailable(Hal0Error):
    """The ApprovalQueue is not initialised on app.state.

    The orchestrator wires ``app.state.approval_queue`` in the FastAPI
    lifespan. Tests that bypass the lifespan see this 503 — the right
    fix is to populate the state, not to rebuild the routes around it.
    """

    code = "approvals.unavailable"
    status = 503


class ApprovalNotFound(Hal0Error):
    """The requested approval id is not in the queue."""

    code = "approvals.not_found"
    status = 404


class ApprovalAlreadyResolved(Hal0Error):
    """The approval has already been approved/denied."""

    code = "approvals.already_resolved"
    status = 409


def _queue(request: Request) -> ApprovalQueue:
    q: ApprovalQueue | None = getattr(request.app.state, "approval_queue", None)
    if q is None:
        raise ApprovalQueueUnavailable("approval queue not initialised on app.state")
    return q


def _require_decider(request: Request) -> None:
    """Refuse a caller that may not decide (ADR-0048); the message names the way in."""
    refusal = approval_decision_refusal(request)
    if refusal is None:
        return
    if refusal[0] == 401:
        raise Unauthorized(
            "sign in to the dashboard to decide an approval, or run "
            "`sudo hal0 agent approvals approve|deny <id>` on the box",
            code=refusal[1],
        )
    raise Forbidden(
        "an API key cannot decide an approval; use the dashboard, or "
        "`sudo hal0 agent approvals approve|deny <id>` on the box",
        code=refusal[1],
    )


@router.get("")
async def list_pending(request: Request) -> dict[str, Any]:
    """Return every entry still in the ``pending`` state.

    The dashboard's bell badge reads ``len(approvals)`` off this. The
    inbox modal renders one row per entry with the (tool, args,
    client_id, enqueued_at) tuple so the owner can decide in context.
    """
    queue = _queue(request)
    return {"approvals": queue.list_pending()}


async def _wants_auto(request: Request) -> bool:
    """True when the body is ``{"auto": true}``: the dashboard's auto-approve switch answered.

    The body is optional and read after the decider check, so a refused caller
    never gets as far as parsing it; anything else in it is ignored.
    """
    try:
        body = await request.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("auto") is True


@router.post("/{approval_id}/approve")
async def approve_approval(approval_id: str, request: Request) -> dict[str, Any]:
    """Approve one pending entry; the queue runs the bound executor.

    Returns the entry's final state — ``executed`` on success or
    ``failed`` with the wrapped error message. A 404 covers "id never
    existed"; a 409 covers "id was already resolved" so retry-storm
    behaviour is distinguishable from a stale dashboard tab.
    """
    queue = _queue(request)
    # The audit action is fixed before the decider check; an unrefused caller
    # decides ``auto`` below, so read the flag only for an allowed one.
    allowed = approval_decision_refusal(request) is None
    auto = allowed and await _wants_auto(request)
    async with record_action(
        request,
        category="approval",
        action="approval.auto_approve" if auto else "approval.approve",
        target=approval_id,
    ) as rec:
        # Inside the audit block, so a refused attempt leaves an error row.
        _require_decider(request)
        try:
            result = await queue.approve(approval_id, auto=auto)
        except KeyError:
            raise ApprovalNotFound(
                f"approval {approval_id!r} not found",
                details={"approval_id": approval_id},
            ) from None
        except ValueError as exc:
            raise ApprovalAlreadyResolved(
                str(exc),
                details={"approval_id": approval_id},
            ) from None
        rec.after = {"id": approval_id, "state": result.get("state"), "auto": auto}
    return {"approval": result}


@router.post("/{approval_id}/deny")
async def deny_approval(approval_id: str, request: Request) -> dict[str, Any]:
    """Deny one pending entry; no executor runs."""
    queue = _queue(request)
    async with record_action(
        request, category="approval", action="approval.deny", target=approval_id
    ) as rec:
        _require_decider(request)
        try:
            result = await queue.deny(approval_id)
        except KeyError:
            raise ApprovalNotFound(
                f"approval {approval_id!r} not found",
                details={"approval_id": approval_id},
            ) from None
        except ValueError as exc:
            raise ApprovalAlreadyResolved(
                str(exc),
                details={"approval_id": approval_id},
            ) from None
        rec.after = {"id": approval_id, "state": result.get("state")}
    return {"approval": result}


@router.get("/events")
async def approval_events(request: Request) -> StreamingResponse:
    """SSE stream: backfill pending entries then live-tail queue events.

    Pattern mirrors :mod:`hal0.api.routes.events` so the dashboard's
    EventSource handling is identical between the footer event bus and
    the approval inbox. Each frame is ``data: <json>\\n\\n`` where
    ``json`` carries ``kind`` (``enqueued|approved|denied|executed|failed``)
    plus the entry projection.
    """
    queue = _queue(request)

    async def _gen() -> AsyncIterator[str]:
        async with queue.subscribe() as q:
            # Backfill pending state so a fresh subscriber sees the
            # current inbox without polling REST first.
            for entry in queue.list_pending():
                frame = {"kind": "snapshot", "entry": entry}
                yield f"data: {json.dumps(frame)}\n\n"
            # Calls approved in the last hour that then failed, so a page opened
            # after the failure (a reload, another tab) still hears of it.
            for entry in queue.list_recent_failed(_FAILED_BACKFILL_S):
                frame = {"kind": "snapshot", "entry": entry}
                yield f"data: {json.dumps(frame)}\n\n"
            while True:
                if await request.is_disconnected():
                    return
                try:
                    event = await asyncio.wait_for(q.get(), timeout=_KEEPALIVE_S)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                frame = {"kind": event.kind, "entry": event.entry}
                yield f"data: {json.dumps(frame)}\n\n"

    async def _safe_gen() -> AsyncIterator[str]:
        try:
            async for chunk in _gen():
                yield chunk
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                pass
            raise

    return StreamingResponse(
        _safe_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
