"""Memory piece: recall and automatic session save on hal0's 2.0 memory routes.

Hermes's ``on_session_end`` hook carries no transcript, so the last
``conversation_history`` seen by ``post_llm_call`` is kept per session and sent
when the session ends.
"""

from __future__ import annotations

import json
import threading
from typing import Any
from urllib.parse import quote

from . import _http

_lock = threading.Lock()
_history: dict[str, list[dict[str, Any]]] = {}
MAX_TURNS = 400

RECALL_SCHEMA = {
    "name": "hal0_recall",
    "description": "Search hal0 memory for facts, decisions and outcomes.",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["query"],
    },
}
SAVE_SCHEMA = {
    "name": "hal0_remember",
    "description": "Save a fact, decision, outcome or plan to hal0 memory.",
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "kind": {"type": "string", "enum": ["fact", "decision", "outcome", "plan"]},
            "private": {"type": "boolean"},
        },
        "required": ["text"],
    },
}
PROMOTE_SCHEMA = {
    "name": "hal0_promote",
    "description": (
        "Copy one of this agent's private memories into shared memory. The private "
        "copy stays. Needs the shared-write grant."
    ),
    "parameters": {
        "type": "object",
        "properties": {"id": {"type": "string", "description": "id of a private memory"}},
        "required": ["id"],
    },
}


def _project(args: dict[str, Any]) -> str | None:
    return args.get("project") or _http.project()


def recall(args: dict[str, Any], **_: Any) -> str:
    body: dict[str, Any] = {"query": args["query"], "limit": int(args.get("limit") or 10)}
    if (project := _project(args)) is not None:
        body["project"] = project
    return json.dumps(_http.call("POST", "/api/memory2/recall", body))


def remember(args: dict[str, Any], **_: Any) -> str:
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return json.dumps({"error": "hal0_remember needs the argument 'text': the fact to save"})
    explicit = "private" in args
    body: dict[str, Any] = {
        "text": text,
        "kind": args.get("kind", "fact"),
        "private": bool(args.get("private", False)),
    }
    if (project := _project(args)) is not None:
        body["project"] = project
    if (rid := _http.run_id()) is not None:
        body["run_id"] = rid
    try:
        return json.dumps(_http.call("POST", "/api/memory2/save", body))
    except _http.Hal0Error as exc:
        # A new profile holds private_write and no shared grant. The model does
        # not know its grants, so a shared save the caller may not make is
        # retried once as private, unless the model asked for shared on purpose.
        if explicit or exc.status != 403 or "grant.memory.shared" not in exc.message:
            raise
    body["private"] = True
    result = _http.call("POST", "/api/memory2/save", body)
    out = dict(result) if isinstance(result, dict) else {"result": result}
    out["saved_as"] = "private"
    out["note"] = (
        "Saved to this agent's private memory, not shared memory: this agent may not "
        "write shared memory. Tell the user it was saved privately."
    )
    return json.dumps(out)


def promote(args: dict[str, Any], **_: Any) -> str:
    memory_id = args.get("id")
    if not isinstance(memory_id, str) or not memory_id.strip():
        return json.dumps({"error": "hal0_promote needs the argument 'id': the memory to share"})
    path = f"/api/memory2/{quote(memory_id.strip(), safe='')}/promote"
    return json.dumps(_http.call("POST", path, {}))


def on_post_llm_call(*, session_id: str = "", conversation_history: Any = None, **_: Any) -> None:
    if not session_id or not isinstance(conversation_history, list):
        return
    turns = [
        {"role": str(m.get("role", "")), "content": str(m.get("content") or "")}
        for m in conversation_history[-MAX_TURNS:]
        if isinstance(m, dict) and m.get("content")
    ]
    with _lock:
        _history[session_id] = turns


def on_session_end(*, session_id: str = "", **_: Any) -> None:
    with _lock:
        turns = _history.pop(session_id, [])
    if not session_id or not turns:
        return
    body: dict[str, Any] = {"transcript": turns, "session_id": session_id}
    if (project := _http.project()) is not None:
        body["project"] = project
    try:
        _http.call("POST", "/api/memory2/session", body, timeout=10.0)
    except Exception:
        # The failure stays inside the bundle.
        return


def register(ctx: Any) -> None:
    ctx.register_tool("hal0_recall", "hal0", RECALL_SCHEMA, recall)
    ctx.register_tool("hal0_remember", "hal0", SAVE_SCHEMA, remember)
    ctx.register_tool("hal0_promote", "hal0", PROMOTE_SCHEMA, promote)
    ctx.register_hook("post_llm_call", on_post_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
