"""KB-1 / §1 authentication: principal resolution, posture, enforcement.

Three-tier, deny-by-default auth built around one classification table
(:mod:`hal0.security.exposure`, seam S9). This module owns:

- :class:`AuthPrincipal` — the resolved identity of a request (``anon`` /
  ``client`` / ``admin``, plus ``bridge`` for an agent-bridge client key and
  ``agent`` for the key of one of the box's own agents).
- Key resolution: cookie -> ``Authorization: Bearer`` -> ``?api_key=``,
  in that priority order (browsers can't set headers on a WebSocket
  upgrade, hence the query-param fallback for WS/SSE).
- :func:`require_auth_enabled` — the rollout posture. Defaults to
  enforcing only when the bind host is non-loopback or a key has been
  configured, so the existing ~700-test TestClient suite (loopback,
  no keys) keeps running dev-open, unchanged.
- :class:`AuthEnforcementMiddleware` — the pure-ASGI gate wired into
  ``create_app()`` right after ``log_scrub.install(app)``. Handles both
  ``http`` (incl. SSE, which is just a long-lived GET) and ``websocket``
  scopes; a denied WebSocket is rejected pre-accept with close code 4403.
  An admitted one stays registered with :mod:`hal0.api.live_sockets`, which
  closes it with 4401 once a key rotation or session expiry means its
  credential would no longer pass this gate (#2801). A streaming HTTP
  response (SSE) is held to the same rule and ended (#2816).

Posture-coupled ADMIN gate (#1822, H1/H3)
------------------------------------------
``require_auth_enabled()`` OFF does not mean "every request is anon-open"
any more. hal0-api binds ``0.0.0.0:8080`` by default (``install.sh``), so
the shipped combination — auth off, bind wide open — let any device on the
LAN drive every ADMIN-class route (model pulls, slot deletes, config
writes, approval execution) with zero credential. :func:`_lan_admin_gate`
closes that gap without touching the ``require_auth`` toggle itself: an
ADMIN-classified request is treated exactly as if enforcement were on
(needs an admin session/key) whenever ALL of these hold —

1. an admin key has been configured (:func:`has_admin_key`) — otherwise
   there would be no way to satisfy the requirement at all, the same
   first-run chicken-egg :class:`~hal0.security.exposure.AuthClass`
   ``BOOTSTRAP`` already carves out;
2. the box is bound beyond loopback (:func:`hal0.config.network.is_loopback_bind`
   is false); and
3. *this request's* own peer did not arrive over loopback.

A loopback-bound box, or a loopback-originating request against a
LAN-bound box (the operator at the console), stays fully frictionless —
"auth off" still means "open on loopback". ``BOOTSTRAP`` routes (the
installer) are gated the same way: condition 1 already keeps them open
until a key exists, and after that they are ADMIN routes. ``OPEN``/``CLIENT``
routes are unaffected either way -- but note the gate is per *class*, not per
method: an ADMIN-classified ``GET`` (settings, memory, approvals, the
activity/log streams) is refused exactly like an ADMIN mutation.
:func:`admin_gated` and :func:`admin_sign_in_required` report the
per-caller outcome on ``GET /api/auth/status`` so the dashboard can ask
for the key at the front door instead of rendering pages whose reads all
401.

The ComfyUI GPU gate's token (#3058)
------------------------------------
The ``hal0_gpu_gate`` node in the img container is not an operator and never
holds the admin key. :mod:`hal0.comfyui.gate_credential` mints it a token of
its own, which admits exactly its four requests (:data:`_GATE_REQUESTS`), from
the box itself only, when the ADMIN gate would refuse them, and marks the request with
:data:`GATE_SCOPE_KEY` so the switch handler holds it to image mode. The token
is not a tier: :func:`resolve_principal` never returns it, so it opens no
other route, no WebSocket and no stream.

The bridge's own credential (ADR-0043)
--------------------------------------
A bridge client (a coding agent on another machine) carries a key of its own,
``hal0bk_<name>.<token>``. The operator mints it, and ``bridge.db``
(:mod:`hal0.bridge.store`) keeps only its hash. :func:`resolve_principal`
accepts it from ``Authorization: Bearer`` only, never from ``?api_key=``, and
resolves it to the ``bridge`` tier carrying the client's name and scopes; a
revoked, rotated-out or unknown key resolves to ``anon``. The tier opens the
BRIDGE class (``/mcp/agents``, ``GET /api/bridge/me``, ``/api/memory/compat``)
and the MCP mounts its scopes name (:data:`BRIDGE_SCOPE_PREFIXES`); every other
route refuses it with 403. Both checks run ahead of the dev-open bypass: a
BRIDGE-class request is never waved through, and a bridge key is held to its
scopes on a box with auth off as well. OPEN routes stay open to it, as to
anyone. On a BRIDGE-class path the middleware checks the tier only, not the
key's scopes (:func:`_verdict`), so a BRIDGE surface that needs a scope checks
it in its handlers, as ``/api/memory/compat`` does for ``memory``
(:func:`hal0.api.routes.memory_compat.require_memory_bridge`).

``[bridge].enabled`` is recorded here when hal0-api boots
(:func:`set_bridge_enabled`). While it is off no bridge key verifies, and the
store is not even opened for one. A request the middleware admits as a bridge
principal carries that principal on its ASGI scope
(:data:`BRIDGE_PRINCIPAL_SCOPE_KEY`), and the handlers behind it (the MCP
identity resolvers, ``GET /api/bridge/me``) read it there through
:func:`judged_principal` instead of verifying the key again. Only
:func:`_still_admitted` verifies a second time, live, so revoking a key ends
the streams it opened.

The box's own agents' credential (ADR-0065)
-------------------------------------------
One of the box's own agents (``hermes``, ``pi``) can carry a key of its own,
``hal0ag_<agent>.<token>``, kept as a hash in the ``agent_keys`` table of
``bridge.db``. :func:`resolve_principal` accepts it from ``Authorization:
Bearer`` only, never from ``?api_key=``, and resolves it to the ``agent`` tier
carrying the agent's name; a revoked, re-issued-over or unknown key resolves to
``anon``. Outside OPEN routes the tier is admitted on exactly three things
(:func:`agent_admits`): the ``/mcp/admin`` and ``/mcp/memory`` mounts, every
CLIENT-class route, and the memory plugin's own requests
(:data:`hal0.security.exposure.AGENT_MEMORY_ROUTES`). Every other route
refuses it with 403: the rest of the ADMIN class, the BRIDGE class, the
BOOTSTRAP class, and the approval routes. Like a bridge key it is judged ahead
of the dev-open bypass, at every posture, so it never reaches more than its
tier on a box with auth off. A request admitted as an agent principal carries
it on its ASGI scope (:data:`AGENT_PRINCIPAL_SCOPE_KEY`), read back through
:func:`judged_principal`. An agent key verifies whether or not ``[bridge]`` is
enabled: the table only shares the bridge's file. While the bridge is off and
``bridge.db`` does not exist, no agent key verifies and the file is not
created on a request's behalf.

Who may decide an approval (ADR-0048)
-------------------------------------
Approving a gated call needs more than the ADMIN tier, or a key holder could
approve its own. :func:`approval_decision_refusal` is that check, and the two
decision routes run it at every posture. It is the one place ``source`` decides
anything. The root CLI does not come through here at all
(:mod:`hal0.mcp.approval_socket`).

The browser session cookie is **reused, not reimplemented**: minting and
verification both delegate to :mod:`hal0.api.agents._auth` (one
HMAC-SHA256 cookie scheme), so
there is exactly one cookie scheme and one secret file in the whole app. A
valid session cookie resolves to the ``admin`` tier — it's the local
operator's browser dashboard session, per ``spec-kb1-auth.md``.

Deliberately NOT covered here (deferred, see the KB-1 delivery report):
- Per-endpoint ``?api_key=`` coverage for every WS/SSE route (step 4) --
  the resolver above already reads ``?api_key=`` generically for ANY
  request, so this already works; step 4 is about auditing each
  individual streaming endpoint's UX around it, not the resolution logic.
- The §22 Settings Security page (step 5).
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs

import structlog

from hal0.api import live_sockets
from hal0.api.agents._auth import SESSION_COOKIE_NAME, verify_session_cookie
from hal0.bridge.keys import AGENT_KEY_PREFIX, KEY_PREFIX, SCOPE_SERVERS, is_reserved_name
from hal0.comfyui.gate_version import GATE_USER_AGENT_PREFIX, GATE_VERSION_HEADER
from hal0.config.network import bind_host, is_loopback_bind
from hal0.identity.records import MODEL_KEY_PREFIX
from hal0.security.exposure import AuthClass, agent_memory_route, classify

if TYPE_CHECKING:
    from hal0.bridge.store import BridgeStore

log = structlog.get_logger(__name__)

Tier = Literal["anon", "client", "admin", "bridge", "agent"]

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class AuthPrincipal:
    """The resolved identity of an in-flight request.

    ``source`` is diagnostic (audit logging / debugging), with one exception:
    :func:`approval_decision_refusal` reads it, because deciding an approval
    needs a session and not merely the tier (ADR-0048). Everywhere else
    ``tier`` is what authorizes, and for a bridge principal so is ``scopes``.

    ``name`` and ``scopes`` are set for the ``bridge`` tier: the bridge
    client's name and the scopes it was granted (ADR-0043). ``name`` is also
    set for the ``agent`` tier, the agent's name (ADR-0065); its ``scopes``
    stay empty, because the tier, not a scope, says what it opens. Every other
    tier leaves both empty.
    """

    tier: Tier
    source: str = "none"
    name: str | None = None
    scopes: frozenset[str] = frozenset()


ANON: AuthPrincipal = AuthPrincipal(tier="anon", source="none")


# ---------------------------------------------------------------------------
# Keys + posture


def _env_key(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _admin_key() -> str | None:
    return _env_key("HAL0_ADMIN_KEY")


def _client_key() -> str | None:
    return _env_key("HAL0_CLIENT_KEY")


def has_admin_key() -> bool:
    """True iff an operator has configured ``HAL0_ADMIN_KEY``.

    Used both by :func:`require_auth_enabled` (posture derivation) and by
    the enforcement middleware's BOOTSTRAP handling (installer routes
    stay open only until this flips true).
    """
    return _admin_key() is not None


def _consteq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def verify_admin_key(candidate: str) -> bool:
    """True iff ``candidate`` matches the configured admin key (or there's none)."""
    admin = _admin_key()
    return admin is not None and bool(candidate) and _consteq(candidate, admin)


def _tier_for_key(candidate: str) -> Tier | None:
    """Resolve a presented key to a tier, or ``None`` if it matches nothing.

    Admin key is checked first: an admin key presented anywhere a client
    key would be accepted should still resolve to the more powerful tier,
    not be rejected for "being the wrong kind of key".
    """
    if not candidate:
        return None
    admin = _admin_key()
    if admin is not None and _consteq(candidate, admin):
        return "admin"
    client = _client_key()
    if client is not None and _consteq(candidate, client):
        return "client"
    return None


def require_auth_enabled() -> bool:
    """The rollout posture: should the enforcement middleware do anything?

    Precedence (highest first):

    1. ``HAL0_REQUIRE_AUTH`` env var (``1``/``true``/``yes``/``on`` or
       ``0``/``false``/``no``/``off``) — an explicit runtime override.
    2. The persisted ``[security].require_auth`` config toggle the
       dashboard Security page writes (``PUT /api/auth/require``).
    3. **OFF** — the shipped default (operator decision 2026-07-19): hal0
       runs trusted-LAN-open unless auth is explicitly enabled.

    This inverts KB-1's original derived default (auto-enable on a
    non-loopback bind OR when a key was configured). That auto-on locked
    operators out of a dashboard that shipped no login UI (finding O19),
    so they disabled auth wholesale to use the product — the posture
    defeated itself. Auth is now explicit-enable only; the enforcement
    machinery, keys, and login flow are all unchanged once it IS enabled.
    """
    raw = os.environ.get("HAL0_REQUIRE_AUTH", "").strip().lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False

    persisted = _config_require_auth()
    if persisted is not None:
        return persisted

    return False


# Cheap live read of the persisted ``[security].require_auth`` toggle for
# the per-request enforcement hot path. Cached on ``(path, mtime)`` so the
# common configured-box case doesn't re-parse hal0.toml on every request,
# yet a Security-page toggle (which rewrites the file, bumping its mtime)
# is picked up on the very next request — no restart, no reload call.
_require_auth_cache: tuple[str, float, bool | None] | None = None


def _config_require_auth() -> bool | None:
    """Return the persisted ``[security].require_auth`` value, or ``None``.

    ``None`` means *unset* (no config file, no ``[security]`` table, or a
    malformed config) — the caller then applies the OFF default. This is
    best-effort by design: a broken hal0.toml must never make the auth
    gate raise on the request path.
    """
    global _require_auth_cache
    try:
        from hal0.config import paths

        target = str(paths.hal0_toml())
        try:
            mtime = os.stat(target).st_mtime
        except OSError:
            return None  # no config file on disk → unset

        cached = _require_auth_cache
        if cached is not None and cached[0] == target and cached[1] == mtime:
            return cached[2]

        from hal0.config.loader import load_hal0_config

        value = load_hal0_config().security.require_auth
        _require_auth_cache = (target, mtime, value)
        return value
    except Exception:  # pragma: no cover - defensive; never fail the gate
        return None


def trust_forwarded_for_enabled() -> bool:
    """Should caller-IP attribution (the login/rotate rate limiter) read
    ``X-Forwarded-For`` instead of the raw TCP peer? (GH #1476)

    Precedence (highest first), mirroring :func:`require_auth_enabled`:

    1. ``HAL0_TRUST_FORWARDED_FOR`` env var — an explicit runtime override.
    2. The persisted ``[security].trust_forwarded_for`` config toggle.
    3. **OFF** — the safe default. Behind a reverse proxy every direct
       peer is the proxy's own IP, so the raw peer collapses every real
       caller onto one shared rate-limit bucket (one guesser 429-locks
       everyone out) — but honouring the header unconditionally lets ANY
       caller pick its own bucket by forging it. This is opt-in only for
       an operator who has verified their reverse proxy strips/overwrites
       any client-supplied ``X-Forwarded-For`` (Traefik/nginx/Caddy do
       this in their default configurations).
    """
    raw = os.environ.get("HAL0_TRUST_FORWARDED_FOR", "").strip().lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False

    persisted = _config_trust_forwarded_for()
    if persisted is not None:
        return persisted

    return False


# Same cheap live-read-with-mtime-cache pattern as ``_config_require_auth``.
_trust_forwarded_for_cache: tuple[str, float, bool | None] | None = None


def _config_trust_forwarded_for() -> bool | None:
    """Return the persisted ``[security].trust_forwarded_for`` value, or
    ``None`` if unset/unreadable. Best-effort — see ``_config_require_auth``."""
    global _trust_forwarded_for_cache
    try:
        from hal0.config import paths

        target = str(paths.hal0_toml())
        try:
            mtime = os.stat(target).st_mtime
        except OSError:
            return None  # no config file on disk → unset

        cached = _trust_forwarded_for_cache
        if cached is not None and cached[0] == target and cached[1] == mtime:
            return cached[2]

        from hal0.config.loader import load_hal0_config

        value = load_hal0_config().security.trust_forwarded_for
        _trust_forwarded_for_cache = (target, mtime, value)
        return value
    except Exception:  # pragma: no cover - defensive; never fail the gate
        return None


# ---------------------------------------------------------------------------
# The bridge's own credential (ADR-0043) — see the module docstring.

#: The MCP mount each bridge scope opens, derived from the one scope table
#: (:data:`hal0.bridge.keys.SCOPE_SERVERS`). ``agents`` has no entry: every
#: bridge client holds it, and the BRIDGE class (``/mcp/agents``,
#: ``GET /api/bridge/me``) admits the tier itself.
BRIDGE_SCOPE_PREFIXES: Mapping[str, str] = MappingProxyType(
    {scope: mount for scope, (_server, mount) in SCOPE_SERVERS.items() if scope != "agents"}
)

#: Set on the ASGI scope of a request the middleware admitted as a bridge
#: principal: the :class:`AuthPrincipal` it was judged as. Handlers read it
#: through :func:`judged_principal`; a client cannot set an ASGI scope key.
BRIDGE_PRINCIPAL_SCOPE_KEY = "hal0.bridge_principal"

_bridge_store_lock = threading.Lock()
_bridge_store_instance: BridgeStore | None = None
_bridge_store_warned = False

#: ``[bridge].enabled`` as hal0-api read it at boot (ADR-0043, Decision 6).
#: On until the ``bridge_store`` boot phase records otherwise, like the
#: shipped default.
_bridge_enabled = True


def set_bridge_enabled(enabled: bool) -> None:
    """Record ``[bridge].enabled`` for this process (the ``bridge_store`` boot phase).

    Off, no bridge key verifies: :func:`_bridge_principal` answers ``None``
    without opening ``bridge.db``, so a disabled bridge never creates the file
    on a request's behalf (ADR-0043).
    """
    global _bridge_enabled
    _bridge_enabled = bool(enabled)


def bridge_enabled() -> bool:
    """``[bridge].enabled`` as recorded when hal0-api started (ADR-0043)."""
    return _bridge_enabled


def bridge_store() -> BridgeStore:
    """Return the process's bridge client store, opening it on first use.

    Built from :func:`hal0.config.paths.bridge_db` and opened (created,
    migrated, narrowed to 0600) once, then reused; rebuilt only when that path
    changes (``HAL0_HOME`` moves between tests). Raises what
    :meth:`~hal0.bridge.store.BridgeStore.open` raises; the auth path catches
    it in :func:`_bridge_principal`. Thread-safe: the live-socket ticker
    thread reaches it through :func:`_still_admitted`.
    """
    global _bridge_store_instance
    from hal0.bridge import store as bridge_store_mod
    from hal0.config import paths

    path = paths.bridge_db()
    with _bridge_store_lock:
        current = _bridge_store_instance
        if current is None or current.path != path:
            current = bridge_store_mod.BridgeStore(path)
            current.open()
            _bridge_store_instance = current
        return current


def _bridge_principal(candidate: str) -> AuthPrincipal | None:
    """Resolve a ``hal0bk_`` key to its bridge principal, or ``None``.

    ``None`` while the bridge is disabled (without building the store), for
    an unknown, revoked or rotated-out key, and also when the store cannot be
    opened or read (an unwritable ``var_lib``, a damaged file): the key then
    simply does not verify. A store failure is logged once per process at
    warning, and never fails the request.
    """
    global _bridge_store_warned
    if not _bridge_enabled:
        return None
    try:
        row = bridge_store().verify_key(candidate)
    except Exception as exc:  # deny by default; never 500 the auth gate
        if not _bridge_store_warned:
            _bridge_store_warned = True
            log.warning("hal0.auth.bridge_store_unavailable", error=f"{type(exc).__name__}: {exc}")
        return None
    if row is None:
        return None
    return AuthPrincipal(tier="bridge", source="bearer", name=row.name, scopes=row.scopes)


def bridge_scope_admits(path: str, principal: AuthPrincipal) -> bool:
    """True iff ``path`` lies under the MCP mount of a scope ``principal`` holds.

    Only a ``bridge`` principal is ever admitted. The match is boundary-safe
    (``/mcp/memory2`` is not under ``/mcp/memory``), and a path with a ``.``
    or ``..`` segment is refused outright rather than reasoned about.
    """
    if principal.tier != "bridge":
        return False
    if any(segment in (".", "..") for segment in path.split("/")):
        return False
    for scope_name in principal.scopes:
        prefix = BRIDGE_SCOPE_PREFIXES.get(scope_name)
        if prefix is not None and (path == prefix or path.startswith(prefix + "/")):
            return True
    return False


def bears_bridge_key(scope: Any) -> bool:
    """True iff the request's bearer is shaped like a bridge key (no store read).

    Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``. The
    MCP identity resolvers use it to refuse the ``X-hal0-Agent`` fallback to
    a bridge-shaped bearer the middleware did not admit as a bridge principal.
    """
    raw_scope = getattr(scope, "scope", scope)
    token = bearer_token(_headers_from_scope(raw_scope))
    return token is not None and token.startswith(KEY_PREFIX)


def judged_principal(scope: Any) -> AuthPrincipal:
    """The principal a handler acts as, without verifying a bridge or agent key again.

    The bridge or agent principal the middleware stored on the scope
    (:data:`BRIDGE_PRINCIPAL_SCOPE_KEY`, :data:`AGENT_PRINCIPAL_SCOPE_KEY`)
    when it admitted the request, else the cookie or box key the request
    carries. A bridge- or agent-shaped bearer with no stored principal is
    never looked up here: it resolves as an unknown key does, so a store error
    or a revoke race can never hand a handler an identity the gate did not
    judge. Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``.
    """
    raw_scope = getattr(scope, "scope", scope)
    stored = raw_scope.get(BRIDGE_PRINCIPAL_SCOPE_KEY)
    if isinstance(stored, AuthPrincipal) and stored.tier == "bridge":
        return stored
    stored = raw_scope.get(AGENT_PRINCIPAL_SCOPE_KEY)
    if isinstance(stored, AuthPrincipal) and stored.tier == "agent":
        return stored
    return resolve_principal(raw_scope, verify_bridge=False)


# ---------------------------------------------------------------------------
# The box's own agents' credential (ADR-0065) — see the module docstring.

#: The MCP mounts an ``agent`` principal is admitted on, beside every
#: CLIENT-class route and :data:`hal0.security.exposure.AGENT_MEMORY_ROUTES`.
AGENT_MCP_PREFIXES: tuple[str, ...] = ("/mcp/admin", "/mcp/memory")

#: Set on the ASGI scope of a request the middleware admitted as an agent
#: principal: the :class:`AuthPrincipal` it was judged as. Handlers read it
#: through :func:`judged_principal`; a client cannot set an ASGI scope key.
AGENT_PRINCIPAL_SCOPE_KEY = "hal0.agent_principal"

_agent_store_warned = False


def _agent_principal(candidate: str) -> AuthPrincipal | None:
    """Resolve a ``hal0ag_`` key to its agent principal, or ``None``.

    ``None`` for an unknown, revoked or re-issued-over key, and when the store
    cannot be opened or read: the key then simply does not verify. While
    ``[bridge]`` is off and ``bridge.db`` does not exist, ``None`` without
    building the store, so the file is never created on a request's behalf. A
    store failure is logged once per process at warning, and never fails the
    request.
    """
    global _agent_store_warned
    try:
        if not _bridge_enabled:
            from hal0.config import paths

            if not paths.bridge_db().exists():
                return None
        row = bridge_store().verify_agent_key(candidate)
    except Exception as exc:  # deny by default; never 500 the auth gate
        if not _agent_store_warned:
            _agent_store_warned = True
            log.warning(
                "hal0.auth.agent_key_store_unavailable", error=f"{type(exc).__name__}: {exc}"
            )
        return None
    if row is None:
        return None
    return AuthPrincipal(tier="agent", source="bearer", name=row.name)


#: ``AuthPrincipal.source`` of an agent principal that came from a model key (#4551).
MODEL_KEY_SOURCE = "model_key"

#: Where a model-key principal may go besides ``/v1``: the models listing, read only.
_MODEL_KEY_READ_PREFIXES: tuple[str, ...] = ("/api/models", "/api/v1/models", "/api/tags")


def _model_key_principal(scope: dict[str, Any], candidate: str) -> AuthPrincipal | None:
    """Resolve an ``h0m_`` model key to its agent principal, or ``None``.

    The key belongs to one install of an identity agent (``hal0.identity``); it
    verifies only while that install exists and is not revoked, so deleting the
    agent or revoking the install ends it. ``None`` on any store failure: the
    key then simply does not verify, and the gate never 500s. The raw key is
    never logged.
    """
    try:
        app = scope.get("app")
        state = getattr(app, "state", None)
        store = getattr(state, "identity", None)
        if store is None:
            from hal0.identity import IdentityStore

            store = IdentityStore()
            if state is not None:
                state.identity = store
        install = store.find_install_by_model_key(candidate)
    except Exception as exc:  # deny by default
        log.warning("hal0.auth.model_key_store_unavailable", error=type(exc).__name__)
        return None
    if install is None or install.revoked_at is not None:
        return None
    return AuthPrincipal(tier="agent", source=MODEL_KEY_SOURCE, name=install.agent)


def _model_key_admits(auth_class: AuthClass, method: str, path: str) -> bool:
    """A model key opens inference and nothing else (#4551).

    ``/v1`` (boundary-safe) and a GET of the models listing, on CLIENT routes. No
    MCP mount, no memory route, no operator route, whatever the class says.
    """
    if auth_class is not AuthClass.CLIENT:
        return False
    if path == "/v1" or path.startswith("/v1/"):
        return True
    if method.upper() not in ("GET", "HEAD"):
        return False
    return any(path == p or path.startswith(p + "/") for p in _MODEL_KEY_READ_PREFIXES)


def bears_agent_key(scope: Any) -> bool:
    """True iff the request's bearer is shaped like an agent key (no store read).

    Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``. The
    admin MCP mount uses it to never forward an agent-shaped bearer the
    middleware did not admit as an agent principal.
    """
    raw_scope = getattr(scope, "scope", scope)
    token = bearer_token(_headers_from_scope(raw_scope))
    return token is not None and token.startswith(AGENT_KEY_PREFIX)


def agent_admits(auth_class: AuthClass, method: str, path: str, principal: AuthPrincipal) -> bool:
    """True iff an ``agent`` principal may make this request (ADR-0065 section 4).

    Only an ``agent`` principal is ever admitted. Outside OPEN, which anyone may
    call, it is admitted on a CLIENT-class route, under an
    :data:`AGENT_MCP_PREFIXES` mount (boundary-safe), and on the memory
    plugin's own requests (:func:`hal0.security.exposure.agent_memory_route`),
    and nowhere else. A path with a ``.`` or ``..`` segment is refused outright
    rather than reasoned about.
    """
    if principal.tier != "agent":
        return False
    if auth_class is AuthClass.OPEN:
        return True
    if any(segment in (".", "..") for segment in path.split("/")):
        return False
    if principal.source == MODEL_KEY_SOURCE:
        return _model_key_admits(auth_class, method, path)
    if auth_class is AuthClass.CLIENT:
        return True
    for prefix in AGENT_MCP_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return agent_memory_route(method, path)


# ---------------------------------------------------------------------------
# Principal resolution (cookie -> bearer -> api_key)


def _headers_from_scope(scope: dict[str, Any]) -> dict[str, str]:
    """Lowercase header-name -> value, first occurrence wins.

    Operates on the raw ASGI ``scope["headers"]`` list so this works
    identically for both ``http`` and ``websocket`` scopes (Starlette's
    ``Request``/``WebSocket`` wrapper types differ; the raw scope doesn't).
    """
    out: dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers") or ():
        key = raw_key.decode("latin-1").lower()
        if key not in out:
            out[key] = raw_value.decode("latin-1")
    return out


def bearer_token(headers: Mapping[str, str]) -> str | None:
    """The ``Authorization: Bearer`` token in ``headers``, stripped, or ``None``.

    ``headers`` is keyed by lowercase name (:func:`_headers_from_scope`, or a
    Starlette ``Headers``). The one parser :func:`resolve_principal`,
    :func:`bears_bridge_key`, the ComfyUI gate check and the MCP mount's
    bearer read share, so they can never disagree on what a request carries.
    """
    authorization = headers.get("authorization", "")
    if authorization[:7].lower() != "bearer ":
        return None
    return authorization[7:].strip()


def _cookie_value(cookie_header: str, name: str) -> str | None:
    for part in cookie_header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, _, value = part.partition("=")
        if key.strip() == name:
            return value.strip()
    return None


def resolve_principal(scope: dict[str, Any], *, verify_bridge: bool = True) -> AuthPrincipal:
    """Resolve an :class:`AuthPrincipal` from a raw ASGI ``scope``.

    Priority (per ``spec-kb1-auth.md``): cookie -> ``Authorization:
    Bearer`` -> ``?api_key=``. A valid ``hal0_session`` cookie always
    resolves to ``admin`` -- it's the operator's own browser dashboard
    session (:mod:`hal0.api.agents._auth` mints it and is the ONLY place
    that ever does; this module never mints its own cookie signature).

    A bearer carrying the ``hal0bk_`` prefix is looked up in the bridge store
    (ADR-0043) and, when it verifies, resolves to the ``bridge`` tier. A
    bearer carrying the ``hal0ag_`` prefix is looked up in the same store's
    agent keys (ADR-0065) and, when it verifies, resolves to the ``agent``
    tier. One that does not verify goes on to the box keys, which it cannot
    match, and so ends ``anon``. The ``?api_key=`` fallback never accepts a
    bridge or agent key. Any other bearer never touches the store.
    ``verify_bridge=False`` skips the store for a bridge- or agent-shaped
    bearer, treating it as unknown; that is what :func:`judged_principal`
    uses once the middleware has judged it.

    Precedence, first match wins: a valid session cookie (``admin``), then the
    bearer (a bridge key, an agent key, then the admin and client keys), then
    ``?api_key=`` (the admin and client keys only).
    """
    headers = _headers_from_scope(scope)

    cookie_header = headers.get("cookie", "")
    if cookie_header:
        cookie_value = _cookie_value(cookie_header, SESSION_COOKIE_NAME)
        if cookie_value and verify_session_cookie(cookie_value):
            return AuthPrincipal(tier="admin", source="cookie")

    candidate = bearer_token(headers)
    if candidate is not None:
        if verify_bridge and candidate.startswith(KEY_PREFIX):
            bridge = _bridge_principal(candidate)
            if bridge is not None:
                return bridge
        if verify_bridge and candidate.startswith(MODEL_KEY_PREFIX):
            modeled = _model_key_principal(scope, candidate)
            if modeled is not None:
                return modeled
        if verify_bridge and candidate.startswith(AGENT_KEY_PREFIX):
            agent = _agent_principal(candidate)
            if agent is not None:
                return agent
        tier = _tier_for_key(candidate)
        if tier is not None:
            return AuthPrincipal(tier=tier, source="bearer")

    query_string = scope.get("query_string") or b""
    if query_string:
        params = parse_qs(query_string.decode("latin-1"))
        candidates = params.get("api_key") or []
        if candidates:
            tier = _tier_for_key(candidates[0])
            if tier is not None:
                return AuthPrincipal(tier=tier, source="api_key")

    return ANON


def resolve_principal_from_scope(scope: Any) -> AuthPrincipal:
    """Compatibility alias accepting a Starlette ``Request``/``WebSocket``.

    ``request.scope`` / ``websocket.scope`` is the raw ASGI mapping
    :func:`resolve_principal` expects; routes that already have a
    ``Request`` object (e.g. ``GET /api/auth/status``) call this directly
    instead of re-deriving the raw scope themselves.
    """
    raw_scope = getattr(scope, "scope", scope)
    return resolve_principal(raw_scope)


# ---------------------------------------------------------------------------
# Origin defence-in-depth (CSRF / drive-by-WS belt-and-suspenders)

# Methods that can change server state. Safe methods (GET/HEAD/OPTIONS) are
# exempt: they carry no side effect, and OPTIONS is the CORS preflight.
_STATE_CHANGING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _origin_allowed(scope: dict[str, Any]) -> bool:
    """Belt-and-suspenders Origin check for browser-driven requests.

    This runs *alongside* the tier auth above, not instead of it. The threat
    it closes is the browser-only one: a malicious page in the operator's own
    browser driving a state-changing request or opening a WebSocket against
    hal0 using the operator's ambient session cookie (classic CSRF / drive-by
    WS). Token-bearing programmatic callers (curl, the OpenAI SDK) are NOT the
    target — they have to steal a key first, and a stolen key works from
    anywhere regardless of Origin.

    Policy:

    * No ``Origin`` header  -> allow. Only browsers set ``Origin`` on
      cross-origin/WS requests; its absence means a same-origin navigation or
      a non-browser client, neither of which is a cross-site vector.
    * ``Origin`` in the shared allowlist (``HAL0_ALLOWED_ORIGINS`` /
      :func:`hal0.api.agents._auth.allowed_origins`) -> allow.
    * ``Origin`` equal to the request's own origin on an **IP-literal**
      ``Host`` -> allow (the dashboard reached by a LAN IP the install-time
      allowlist doesn't know, e.g. after a DHCP change), via
      :func:`hal0.api.agents._auth._is_same_origin`. A DNS-name ``Host``
      never takes this path: an attacker page can rebind its own name to
      the box and send a matching ``Origin``/``Host`` pair (#2327). Named
      origins (``hal0.local``, the box hostname, a reverse proxy's
      ``public_url``) reach the box through the allowlist instead.
    * ``Origin`` with an application or extension scheme
      (``chrome-extension://…``, ``app://…``, ``tauri://…``) -> allow. A web
      page cannot present one: the browser sets ``Origin`` from the page's
      own URL, so a page reaches hal0 as ``http``/``https``, or as the
      literal ``null`` when it has no origin of its own (a sandboxed frame,
      a local file, a ``data:`` document). Desktop apps and browser
      extensions that send their own scheme are programmatic clients like
      curl, and still need a key wherever one is required. See
      :func:`_is_app_origin`.
    * otherwise (an unlisted web origin, ``null``, a malformed value) -> deny.
    """
    headers = _headers_from_scope(scope)
    origin = headers.get("origin", "")
    if not origin:
        return True

    from hal0.api.agents._auth import _is_same_origin, allowed_origins

    if origin in allowed_origins():
        return True

    if _is_app_origin(origin):
        return True

    return _is_same_origin(origin, headers.get("host", ""), scope.get("scheme", "http"))


_ORIGIN_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*")

# Schemes a browser can load a document from. ``http``/``https`` are web
# origins and take the allowlist rules. The rest serialise their Origin as
# ``null`` in current browsers; they are listed so that a browser which sent
# the scheme instead would still be refused.
_DOCUMENT_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "file", "data", "blob", "about", "javascript", "filesystem"}
)


