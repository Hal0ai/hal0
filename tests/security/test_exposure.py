"""§21.11 exposure-CI ratchet (KB-1 / §1, seam S9).

Walks the *real* mounted route table of ``create_app()`` and checks two
invariants against ``hal0.security.exposure``:

1. Every currently-mounted route resolves via an EXPLICIT rule — none of
   them silently falls through to the deny-by-default ADMIN fallback.
   (A brand-new, not-yet-classified router *should* trip this the moment
   it's mounted; that's the ratchet doing its job. Classify it in
   ``exposure.py`` before merging.)
2. The set of OPEN-classified routes is *exactly*
   ``exposure.OPEN_ALLOWLIST`` — no more, no less. This is what makes
   "OPEN" mean something: widening it requires a conscious diff to both
   the rule table and this allowlist.

No auth *behavior* is asserted in the first two tests below — the
enforcement middleware itself is covered by ``test_enforcement_wired``
plus ``tests/api/test_auth_core.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.routing import BaseRoute, Mount

from hal0.api import _mount_dashboard, create_app
from hal0.security.exposure import (
    AGENT_MEMORY_ROUTES,
    OPEN_ALLOWLIST,
    AuthClass,
    classify,
    match_rule,
)


def _iter_effective(route: BaseRoute) -> Iterator[BaseRoute]:
    """Recursively resolve FastAPI's lazy included-router wrappers.

    FastAPI >=0.139 keeps ``include_router``'d routes behind a lazy
    ``_IncludedRouter`` wrapper (perf optimisation) instead of eagerly
    flattening them onto ``app.routes``. We duck-type on
    ``effective_candidates`` rather than importing the private class, so
    this keeps working whether or not a given installed FastAPI still
    does the lazy-wrap thing (older/future versions that flatten eagerly
    simply never have this attribute, and we yield the route as-is).
    """
    candidates = getattr(route, "effective_candidates", None)
    if callable(candidates):
        for child in candidates():
            yield from _iter_effective(child)
    else:
        yield route


def _resolve_path(route: BaseRoute) -> str | None:
    """Return the effective path template for ``route``.

    FastAPI's ``_EffectiveRouteContext`` (the lazy include-router
    wrapper's leaf) is a dataclass whose own ``path`` field is only
    populated by the ``from_api_route`` constructor (the common case --
    a regular ``@router.get/post/...`` route). Plain ``Route``,
    ``APIWebSocketRoute``, ``Mount``, and ``Host`` wrap a *separate*
    ``starlette_route`` object instead and leave the dataclass's own
    ``path`` field at its default ``""`` -- so for those we need to read
    ``starlette_route.path`` instead, or every websocket/mount route
    enumerates with an empty path.
    """
    path = getattr(route, "path", None)
    if path:
        return path
    starlette_route = getattr(route, "starlette_route", None)
    if starlette_route is not None:
        sr_path = getattr(starlette_route, "path", None)
        if sr_path:
            return sr_path
    return path


def _enumerate_routes(app: FastAPI) -> set[tuple[str, str]]:
    """Return every concrete ``(method, path)`` pair the app actually serves.

    ``path`` is the FastAPI *template* (e.g.
    ``/v1/models/{model_id:path}``) -- a route's stable identity
    regardless of which concrete id a caller substitutes. HEAD is folded
    into GET (FastAPI auto-adds HEAD for every GET route; it carries
    identical auth semantics). Routes with no HTTP ``methods`` (websocket
    endpoints) are represented with the pseudo method ``"WEBSOCKET"``;
    ``Mount`` sub-apps (the raw MCP JSON-RPC servers) are represented as a
    single representative ``GET`` entry.
    """
    entries: set[tuple[str, str]] = set()
    for top in app.router.routes:
        for route in _iter_effective(top):
            path = _resolve_path(route)
            if not path:
                continue
            if isinstance(route, Mount):
                entries.add(("GET", path))
                continue
            methods = getattr(route, "methods", None)
            if methods:
                for m in methods:
                    if m == "HEAD":
                        continue
                    entries.add((m, path))
            else:
                entries.add(("WEBSOCKET", path))
    return entries


def _classify_method(method: str) -> str:
    """Websocket handshakes are HTTP GETs at the transport level."""
    return "GET" if method == "WEBSOCKET" else method


@pytest.fixture(scope="module")
def app_routes(tmp_path_factory: pytest.TempPathFactory) -> set[tuple[str, str]]:
    hal0_home = tmp_path_factory.mktemp("exposure-hal0-home")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("HAL0_HOME", str(hal0_home))
        monkeypatch.setattr("hal0.api._mount_dashboard", lambda _app: None)
        app = create_app()

    routes = _enumerate_routes(app)
    assert len(routes) > 100, (
        f"only found {len(routes)} routes -- the route walker probably isn't "
        "resolving FastAPI's lazy _IncludedRouter wrappers correctly; see "
        "_iter_effective's docstring"
    )
    return routes


def test_every_mounted_route_is_explicitly_classified(
    app_routes: set[tuple[str, str]],
) -> None:
    """No currently-mounted route may resolve via the ADMIN fallback.

    This is the ratchet: a brand-new router that nobody has classified
    yet has NO rule matching it, so ``match_rule`` returns ``None`` here
    and this test fails, forcing the author to add an explicit rule to
    ``security/exposure.py`` (even if the answer ends up being ADMIN --
    it must be an *explicit* ADMIN rule, not silence).
    """
    unclassified = sorted(
        (method, path)
        for method, path in app_routes
        if match_rule(_classify_method(method), path) is None
    )
    assert unclassified == [], (
        "route(s) fall through to the deny-by-default ADMIN fallback "
        "without an explicit rule in hal0.security.exposure.RULES -- "
        f"classify them: {unclassified}"
    )


def test_agent_memory_routes_are_mounted_admin_routes(app_routes: set[tuple[str, str]]) -> None:
    """ADR-0065: the agent tier's memory routes exist, and keep their ADMIN class."""
    assert not AGENT_MEMORY_ROUTES - app_routes, sorted(AGENT_MEMORY_ROUTES - app_routes)
    for method, path in AGENT_MEMORY_ROUTES:
        assert classify(method, path) is AuthClass.ADMIN, (method, path)


def test_open_allowlist_is_exact(app_routes: set[tuple[str, str]]) -> None:
    """The OPEN set is exactly ``OPEN_ALLOWLIST`` -- neither wider nor narrower.

    Widening OPEN (a route that used to require auth no longer does) is
    exactly the class of regression this ratchet exists to catch.
    Narrowing is also asserted so the allowlist constant doesn't silently
    drift out of sync with the rule table.
    """
    actual_open = {
        (method, path)
        for method, path in app_routes
        if classify(_classify_method(method), path) is AuthClass.OPEN
    }
    assert actual_open == OPEN_ALLOWLIST, (
        f"OPEN set drifted from the expected allowlist.\n"
        f"Newly OPEN (not expected): {sorted(actual_open - OPEN_ALLOWLIST)}\n"
        f"Missing (expected but not OPEN): {sorted(OPEN_ALLOWLIST - actual_open)}"
    )


def test_dashboard_route_templates_are_open_when_mounted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "brand").mkdir()
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg></svg>", encoding="utf-8")
    monkeypatch.setenv("HAL0_UI_DIST", str(dist))

    app = FastAPI()
    _mount_dashboard(app)
    mounted = _enumerate_routes(app)
    expected = {
        ("GET", "/assets"),
        ("GET", "/brand"),
        ("GET", "/favicon.svg"),
        ("GET", "/{full_path:path}"),
    }

    assert expected <= mounted
    assert all(classify(method, path) is AuthClass.OPEN for method, path in expected)


def test_bootstrap_class_covers_installer(app_routes: set[tuple[str, str]]) -> None:
    """Every ``/api/install/*`` route classifies as BOOTSTRAP, nothing else does."""
    bootstrap_routes = {
        (method, path)
        for method, path in app_routes
        if classify(_classify_method(method), path) is AuthClass.BOOTSTRAP
    }
    assert bootstrap_routes, "expected at least one BOOTSTRAP-classified route"
    assert all(path.startswith("/api/install") for _, path in bootstrap_routes)
    installer_routes = {(m, p) for m, p in app_routes if p.startswith("/api/install")}
    assert bootstrap_routes == installer_routes


def test_representative_admin_routes_are_admin() -> None:
    """Spot-check a handful of unambiguously RCE-class routes stay ADMIN."""
    admin_examples = [
        ("POST", "/api/slots"),
        ("DELETE", "/api/slots/{name}"),
        ("POST", "/api/models/{model_id}/pull"),
        ("POST", "/api/updates/apply"),
        ("PUT", "/api/settings"),
        ("GET", "/api/settings"),
        ("POST", "/api/secrets/{name}"),
        ("GET", "/api/secrets"),
        # Not the OPEN liveness route: /api/health matches exactly (ADR-0058).
        ("GET", "/api/memory/health"),
        ("POST", "/api/auth/rotate"),
        ("GET", "/api/oauth/providers"),
        ("POST", "/api/oauth/{provider_id}/start"),
        ("GET", "/api/oauth/{provider_id}/status"),
        ("DELETE", "/api/oauth/{provider_id}"),
        ("POST", "/api/oauth/{provider_id}/client-secret"),
    ]
    for method, path in admin_examples:
        assert classify(method, path) is AuthClass.ADMIN, f"{method} {path} should be ADMIN"


def test_oauth_callback_is_open_but_nothing_else_under_oauth_is() -> None:
    """The provider redirect target is the one OAuth route with no auth.

    A provider's 302 back to hal0 carries none of hal0's own bearer/cookie
    — the security boundary there is the single-use state nonce
    (hal0.oauth.state), not the exposure tier. Everything else under
    /api/oauth stays ADMIN, same posture as /api/secrets.
    """
    assert classify("GET", "/api/oauth/{provider_id}/callback") is AuthClass.OPEN
    assert classify("POST", "/api/oauth/{provider_id}/callback") is AuthClass.ADMIN


@pytest.mark.parametrize("provider_id", ["google", "spotify", "my-provider_2", "g.co"])
def test_concrete_oauth_callback_paths_are_open(provider_id: str) -> None:
    """#2266: the middleware classifies the REAL request path, not the template.

    The rule used to be ``_exact("/api/oauth/{provider_id}/callback")`` -- a
    literal compare that only the placeholder path itself ever matched, so a
    provider's redirect to ``/api/oauth/google/callback`` fell through to the
    ADMIN ``/api/oauth`` prefix rule and was 401'd under enforcement.
    """
    path = f"/api/oauth/{provider_id}/callback"
    assert classify("GET", path) is AuthClass.OPEN
    assert classify("HEAD", path) is AuthClass.OPEN
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        assert classify(method, path) is not AuthClass.OPEN, f"{method} {path}"
        assert classify(method, path) is AuthClass.ADMIN, f"{method} {path}"


@pytest.mark.parametrize(
    "path",
    [
        "/api/oauth",
        "/api/oauth/providers",
        "/api/oauth/google",
        "/api/oauth/google/start",
        "/api/oauth/google/status",
        "/api/oauth/google/client-secret",
        "/api/oauth/callback",
        "/api/oauth/google/callback/extra",
        "/api/oauth//callback",
        "/api/oauth/a/b/callback",
        "/api/oauth/../callback",
        "/api/oauth/./callback",
        "/api/oauth/google/callback/",
        "/api/oauth/google/callback//",
        "/api/oauth/google/callbackx",
        "/api/oauth/google/callback.json",
        "/api/oauthx/google/callback",
        "/api/oauth/google/../google/callback",
    ],
)
def test_near_miss_oauth_paths_are_not_open(path: str) -> None:
    """Only exactly one non-empty, non-dot segment may stand in for the provider id."""
    assert classify("GET", path) is not AuthClass.OPEN, path
    if path.startswith("/api/oauth/") or path == "/api/oauth":
        assert classify("GET", path) is AuthClass.ADMIN, path


def test_template_matcher_semantics() -> None:
    from hal0.security.exposure import _template

    m = _template("/api/x/{a}/y/{b}")
    assert m.kind == "template"  # type: ignore[attr-defined]
    assert m.pattern == "/api/x/{a}/y/{b}"  # type: ignore[attr-defined]

    assert m("/api/x/1/y/2")
    assert m("/api/x/{a}/y/{b}")  # the template itself (route-table identity)
    assert m("/api/x/a-b_c.d~e/y/%2F")  # any non-empty, non-dot segment

    for miss in [
        "/api/x/1/y",  # too few segments
        "/api/x/1/y/2/3",  # sub-path
        "/api/x/1/y/2/",  # trailing slash
        "/api/x//y/2",  # empty param
        "/api/x/1/y/",  # empty trailing param
        "/api/x/./y/2",
        "/api/x/../y/2",
        "/api/x/1/z/2",  # literal mismatch
        "/api/X/1/y/2",  # literals are case-sensitive
        "api/x/1/y/2",  # not absolute
        "",
    ]:
        assert not m(miss), miss

    for bad in ["api/x/{a}", "/api/{a:path}", "/api/v{n}", "/api//{a}", "/api/{a}/", "/api/{}"]:
        with pytest.raises(ValueError):
            _template(bad)


def test_representative_client_routes_are_client() -> None:
    """Spot-check the read-only introspection + inference surface stays CLIENT."""
    client_examples = [
        ("POST", "/v1/chat/completions"),
        ("GET", "/api/models"),
        ("GET", "/api/slots"),
        ("GET", "/api/hardware"),
        ("GET", "/api/backends"),
    ]
    for method, path in client_examples:
        assert classify(method, path) is AuthClass.CLIENT, f"{method} {path} should be CLIENT"


def test_mcp_mount_tiers() -> None:
    """The MCP mount split is deliberate: memory is CLIENT, admin is ADMIN.

    The memory mount's blast radius is bounded by the fail-closed namespace
    ACL plus the destructive-tool approval gate, so memory-only agents must
    not be forced to carry the platform-admin key. Any future /mcp/* mount
    falls to ADMIN via the prefix rule until someone classifies it here.
    """
    for method in ("GET", "POST", "DELETE"):
        assert classify(method, "/mcp/memory/mcp") is AuthClass.CLIENT
        assert classify(method, "/mcp/admin/mcp") is AuthClass.ADMIN
        assert classify(method, "/mcp/some-future-mount/mcp") is AuthClass.ADMIN
    # Boundary safety: a mount merely *named* like memory must not inherit
    # its CLIENT class.
    assert classify("POST", "/mcp/memory2/mcp") is AuthClass.ADMIN


