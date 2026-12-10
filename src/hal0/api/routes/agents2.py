"""2.0 agents and installs (operator only), plus ``GET /api/me``.

Additive beside the 1.x ``/api/agents`` router, which owns that prefix until
the flip; these routes live under ``/api/identity``. Every route here
authenticates through :mod:`hal0.identity.caller`, so the exposure rule for
this prefix is OPEN and the dependencies do the work.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from hal0.agents import instructions as agent_instructions
from hal0.agents.hermes_profile_create import DEFAULT_SLOT, ProfileCreateError, create_profile
from hal0.api._audit import record_action
from hal0.errors import BadRequest, Conflict, NotFound
from hal0.identity import Agent, AgentKind, Grants, IdentityStore, Install
from hal0.identity.caller import Caller, require_agent, require_operator

log = structlog.get_logger(__name__)
router = APIRouter(tags=["identity"])

KEY_SHOWN_WARNING = "shown once; less safe than sign-in"


class GrantsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slots: list[str] = []
    default_slot: str = ""
    shared: Literal["none", "read", "write"] = "none"
    private_read: bool = False
    private_write: bool = False
    tools: list[str] = []
    may_run: list[str] = []

    def to_grants(self) -> Grants:
        return Grants.from_dict(self.model_dump())


class CreateAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: AgentKind
    grants: GrantsBody = Field(default_factory=GrantsBody)


class CreateHermesProfileBody(BaseModel):
    """The name and the slot the profile talks to. Nothing else is accepted."""

    model_config = ConfigDict(extra="forbid")

    name: str
    slot: str = DEFAULT_SLOT


class CreateInstallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    memory_mode: Literal["hooks", "tools-only"] = "hooks"


def _store(request: Request) -> IdentityStore:
    store = getattr(request.app.state, "identity", None)
    if store is None:
        store = IdentityStore()
        request.app.state.identity = store
    return store


def _agent_json(agent: Agent) -> dict[str, Any]:
    return {
        "name": agent.name,
        "kind": agent.kind,
        "grants": agent.grants.to_dict(),
        "created_at": agent.created_at.isoformat(),
    }


def _install_json(install: Install) -> dict[str, Any]:
    """An install as the API shows it. Never carries a key or a key hash."""
    return {
        "id": install.id,
        "agent": install.agent,
        "label": install.label,
        "memory_mode": install.memory_mode,
        "created_at": install.created_at.isoformat(),
        "last_seen": install.last_seen.isoformat() if install.last_seen else None,
        "revoked_at": install.revoked_at.isoformat() if install.revoked_at else None,
    }


def _known_agent(store: IdentityStore, name: str) -> Agent:
    agent = store.get_agent(name)
    if agent is None:
        raise NotFound(f"no such agent: {name}", code="agent.not_found")
    return agent


def _known_install(store: IdentityStore, install_id: str) -> Install:
    install = store.get_install(install_id)
    if install is None:
        raise NotFound(f"no such install: {install_id}", code="install.not_found")
    return install


@router.get("/api/me")
def me(caller: Caller = Depends(require_agent)) -> dict[str, Any]:
    """Who the presented agent credential belongs to."""
    assert caller.agent is not None
    return {
        "kind": caller.kind,
        "agent": caller.agent.name,
        "install": caller.install.label if caller.install else None,
        "run_id": caller.run_id,
    }


@router.get("/api/identity/agents")
def list_agents(request: Request, _: Caller = Depends(require_operator)) -> dict[str, Any]:
    return {"agents": [_agent_json(a) for a in _store(request).list_agents()]}


@router.post("/api/identity/agents", status_code=201)
async def create_agent(
    body: CreateAgentBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    store = _store(request)
    async with record_action(request, category="identity", action="agent.create", target=body.name):
        try:
            agent = store.create_agent(body.name, body.kind, body.grants.to_grants())
        except ValueError as exc:
            raise BadRequest(str(exc), code="agent.invalid") from exc
    return _agent_json(agent)


@router.post("/api/identity/agents/hermes-profile", status_code=201)
async def create_hermes_profile(
    body: CreateHermesProfileBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    """Make a Hermes profile and its agent record. The key is never in the answer."""
    store = _store(request)
    mirror = True
    try:
        async with record_action(
            request, category="identity", action="agent.create_hermes_profile", target=body.name
        ):
            try:
                agent = await asyncio.to_thread(create_profile, store, body.name, body.slot)
            except ProfileCreateError as exc:
                # Busy: another create holds the lock and its own finally mirrors (or drops)
                # its profile. A pass from here could only see that profile half made.
                mirror = exc.code != "agent.busy"
                error = Conflict if exc.conflict else BadRequest
                raise error(str(exc), code=exc.code) from exc
    finally:
        # Mirror the profile's API key into hal0-api's environment and registry now, so a run
        # started right after create works without a restart; after a rollback the same pass
        # drops anything a concurrent reconcile mirrored for the vanished profile.
        if mirror:
            await _mirror_hermes_profiles(request)
    return _agent_json(agent)


async def _mirror_hermes_profiles(request: Request) -> None:
    """Run the Hermes upstream reconcile in-process. Best effort: the periodic pass retries."""
    from hal0.agents.hermes_upstreams import sync_hermes_upstreams

    registry = getattr(request.app.state, "upstreams", None)
    if registry is None:
        return
    try:
        await sync_hermes_upstreams(
            registry, model_cache=getattr(request.app.state, "upstream_models", None)
        )
    except Exception as exc:
        log.warning("agents.hermes_upstreams_sync_failed", error=type(exc).__name__)


class InstructionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


def _hermes_profile_agent(store: IdentityStore, name: str) -> Agent:
    agent = _known_agent(store, name)
    if agent.kind != "hermes-profile":
        raise BadRequest("only a Hermes profile has instructions", code="agent.not_hermes_profile")
    return agent


def _instructions_error(exc: agent_instructions.InstructionsError) -> Exception:
    error = NotFound if exc.missing else BadRequest
    return error(exc.message, code=exc.code)


@router.get("/api/identity/agents/{name}/instructions")
async def get_instructions(
    name: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    """The agent's standing instructions: the text of its profile's ``SOUL.md``."""
    _hermes_profile_agent(_store(request), name)
    try:
        text = await asyncio.to_thread(agent_instructions.read, name)
    except agent_instructions.InstructionsError as exc:
        raise _instructions_error(exc) from exc
    return {"name": name, "text": text, "cap_bytes": agent_instructions.INSTRUCTIONS_CAP}


@router.put("/api/identity/agents/{name}/instructions")
async def put_instructions(
    name: str, body: InstructionsBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    """Replace the agent's standing instructions. The audit records the byte count, not the text."""
    _hermes_profile_agent(_store(request), name)
    async with record_action(
        request, category="identity", action="agent.instructions", target=name
    ) as rec:
        try:
            size = await asyncio.to_thread(agent_instructions.write, name, body.text)
        except agent_instructions.InstructionsError as exc:
            raise _instructions_error(exc) from exc
        rec.after = {"bytes": size}
    return {"name": name, "bytes": size}