def _is_app_origin(origin: str) -> bool:
    """True for an ``Origin`` no web page can present: ``scheme://rest`` with an app scheme."""
    scheme, sep, rest = origin.partition("://")
    scheme = scheme.lower()
    if not sep or not rest or not _ORIGIN_SCHEME_RE.fullmatch(scheme):
        return False
    return scheme not in _DOCUMENT_SCHEMES


# ---------------------------------------------------------------------------
# Posture-coupled ADMIN gate (#1822) — see the module docstring.


def _is_loopback_peer(scope: Mapping[str, Any]) -> bool:
    """True iff the ASGI ``scope["client"]`` peer address is loopback.

    Missing client info (``None`` — some non-TCP test transports) is
    treated as NOT loopback: deny-by-default, same philosophy as
    :mod:`hal0.security.exposure`'s unclassified-path fallback. An
    unparseable address (shouldn't happen for a real ASGI server) is the
    same.
    """
    client = scope.get("client")
    if not client:
        return False
    try:
        return ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


def _lan_admin_gate(auth_class: AuthClass, scope: dict[str, Any]) -> bool:
    """True iff this request must be treated as if enforcement were ON.

    Only ever true for :data:`AuthClass.ADMIN` and :data:`AuthClass.BOOTSTRAP`
    (which :func:`_decide` holds to the ADMIN rule once an admin key exists).
    See the module docstring ("Posture-coupled ADMIN gate") for the full
    three-condition rule.
    """
    if auth_class not in (AuthClass.ADMIN, AuthClass.BOOTSTRAP):
        return False
    if not has_admin_key():
        return False
    if is_loopback_bind():
        return False
    return not _is_loopback_peer(scope)


