"""MCP sign-in: authorize, consent, token (authorization code + PKCE S256).

The access token is the install key, so there is one credential per install
and revoking the install ends access. Keys do not expire, so no refresh token
is issued. Codes and pending requests live in memory for ten minutes: a
restart drops them and the agent starts the flow again.

The client is identified by a client ID metadata document: ``client_id`` is an
``https`` URL whose JSON document repeats the URL and lists its redirect URIs.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from hal0.errors import BadRequest
from hal0.identity import Grants
from hal0.identity.caller import resolve_caller
from hal0.identity.records import AGENT_KINDS, IdentityStore

router = APIRouter()

CODE_TTL_S = 600
_MAX_DOC_BYTES = 64 * 1024
_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent),
    autoescape=select_autoescape(["j2"], default_for_string=True, default=True),
)

# What an outside agent gets when the operator pairs a new one (spec 5.4).
DEFAULT_TOOLS = ("hal0-memory", "hal0-agents.run", "hal0-map")

ClientDocFetcher = Callable[[str], Awaitable[dict[str, Any]]]


@dataclass
class _Pending:
    client_id: str
    client_name: str
    redirect_uri: str
    challenge: str
    state: str | None
    expires: float


@dataclass
class _Code:
    install_id: str
    key: str
    client_id: str
    redirect_uri: str
    challenge: str
    expires: float


class _Memory:
    """Pending requests and issued codes, per process."""

    def __init__(self) -> None:
        self.pending: dict[str, _Pending] = {}
        self.codes: dict[str, _Code] = {}

    def sweep(self, store: IdentityStore) -> None:
        """Drop what expired. A code nobody exchanged takes its install with it."""
        now = time.monotonic()
        for k in [k for k, v in self.pending.items() if v.expires < now]:
            del self.pending[k]
        for k in [k for k, v in self.codes.items() if v.expires < now]:
            _revoke(store, self.codes.pop(k).install_id)

    def expire(self, store: IdentityStore, code: str) -> None:
        issued = self.codes.pop(code, None)
        if issued is not None:
            _revoke(store, issued.install_id)


def _revoke(store: IdentityStore, install_id: str) -> None:
    """Retire an install whose key was never delivered."""
    with contextlib.suppress(KeyError, ValueError):
        store.revoke_install(install_id)


def _memory(request: Request) -> _Memory:
    mem = getattr(request.app.state, "oauth_memory", None)
    if mem is None:
        mem = _Memory()
        request.app.state.oauth_memory = mem
    return mem


def _store(request: Request) -> IdentityStore:
    store = getattr(request.app.state, "identity", None)
    if store is None:
        store = IdentityStore()
        request.app.state.identity = store
    return store


def _public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for an address a stranger's server may legitimately have."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_unspecified or ip.is_loopback)


async def fetch_client_document(
    url: str, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Fetch a client ID metadata document from an address that was checked.

    The host is resolved once, every address must be public, and the request
    goes to one of those addresses with the original name as ``Host`` and TLS
    server name, so a second lookup cannot send it somewhere else.
    """
    parts = urlparse(url)
    host = parts.hostname or ""
    port = parts.port or 443
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise BadRequest(
            "client_id host does not resolve", code="oauth.client_unreachable"
        ) from exc
    addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not addrs or not all(_public_address(a) for a in addrs):
        raise BadRequest("client_id must be a public address", code="oauth.client_private")
    ip = str(addrs[0])
    netloc = f"[{ip}]" if addrs[0].version == 6 else ip
    pinned = parts._replace(netloc=f"{netloc}:{port}").geturl()
    async with httpx.AsyncClient(
        timeout=5.0, follow_redirects=False, transport=transport
    ) as client:
        resp = await client.get(
            pinned,
            headers={"Accept": "application/json", "Host": parts.netloc},
            extensions={"sni_hostname": host},
        )
    if resp.status_code != 200 or len(resp.content) > _MAX_DOC_BYTES:
        raise BadRequest("client metadata document unavailable", code="oauth.client_document")
    try:
        doc = resp.json()
    except ValueError as exc:
        raise BadRequest(
            "client metadata document is not JSON", code="oauth.client_document"
        ) from exc
    if not isinstance(doc, dict):
        raise BadRequest("client metadata document is not an object", code="oauth.client_document")
    return doc


def _fetcher(request: Request) -> ClientDocFetcher:
    return getattr(request.app.state, "oauth_fetch_client", None) or fetch_client_document


def _challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _redirect(base: str, **params: str | None) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    sep = "&" if "?" in base else "?"
    return RedirectResponse(base + sep + query, status_code=303)


