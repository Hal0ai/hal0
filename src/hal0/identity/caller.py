"""Who is calling: operator, agent install, or agent run.

One place turns a request into a :class:`Caller`; routes depend on
:func:`require_operator`, :func:`require_agent` or :func:`require_grant`
instead of reading headers themselves.

Credentials:

* operator: the dashboard session cookie, the admin key, or (when auth is
  off) any request that carries no bearer at all -- the same posture the
  1.x gate applies. Resolved by :func:`hal0.api.auth.resolve_principal`.
* agent install: ``Authorization: Bearer h0k_...``.
* agent run: a run token issued by the run tree (lane D), resolved through
  the :class:`RunTokenResolver` set at app start.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from fastapi import Depends, Request

from hal0.errors import Forbidden, Unauthorized
from hal0.identity.records import KEY_PREFIX, Agent, IdentityStore, Install

if TYPE_CHECKING:
    from collections.abc import Callable

#: An install's ``last_seen`` is written at most this often.
TOUCH_INTERVAL_S = 60.0


@dataclass(frozen=True)
class Caller:
    kind: Literal["operator", "agent", "run"]
    agent: Agent | None = None
    install: Install | None = None
    run_id: str | None = None
    parent_run_id: str | None = None


class RunTokenResolver(Protocol):
    def resolve(self, token: str) -> Caller | None: ...


_lock = threading.Lock()
_last_touch: dict[str, float] = {}


def _store(request: Request) -> IdentityStore:
    store = getattr(request.app.state, "identity", None)
    if store is None:
        store = IdentityStore()
        request.app.state.identity = store
    return store


def _bearer(request: Request) -> str | None:
    from hal0.api.auth import bearer_token

    return bearer_token(request.headers)


def _touch_throttled(store: IdentityStore, install_id: str) -> None:
    now = time.monotonic()
    with _lock:
        if now - _last_touch.get(install_id, -TOUCH_INTERVAL_S) < TOUCH_INTERVAL_S:
            return
        _last_touch[install_id] = now
    store.touch(install_id)


def _resolve_operator(request: Request) -> Caller | None:
    from hal0.api.auth import require_auth_enabled, resolve_principal

    if _bearer(request) is None and not require_auth_enabled():
        return Caller(kind="operator")
    principal = resolve_principal(dict(request.scope), verify_bridge=False)
    return Caller(kind="operator") if principal.tier == "admin" else None


def resolve_caller(request: Request) -> Caller | None:
    """The caller, or ``None`` when the request carries no valid credential."""
    token = _bearer(request)
    if token is not None and token.startswith(KEY_PREFIX):
        store = _store(request)
        install = store.find_install_by_key(token)
        if install is None or install.revoked_at is not None:
            return None
        agent = store.get_agent(install.agent)
        if agent is None:
            return None
        _touch_throttled(store, install.id)
        return Caller(kind="agent", agent=agent, install=install)
    if token is not None:
        resolver: RunTokenResolver | None = getattr(request.app.state, "run_tokens", None)
        if resolver is not None:
            caller = resolver.resolve(token)
            if caller is not None:
                return caller
    return _resolve_operator(request)


def require_operator(request: Request) -> Caller:
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    if caller.kind != "operator":
        raise Forbidden("this credential cannot do that", code="auth.forbidden")
    return caller


def require_agent(request: Request) -> Caller:
    """An install key or run token. The operator is not an agent."""
    caller = resolve_caller(request)
    if caller is None:
        raise Unauthorized("credentials required", code="auth.required")
    if caller.kind == "operator":
        raise Forbidden("this credential cannot do that", code="auth.forbidden")
    return caller


def require_grant(tool: str) -> Callable[..., Caller]:
    """A dependency that admits an agent whose grants name ``tool``."""

    def dependency(caller: Caller = Depends(require_agent)) -> Caller:
        if caller.agent is None or tool not in caller.agent.grants.tools:
            raise Forbidden(f"grant missing: {tool}", {"tool": tool}, code="grant.missing")
        return caller

    return dependency