# ---------------------------------------------------------------------------
# Enforcement decision


# The 403 body names the remedy rather than echoing the caller's Origin.
# A named origin (a reverse proxy's domain, a router-assigned DNS name)
# passes only through the allowlist since #2327; `hal0 network` persists one
# in hal0.toml's [network] section (#2382).
_ORIGIN_FORBIDDEN_MSG = (
    "origin not allowed; to allow a reverse-proxy or other named origin, run "
    "`hal0 network public-url set <url>` or `hal0 network origins add <origin>`"
)


def _envelope(code: str, message: str) -> dict[str, Any]:
    # Mirrors hal0.api.middleware.error_codes._envelope's shape exactly so
    # a 401/403 from this middleware looks identical to one raised by a
    # route via hal0.errors.Unauthorized/Forbidden. Not imported directly:
    # that helper is private to error_codes.py and this middleware sits
    # OUTSIDE the exception-handling middleware Starlette wires those
    # into (it runs before routing), so it must build the JSON itself.
    return {"error": {"code": code, "message": message, "details": {}}}


# ---------------------------------------------------------------------------
# The ComfyUI GPU gate's own credential (#3058)

#: The only requests the ComfyUI GPU gate's token admits: its arbiter read,
#: its prompt hand-off, its switch request and its report of a refused prompt,
#: matched on the exact method and path. The token lives in
#: :mod:`hal0.comfyui.gate_credential`.
_GATE_REQUESTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/comfyui/arbiter"),
        ("POST", "/api/comfyui/prompt-handoff"),
        ("POST", "/api/comfyui/switchover"),
        ("POST", "/api/comfyui/gate-refusal"),
    }
)

#: Set to ``True`` on the ASGI scope of a request the gate's token admitted.
#: The switch handler reads it to hold such a request to a plain switch into
#: image mode (no inference, no ``force``, no ``pin``).
GATE_SCOPE_KEY = "hal0.comfyui_gate"


def _gate_peer(scope: Mapping[str, Any]) -> bool:
    """True iff the request comes from where the gate dials: the box itself.

    The img container shares the host's network, so the gate reaches hal0-api
    on loopback, or on the one address hal0-api binds (a request from the box
    to its own address arrives from that address). A token carried off the box
    is refused from anywhere else.
    """
    if _is_loopback_peer(scope):
        return True
    client = scope.get("client")
    if not client:
        return False
    try:
        return ipaddress.ip_address(client[0]) == ipaddress.ip_address(bind_host())
    except ValueError:
        return False


def _gate_admits(scope: dict[str, Any], method: str, path: str) -> bool:
    """True iff this is one of the gate's requests, from the box, carrying its token."""
    if scope.get("type") != "http" or (method, path) not in _GATE_REQUESTS:
        return False
    if not _gate_peer(scope):
        return False
    token = bearer_token(_headers_from_scope(scope))
    if token is None:
        return False
    from hal0.comfyui import gate_credential

    return gate_credential.verify(token)


#: When a request shaped like the ComfyUI gate's, from the box, without the gate's
#: version header, was last refused (epoch seconds), else ``None``. Only a marker
#: for ``GET /api/comfyui/status``: no decision here reads it.
_gate_path_refused_at: float | None = None

#: The requests whose refusal can mark an old gate: the gate's own, and the one v1.6.5's
#: gate made instead of ``/arbiter`` (its status read). Admission never reads this set;
#: it is :data:`_GATE_REQUESTS` alone.
_GATE_MARK_REQUESTS: frozenset[tuple[str, str]] = _GATE_REQUESTS | {
    ("GET", "/api/comfyui/status"),
}


def gate_path_refused_at() -> float | None:
    """When the auth layer last refused a version-less gate request, else ``None``.

    A gate that predates ``X-Hal0-Gate-Version`` (or the token) is refused here, on a
    box that enforces auth, before it reaches a route that could record its call. The
    marker is how ``/status`` still tells that engine to restart.
    """
    return _gate_path_refused_at


def _note_unversioned_gate_refusal(scope: dict[str, Any], method: str, path: str) -> None:
    """Set :data:`_gate_path_refused_at` for a refused request that looks like an old gate's.

    Called only after the middleware has decided to refuse. It reads the request and
    changes nothing about the refusal. All four must hold: one of the gate's
    ``(method, path)`` pairs or its predecessor's status read
    (:data:`_GATE_MARK_REQUESTS`, HTTP only), from where the gate dials
    (:func:`_gate_peer`), none of the gate's version header, and the gate's default HTTP
    client as its ``User-Agent``. For the gate's own pairs the first two are the checks
    :func:`_gate_admits` has just run on this request.

    The User-Agent test is a heuristic, scoped to those loopback gate paths: it keeps a
    browser or ``curl`` on the box (an operator, a dashboard session that expired) from
    marking an engine as old. Anything on the box can send that header, which costs
    nothing worse than ``/status`` saying "restart the engine" until the next gate call.
    """
    global _gate_path_refused_at
    if scope.get("type") != "http" or (method, path) not in _GATE_MARK_REQUESTS:
        return
    if not _gate_peer(scope):
        return
    headers = _headers_from_scope(scope)
    if GATE_VERSION_HEADER.lower() in headers:
        return
    if not headers.get("user-agent", "").startswith(GATE_USER_AGENT_PREFIX):
        return
    _gate_path_refused_at = time.time()