def _token_error(error: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error},
        status_code=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.get("/oauth/authorize")
async def authorize(
    request: Request,
    response_type: str = "",
    client_id: str = "",
    redirect_uri: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "",
    state: str | None = None,
) -> Any:
    caller = resolve_caller(request)
    if caller is None or caller.kind != "operator":
        back = "/oauth/authorize?" + str(request.url.query)
        return RedirectResponse("/#/login?" + urlencode({"next": back}), status_code=303)
    if response_type != "code" or code_challenge_method != "S256" or not code_challenge:
        raise BadRequest("code flow with an S256 challenge is required", code="oauth.bad_request")
    if urlparse(client_id).scheme != "https" or not urlparse(client_id).path.strip("/"):
        raise BadRequest(
            "client_id must be an https metadata document URL", code="oauth.bad_client"
        )
    doc = await _fetcher(request)(client_id)
    if doc.get("client_id") != client_id:
        raise BadRequest("client_id does not match its document", code="oauth.bad_client")
    if redirect_uri not in (doc.get("redirect_uris") or []):
        raise BadRequest("redirect_uri is not listed by the client", code="oauth.bad_redirect")
    mem = _memory(request)
    mem.sweep(_store(request))
    req = secrets.token_urlsafe(24)
    name = str(doc.get("client_name") or client_id)[:64]
    mem.pending[req] = _Pending(
        client_id, name, redirect_uri, code_challenge, state, time.monotonic() + CODE_TTL_S
    )
    store = _store(request)
    page = _env.get_template("consent.html.j2").render(
        client_name=name,
        client_id=client_id,
        req=req,
        agents=[a.name for a in store.list_agents()],
        kinds=sorted(AGENT_KINDS),
        default_agent="",
        model_key=None,
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.post("/oauth/consent")
async def consent(
    request: Request,
    req: str = Form(""),
    agent: str = Form(""),
    kind: str = Form("generic-mcp"),
    label: str = Form(""),
    decision: str = Form(""),
    use_models: bool = Form(False),
) -> Any:
    caller = resolve_caller(request)
    if caller is None or caller.kind != "operator":
        raise BadRequest("operator sign-in required", code="oauth.signin_required")
    mem = _memory(request)
    mem.sweep(_store(request))
    pending = mem.pending.pop(req, None)
    if pending is None:
        raise BadRequest("this request expired; start again from the agent", code="oauth.expired")
    if decision != "allow":
        return _redirect(pending.redirect_uri, error="access_denied", state=pending.state)
    store = _store(request)
    try:
        if store.get_agent(agent) is None:
            if kind not in AGENT_KINDS:
                raise ValueError(f"unknown agent kind: {kind!r}")
            store.create_agent(
                agent,
                kind,  # type: ignore[arg-type]
                Grants(shared="write", private_read=True, private_write=True, tools=DEFAULT_TOOLS),
            )
        install, key = store.add_install(agent, label)
    except ValueError as exc:
        raise BadRequest(str(exc), code="oauth.bad_pairing") from exc
    code = secrets.token_urlsafe(32)
    mem.codes[code] = _Code(
        install.id,
        key,
        pending.client_id,
        pending.redirect_uri,
        pending.challenge,
        time.monotonic() + CODE_TTL_S,
    )
    # Without traffic nothing sweeps, so a timer retires the install too.
    asyncio.get_running_loop().call_later(CODE_TTL_S + 1, mem.expire, store, code)
    target = _redirect(pending.redirect_uri, code=code, state=pending.state)
    if not use_models:
        return target
    model_key = store.mint_model_key(install.id)
    page = _env.get_template("consent.html.j2").render(
        client_name=pending.client_name,
        model_key=model_key,
        continue_url=target.headers["location"],
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.post("/oauth/token")
async def token(
    request: Request,
    grant_type: str = Form(""),
    code: str = Form(""),
    code_verifier: str = Form(""),
    client_id: str = Form(""),
    redirect_uri: str = Form(""),
) -> JSONResponse:
    if grant_type != "authorization_code":
        return _token_error("unsupported_grant_type")
    store = _store(request)
    mem = _memory(request)
    mem.sweep(store)
    issued = mem.codes.pop(code, None)  # single use, even when the checks below fail
    if issued is None:
        return _token_error("invalid_grant")
    if (
        client_id != issued.client_id
        or redirect_uri != issued.redirect_uri
        or not code_verifier
        or not hmac.compare_digest(_challenge_of(code_verifier), issued.challenge)
    ):
        _revoke(store, issued.install_id)  # the key was never delivered
        return _token_error("invalid_grant")
    return JSONResponse(
        {"access_token": issued.key, "token_type": "Bearer"},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )
