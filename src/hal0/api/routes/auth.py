"""KB-1 / §1 auth surface: ``POST /api/auth/login`` + ``GET /api/auth/status``.

Both routes are OPEN in :mod:`hal0.security.exposure` (they have to be --
you can't require a session cookie to obtain one, and the dashboard needs
``/status`` to render its own auth gate before any credential exists).

Mounted at ``/api/auth`` in ``create_app()``.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Literal

import structlog
from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import BaseModel

from hal0.api import live_sockets
from hal0.api.agents import _auth as agent_auth
from hal0.api.agents._auth import (
    SESSION_COOKIE_NAME,
    SESSION_COOKIE_REMEMBER_TTL_SECONDS,
    SESSION_COOKIE_TTL_SECONDS,
    request_uses_tls,
    session_cookie_expiry,
    set_session_cookie,
)
from hal0.api.auth import (
    admin_gated,
    admin_sign_in_required,
    has_admin_key,
    require_auth_enabled,
    resolve_principal_from_scope,
    trust_forwarded_for_enabled,
    verify_admin_key,
)
from hal0.config.loader import hal0_config_txn
from hal0.config.network import is_loopback_bind
from hal0.errors import BadRequest, TooManyRequests, Unauthorized
from hal0.security.exposure import OPEN_ALLOWLIST, RULES, AuthClass
from hal0.service_identity import rotate_api_env_key

log = structlog.get_logger(__name__)

router = APIRouter()


class LoginRequest(BaseModel):
    key: str
    # "Remember me": a 30-day session instead of the 8h default. Off unless
    # the operator asks for it -- a shared or borrowed browser should not
    # keep an admin session for a month by default.
    remember: bool = False


class RequireAuthRequest(BaseModel):
    require_auth: bool


class RotateKeyRequest(BaseModel):
    tier: Literal["admin", "client"] = "admin"
    # #2633: an admin rotation signs out every browser session unless this is
    # set. Rotation usually follows a suspected compromise, and leaving the
    # old sessions alive would make it look as if the old holder were cut off.
    # Ignored for the client tier, which never touches sessions.
    keep_sessions: bool = False


class ExposureRule(BaseModel):
    label: str
    auth_class: str
    methods: list[str] | None = None
    pattern: str | None = None
    kind: str = "custom"


class ExposureAllowlistEntry(BaseModel):
    method: str
    path: str


class ExposureResponse(BaseModel):
    classes: list[str]
    rules: list[ExposureRule]
    open_allowlist: list[ExposureAllowlistEntry]


def _client_ip(request: Request) -> str:
    """Best-effort caller IP for the login rate-limit key.

    Falls back to a constant bucket when the ASGI scope carries no client
    tuple (some test transports) so those requests still share ONE budget
    rather than silently escaping the limiter.

    Behind a reverse proxy the raw TCP peer is the proxy itself — every
    real caller then collapses onto one shared bucket, so a single remote
    guesser can 429-lock out the operator too (GH #1476). When
    ``trust_forwarded_for_enabled()`` opts in (OFF by default — a client
    can forge this header), the leftmost ``X-Forwarded-For`` entry is used
    instead: the convention for the original client behind a single
    well-behaved hop that appends rather than overwrites.
    """
    if trust_forwarded_for_enabled():
        forwarded = request.headers.get("x-forwarded-for", "")
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    client = request.client
    return client.host if client is not None else "unknown"


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, object]:
    """Validate ``key`` against ``HAL0_ADMIN_KEY`` and mint the session cookie.

    Reuses the HMAC cookie machinery in ``agents/_auth.py`` -- one
    cookie scheme, one verifier, admin-equivalent everywhere it's
    accepted. There is no client-key login: the client tier is
    Bearer/``?api_key=``-only by design (it's meant for programmatic /
    embedded callers, not a browser session).

    ``remember`` picks the session lifetime: 8 hours by default, 30 days
    when true (``SESSION_COOKIE_REMEMBER_TTL_SECONDS``). The response echoes
    the lifetime actually granted as ``session_ttl_s``. Either way it is one
    signed cookie whose expiry the holder cannot extend; there is no
    per-session revocation, see :mod:`hal0.api.agents._auth`.

    Brute-force guard: every attempt (success OR failure) is metered by a
    per-IP sliding-window limiter (``app.state.login_limiter``) BEFORE the
    key is checked, so an automated guesser is capped at a handful of tries
    per minute per source. The check runs first — a blocked caller never
    reaches the constant-time key compare. The limiter is optional on
    ``app.state`` so a bare/mocked app still logs in.
    """
    limiter = getattr(request.app.state, "login_limiter", None)
    if limiter is not None:
        client_ip = _client_ip(request)
        if not limiter.allow(client_ip):
            log.warning("hal0.auth.login_rate_limited", client=client_ip)
            raise TooManyRequests(
                "too many login attempts; slow down and retry shortly",
                code="auth.rate_limited",
                details={"retry_after_s": int(limiter.retry_after(client_ip)) + 1},
            )
    if not verify_admin_key(body.key):
        log.warning("hal0.auth.login_failed")
        raise Unauthorized("invalid key", code="auth.invalid_key")
    ttl = SESSION_COOKIE_REMEMBER_TTL_SECONDS if body.remember else SESSION_COOKIE_TTL_SECONDS
    set_session_cookie(response, ttl_seconds=ttl, secure=request_uses_tls(request))
    log.info("hal0.auth.login_ok", remember=body.remember)
    return {"ok": True, "tier": "admin", "session_ttl_s": ttl}


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict[str, object]:
    """Clear the browser session cookie so the operator returns to anonymous.

    OPEN (see :mod:`hal0.security.exposure`): clearing *your own* cookie is
    harmless and must work regardless of posture. The cookie is
    ``HttpOnly`` so JS can never delete it client-side — this route is the
    only way the dashboard can end a session. Deleting a cookie the caller
    doesn't have is a no-op, so an anonymous hit is fine too.
    """
    # Same ``Secure`` as the cookie being cleared: a browser may refuse to let
    # a non-Secure Set-Cookie touch a Secure cookie of the same name.
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=request_uses_tls(request))
    log.info("hal0.auth.logout")
    return {"ok": True}


@router.put("/require")
async def set_require_auth(body: RequireAuthRequest, request: Request) -> dict[str, object]:
    """Persist the ``[security].require_auth`` enforcement toggle. ADMIN-gated.

    Writes the durable posture the dashboard Security page controls.
    :func:`hal0.api.auth.require_auth_enabled` reads this on the next
    request (its cache keys on the file mtime, which the atomic write
    bumps), so the change **applies live** — no restart, no reload call.

    Lockout guard: enabling enforcement with no ``HAL0_ADMIN_KEY``
    configured would lock EVERYONE out (``/login`` rejects every attempt
    when no admin key exists), so we refuse it with a clear 400. The
    caller (and UI) must configure a key first. Disabling is always
    allowed.

    ADMIN classification matters only once auth is already ON: while it's
    OFF the middleware doesn't enforce, so the first enable succeeds
    unauthenticated (the intended "operator turns it on" path); after that
    the operator logs in and any later toggle rides their admin cookie.
    """
    if body.require_auth and not has_admin_key():
        raise BadRequest(
            "cannot enable auth with no admin key configured — set HAL0_ADMIN_KEY "
            "first, or you will lock yourself out",
            code="auth.no_admin_key",
        )

    # Serialized read-modify-write (#1721): unlocked, this toggle could
    # persist its own pre-read snapshot over a concurrent settings /
    # memory-graph / models / channel write. ``txn.save`` also keeps the
    # in-process settings view (app.state.hal0_config) coherent with what the
    # other settings surfaces read.
    async with hal0_config_txn(request) as txn:
        cfg = txn.config
        cfg.security.require_auth = body.require_auth
        txn.save(cfg)
    log.info("hal0.auth.require_toggled", require_auth=body.require_auth)
    return {"require_auth": body.require_auth, "applies_live": True}


@router.post("/rotate")
async def rotate_key(
    body: RotateKeyRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
) -> dict[str, object]:
    """Rotate the ``admin`` or ``client`` box key. ADMIN-gated, status-only.

    Mints a fresh ``secrets.token_urlsafe(32)`` key, writes it atomically into
    ``/etc/hal0/api.env`` (same-dir tmpfile + ``os.replace``, existing owner
    preserved, mode forced to a never-world-readable ``0640``), and updates the
    running process' ``os.environ`` so the auth layer honours it on the very
    next request — **live, no restart** (``restart_required: false``). See
    :func:`hal0.service_identity.rotate_api_env_key`.

    ADMIN gating is enforced by the exposure middleware
    (:mod:`hal0.security.exposure` classifies ``POST /api/auth/rotate`` ADMIN),
    exactly like ``PUT /api/auth/require``: while enforcement is OFF the box is
    trusted-LAN-open by the operator's own posture, so the call rides through;
    once auth is ON only an admin session/bearer reaches this route.

    Response is **status only** — ``{tier, rotated_at, key_len, fingerprint,
    applies_live, restart_required, session_preserved, note}``. The key VALUE
    is never returned, logged, or revealed anywhere; retrieve it out-of-band
    from ``/etc/hal0/api.env`` on the box. ``fingerprint`` is a one-way
    sha256 prefix that proves which key is live without exposing it.

    Sessions (#2633): browser session cookies are HMAC-signed with
    ``secret.bin``, not with the admin key, so a key change alone would leave
    every signed-in browser signed in. An admin rotation therefore also
    regenerates that secret (:func:`hal0.api.agents._auth.regenerate_secret`),
    which signs out every session, unless the body sets ``keep_sessions``. The
    caller's own browser is not locked out: if it presented a valid session it
    gets a fresh cookie, signed with the new secret, in this same response,
    expiring no later than the one it replaces. A bearer caller gets no
    cookie. ``session_preserved`` is ``false`` when sessions were signed out.
    The secret is replaced before the key, so a failure there aborts the
    rotation with nothing changed, and a success is never reported while the
    old sessions still verify. Bearer/API clients using the OLD key stop
    working immediately and must switch to the new key. Open WebSockets and
    streaming responses (SSE) are checked only when they open, so the
    rotation then ends every one whose cookie or key no longer passes its
    gate: a socket closes with 4401, a stream ends after an ``event:
    revoked`` frame (:func:`hal0.api.live_sockets.revalidate`, #2801, #2816).

    Brute-force guard: metered by the shared per-IP login limiter (``login``
    reuses the same ``app.state.login_limiter``) BEFORE any work happens.
    """
    limiter = getattr(request.app.state, "login_limiter", None)
    if limiter is not None:
        client_ip = _client_ip(request)
        if not limiter.allow(client_ip):
            log.warning("hal0.auth.rotate_rate_limited", client=client_ip)
            raise TooManyRequests(
                "too many rotate attempts; slow down and retry shortly",
                code="auth.rate_limited",
                details={"retry_after_s": int(limiter.retry_after(client_ip)) + 1},
            )

    tier = body.tier
    sign_out = tier == "admin" and not body.keep_sessions
    caller_expiry: int | None = None
    try:
        if sign_out:
            # Read the caller's session before its signing secret changes.
            caller_expiry = session_cookie_expiry(request.cookies.get(SESSION_COOKIE_NAME, ""))
            agent_auth.regenerate_secret()
        # status = {tier, key_len, fingerprint} — NEVER the key value.
        status_only = rotate_api_env_key(tier)
    finally:
        # Open WebSockets and streams were admitted once, when they opened
        # (#2801, #2816): end every one whose cookie or key no longer passes
        # its gate. In a ``finally`` so a key write that fails after the
        # secret was replaced still ends the sockets and streams of the
        # sessions that just stopped verifying.
        sockets_closed = live_sockets.revalidate()
    reissued = False
    if caller_expiry is not None:
        # Fresh session id under the new secret; never a longer life than the
        # cookie it replaces, so a rotation cannot extend a session.
        set_session_cookie(
            response,
            ttl_seconds=max(1, caller_expiry - int(time.time())),
            secure=request_uses_tls(request),
        )
        reissued = True
    rotated_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    # Only the fingerprint / length are logged — never the key itself.
    log.info(
        "hal0.auth.key_rotated",
        tier=tier,
        fingerprint=status_only["fingerprint"],
        key_len=status_only["key_len"],
        sessions_signed_out=sign_out,
        sockets_closed=sockets_closed,
    )

    if tier == "admin":
        note = (
            "New admin key written to /etc/hal0/api.env — retrieve it there; it is never "
            "shown in the dashboard. Bearer/API clients must switch to the new key."
        )
        if sign_out:
            note += " Other sessions were signed out"
            note += "; this browser stays signed in." if reissued else "."
        else:
            note += (
                " Other sessions stay signed in, as requested; rotate again without "
                "keeping sessions to sign them out."
            )
        session_preserved = not sign_out
    else:
        note = (
            "New client key written to /etc/hal0/api.env — retrieve it there; it is never "
            "shown in the dashboard. Clients using the old client key must switch to it."
        )
        # A client-key rotation never touches the operator's admin session.
        session_preserved = True
        # OpenWebUI presents the client key to /v1 (hal0.openwebui.env_writer);
        # re-render its env and restart it only if the render changed.
        from hal0.components.openwebui_arm import reconcile_openwebui_env_background

        background_tasks.add_task(reconcile_openwebui_env_background)
        note += " OpenWebUI is re-pointed at the new key automatically."

    if status_only.get("hindsight_llm_env_refreshed"):
        # hindsight-api reads its LLM key from hindsight-llm.env only at start;
        # without a restart every extraction call 401s on the old key (#2448).
        # Same fire-and-forget posture as the OpenWebUI re-point above: a failed
        # restart is logged, never a failure of the rotate itself.
        from hal0.memory.extraction_env import restart_hindsight_background

        background_tasks.add_task(restart_hindsight_background)
        note += (
            " The memory engine's LLM credential (/etc/hal0/hindsight-llm.env) was "
            "refreshed too — restarting hindsight-api to apply it (if memory writes "
            "still fail, run `systemctl restart hindsight-api`)."
        )

    return {
        **status_only,
        "rotated_at": rotated_at,
        "applies_live": True,
        "restart_required": False,
        "session_preserved": session_preserved,
        "note": note,
    }


@router.get("/status")
async def status(request: Request) -> dict[str, object]:
    """Posture report for the dashboard's own auth gate. Never returns secrets.

    ``auth_required`` lets the UI decide whether to show a login screen at
    all (dev-open installs skip it entirely); ``has_admin_key`` lets it
    distinguish "not configured yet" (first-run bootstrap window) from
    "configured, please log in"; ``tier`` is this caller's own resolved
    identity (useful for the dashboard to know if it's already logged in
    via an existing cookie). ``lan_exposed`` (#1822) is true when the box is
    bound beyond loopback — independent of ``auth_required`` — so the
    dashboard and ``hal0 doctor all`` can both explain that ADMIN mutations
    already require a sign-in from off-box callers even while enforcement
    itself reads as "off" (see :mod:`hal0.api.auth`'s posture-coupled gate).
    ``admin_gated`` and ``admin_sign_in_required`` are the per-caller
    answers the three fields above cannot give on their own, because the
    gate depends on this request's own peer (loopback or not):
    ``admin_gated`` -- are ADMIN-class requests from THIS caller enforced at
    all (true before and after signing in); ``admin_sign_in_required`` --
    would one be refused right now. The dashboard keys its login screen on
    the second and its session chip on both, rather than re-deriving the
    gate client-side.
    """
    principal = resolve_principal_from_scope(request)
    return {
        "auth_required": require_auth_enabled(),
        "has_admin_key": has_admin_key(),
        "lan_exposed": not is_loopback_bind(),
        "admin_gated": admin_gated(request),
        "admin_sign_in_required": admin_sign_in_required(request),
        "tier": principal.tier,
    }


@router.get("/local-callers")
async def local_callers_report() -> dict[str, object]:
    """Who on the box connects, and the keyless ADMIN requests they make (#4184).

    ADMIN-gated (its rule in ``exposure.py``): it names accounts. It reports
    only, and nothing reads it to decide access:

    - ``attribution``: the start-up self-test, the lookup paths in use, the
      outcome counts, lookup p50 and p99, and the last 32 local records;
    - ``loopback_keyless``: warn-only rule 1's counts per route and per account
      since hal0-api started;
    - ``forwarded``: uvicorn's proxy-header settings as this server runs them,
      and hal0's own ``trust_forwarded_for``.

    Never returns a key, a header or a query string.
    """
    from hal0.api import local_attribution, local_callers

    return {
        "has_admin_key": has_admin_key(),
        "attribution": local_attribution.snapshot(),
        "loopback_keyless": local_callers.snapshot(),
        "forwarded": {
            **local_attribution.forwarded_settings(),
            "trust_forwarded_for": trust_forwarded_for_enabled(),
        },
    }


@router.get("/exposure", response_model=ExposureResponse)
async def exposure() -> ExposureResponse:
    """Serialize the deny-by-default route classification table.

    Live per-(method, path)-rule view of :mod:`hal0.security.exposure`'s
    ``RULES`` + ``OPEN_ALLOWLIST`` — the Settings ▸ Security page's route
    exposure table (``ExposureTable.jsx``) is a stub-with-reason until this
    route exists; ``exposure.py``'s own module docstring names this
    consumer. ADMIN-gated (see the rule for this route in ``exposure.py``):
    the full rule table is itself a map of the API's whole auth posture.

    Never fabricated — walks the real ``RULES`` tuple in evaluation order,
    so a widening/narrowing PR to the table shows up here immediately with
    no separate copy to keep in sync.
    """
    rules = [
        ExposureRule(
            label=rule.label,
            auth_class=rule.auth_class.value,
            methods=sorted(rule.methods) if rule.methods else None,
            pattern=getattr(rule.match, "pattern", None),
            kind=getattr(rule.match, "kind", "custom"),
        )
        for rule in RULES
    ]
    allowlist = [
        ExposureAllowlistEntry(method=method, path=path) for method, path in sorted(OPEN_ALLOWLIST)
    ]
    return ExposureResponse(
        classes=[c.value for c in AuthClass],
        rules=rules,
        open_allowlist=allowlist,
    )


__all__ = ["router"]