def _decide(auth_class: AuthClass, principal: AuthPrincipal) -> tuple[bool, int, str]:
    """Return ``(allowed, status_if_denied, error_code_if_denied)``."""
    if auth_class is AuthClass.OPEN:
        return True, 200, ""

    if auth_class is AuthClass.BOOTSTRAP:
        # Open only until an admin key exists (spec-kb1-auth.md risk #3:
        # the first-run chicken-egg). Once configured, the installer is
        # exactly as sensitive as any other ADMIN route.
        if not has_admin_key():
            return True, 200, ""
        auth_class = AuthClass.ADMIN

    if auth_class is AuthClass.BRIDGE:
        # ADR-0043: a bridge client key, or the operator's admin credential.
        if principal.tier in ("bridge", "admin"):
            return True, 200, ""
        code = "auth.required" if principal.tier == "anon" else "auth.forbidden"
        status = 401 if principal.tier == "anon" else 403
        return False, status, code

    if auth_class is AuthClass.CLIENT:
        if principal.tier in ("client", "admin"):
            return True, 200, ""
        code = "auth.required" if principal.tier == "anon" else "auth.forbidden"
        status = 401 if principal.tier == "anon" else 403
        return False, status, code

    # ADMIN (including BOOTSTRAP-once-keyed, above).
    if principal.tier == "admin":
        return True, 200, ""
    code = "auth.required" if principal.tier == "anon" else "auth.forbidden"
    status = 401 if principal.tier == "anon" else 403
    return False, status, code


#: The code a bridge key under a reserved client name is refused with (#3560).
BRIDGE_NAME_RESERVED_CODE = "bridge.client_name_reserved"
_BRIDGE_NAME_RESERVED_MSG = (
    "this bridge client's name is reserved; revoke it with `hal0 bridge revoke <name>` "
    "and mint a key under another name with `hal0 bridge add <new-name>`"
)


def reserved_bridge_principal(principal: AuthPrincipal) -> bool:
    """True iff ``principal`` is a bridge client whose name hal0 reserves (#3560).

    No key can be minted under a reserved name (:func:`hal0.bridge.keys.is_reserved_name`,
    the one list), but a key minted before a name joined the list still
    verifies. Its name would be its memory identity, and a reserved name is
    one hal0 uses itself (``unknown`` is stamped on every write whose caller
    had none), so such a principal is refused on every non-OPEN path.
    """
    return principal.tier == "bridge" and bool(principal.name) and is_reserved_name(principal.name)


def _verdict(
    auth_class: AuthClass, principal: AuthPrincipal, path: str, method: str = "GET"
) -> tuple[bool, int, str]:
    """:func:`_decide`, with a bridge principal held to its scopes (ADR-0043)
    and an agent principal held to its tier (ADR-0065).

    Outside OPEN and BRIDGE, a bridge principal is admitted only on the MCP
    mount of a scope it holds (:func:`bridge_scope_admits`) and refused with
    403 everywhere else, whatever class the path has. A bridge principal
    under a reserved client name (:func:`reserved_bridge_principal`) is
    refused with 403 :data:`BRIDGE_NAME_RESERVED_CODE` on every path but an
    OPEN one, which anyone may call without a key. An agent principal is
    admitted where :func:`agent_admits` says and refused with 403 everywhere
    else, BRIDGE and BOOTSTRAP included.
    """
    if auth_class is not AuthClass.OPEN and reserved_bridge_principal(principal):
        return False, 403, BRIDGE_NAME_RESERVED_CODE
    if principal.tier == "bridge" and auth_class not in (AuthClass.OPEN, AuthClass.BRIDGE):
        if bridge_scope_admits(path, principal):
            return True, 200, ""
        return False, 403, "auth.forbidden"
    if principal.tier == "agent":
        if agent_admits(auth_class, method, path, principal):
            return True, 200, ""
        return False, 403, "auth.forbidden"
    return _decide(auth_class, principal)


