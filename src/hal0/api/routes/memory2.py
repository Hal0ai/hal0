"""2.0 memory: save, recall, get by id, and the automatic (hook) session save.

Mounted under ``/api/memory2`` — beside the 1.x ``/api/memory/*`` surface,
which owns that prefix until the flip (``POST /api/memory/recall`` is a 1.x
route there, so the 2.0 surface cannot share it; the flip re-points this
router's four paths at ``/api/memory``).

Every route authenticates through :mod:`hal0.identity.caller`: an install
key or a run token, and the grants on the caller's agent decide what it may
read and write (:mod:`hal0.memory.layout2`). The engine is reached through
the live provider's Hindsight client, one bank at a time: the 2.0 layout
names its banks (``hal0:shared``, ``hal0:agent:<name>``) and the 1.x
provider's namespace envelope does not apply to them.

The engine call has a five second budget. A hook that saves a session at
the end of an agent's turn must be able to log an error and end, never to
hang (the slice-1 review focus 5): an engine that is down answers
``503 memory.unavailable`` and nothing is written.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Literal, Protocol

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from hal0.api._audit import record_action
from hal0.errors import (
    BadRequest,
    Conflict,
    Forbidden,
    MemoryUnavailable,
    NotFound,
    Unauthorized,
)
from hal0.identity.caller import Caller, require_agent, resolve_caller
from hal0.memory.layout2 import (
    AGENT_TAG_PREFIX,
    INSTALL_TAG_PREFIX,
    PROJECT_TAG_PREFIX,
    RUN_TAG_PREFIX,
    SESSION_KIND,
    SHARED_BANK,
    WRITE_KINDS,
    private_bank,
    project_tag,
    read_scopes,
    write_target,
)
from hal0.memory.promotion import PROMOTED_FROM_PREFIX
from hal0.memory.store2 import Memory2Store
from hal0.memory.write_gate import require_writes_allowed

router = APIRouter(tags=["memory2"])

#: The budget of one engine call, in seconds.
ENGINE_TIMEOUT_S = 5.0

#: The largest number of items one recall answers with.
MAX_RECALL_LIMIT = 20

#: The most memories read back for one saved document.
MAX_DOCUMENT_UNITS = 1000


class MemoryEngine(Protocol):
    """The engine calls the 2.0 memory routes make.

    The live implementation is
    :class:`hal0.memory.hindsight_client.HindsightRestClient`, reached
    through the provider on ``app.state.memory_provider``.
    """

    async def retain_batch(
        self,
        *,
        bank_id: str,
        items: list[dict[str, Any]],
        async_: bool | None = None,
        timeout_s: float | None = None,
    ) -> Any: ...

    async def recall(
        self,
        *,
        bank_id: str,
        query: str,
        tags: list[str] | None = None,
        max_tokens: int = 4096,
    ) -> Any: ...

    async def get_memory(self, *, bank_id: str, memory_id: str) -> Any: ...

    async def list_memories(
        self, *, bank_id: str, limit: int = 50, document_id: str | None = None
    ) -> Any: ...


class SaveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    project: str | None = None
    private: bool = False
    kind: Literal["fact", "decision", "outcome", "plan"] = "fact"
    run_id: str | None = None


class RecallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    project: str | None = None
    limit: int = Field(default=10, ge=1, le=MAX_RECALL_LIMIT)


class PromoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The bank the memory is in. Optional: every bank the caller may read is
    #: searched when it is left out.
    bank: str | None = None


class Turn(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str = ""
    content: str = ""


class SessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript: list[str | Turn] = Field(min_length=1)
    session_id: str = Field(min_length=1, max_length=128)
    project: str | None = None


def _client(request: Request) -> MemoryEngine:
    """The engine client, or a 503 when this box has no engine."""
    provider = getattr(request.app.state, "memory_provider", None)
    client = getattr(provider, "hindsight_client", None) if provider is not None else None
    if client is None:
        raise MemoryUnavailable("the memory engine is not available on this hal0 instance")
    return client  # type: ignore[no-any-return]


def _store(request: Request) -> Memory2Store:
    """The 2.0 memory ledgers."""
    store = getattr(request.app.state, "memory2", None)
    if store is None:
        store = Memory2Store()
        request.app.state.memory2 = store
    return store


def _grant(exc: PermissionError) -> Forbidden:
    """The 403 a refused grant answers with."""
    return Forbidden(str(exc), code=str(exc))


async def _call(awaitable: Any) -> Any:
    """Await one engine call inside the budget; a failure is the typed 503."""
    try:
        async with asyncio.timeout(ENGINE_TIMEOUT_S):
            return await awaitable
    except (TimeoutError, OSError, httpx.HTTPError) as exc:
        raise MemoryUnavailable(f"the memory engine did not answer: {type(exc).__name__}") from exc


def _item(fact: dict[str, Any], bank: str) -> dict[str, Any]:
    """One memory as the API shows it, with its provenance read off its tags."""
    tags = [str(tag) for tag in (fact.get("tags") or [])]
    scores = fact.get("scores") or {}
    score = scores.get("final")
    return {
        "id": fact.get("document_id") or fact.get("id"),
        "text": fact.get("text", ""),
        "timestamp": fact.get("mentioned_at"),
        "bank": bank,
        "tags": tags,
        "agent": _tag_value(tags, AGENT_TAG_PREFIX),
        "install": _tag_value(tags, INSTALL_TAG_PREFIX),
        "run": _tag_value(tags, RUN_TAG_PREFIX),
        "score": float(score) if isinstance(score, (int, float)) else None,
    }


def _tag_value(tags: list[str], prefix: str) -> str | None:
    """The value of the first tag with ``prefix``, or ``None``."""
    for tag in tags:
        if tag.startswith(prefix):
            return tag[len(prefix) :]
    return None


def _turn_text(turn: str | Turn) -> str:
    """The text one turn is stored as."""
    if isinstance(turn, str):
        return turn
    return json.dumps({"role": turn.role, "text": turn.content}, ensure_ascii=False)


def _run_tags(tags: list[str], caller: Caller, run_id: str | None) -> list[str]:
    """The tags with the run stamp of this write.

    The caller's own run wins: a run token may not attribute a write to
    another run. A caller that is not a run may name one.
    """
    out = [tag for tag in tags if not tag.startswith(RUN_TAG_PREFIX)]
    run = caller.run_id or run_id
    if run:
        out.append(f"{RUN_TAG_PREFIX}{run}")
    return out


@router.post("/api/memory2/save")
async def save(
    body: SaveBody, request: Request, caller: Caller = Depends(require_agent)
) -> dict[str, Any]:
    """Save one memory. Returns its id.

    A shared write needs the ``shared`` grant at ``write``; a private one
    (``private: true``) the ``private_write`` grant, and lands in the
    caller's own bank. Every write is stamped with the agent, the install
    and the run it came from.
    """
    try:
        bank, tags = write_target(caller, body.project, body.private)
    except PermissionError as exc:
        raise _grant(exc) from exc
    require_writes_allowed()
    agent = caller.agent
    assert agent is not None  # write_target refuses a caller with no agent
    tags = _run_tags(tags, caller, body.run_id)
    tags.append(body.kind)
    document_id = uuid.uuid4().hex
    item = {
        "content": body.text,
        "document_id": document_id,
        "tags": tags,
        "metadata": {"source": agent.name},
    }
    client = _client(request)
    await _call(client.retain_batch(bank_id=bank, items=[item], async_=True))
    return {"id": document_id, "bank": bank, "tags": tags}


@router.post("/api/memory2/recall")
async def recall(
    body: RecallBody, request: Request, caller: Caller = Depends(require_agent)
) -> dict[str, Any]:
    """Recall what the caller's grants allow. Returns ``{items}``.

    The shared bank is read for the project named (or for the global scope
    when none is), then the caller's own private bank. Every item carries
    the provenance its write was stamped with.
    """
    try:
        scopes = read_scopes(caller, body.project)
    except PermissionError as exc:
        raise _grant(exc) from exc
    client = _client(request)
    items: list[dict[str, Any]] = []
    for bank, tags in scopes:
        answer = await _call(
            client.recall(bank_id=bank, query=body.query, tags=tags, max_tokens=4096)
        )
        for fact in answer.get("results", []) or []:
            items.append(_item(fact, bank))
    items.sort(key=lambda item: item["score"] if item["score"] is not None else -1.0, reverse=True)
    return {"items": items[: body.limit]}


def require_reader(request: Request) -> Caller:
    """The operator or an agent: whoever may read a memory by id."""
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    return caller


@router.get("/api/memory2/{memory_id}")
async def get_memory(
    memory_id: str, request: Request, caller: Caller = Depends(require_reader)
) -> dict[str, Any]:
    """One memory by id.

    The operator reads any bank (the shared one and every agent's own); an
    agent reads only the banks its grants cover, the same as a recall.
    """
    banks: list[str]
    if caller.kind == "operator":
        identity = getattr(request.app.state, "identity", None)
        agents = identity.list_agents() if identity is not None else []
        banks = [SHARED_BANK, *(private_bank(a.name) for a in agents)]
    else:
        try:
            banks = [bank for bank, _tags in read_scopes(caller, None)]
        except PermissionError as exc:
            raise _grant(exc) from exc
    client = _client(request)
    for bank in banks:
        answer = await _find(client, bank, memory_id)
        if answer is not None:
            return _item(answer, bank)
    raise NotFound(f"no such memory: {memory_id}", code="memory.not_found")


@router.post("/api/memory2/{memory_id}/promote")
async def promote_memory(
    memory_id: str,
    request: Request,
    body: PromoteBody | None = None,
    caller: Caller = Depends(require_reader),
) -> dict[str, Any]:
    """Copy one private memory into the shared bank. The original stays.

    The operator may promote a memory from any agent's private bank; an
    agent only from its own, and only when it holds the ``shared`` grant at
    ``write`` (the same grant a shared save needs). The copy carries the
    source's scope, kind and author tags, the promoter's own provenance
    (agent, install and run, as a save stamps them), and
    ``promoted-from:<memory id>`` naming the source; its metadata names the
    source bank and id. Promoting the same memory again writes nothing and
    answers ``already_promoted: true``.

    ``memory_id`` is either id a caller can hold (see :func:`_find`). A memory
    marked wrong is refused with ``409 memory.marked_wrong``.
    """
    wanted = body.bank if body is not None else None
    tags: list[str] = []
    if caller.kind == "operator":
        identity = getattr(request.app.state, "identity", None)
        agents = identity.list_agents() if identity is not None else []
        banks = [private_bank(a.name) for a in agents]
        promoter = "operator"
    else:
        # The write grant is checked before any read: a caller that may not
        # write shared memory learns nothing about the source.
        try:
            _bank, tags = write_target(caller, None, False)
            banks = [b for b, _t in read_scopes(caller, None) if b != SHARED_BANK]
        except PermissionError as exc:
            raise _grant(exc) from exc
        assert caller.agent is not None  # write_target refuses a caller with no agent
        promoter = caller.agent.name
    require_writes_allowed()
    if wanted == SHARED_BANK:
        raise Conflict("that memory is already in the shared bank", code="memory.already_shared")
    if wanted is not None and wanted not in banks:
        raise Forbidden("that bank is not readable by this caller", code="memory.bank_unreadable")
    client = _client(request)
    source: dict[str, Any] | None = None
    source_bank = ""
    for bank in [wanted] if wanted is not None else banks:
        source = await _find(client, bank, memory_id)
        if source is not None:
            source_bank = bank
            break
    if source is None:
        # A memory in the shared bank or in another agent's bank is not found
        # here either: the caller may not read the second, and need not copy
        # the first.
        raise NotFound(f"no such memory: {memory_id}", code="memory.not_found")
    if source.get("state") == "invalidated":
        raise Conflict(
            "that memory is marked wrong; restore it before sharing it", code="memory.marked_wrong"
        )
    source_tags = [str(t) for t in (source.get("tags") or [])]
    kind = next((t for t in source_tags if t in WRITE_KINDS), None)
    if kind is None or SESSION_KIND in source_tags:
        raise BadRequest(
            "only a fact, decision, outcome or plan can be promoted", code="memory.not_promotable"
        )
    store = _store(request)
    # The ledger holds unit ids, whichever id was asked with, so the operator, an
    # agent and automatic promotion never copy the same memory twice. A document
    # shares only the units not shared yet; when its copy exists already and a unit
    # was restored since, the copy is written again whole, because it keeps its id.
    done = store.promoted_ids()
    units = source.get("units") or [source]
    left = [u for u in units if str(u.get("id")) not in done]
    already = not left
    if already:
        document = str(source.get("document_id") or "")
        shared_as = next(
            (i for i in (document, memory_id, str(units[0].get("id"))) if i in done), memory_id
        )
    else:
        shared_as = memory_id
        if "units" in source:
            source = _document(units if memory_id in done else left)
    # The promoter's own stamps only: the scope tag comes from the source.
    provenance = [
        t
        for t in _run_tags(tags, caller, None)
        if t.startswith((AGENT_TAG_PREFIX, INSTALL_TAG_PREFIX, RUN_TAG_PREFIX))
    ]
    if caller.kind == "operator":
        async with record_action(
            request,
            category="memory",
            action="memory.promote",
            target=memory_id,
            message=f"promoted from {source_bank} to {SHARED_BANK}",
        ):
            if not already:
                await _write_copy(client, store, source, source_bank, memory_id, kind, provenance)
    elif not already:
        await _write_copy(client, store, source, source_bank, memory_id, kind, provenance)
    return {
        "id": f"promoted:{shared_as}",
        "bank": SHARED_BANK,
        "from": memory_id,
        "from_bank": source_bank,
        "already_promoted": already,
        "promoted_by": promoter,
    }


async def _write_copy(
    client: MemoryEngine,
    store: Memory2Store,
    source: dict[str, Any],
    source_bank: str,
    memory_id: str,
    kind: str,
    provenance: list[str],
) -> None:
    """Retain the shared copy of ``source`` and record it in the ledger."""
    source_tags = [str(t) for t in (source.get("tags") or [])]
    project = _tag_value(source_tags, PROJECT_TAG_PREFIX)
    author = [t for t in source_tags if t.startswith(AGENT_TAG_PREFIX)]
    tags = [project_tag(project)]
    for t in [*author, *provenance, kind, f"{PROMOTED_FROM_PREFIX}{memory_id}"]:
        if t not in tags:
            tags.append(t)
    item = {
        "content": str(source.get("text") or ""),
        "document_id": f"promoted:{memory_id}",
        "tags": tags,
        "metadata": {
            "source": _tag_value(author, AGENT_TAG_PREFIX) or "",
            "promoted_from_bank": source_bank,
            "promoted_from_id": memory_id,
        },
    }
    await _call(client.retain_batch(bank_id=SHARED_BANK, items=[item], async_=True))
    for unit in source.get("units") or []:
        store.record_promotion(str(unit["id"]), SHARED_BANK)
    store.record_promotion(memory_id, SHARED_BANK)


async def _find(client: MemoryEngine, bank: str, memory_id: str) -> dict[str, Any] | None:
    """One memory by either id a caller can hold, or ``None``.

    The dashboard lists the engine's memory units, each with its own id. An
    agent holds what :func:`save` and :func:`recall` answered: a document id,
    which the engine's single-memory route does not know. A document reads as
    the text of its units, without the ones marked wrong.
    """
    unit = await _get(client, bank, memory_id)
    if unit is not None:
        return unit
    page = await _call(
        client.list_memories(bank_id=bank, limit=MAX_DOCUMENT_UNITS, document_id=memory_id)
    )
    units = [u for u in (page or {}).get("items") or [] if u.get("document_id") == memory_id]
    if not units:
        return None
    return _document(units)


def _document(units: list[dict[str, Any]]) -> dict[str, Any]:
    """The units of one saved document, read as one memory."""
    text = "\n".join(str(u.get("text") or "") for u in units)
    return {**units[0], "text": text, "units": units}


async def _get(client: MemoryEngine, bank: str, memory_id: str) -> dict[str, Any] | None:
    """One memory from one bank, or ``None`` when the bank has no such id."""
    try:
        async with asyncio.timeout(ENGINE_TIMEOUT_S):
            found: dict[str, Any] | None = await client.get_memory(
                bank_id=bank, memory_id=memory_id
            )
            return found
    except httpx.HTTPStatusError as exc:
        # 404: no such id. 400/422: the engine refused the id itself (not a
        # UUID), which is also "no such memory" (#4599). 5xx stays unavailable.
        if exc.response.status_code in (400, 404, 422):
            return None
        raise MemoryUnavailable(f"the memory engine did not answer: {type(exc).__name__}") from exc
    except (TimeoutError, OSError, httpx.HTTPError) as exc:
        raise MemoryUnavailable(f"the memory engine did not answer: {type(exc).__name__}") from exc


@router.post("/api/memory2/session")
async def session(
    body: SessionBody, request: Request, caller: Caller = Depends(require_agent)
) -> dict[str, Any]:
    """Save an agent session's turns. Always private.

    The hook that fires at the end of a session sends the whole history; the
    turns already saved are not sent again. Every new turn is one write, and
    the engine call is one: an engine that is down leaves nothing written.
    """
    try:
        bank, tags = write_target(caller, body.project, True)
    except PermissionError as exc:
        raise _grant(exc) from exc
    require_writes_allowed()
    agent = caller.agent
    assert agent is not None  # write_target refuses a caller with no agent
    tags.append(SESSION_KIND)
    store = _store(request)
    seen = store.seen_turns(agent.name, body.session_id)
    new = [
        (str(index), turn) for index, turn in enumerate(body.transcript) if str(index) not in seen
    ]
    if not new:
        return {"saved": 0, "skipped": len(body.transcript)}
    # The document id needs no agent part: a session save always lands in the
    # caller's own private bank, which no other agent writes.
    items = [
        {
            "content": _turn_text(turn),
            "document_id": f"{body.session_id}:{index}",
            "tags": tags,
            "metadata": {"source": agent.name, "session_id": body.session_id},
        }
        for index, turn in new
    ]
    client = _client(request)
    await _call(client.retain_batch(bank_id=bank, items=items, async_=True))
    store.record_turns(
        agent.name, body.session_id, [(index, f"{body.session_id}:{index}") for index, _ in new]
    )
    return {"saved": len(new), "skipped": len(body.transcript) - len(new)}


__all__ = [
    "ENGINE_TIMEOUT_S",
    "MAX_RECALL_LIMIT",
    "MemoryEngine",
    "PromoteBody",
    "RecallBody",
    "SaveBody",
    "SessionBody",
    "Turn",
    "router",
]
