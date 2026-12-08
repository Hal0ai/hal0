"""``/api/chat/sessions``: the dashboard Chat screen's conversation list (#4501, ADR-0069).

The source of truth is Hermes's own session store, one per profile, which the gateway
serves at ``/api/sessions`` (``gateway/platforms/api_server.py`` at the pin). hal0 keeps
no copy: a conversation here is a Hermes session of an agent hal0 knows (the default
``hermes`` profile and every ``hermes-profile`` agent), listed, read, renamed and deleted
through :class:`~hal0.bridge.hermes_client.HermesGateway`.

A session id on this surface is ``<agent>:<hermes session id>``, because Hermes session
ids are only unique within one profile. Operator only, like the rest of the dashboard API.
Deleting removes the session and its transcript in Hermes, which is what Hermes's own
delete does; there is no second hal0 record to keep.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from hal0.api.routes.runs import run_service
from hal0.bridge.errors import BridgeError
from hal0.bridge.hermes_client import HermesGateway, HermesRefused
from hal0.errors import BadRequest, Hal0Error, NotFound
from hal0.identity import IdentityStore
from hal0.identity.caller import Caller, require_operator

router = APIRouter()

DEFAULT_AGENT = "hermes"
#: Sessions Hermes holds for hal0's runs; other sources (a Discord channel, the CLI) are not chats here.
SOURCE = "api_server"
LIST_LIMIT = 100
UNTITLED = "New chat"
#: ``run:<run id>`` names the conversation a run belongs to (agent names never hold a colon).
RUN_ALIAS = "run"


class SessionUnavailable(Hal0Error):
    """502 — Hermes could not serve the session request."""

    code = "chat.session_unavailable"
    status = 502


class RenameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)


def _gateway(request: Request) -> HermesGateway:
    gw = getattr(request.app.state, "chat_gateway", None)
    if gw is None:
        gw = HermesGateway()
        request.app.state.chat_gateway = gw
    return gw


def _agents(request: Request) -> list[str]:
    """The agents whose Hermes sessions are chats: the default profile and each profile agent."""
    store = getattr(request.app.state, "identity", None)
    if store is None:
        store = IdentityStore()
        request.app.state.identity = store
    names = [a.name for a in store.list_agents() if a.kind == "hermes-profile"]
    return [DEFAULT_AGENT, *sorted(n for n in names if n != DEFAULT_AGENT)]


def _profile(agent: str) -> str:
    return HermesGateway.profile_of("hermes" if agent == DEFAULT_AGENT else f"hermes/{agent}")


async def _split(request: Request, sid: str) -> tuple[str, str]:
    """``(agent, hermes session id)`` for ``<agent>:<id>``, or for ``run:<run id>``.

    The run form lets the Chat screen name a conversation the moment its first run starts,
    before it knows Hermes's session id: Hermes's run status carries that id.
    """
    agent, sep, hermes_id = sid.partition(":")
    if sep and agent == RUN_ALIAS:
        return await _of_run(request, hermes_id, sid)
    if not sep or not hermes_id or agent not in _agents(request):
        raise NotFound(f"no such conversation: {sid}", code="chat.session_not_found")
    return agent, hermes_id


async def _of_run(request: Request, run_id: str, sid: str) -> tuple[str, str]:
    run = run_service(request).runs.get(run_id)
    if run is None or not run.hermes_run_id:
        raise NotFound(f"no such conversation: {sid}", code="chat.session_not_found")
    agent = run.agent
    status = await _hermes(_gateway(request).get_run(_profile(agent), run.hermes_run_id), sid)
    hermes_id = status.get("session_id") if isinstance(status, dict) else None
    if not hermes_id:
        raise NotFound(f"no such conversation: {sid}", code="chat.session_not_found")
    return agent, str(hermes_id)


def _iso(value: Any) -> str:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, UTC).isoformat()
    return str(value) if value else datetime.fromtimestamp(0, UTC).isoformat()


def _title(row: dict[str, Any]) -> str:
    title = str(row.get("title") or "").strip()
    if title:
        return title
    preview = " ".join(str(row.get("preview") or "").split())
    return preview[:60] if preview else UNTITLED


def _session_json(agent: str, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"{agent}:{row.get('id')}",
        "title": _title(row),
        "agent": agent,
        "project": None,
        "updated_at": _iso(row.get("last_active") or row.get("ended_at") or row.get("started_at")),
    }


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "") if isinstance(p, dict) else str(p)
            for p in content
            if not isinstance(p, dict)
            or p.get("type") in (None, "text", "input_text", "output_text")
        ]
        return "".join(parts)
    return ""


def _turns(agent: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        text = _text(m.get("content")).strip()
        if role not in ("user", "assistant") or not text or m.get("display_kind") == "hidden":
            continue
        turn: dict[str, Any] = {
            "id": str(m.get("id")),
            "role": "user" if role == "user" else "agent",
            "text": text,
        }
        if role == "assistant":
            turn["agent"] = agent
        turns.append(turn)
    return turns


async def _hermes(call: Any, sid: str) -> Any:
    """Run one gateway call; a Hermes 404 is this conversation not existing, the rest a 502."""
    try:
        return await call
    except HermesRefused as exc:
        if exc.hermes_status == 404:
            raise NotFound(f"no such conversation: {sid}", code="chat.session_not_found") from None
        raise SessionUnavailable(exc.message) from None
    except BridgeError as exc:
        raise SessionUnavailable(exc.message) from None


@router.get("/api/chat/sessions")
async def list_sessions(request: Request, _: Caller = Depends(require_operator)) -> dict[str, Any]:
    gw = _gateway(request)
    agents = _agents(request)

    async def one(agent: str) -> list[dict[str, Any]]:
        try:
            rows = await gw.list_sessions(_profile(agent), limit=LIST_LIMIT, source=SOURCE)
        except BridgeError:
            # One profile that is down, unkeyed or not served must not hide the others.
            return []
        return [_session_json(agent, r) for r in rows if r.get("id")]

    groups = await asyncio.gather(*(one(a) for a in agents))
    sessions = [s for g in groups for s in g]
    sessions.sort(key=lambda s: s["updated_at"], reverse=True)
    return {"sessions": sessions}


@router.get("/api/chat/sessions/{sid}")
async def get_session(
    sid: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    agent, hid = await _split(request, sid)
    gw, profile = _gateway(request), _profile(agent)
    row = await _hermes(gw.get_session(profile, hid), sid)
    messages = await _hermes(gw.session_messages(profile, hid), sid)
    return {"session": _session_json(agent, {**row, "id": hid}), "turns": _turns(agent, messages)}


@router.patch("/api/chat/sessions/{sid}")
async def rename_session(
    sid: str, body: RenameBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    agent, hid = await _split(request, sid)
    title = body.title.strip()
    if not title:
        raise BadRequest("title must not be empty", code="chat.invalid_title")
    row = await _hermes(_gateway(request).rename_session(_profile(agent), hid, title), sid)
    return _session_json(agent, {**row, "id": hid})


@router.delete("/api/chat/sessions/{sid}")
async def delete_session(
    sid: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    agent, hid = await _split(request, sid)
    deleted = await _hermes(_gateway(request).delete_session(_profile(agent), hid), sid)
    return {"id": sid, "deleted": bool(deleted)}