def _enforced_principal(auth_class: AuthClass, scope: dict[str, Any]) -> AuthPrincipal | None:
    """The principal this request is judged as, or ``None`` when it rides the dev-open bypass.

    The bypass (enforcement off and the posture-coupled ADMIN gate not in
    effect) never applies to a BRIDGE-class request, and never to a bridge
    or agent key outside OPEN routes: a bridge key is held to its scopes and
    an agent key to its tier whatever the posture (ADR-0043, ADR-0065).
    Otherwise the bypass is as before and resolves no principal; only a
    bearer shaped like a bridge or agent key costs a store read.
    """
    if (
        auth_class is AuthClass.BRIDGE
        or require_auth_enabled()
        or _lan_admin_gate(auth_class, scope)
    ):
        return resolve_principal(scope)
    if auth_class is AuthClass.OPEN or not (bears_bridge_key(scope) or bears_agent_key(scope)):
        return None
    principal = resolve_principal(scope)
    return principal if principal.tier in ("bridge", "agent") else None


def admin_gated(scope: Any) -> bool:
    """True iff ADMIN-class requests from this caller are enforced at all.

    I.e. an admin session/key is what stands between this caller and ADMIN
    routes: explicit enforcement is on, or the posture-coupled gate
    (:func:`_lan_admin_gate`) applies to this request's own peer. This is
    exactly the condition under which :class:`AuthEnforcementMiddleware`
    stops waving an ADMIN request through, and it is independent of whether
    the caller currently holds a session -- which is the point: the
    dashboard uses it to tell a session that grants access (worth showing,
    worth logging out of) from a cookie held by a caller the gate exempts.

    Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``.
    """
    raw_scope = getattr(scope, "scope", scope)
    return require_auth_enabled() or _lan_admin_gate(AuthClass.ADMIN, raw_scope)


def admin_sign_in_required(scope: Any) -> bool:
    """True iff an ADMIN-class request from this caller would be refused now.

    The dashboard's single front-door signal (``GET /api/auth/status``).
    ``auth_required`` alone cannot answer it: the posture-coupled gate
    (:func:`_lan_admin_gate`) enforces ADMIN routes -- reads included --
    while enforcement itself reads OFF, and whether it applies depends on
    this request's own peer, which only the server can see. Built from the
    same two predicates :class:`AuthEnforcementMiddleware` runs
    (:func:`admin_gated` + :func:`_decide`) so the answer cannot drift
    from what the middleware would actually do.

    Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``.
    """
    raw_scope = getattr(scope, "scope", scope)
    if not admin_gated(raw_scope):
        return False
    allowed, _status, _code = _decide(AuthClass.ADMIN, resolve_principal(raw_scope))
    return not allowed


def _still_admitted(auth_class: AuthClass, scope: dict[str, Any]) -> bool:
    """Would this open WebSocket's upgrade, or streaming request, pass the gate now?

    Re-runs the middleware's own posture + :func:`_decide` against the
    credential the request carried (a WebSocket or an open stream cannot
    change its cookie, bearer or ``api_key`` later), so a rotated key, a
    replaced session secret or an expired session revokes exactly the
    sockets and streams it would refuse to open today. The Origin half is not
    repeated: it cannot change for an open connection.

    A request the middleware admitted as a bridge principal
    (:data:`BRIDGE_PRINCIPAL_SCOPE_KEY` on its scope) or an agent principal
    (:data:`AGENT_PRINCIPAL_SCOPE_KEY`) is held to that credential whatever
    the posture (ADR-0043, ADR-0065). With enforcement off, a key
    that stops verifying leaves :func:`_enforced_principal` with nothing to
    judge on a CLIENT-class route, which reads as the dev-open bypass and
    would keep the stream alive. So the bearer is verified again, live, and
    the stream ends unless it still resolves to the same bridge client or
    agent (not revoked, rotated out, or for a bridge client switched off with
    the bridge). A stream that never held either principal, an anonymous
    dev-open one, is judged as before. The stored principal is cleared on
    failure, so a handler behind the ended stream no longer acts as that
    client or agent.
    """
    stored_key = None
    stored: Any = None
    for key, tier in ((BRIDGE_PRINCIPAL_SCOPE_KEY, "bridge"), (AGENT_PRINCIPAL_SCOPE_KEY, "agent")):
        candidate = scope.get(key)
        if isinstance(candidate, AuthPrincipal) and candidate.tier == tier:
            stored_key, stored = key, candidate
            break
    if stored_key is not None:
        principal = resolve_principal(scope)
        if principal.tier != stored.tier or principal.name != stored.name:
            scope.pop(stored_key, None)
            return False
    else:
        enforced = _enforced_principal(auth_class, scope)
        if enforced is None:
            return True
        principal = enforced
    method = scope.get("method", "GET") if scope.get("type") == "http" else "GET"
    allowed, _status, _code = _verdict(auth_class, principal, scope.get("path", "/"), method)
    return allowed


# ---------------------------------------------------------------------------
# Who may decide an approval (ADR-0048) — see the module docstring.


def approval_decision_refusal(scope: Any) -> tuple[int, str] | None:
    """Why this caller may not approve or deny a gated call: ``(status, code)``, or ``None``.

    - A valid session cookie may decide, at every posture.
    - A request presenting a key may not, whichever key it is and whether or
      not it verifies: ``403 auth.forbidden``. This is what stops an agent
      using the key it was provisioned with.
    - No credential at all, on a box with an admin key, is refused with ``401
      auth.required`` even over loopback and with ``require_auth`` off, because
      an agent is on loopback too. The dashboard answers that 401 with its
      sign-in drawer and retries, so the operator is asked for the key once.
    - No credential at all, on a box with no admin key, may decide. Nothing on
      such a box can sign in, so refusing would strand the dashboard, and the
      keyless posture is open by design (see "Posture-coupled ADMIN gate"). It
      also means this check is no gate on that box: anything that can reach the
      API can decide by not sending a key. ADR-0048 records that conflict.

    Accepts a raw ASGI scope or a Starlette ``Request``/``WebSocket``.
    """
    raw_scope = getattr(scope, "scope", scope)
    if judged_principal(raw_scope).source == "cookie":
        return None
    query_string = raw_scope.get("query_string") or b""
    presents_key = bearer_token(
        _headers_from_scope(raw_scope)
    ) is not None or "api_key" in parse_qs(query_string.decode("latin-1"), keep_blank_values=True)
    if presents_key:
        return 403, "auth.forbidden"
    if has_admin_key():
        return 401, "auth.required"
    return None


# ---------------------------------------------------------------------------
# Warn-only rule 1 (ADR-0065 section 5, #4184) — observes, decides nothing

_observe_failed_logged = False