@pytest.mark.parametrize(
    ("method", "path", "cls"),
    [
        ("GET", "/api/bridge/me", AuthClass.BRIDGE),
        ("HEAD", "/api/bridge/me", AuthClass.BRIDGE),
        ("GET", "/api/bridge/clients", AuthClass.ADMIN),
        ("POST", "/api/bridge/clients", AuthClass.ADMIN),
        ("POST", "/api/bridge/me", AuthClass.ADMIN),
        ("POST", "/api/bridge/runs/run_x/stop", AuthClass.ADMIN),
        ("POST", "/mcp/agents/mcp", AuthClass.BRIDGE),
        ("GET", "/mcp/agents/mcp", AuthClass.BRIDGE),
        ("POST", "/mcp/agents2/mcp", AuthClass.ADMIN),
        ("POST", "/mcp/memory/mcp", AuthClass.CLIENT),
        ("POST", "/mcp/admin/mcp", AuthClass.ADMIN),
        # The engine-compatible memory endpoint (ADR-0058 decision 4b): BRIDGE
        # for every method, DELETE included, and only under its own prefix.
        ("GET", "/api/memory/compat/version", AuthClass.BRIDGE),
        ("POST", "/api/memory/compat/v1/default/banks/b/memories", AuthClass.BRIDGE),
        ("DELETE", "/api/memory/compat/v1/default/banks/b/documents/d", AuthClass.BRIDGE),
        ("DELETE", "/api/memory/compat/v1/default/banks/b", AuthClass.BRIDGE),
        ("PATCH", "/api/memory/compat/v1/default/banks/b/knowledge-base/nodes/n", AuthClass.BRIDGE),
        ("GET", "/api/memory/compat", AuthClass.BRIDGE),
        ("DELETE", "/api/memory/compat2/v1/default/banks/b", AuthClass.ADMIN),
        ("GET", "/api/memory/compatible", AuthClass.ADMIN),
        ("DELETE", "/api/memory/banks/b", AuthClass.ADMIN),
    ],
)
def test_bridge_rules(method: str, path: str, cls: AuthClass) -> None:
    """ADR-0043: the bridge's own surfaces, and the operator's management routes."""
    assert classify(method, path) is cls


def test_unclassified_new_route_denies_by_default() -> None:
    """A path nobody has classified must fall back to ADMIN (not OPEN/CLIENT)."""
    assert match_rule("GET", "/api/totally-new-router-nobody-classified-yet") is None
    assert classify("GET", "/api/totally-new-router-nobody-classified-yet") is AuthClass.ADMIN


# ---------------------------------------------------------------------------
# Enforcement wiring (step 3): the classification table is only as good as
# the middleware that actually reads it. This proves the middleware is
# installed in create_app() and gates a real request end-to-end.


def test_enforcement_wired(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    """With auth forced on, an ADMIN route 401s with no creds and 200s with the key."""
    import os

    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_HOME", str(tmp_path))
    os.makedirs(str(tmp_path) + "/etc/hal0", exist_ok=True)
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", "test-admin-key-123")

    app = create_app()
    with TestClient(app) as client:
        # OPEN route: always reachable, no creds.
        resp = client.get("/api/health")
        assert resp.status_code == 200

        # ADMIN route, no creds: denied.
        resp = client.get("/api/settings")
        assert resp.status_code in (401, 403), resp.text

        # ADMIN route, correct bearer key: allowed through the gate (the
        # route itself may still fail for unrelated reasons in this bare
        # sandbox, but it must not be an auth 401/403).
        resp = client.get(
            "/api/settings",
            headers={"Authorization": "Bearer test-admin-key-123"},
        )
        assert resp.status_code not in (401, 403), resp.text


@pytest.mark.parametrize(
    ("method", "path", "cls"),
    [
        ("GET", "/api/images", AuthClass.OPEN),
        ("DELETE", "/api/images/0123456789abcdef0123456789abcdef", AuthClass.OPEN),
        # Only those two. The cached bytes, other verbs and sub-paths stay ADMIN.
        ("GET", "/api/images/cache/0123456789abcdef0123456789abcdef.png", AuthClass.ADMIN),
        ("POST", "/api/images", AuthClass.ADMIN),
        ("GET", "/api/images/0123456789abcdef0123456789abcdef", AuthClass.ADMIN),
        ("DELETE", "/api/images/a/b", AuthClass.ADMIN),
        ("DELETE", "/api/images", AuthClass.ADMIN),
    ],
)
def test_image_list_and_delete_classes(method: str, path: str, cls: AuthClass) -> None:
    assert classify(method, path) is cls
