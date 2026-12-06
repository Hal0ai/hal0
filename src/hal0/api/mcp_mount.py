"""Glue layer that mounts the hal0 admin, memory and agents MCP servers on the
FastAPI app.

Lives here (the orchestrator's package) because every piece it touches —
the FastAPI ``app``, the lifespan-scoped
:class:`hal0.mcp.approval_queue.ApprovalQueue` — is orchestrator-owned.

The trick the mount needs to solve: FastMCP runs as a sub-ASGI app
underneath ``/mcp/admin`` and ``/mcp/memory``, but the MCP tool handlers
need to know *who* is calling so the audit log + the ``--private``
namespace promotion can stamp the right ``client_id``. Solution =
resolver callbacks (wired into each ``build_server``) that read the
caller headers straight off the MCP SDK's per-handler request context.

Why not a Starlette-middleware contextvar (issue #413)? FastMCP runs
tool handlers inside a *lifespan-scoped* anyio task group spun up by
``StreamableHTTPSessionManager.run()`` — not in the per-request task a
Starlette ``BaseHTTPMiddleware`` writes into. A contextvar ``set()`` in
request-dispatch therefore never propagates to the handler: it always
reads the default (``private=False``, ``client_id="anonymous"``), so
every write silently collapsed to the ``shared`` namespace regardless of
``X-hal0-Private: 1``. The MCP SDK *does* set its own ``request_ctx``
contextvar inside the handler's own task (``mcp.server.lowlevel.server``)
and stashes the originating Starlette ``Request`` on it; we read the
headers off that request at call time, mirroring the REST surface in
:mod:`hal0.api.routes.memory` which reads them straight off ``request``.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import structlog
from starlette.requests import Request
from starlette.types import ASGIApp

from hal0.api.auth import (
    ANON,
    AuthPrincipal,
    bearer_token,
    bears_agent_key,
    bears_bridge_key,
    judged_principal,
)
from hal0.memory.namespace import replayed_caller
from hal0.service_identity import service_key

if TYPE_CHECKING:
    from mcp.server.transport_security import TransportSecuritySettings

log = structlog.get_logger("hal0.api.mcp_mount")

# Header carrying the caller's agent identity (Bearer auth was removed;
# identity flows on this header, same as the REST memory
# surface in :mod:`hal0.api.routes.memory`).
_AGENT_HEADER = "x-hal0-agent"

# Identity grammar — alnum + ``-`` + ``_``, ≤64 chars. The
# value feeds the ``private:<agent>`` dataset name + the audit source, so
# it must be path-traversal-free and bounded. Mirrors
# ``hal0.api.routes.memory._AGENT_ID_PATTERN`` so MCP + REST resolve the
# same identity to the same namespace (issue #317).
_AGENT_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")

# Localhost values FastMCP itself uses when it auto-enables DNS-rebinding
# protection for a 127.0.0.1 server. We keep them as the secure floor so
# the default posture is unchanged even when an operator widens the set.
# ``host.docker.internal`` is the podman host-gateway name, resolvable only from
# containers on this box (the Open WebUI unit passes ``--add-host`` for it).
_LOCALHOST_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*", "host.docker.internal:*")
_LOCALHOST_ORIGINS = (
    "http://127.0.0.1:*",
    "http://localhost:*",
    "http://[::1]:*",
    "http://host.docker.internal:*",
)


def _resolve_bearer(request: Request) -> str | None:
    """Extract a bearer token from the Authorization header, if present.

    Parsed by :func:`hal0.api.auth.bearer_token`, the auth gate's own parser,
    so this mount never reads a bearer the gate did not see.
    """
    return bearer_token(request.headers) or None


def _box_public_authority() -> tuple[str, str, int | None] | None:
    """``(scheme, host, port)`` of ``[network].public_url``, or None when unset or unreadable.

    The host is bracketed when it is an IPv6 literal, as it appears in a ``Host``
    header. An unreadable ``hal0.toml`` is another check's finding (``hal0 doctor``),
    and must not stop the MCP mounts, so it reads as "no public URL".
    """
    from urllib.parse import urlsplit

    from hal0.config.loader import load_hal0_config

    try:
        url = load_hal0_config().network.public_url
        if not url:
            return None
        parts = urlsplit(url)
        host = parts.hostname
        if not host:
            return None
        return parts.scheme, (f"[{host}]" if ":" in host else host), parts.port
    except Exception:  # config errors, bad ports: no public URL
        return None


def _box_hosts_and_origins() -> tuple[list[str], list[str]]:
    """``Host`` header values and browser origins for the names this box is reached by.

    A remote bridge client (ADR-0043) connects to the box by its LAN address or
    name, and the SDK matches the ``Host`` header exactly, so the allowlist must
    carry each such name both bare (a proxy on 80/443) and with the API port.
    The names: ``localhost`` and ``127.0.0.1``, every detected LAN address, the
    hostname, its mDNS ``.local`` name, and the ``[network].public_url`` host.
    Allowing the box's own names loosens nothing: DNS rebinding sends a name the
    attacker controls, which is not among them.

    The names are a convenience on top of the configured list, so an unexpected
    failure collecting them (a broken network stack, a bad config) is logged and
    reads as "no names": the mount then keeps the localhost floor and
    ``HAL0_MCP_ALLOWED_HOSTS`` instead of failing every ``/mcp/*`` mount.
    """
    try:
        return _collect_box_hosts_and_origins()
    except Exception as exc:
        log.warning(
            "hal0.mcp_mount.box_names_unavailable",
            error=f"{type(exc).__name__}: {exc}",
            note="the MCP allowlist keeps the localhost floor and HAL0_MCP_ALLOWED_HOSTS only",
            exc_info=True,
        )
        return [], []


def _collect_box_hosts_and_origins() -> tuple[list[str], list[str]]:
    """The unguarded collection behind :func:`_box_hosts_and_origins`."""
    from hal0.config import network
    from hal0.services.mdns import mdns_hostname

    port = network.api_port()
    names = [
        "localhost",
        "127.0.0.1",
        *network.detect_lan_ips(),
        network.hostname(),
        mdns_hostname(),
    ]
    hosts: list[str] = []
    origins: list[str] = []
    for name in names:
        for authority in (name, f"{name}:{port}"):
            hosts.append(authority)
            origins.append(f"http://{authority}")
    public = _box_public_authority()
    if public is not None:
        scheme, name, public_port = public
        bare = name if public_port is None else f"{name}:{public_port}"
        for authority in dict.fromkeys((bare, name, f"{name}:{port}")):
            hosts.append(authority)
            origins.append(f"{scheme}://{authority}")
    return hosts, origins


def _mcp_transport_security() -> TransportSecuritySettings:
    """Build the MCP transport's DNS-rebinding allowlist from the env and the box.

    FastMCP auto-enables a *localhost-only* ``TransportSecuritySettings``
    whenever a server is built with the default ``127.0.0.1`` host (see
    ``mcp.server.fastmcp.FastMCP.__init__``). That lockdown is invisible
    until a non-localhost client hits the mount and gets a bare
    ``421 Invalid Host header`` — exactly what happens the moment another
    homelab node, or the Traefik vhost, tries to reach ``/mcp/*``.

    hal0 removed network auth entirely and binds ``0.0.0.0`` on
    the trusted LAN, so the mount has to be reachable by its real host
    name. The allowlist is the secure localhost floor (plus ``host.docker.internal``,
    the podman host-gateway name the Open WebUI container uses), plus the names this
    box answers to (:func:`_box_hosts_and_origins`: LAN addresses, hostname,
    mDNS name, public URL, each bare and with the API port, so a bridge client
    on another machine connects without setup), plus whatever the operator
    adds, mirroring the ``HAL0_ALLOWED_ORIGINS`` knob in ``api/agents/_auth``:

    * ``HAL0_MCP_ALLOWED_HOSTS`` — comma-separated ``host`` / ``host:port``
      / ``host:*`` values added to the allowlist. The single
      value ``*`` disables DNS-rebinding protection altogether (the
      fully-open posture some LAN-only deployments want).
    * ``HAL0_MCP_ALLOWED_ORIGINS`` — comma-separated browser origins.
      When unset, ``http``+``https`` origins are derived from each added
      host so the dashboard and Traefik vhost work without a second knob.

    Returns a ``TransportSecuritySettings``. Imported lazily to keep the
    ``mcp`` dependency out of this module's import path until a mount
    actually happens.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    raw_hosts = os.environ.get("HAL0_MCP_ALLOWED_HOSTS", "").strip()
    if raw_hosts == "*":
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    extra_hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
    box_hosts, box_origins = _box_hosts_and_origins()
    # dict.fromkeys de-dupes while preserving order.
    hosts = list(dict.fromkeys((*_LOCALHOST_HOSTS, *box_hosts, *extra_hosts)))

    raw_origins = os.environ.get("HAL0_MCP_ALLOWED_ORIGINS", "").strip()
    extra_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
    if not extra_origins:
        # Derive http+https origins from each operator host so browser
        # clients (dashboard, Traefik vhost) work without a second env var.
        for host in extra_hosts:
            base = host[:-2] if host.endswith(":*") else host
            extra_origins.extend((f"http://{base}", f"https://{base}"))

    origins = list(dict.fromkeys((*_LOCALHOST_ORIGINS, *box_origins, *extra_origins)))

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def _current_mcp_request() -> Request | None:
    """Return the Starlette ``Request`` for the in-flight MCP tool call.

    The MCP SDK sets its ``request_ctx`` contextvar *inside* the handler's
    own anyio task (``mcp.server.lowlevel.server``) and stashes the
    originating Starlette ``Request`` on ``RequestContext.request`` — that
    request carries the caller's HTTP headers. Returns ``None`` outside an
    MCP request (e.g. direct dispatcher calls in unit tests), so resolvers
    fall back to their anonymous defaults.
    """
    try:
        from mcp.server.lowlevel.server import request_ctx
    except ImportError:  # pragma: no cover — mcp SDK absent (stubbed tests)
        return None
    try:
        ctx = request_ctx.get()
    except LookupError:
        return None
    request = getattr(ctx, "request", None)
    return request if isinstance(request, Request) else None


def _bearer_label(bearer: str) -> str:
    """Derive a non-secret ``client_id`` label from a raw bearer token.

    The label is a SHA-256 prefix, never the bearer itself — the returned
    value is stamped into the audit trail (:func:`hal0.mcp.admin._audit`)
    which feeds journald, and journald entries are readable via
    ``/api/logs`` and support bundles. A raw admin/client key surviving in
    ``client_id`` there would be a live, replayable credential (and one
    the redactor regexes — keyed on header/config *names*, not on
    arbitrary ``client_id=...`` log fields — can't catch). The hash is
    stable per-key (same key -> same label across calls) without being
    reversible.
    """
    return hashlib.sha256(bearer.encode()).hexdigest()[:12]


def bearer_resolver() -> tuple[str | None, str]:
    """Return ``(raw_bearer, client_id)`` for the current MCP request.

    Wired into :func:`hal0.mcp.admin.build_server`. Reads the
    ``Authorization`` header off the live MCP request context; falls back
    to ``(None, "anonymous")`` outside of an MCP request — useful for
    direct dispatcher calls in tests.

    ``client_id`` (element 1) is derived from the bearer via
    :func:`_bearer_label` — a hashed label, NOT the raw token. Callers
    that need the actual bearer for auth read element 0; nothing should
    ever treat element 1 as a credential. See :func:`_bearer_label` for
    why (issue: raw bearer stamped into journald as client_id).

    A bridge client holding the ``admin`` scope (ADR-0043) gets the box's
    own admin key as element 0, because its bridge key opens no ``/api/*``
    route the admin tools call, and ``bridge:<name>`` as element 1, so the
    audit trail names the client rather than the service key. The bridge
    principal is the one the auth middleware judged and stored on the request
    (:func:`hal0.api.auth.judged_principal`); the key is never verified again
    here. A bridge-shaped bearer without one gets ``(None, "anonymous")``:
    never the service key, and never the bridge key forwarded as a bearer.

    An agent principal (ADR-0065) is treated the same way: the service key as
    element 0 and ``agent:<name>`` as element 1. Its agent key is never
    forwarded, and an agent-shaped bearer the middleware did not admit as an
    agent principal gets ``(None, "anonymous")``.
    """
    request = _current_mcp_request()
    if request is None:
        return None, "anonymous"
    principal = judged_principal(request)
    if principal.tier == "bridge" and "admin" in principal.scopes:
        return service_key(prefer="admin"), f"bridge:{principal.name}"
    if principal.tier == "agent" and principal.name:
        return service_key(prefer="admin"), f"agent:{principal.name}"
    if principal.tier != "bridge" and bears_bridge_key(request):
        return None, "anonymous"
    if bears_agent_key(request):
        return None, "anonymous"
    bearer = _resolve_bearer(request)
    return bearer, _bearer_label(bearer) if bearer else "anonymous"


def caller_tier_resolver() -> str | None:
    """Return the judged tier of the current MCP request, or ``None`` outside one.

    Wired into :func:`hal0.mcp.admin.build_server` and
    :func:`hal0.mcp.memory.build_server`, which both hold an ``agent`` caller
    to the agent tier's tool split (:func:`hal0.mcp.admin.is_gated`), so one
    memory tool is judged alike on ``/mcp/admin`` and ``/mcp/memory``.
    ``None`` (no request in context) is "cannot tell": both servers refuse
    the call with ``mcp.caller_tier_unknown`` rather than judge it untiered.
    It reads the principal the auth middleware judged
    (:func:`hal0.api.auth.judged_principal`), the same one
    :func:`bearer_resolver` reads.
    """
    request = _current_mcp_request()
    if request is None:
        return None
    return judged_principal(request).tier


def _header_claim(headers: Any) -> str | None:
    """The well-formed ``X-hal0-Agent`` value in ``headers``, else ``None``.

    The value must match ``^[a-zA-Z0-9_\\-]{1,64}$`` and must not carry a
    ``private:`` prefix (the namespace is reached via :func:`private_resolver`,
    not by smuggling the prefix through identity).
    """
    raw = headers.get(_AGENT_HEADER)
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate or candidate.startswith("private:"):
        return None
    if not _AGENT_ID_PATTERN.match(candidate):
        return None
    return candidate


def client_id_resolver() -> str:
    """Return ``client_id`` for the current MCP request (issues #317, #3569).

    ``client_id`` is the memory identity: it names the ``private:<id>``
    namespace a private write lands in and the owner whose
    ``visibility:private`` notes a read may see. So it comes from a
    credential, never from a header alone:

    * A request carrying a bridge client key (ADR-0043) is its client's name,
      bound to the key; the header is ignored, so a bridge client cannot act
      as another agent. The name comes from the principal the auth middleware
      judged and stored on the request (:func:`hal0.api.auth.judged_principal`),
      not from a second verify. A bridge-shaped bearer without one (a revoke
      race, a store error, a disabled bridge on a dev-open box) is
      ``"anonymous"``, never the header's claim.
    * Otherwise the ``X-hal0-Agent`` value is the identity only when the
      request also carries that agent's identity key in ``X-hal0-Agent-Key``
      (:mod:`hal0.agent_identity`), which hal0 writes for its own agents.
    * Any other claim is an audit label and the identity is ``"anonymous"``:
      shared memory only, and a private write is refused by the namespace
      resolver rather than mis-scoped. A reserved name claimed without its key
      never reaches here on ``/mcp/memory``: :func:`guard_agent_claim` refuses
      it with 403 first.
    """
    from hal0.agent_identity import AGENT_KEY_HEADER, CLAIM_VERIFIED, judge_claim

    replayed = replayed_caller()
    if replayed is not None:
        return replayed[0]
    request = _current_mcp_request()
    if request is None:
        return "anonymous"
    principal = judged_principal(request)
    if principal.tier == "bridge" and principal.name:
        return principal.name
    if bears_bridge_key(request):
        return "anonymous"
    candidate = _header_claim(request.headers)
    if candidate is None:
        return "anonymous"
    if judge_claim(candidate, request.headers.get(AGENT_KEY_HEADER)) == CLAIM_VERIFIED:
        return candidate
    return "anonymous"


def guard_agent_claim(app: ASGIApp) -> ASGIApp:
    """Wrap a memory MCP mount: refuse a reserved ``X-hal0-Agent`` claimed without its key.

    A request that names one of the identities hal0's own agents use
    (``hermes``, ``hermes__<profile>``, ``pi``, ...) and carries no matching
    ``X-hal0-Agent-Key`` gets ``403 bridge.client_name_reserved``, the code a
    bridge key under a reserved name gets (#3560). A bridge principal is not
    refused: its identity is its key's name and the header is ignored. Every
    other request passes through untouched; :func:`client_id_resolver` decides
    what identity it acts as.
    """
    from starlette.responses import JSONResponse

    from hal0.agent_identity import (
        AGENT_KEY_HEADER,
        CLAIM_RESERVED,
        RESERVED_CLAIM_CODE,
        RESERVED_CLAIM_MESSAGE,
        judge_claim,
    )

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            request = Request(scope)
            candidate = _header_claim(request.headers)
            if (
                candidate is not None
                and judged_principal(scope).tier != "bridge"
                and not bears_bridge_key(scope)
                and judge_claim(candidate, request.headers.get(AGENT_KEY_HEADER)) == CLAIM_RESERVED
            ):
                log.warning(
                    "hal0.memory.agent_claim_reserved",
                    path=scope.get("path"),
                    claimed_agent=candidate,
                )
                response = JSONResponse(
                    {
                        "error": {
                            "code": RESERVED_CLAIM_CODE,
                            "message": RESERVED_CLAIM_MESSAGE,
                            "details": {"header": "X-hal0-Agent"},
                        }
                    },
                    status_code=403,
                )
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return guarded


_OWUI_CLIENT = "openwebui"
_OWUI_USER_HEADER = "x-openwebui-user-name"
_OWUI_CHAT_HEADER = "x-openwebui-chat-id"
_USER_TAG_JUNK = re.compile(r"[^a-z0-9_-]+")


def normalise_user_tag(raw: str) -> str:
    """Lowercase, collapse runs outside ``[a-z0-9_-]`` to ``-``, cap at 64."""
    return _USER_TAG_JUNK.sub("-", raw.strip().lower()).strip("-")[:64]


def provenance_resolver() -> dict[str, str]:
    """Open WebUI user/chat annotations for the current memory write.

    Empty unless the judged principal is the bridge client named ``openwebui``
    (ADR-0043): the headers only annotate, they never establish identity. Read
    off the live MCP request, never the mount-time scope. Open WebUI sends the
    user name percent-encoded.
    """
    request = _current_mcp_request()
    if request is None:
        return {}
    principal = judged_principal(request)
    if principal.tier != "bridge" or principal.name != _OWUI_CLIENT:
        return {}
    out: dict[str, str] = {}
    user = normalise_user_tag(unquote(request.headers.get(_OWUI_USER_HEADER, "")))
    if user:
        out["user"] = user
    chat = request.headers.get(_OWUI_CHAT_HEADER, "").strip()
    if chat:
        out["chat_id"] = chat[:128]
    return out


def private_resolver() -> bool:
    """Return whether the calling client toggled ``--private`` mode.

    An approved call replays the value captured when it was queued
    (:func:`hal0.memory.namespace.replay_caller`), first.

    Read from the ``X-hal0-Private: 1`` request header off the live MCP
    request context — namespace promotion is opt-in per
    client.
    """
    replayed = replayed_caller()
    if replayed is not None:
        return replayed[1]
    request = _current_mcp_request()
    if request is None:
        return False
    return request.headers.get("x-hal0-private", "").strip().lower() in {"1", "true"}


def principal_resolver() -> AuthPrincipal:
    """Return the :class:`AuthPrincipal` of the current MCP request (ADR-0043).

    Wired into :func:`hal0.mcp.agents.build_server`, which maps it to the bridge
    caller of each run tool. It is :func:`hal0.api.auth.judged_principal`: the
    bridge principal the auth middleware stored on the request's ASGI scope
    when it admitted the request, else the cookie or box key the request
    carries. A bridge key is never verified a second time here, so a revoke
    race or a store error cannot hand a tool an identity the gate did not
    judge. Outside an MCP request (direct tool calls in unit tests) the caller
    is anonymous, and the tools refuse an anonymous caller.
    """
    request = _current_mcp_request()
    if request is None:
        return ANON
    return judged_principal(request)


def _bridge_enabled(app: Any) -> bool:
    """``[bridge].enabled`` for this app: the loaded config, else hal0.toml, else the default (on).

    ``create_app`` mounts before the lifespan publishes ``app.state.hal0_config``,
    so the file is read here when it is not there yet. A config that cannot be
    read falls back to the shipped default, like ``create_app``'s own load.
    """
    from hal0.config.loader import ConfigError, load_hal0_config

    config = getattr(app.state, "hal0_config", None)
    if config is None:
        try:
            config = load_hal0_config()
        except (ConfigError, OSError):
            return True
    return bool(config.bridge.enabled)


def mount_mcp_servers(
    app,
    *,
    approval_queue,
    memory_provider=None,
    memory_dispatcher=None,
    base_url: str = "http://127.0.0.1:8080",
) -> None:
    """Build + mount the admin, (optionally) memory and (when enabled) agents MCP sub-apps.

    Called once from :func:`create_app`. ``memory_provider`` may be None
    when the memory engine isn't initialized (e.g. tests that don't exercise
    /mcp/memory); the mount silently skips the memory server in that
    case.

    The admin server takes an in-process ``memory_dispatcher`` callable
    so its ``memory_*`` tools route through the memory MCP server's
    dispatcher without an HTTP round-trip — same in-process call path
    the memory MCP itself uses.

    Cheap per app (#2396): the tool definitions are built once per process
    and shared; each mounted server carries ``app.state``, and its tools read
    the approval queue, memory provider, memory dispatcher and base URL off
    it at call time. The arguments are therefore recorded on ``app.state``
    here (``create_app`` already set the same values for all but
    ``mcp_base_url``), never captured in a tool closure.
    """
    from hal0.mcp.admin import build_server as build_admin_server
    from hal0.mcp.admin import install_admin_route_map

    # The per-app state every mounted tool resolves at call time.
    app.state.approval_queue = approval_queue
    app.state.memory_provider = memory_provider
    app.state.memory_dispatcher = memory_dispatcher
    app.state.mcp_base_url = base_url

    # Autogenerate the admin route map from the LIVE route table before the
    # server is built. ``build_admin_server`` reads ``_PATH_ARGS`` to advertise
    # each tool's schema in tools/list, so the map MUST be installed first. By
    # this point every ``/api/*`` router is included (only the SPA catch-all +
    # the /mcp mounts land afterwards, and both are skipped by the walker), so
    # every classified route resolves (spec §4.4, route-id keyed, deny-by-default).
    install_admin_route_map(app)

    # DNS-rebinding allowlist for every mounted FastMCP sub-app. Set on
    # the server's settings *before* ``streamable_http_app()`` builds the
    # session manager — that's when ``self.settings.transport_security``
    # is read. Without this each server inherits FastMCP's localhost-only
    # default and rejects LAN / Traefik clients with a bare 421.
    transport_security = _mcp_transport_security()

    admin_server = build_admin_server(
        state=app.state,
        bearer_resolver=bearer_resolver,
        caller_tier_resolver=caller_tier_resolver,
        memory_identity_resolver=client_id_resolver,
        memory_private_resolver=private_resolver,
    )
    admin_server.settings.transport_security = transport_security
    # ``streamable_http_app()`` must be called BEFORE
    # ``session_manager`` is accessible — FastMCP creates the manager
    # lazily on the first app build. The lifespan reads
    # ``app.state.mcp_session_managers`` to enter each manager's
    # ``run()`` ctxmgr (which actually starts the anyio task group);
    # without that, mounted requests crash with
    # ``Task group is not initialized``.
    admin_app: ASGIApp = admin_server.streamable_http_app()
    app.mount("/mcp/admin", admin_app, name="mcp-admin")

    session_managers = [admin_server.session_manager]
    # Issue #206 — stash the live FastMCP instances on app.state so the
    # /api/mcp/* introspection routes can read tool / resource / prompt
    # counts via ``await server.list_tools()`` without re-importing the
    # builders. Keyed by mount id (matches ``connect_url`` last segment).
    mcp_servers: dict[str, object] = {"hal0-admin": admin_server}
    # Mount path -> the server behind it. A server on a mount an ``agent``
    # caller is admitted to (hal0.api.auth.AGENT_MCP_PREFIXES) must carry
    # ``caller_tier_resolver``; tests/api/test_mcp_mount_tier_hooks.py reads
    # this map to hold every mount to that (#4178).
    mcp_mounts: dict[str, object] = {"/mcp/admin": admin_server}

    if memory_provider is not None:
        from hal0.api.routes.memory import make_add_preflight
        from hal0.mcp.memory import build_server as build_memory_server

        # The memory server is an outermost mount — no admin dispatcher
        # sits in front of it to classify calls — so it carries the
        # approval queue (``app.state.approval_queue``) itself and gates bulk
        # deletes exactly like ``/mcp/admin`` does (#1302). The
        # ``memory_dispatcher`` the admin server uses deliberately does NOT
        # carry the queue: admin gates first, then runs the approved call
        # through it. It takes ``caller_tier_resolver`` as the admin server
        # does, so an agent caller waits for approval on the same memory
        # tools on both mounts (ADR-0065 section 4, #4178).
        #
        # #1930: the same extraction-window preflight /api/memory/add runs
        # (#1903) — this is the path agents actually retain through.
        app.state.mcp_memory_add_preflight = make_add_preflight(app, memory_provider)
        memory_server = build_memory_server(
            state=app.state,
            client_id_resolver=client_id_resolver,
            private_resolver=private_resolver,
            provenance_resolver=provenance_resolver,
            caller_tier_resolver=caller_tier_resolver,
        )
        memory_server.settings.transport_security = transport_security
        memory_app: ASGIApp = guard_agent_claim(memory_server.streamable_http_app())
        app.mount("/mcp/memory", memory_app, name="mcp-memory")
        session_managers.append(memory_server.session_manager)
        mcp_servers["hal0-memory"] = memory_server
        mcp_mounts["/mcp/memory"] = memory_server

    bridge_on = _bridge_enabled(app)
    if bridge_on:
        from hal0.mcp.agents import build_server as build_agents_server

        agents_server = build_agents_server(state=app.state, principal_resolver=principal_resolver)
        agents_server.settings.transport_security = transport_security
        agents_app: ASGIApp = agents_server.streamable_http_app()
        app.mount("/mcp/agents", agents_app, name="mcp-agents")
        session_managers.append(agents_server.session_manager)
        mcp_servers["hal0-agents"] = agents_server
        mcp_mounts["/mcp/agents"] = agents_server

    app.state.mcp_session_managers = session_managers
    app.state.mcp_servers = mcp_servers
    app.state.mcp_mounts = mcp_mounts

    log.info(
        "hal0.mcp.mounted",
        admin=True,
        memory=memory_provider is not None,
        agents=bridge_on,
        dns_rebinding_protection=transport_security.enable_dns_rebinding_protection,
        allowed_hosts=len(transport_security.allowed_hosts),
    )


__all__ = [
    "bearer_resolver",
    "caller_tier_resolver",
    "client_id_resolver",
    "guard_agent_claim",
    "mount_mcp_servers",
    "principal_resolver",
    "private_resolver",
]