def _observe_local_keyless_admin(
    scope: dict[str, Any], auth_class: AuthClass, method: str, path: str
) -> None:
    """Count an ADMIN request from the box that rides the dev-open bypass without the admin tier.

    Called only for a request the middleware has already decided to admit
    through the bypass, after that decision, and it changes nothing: no
    verdict, posture or principal reads what it records. It counts when the
    box has an admin key, the class is ADMIN or BOOTSTRAP (which is ADMIN once
    a key exists), the connection's accept-time record
    (:func:`hal0.api.local_attribution.from_scope`, never ``scope["client"]``)
    is a caller on the box, and the request carries no admin credential.
    """
    global _observe_failed_logged
    try:
        if auth_class not in (AuthClass.ADMIN, AuthClass.BOOTSTRAP) or not has_admin_key():
            return
        from hal0.api import local_attribution, local_callers
        from hal0.security.exposure import match_rule

        record = local_attribution.from_scope(scope)
        if not record.is_local:
            return
        principal = resolve_principal(scope, verify_bridge=False)
        if principal.tier == "admin":
            return
        rule = match_rule(method, path)
        local_callers.note(
            method=method,
            route=rule.label if rule is not None else "unclassified",
            account=local_attribution.account_label(record),
            uid=record.uid,
            credential="none" if principal.tier == "anon" else principal.tier,
        )
    except Exception as exc:  # a report must never touch the request
        if not _observe_failed_logged:
            _observe_failed_logged = True
            log.warning("hal0.auth.loopback_keyless_unavailable", error=type(exc).__name__)


# ---------------------------------------------------------------------------
# Pure-ASGI enforcement middleware


class AuthEnforcementMiddleware:
    """Deny-by-default gate wired into ``create_app()`` after ``log_scrub``.

    A pure-ASGI middleware (not a per-route ``Depends``) is deliberate:
    with 60+ routers, a per-route dependency is one omission away from a
    hole. This runs on every request before it reaches routing, for both
    ``http`` (incl. SSE, a long-lived GET) and ``websocket`` scopes.

    Dev-open bypass: when :func:`require_auth_enabled` is false (the
    default on loopback with no keys configured), every request passes
    tier auth untouched -- this is what keeps the pre-existing TestClient
    suite green without modification. The Origin check still applies: it
    is not a credential check, and it runs before the bypass. The one
    tier-auth exception is the
    posture-coupled ADMIN gate (:func:`_lan_admin_gate`, #1822): an
    ADMIN- or BOOTSTRAP-classified request from a non-loopback peer against a
    non-loopback bind with an admin key already configured is enforced
    even while the dev-open bypass is otherwise in effect. The bridge
    credential (ADR-0043) is the other: a BRIDGE-class request, and any
    request bearing a bridge key outside OPEN routes, is judged here at
    every posture (:func:`_enforced_principal`). A request bearing an agent
    key (ADR-0065) outside OPEN routes is judged at every posture too.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "/")
        # A WebSocket upgrade is an HTTP GET at the transport level; there
        # is no scope["method"] for a websocket scope, so classify() gets
        # the same pseudo-method the exposure-CI test uses.
        method = scope.get("method", "GET") if scope_type == "http" else "GET"
        auth_class = classify(method, path)

        # Origin defence-in-depth: reject browser cross-site WebSocket
        # upgrades and state-changing requests BEFORE tier auth, at every
        # posture. It runs ahead of the dev-open bypass below on purpose: a
        # box with enforcement off has no credential for a browser to be
        # missing, so the Origin header is the only thing that tells the
        # operator's own dashboard from another site open in the same
        # browser. Requests with no Origin (SDKs/curl/same-origin) pass
        # through untouched -- see _origin_allowed for the full policy.
        origin_gated = scope_type == "websocket" or method in _STATE_CHANGING_METHODS
        if origin_gated and not _origin_allowed(scope):
            log.info(
                "hal0.auth.origin_rejected",
                path=path,
                method=method,
                scope_type=scope_type,
                # Truncated: the header is caller-supplied. Logged so an
                # operator behind a reverse proxy can see which origin to
                # allow (#2327).
                origin=_headers_from_scope(scope).get("origin", "")[:200],
            )
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            payload = json.dumps(_envelope("auth.origin_forbidden", _ORIGIN_FORBIDDEN_MSG)).encode(
                "utf-8"
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": payload})
            return

        principal = _enforced_principal(auth_class, scope)
        if principal is None:
            _observe_local_keyless_admin(scope, auth_class, method, path)
            await self.app(scope, receive, send)
            return

        allowed, status, code = _verdict(auth_class, principal, path, method)

        if allowed:
            if principal.tier == "bridge" and not reserved_bridge_principal(principal):
                # What the handlers behind this request act as (ADR-0043); they
                # read it through judged_principal() and never verify again.
                scope[BRIDGE_PRINCIPAL_SCOPE_KEY] = principal
            elif principal.tier == "agent":
                # Same for an agent principal (ADR-0065).
                scope[AGENT_PRINCIPAL_SCOPE_KEY] = principal
            if scope_type == "websocket":
                # The upgrade was the only check; keep the socket only while
                # its credential still passes this same gate (#2801).
                await live_sockets.guard_websocket(
                    self.app,
                    scope,
                    receive,
                    send,
                    lambda: _still_admitted(auth_class, scope),
                )
                return
            if auth_class is AuthClass.OPEN:
                await self.app(scope, receive, send)
                return
            # Same for a response that streams (SSE feeds, streamed
            # completions): it ends once its credential stops passing (#2816).
            await live_sockets.guard_http_stream(
                self.app,
                scope,
                receive,
                send,
                lambda: _still_admitted(auth_class, scope),
            )
            return

        if _gate_admits(scope, method, path):
            scope[GATE_SCOPE_KEY] = True
            await self.app(scope, receive, send)
            return

        _note_unversioned_gate_refusal(scope, method, path)

        if code == BRIDGE_NAME_RESERVED_CODE:
            # Names the client, never the key: the operator revokes it by name.
            log.warning(
                "hal0.auth.bridge_client_name_reserved",
                path=path,
                method=method,
                bridge_client=principal.name,
            )

        log.info(
            "hal0.auth.denied",
            path=path,
            method=method,
            auth_class=auth_class.value,
            principal_tier=principal.tier,
            bridge_client=principal.name if principal.tier == "bridge" else None,
            agent=principal.name if principal.tier == "agent" else None,
            status=status,
        )

        if scope_type == "websocket":
            # Code 4403 = policy violation: one rejection code for
            # "you may not upgrade this socket".
            await send({"type": "websocket.close", "code": 4403})
            return

        if code == BRIDGE_NAME_RESERVED_CODE:
            message = _BRIDGE_NAME_RESERVED_MSG
        else:
            message = "authentication required" if status == 401 else "insufficient scope"
        payload = json.dumps(_envelope(code, message)).encode("utf-8")
        # Build the JSON body ourselves via two raw ASGI send() events
        # (what Starlette's JSONResponse.__call__ does under the hood) --
        # no Response import needed, and no dependency on the
        # exception-handling middleware this gate sits outside of.
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload})


__all__ = [
    "AGENT_MCP_PREFIXES",
    "AGENT_PRINCIPAL_SCOPE_KEY",
    "ANON",
    "BRIDGE_NAME_RESERVED_CODE",
    "BRIDGE_PRINCIPAL_SCOPE_KEY",
    "BRIDGE_SCOPE_PREFIXES",
    "GATE_SCOPE_KEY",
    "AuthEnforcementMiddleware",
    "AuthPrincipal",
    "Tier",
    "admin_gated",
    "admin_sign_in_required",
    "agent_admits",
    "approval_decision_refusal",
    "bearer_token",
    "bears_agent_key",
    "bears_bridge_key",
    "bridge_enabled",
    "bridge_scope_admits",
    "bridge_store",
    "gate_path_refused_at",
    "has_admin_key",
    "judged_principal",
    "require_auth_enabled",
    "reserved_bridge_principal",
    "resolve_principal",
    "resolve_principal_from_scope",
    "set_bridge_enabled",
    "verify_admin_key",
]