@router.patch("/api/identity/agents/{name}/grants")
async def patch_grants(
    name: str, body: GrantsBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    store = _store(request)
    before = _known_agent(store, name)
    async with record_action(
        request,
        category="identity",
        action="agent.grants",
        target=name,
        before=before.grants.to_dict(),
    ) as rec:
        agent = store.update_grants(name, body.to_grants())
        rec.after = agent.grants.to_dict()
    return _agent_json(agent)


@router.get("/api/identity/agents/{name}/installs")
def list_installs(
    name: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    store = _store(request)
    _known_agent(store, name)
    return {"installs": [_install_json(i) for i in store.list_installs(name)]}


@router.post("/api/identity/agents/{name}/installs", status_code=201)
async def add_install(
    name: str, body: CreateInstallBody, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    """The generic-MCP path: the key is in this response and nowhere else."""
    store = _store(request)
    _known_agent(store, name)
    async with record_action(
        request,
        category="identity",
        action="install.key_shown",
        target=f"{name}/{body.label}",
    ):
        try:
            install, key = store.add_install(name, body.label, body.memory_mode)
        except ValueError as exc:
            raise Conflict(str(exc), code="install.label_in_use") from exc
    return {**_install_json(install), "key": key, "warning": KEY_SHOWN_WARNING}


@router.post("/api/identity/installs/{install_id}/revoke")
async def revoke_install(
    install_id: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    store = _store(request)
    install = _known_install(store, install_id)
    async with record_action(
        request,
        category="identity",
        action="install.revoke",
        target=f"{install.agent}/{install.label}",
    ):
        store.revoke_install(install_id)
    return _install_json(_known_install(store, install_id))


@router.post("/api/identity/installs/{install_id}/rotate")
async def rotate_install(
    install_id: str, request: Request, _: Caller = Depends(require_operator)
) -> dict[str, Any]:
    store = _store(request)
    install = _known_install(store, install_id)
    async with record_action(
        request,
        category="identity",
        action="install.key_shown",
        target=f"{install.agent}/{install.label}",
        message="key rotated",
    ):
        try:
            key = store.rotate_install(install_id)
        except ValueError as exc:
            raise Conflict(str(exc), code="install.revoked") from exc
    return {
        **_install_json(_known_install(store, install_id)),
        "key": key,
        "warning": KEY_SHOWN_WARNING,
    }
