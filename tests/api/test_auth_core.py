"""Unit tests for hal0.api.auth (KB-1 / §1): principal resolution + posture.

Covers the pieces the exposure-CI + login/status routes lean on:
``resolve_principal`` (cookie -> bearer -> api_key priority),
``require_auth_enabled`` (the dev-open-by-default posture derivation),
``verify_admin_key``, and ``_decide`` (the OPEN/BOOTSTRAP/CLIENT/ADMIN
enforcement table). End-to-end middleware behaviour through a real app is
covered by ``tests/security/test_exposure.py::test_enforcement_wired`` plus
the route-level ``TestClient`` tests at the bottom of this file (login /
status + the dev-open bypass).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hal0.api import auth as auth_mod
from hal0.api.agents import _auth as agents_auth
from hal0.security.exposure import AuthClass


@pytest.fixture(autouse=True)
def isolate_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Force the HMAC secret + config home onto per-test paths.

    HAL0_HOME isolation keeps ``require_auth_enabled``'s persisted-config
    read (``[security].require_auth``) hermetic — it must never see a
    stray hal0.toml on the dev/CI box. The module-level mtime cache is
    also reset so no prior test's read leaks across.
    """
    secret_path = tmp_path / "secret.bin"
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(secret_path))
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0_home"))
    auth_mod._require_auth_cache = None
    yield secret_path


def _scope(
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    query_string: bytes = b"",
    scope_type: str = "http",
) -> dict[str, object]:
    return {
        "type": scope_type,
        "path": "/api/whatever",
        "headers": headers or [],
        "query_string": query_string,
    }


# ---------------------------------------------------------------------------
# resolve_principal


def test_resolve_principal_anon_by_default() -> None:
    assert auth_mod.resolve_principal(_scope()) == auth_mod.ANON


def test_resolve_principal_bearer_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "s3cr3t-admin")
    principal = auth_mod.resolve_principal(
        _scope(headers=[(b"authorization", b"Bearer s3cr3t-admin")])
    )
    assert principal.tier == "admin"
    assert principal.source == "bearer"


def test_resolve_principal_bearer_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_CLIENT_KEY", "cli3nt-key")
    principal = auth_mod.resolve_principal(
        _scope(headers=[(b"authorization", b"Bearer cli3nt-key")])
    )
    assert principal.tier == "client"


def test_resolve_principal_bearer_wrong_key_is_anon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "s3cr3t-admin")
    principal = auth_mod.resolve_principal(
        _scope(headers=[(b"authorization", b"Bearer not-the-key")])
    )
    assert principal == auth_mod.ANON


def test_resolve_principal_api_key_query_param(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_CLIENT_KEY", "cli3nt-key")
    principal = auth_mod.resolve_principal(_scope(query_string=b"api_key=cli3nt-key&x=1"))
    assert principal.tier == "client"
    assert principal.source == "api_key"


def test_resolve_principal_admin_key_wins_over_client_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin key presented anywhere resolves to admin, not client."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "admin-key")
    monkeypatch.setenv("HAL0_CLIENT_KEY", "client-key")
    principal = auth_mod.resolve_principal(_scope(query_string=b"api_key=admin-key"))
    assert principal.tier == "admin"


def test_resolve_principal_cookie_beats_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Priority is cookie -> bearer -> api_key; a valid cookie wins outright."""
    monkeypatch.setenv("HAL0_CLIENT_KEY", "cli3nt-key")
    cookie = agents_auth.mint_session_cookie()
    scope = _scope(
        headers=[
            (b"cookie", f"{agents_auth.SESSION_COOKIE_NAME}={cookie}".encode()),
            (b"authorization", b"Bearer cli3nt-key"),
        ]
    )
    principal = auth_mod.resolve_principal(scope)
    assert principal.tier == "admin"
    assert principal.source == "cookie"


def test_resolve_principal_invalid_cookie_falls_through_to_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAL0_CLIENT_KEY", "cli3nt-key")
    scope = _scope(
        headers=[
            (b"cookie", f"{agents_auth.SESSION_COOKIE_NAME}=garbage".encode()),
            (b"authorization", b"Bearer cli3nt-key"),
        ]
    )
    principal = auth_mod.resolve_principal(scope)
    assert principal.tier == "client"
    assert principal.source == "bearer"


def test_resolve_principal_from_scope_accepts_wrapper_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``resolve_principal_from_scope`` unwraps a Request/WebSocket-like object."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "s3cr3t-admin")

    class _FakeRequest:
        scope = _scope(headers=[(b"authorization", b"Bearer s3cr3t-admin")])

    principal = auth_mod.resolve_principal_from_scope(_FakeRequest())
    assert principal.tier == "admin"


# ---------------------------------------------------------------------------
# verify_admin_key / has_admin_key


def test_verify_admin_key_no_key_configured() -> None:
    assert auth_mod.verify_admin_key("anything") is False


def test_verify_admin_key_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-key")
    assert auth_mod.verify_admin_key("the-key") is True
    assert auth_mod.verify_admin_key("wrong") is False
    assert auth_mod.verify_admin_key("") is False


def test_has_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert auth_mod.has_admin_key() is False
    monkeypatch.setenv("HAL0_ADMIN_KEY", "x")
    assert auth_mod.has_admin_key() is True
    monkeypatch.setenv("HAL0_ADMIN_KEY", "   ")
    assert auth_mod.has_admin_key() is False


# ---------------------------------------------------------------------------
# require_auth_enabled posture


# New posture (operator decision 2026-07-19, finding O19): auth is OFF unless
# explicitly enabled. KB-1's bind-address / key-presence auto-on is retired —
# it locked operators out of a login-less dashboard, so they disabled auth
# wholesale. These tests PIN the inverted default: off-by-default, explicit
# env / persisted-config enable still works, and enforcement once on is
# unchanged (covered by test_exposure::test_enforcement_wired).


def test_require_auth_disabled_by_default_on_loopback_no_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.delenv("HAL0_CLIENT_KEY", raising=False)
    monkeypatch.delenv("HAL0_BIND_HOST", raising=False)
    assert auth_mod.require_auth_enabled() is False


def test_require_auth_key_presence_no_longer_auto_enables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configuring a key no longer arms enforcement — explicit-enable only."""
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    monkeypatch.setenv("HAL0_ADMIN_KEY", "x")
    assert auth_mod.require_auth_enabled() is False

    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_CLIENT_KEY", "x")
    assert auth_mod.require_auth_enabled() is False


def test_require_auth_bind_host_no_longer_auto_enables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.0.0.0 bind no longer arms enforcement (the retired KB-1 auto-on)."""
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.delenv("HAL0_CLIENT_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    assert auth_mod.require_auth_enabled() is False


def test_require_auth_persisted_config_enables(monkeypatch: pytest.MonkeyPatch) -> None:
    """The persisted [security].require_auth toggle arms enforcement."""
    from hal0.config import paths
    from hal0.config.loader import save_hal0_config
    from hal0.config.schema import Hal0Config

    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    cfg = Hal0Config()
    cfg.security.require_auth = True
    paths.hal0_toml().parent.mkdir(parents=True, exist_ok=True)
    save_hal0_config(cfg)
    auth_mod._require_auth_cache = None
    assert auth_mod.require_auth_enabled() is True

    # And an explicit disable persists as False.
    cfg.security.require_auth = False
    save_hal0_config(cfg)
    auth_mod._require_auth_cache = None
    assert auth_mod.require_auth_enabled() is False


def test_require_auth_env_override_beats_persisted_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hal0.config import paths
    from hal0.config.loader import save_hal0_config
    from hal0.config.schema import Hal0Config

    cfg = Hal0Config()
    cfg.security.require_auth = True
    paths.hal0_toml().parent.mkdir(parents=True, exist_ok=True)
    save_hal0_config(cfg)
    auth_mod._require_auth_cache = None

    # Env OFF beats persisted ON.
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "0")
    assert auth_mod.require_auth_enabled() is False


def test_require_auth_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "x")
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "0")
    assert auth_mod.require_auth_enabled() is False

    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "true")
    assert auth_mod.require_auth_enabled() is True


# ---------------------------------------------------------------------------
# _decide (the OPEN/BOOTSTRAP/CLIENT/ADMIN enforcement table)


def test_decide_open_always_allowed() -> None:
    allowed, _, _ = auth_mod._decide(AuthClass.OPEN, auth_mod.ANON)
    assert allowed is True


def test_decide_bootstrap_open_without_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    allowed, _, _ = auth_mod._decide(AuthClass.BOOTSTRAP, auth_mod.ANON)
    assert allowed is True


def test_decide_bootstrap_becomes_admin_once_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "x")
    allowed, status, _ = auth_mod._decide(AuthClass.BOOTSTRAP, auth_mod.ANON)
    assert allowed is False
    assert status == 401

    admin = auth_mod.AuthPrincipal(tier="admin", source="bearer")
    allowed, _, _ = auth_mod._decide(AuthClass.BOOTSTRAP, admin)
    assert allowed is True


def test_decide_client_requires_client_or_admin_tier() -> None:
    anon = auth_mod.ANON
    client = auth_mod.AuthPrincipal(tier="client", source="bearer")
    admin = auth_mod.AuthPrincipal(tier="admin", source="cookie")

    allowed, status, _ = auth_mod._decide(AuthClass.CLIENT, anon)
    assert (allowed, status) == (False, 401)

    allowed, _, _ = auth_mod._decide(AuthClass.CLIENT, client)
    assert allowed is True

    allowed, _, _ = auth_mod._decide(AuthClass.CLIENT, admin)
    assert allowed is True


def test_decide_admin_requires_admin_tier() -> None:
    anon = auth_mod.ANON
    client = auth_mod.AuthPrincipal(tier="client", source="bearer")
    admin = auth_mod.AuthPrincipal(tier="admin", source="cookie")

    allowed, status, _ = auth_mod._decide(AuthClass.ADMIN, anon)
    assert (allowed, status) == (False, 401)

    allowed, status, _ = auth_mod._decide(AuthClass.ADMIN, client)
    assert (allowed, status) == (False, 403)

    allowed, _, _ = auth_mod._decide(AuthClass.ADMIN, admin)
    assert allowed is True


# ---------------------------------------------------------------------------
# Posture-coupled ADMIN gate (#1822): _is_loopback_peer + _lan_admin_gate


def _scope_with_client(client: tuple[str, int] | None) -> dict[str, object]:
    scope = _scope()
    scope["client"] = client
    return scope


def test_is_loopback_peer_true_for_v4_and_v6() -> None:
    assert auth_mod._is_loopback_peer(_scope_with_client(("127.0.0.1", 5000))) is True
    assert auth_mod._is_loopback_peer(_scope_with_client(("127.5.5.5", 5000))) is True
    assert auth_mod._is_loopback_peer(_scope_with_client(("::1", 5000))) is True


def test_is_loopback_peer_false_for_lan_or_missing() -> None:
    assert auth_mod._is_loopback_peer(_scope_with_client(("192.168.1.20", 5000))) is False
    # No client tuple at all (some non-TCP test transports) -- deny-by-default.
    assert auth_mod._is_loopback_peer(_scope_with_client(None)) is False
    assert auth_mod._is_loopback_peer(_scope()) is False
    # TestClient's default fake peer -- not an IP address at all.
    assert auth_mod._is_loopback_peer(_scope_with_client(("testclient", 50000))) is False


def test_lan_admin_gate_applies_to_admin_and_bootstrap_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BOOTSTRAP is ADMIN once a key exists, so the gate covers both."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "k")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    scope = _scope_with_client(("192.0.2.20", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.OPEN, scope) is False
    assert auth_mod._lan_admin_gate(AuthClass.CLIENT, scope) is False
    assert auth_mod._lan_admin_gate(AuthClass.BOOTSTRAP, scope) is True
    assert auth_mod._lan_admin_gate(AuthClass.ADMIN, scope) is True


def test_lan_admin_gate_false_for_bootstrap_without_admin_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No admin key yet: the first-run installer stays open from any peer."""
    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    scope = _scope_with_client(("192.0.2.20", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.BOOTSTRAP, scope) is False


def test_lan_admin_gate_false_without_admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """No admin key -> nothing to log in with yet; mirrors BOOTSTRAP's own carve-out."""
    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    scope = _scope_with_client(("192.168.1.20", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.ADMIN, scope) is False


def test_lan_admin_gate_false_on_loopback_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "k")
    monkeypatch.delenv("HAL0_BIND_HOST", raising=False)  # defaults to 127.0.0.1
    scope = _scope_with_client(("192.168.1.20", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.ADMIN, scope) is False


def test_lan_admin_gate_false_for_loopback_peer_even_on_lan_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator at the console stays frictionless even on a LAN-bound box."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "k")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    scope = _scope_with_client(("127.0.0.1", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.ADMIN, scope) is False


def test_lan_admin_gate_true_when_all_conditions_met(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "k")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    scope = _scope_with_client(("192.168.1.20", 5000))
    assert auth_mod._lan_admin_gate(AuthClass.ADMIN, scope) is True


# ---------------------------------------------------------------------------
# Route-level: POST /api/auth/login + GET /api/auth/status, and the
# dev-open bypass end-to-end through a real TestClient app.


@pytest.fixture
def auth_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A fresh app with an isolated secret + HAL0_HOME (own fixture, not the
    project-wide ``client``, so each test controls HAL0_ADMIN_KEY /
    HAL0_REQUIRE_AUTH before the app -- and its middleware's per-request env
    reads -- come into play).
    """
    import os

    from fastapi.testclient import TestClient

    from hal0.api import create_app

    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0_home"))
    os.makedirs(tmp_path / "hal0_home" / "etc" / "hal0", exist_ok=True)

    app = create_app()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth_app_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Factory variant of ``auth_client``: returns a callable that builds a
    fresh isolated app on demand, so a test can set ``HAL0_ADMIN_KEY`` /
    ``HAL0_BIND_HOST`` first and then wrap the app in its OWN
    ``TestClient(app, client=(...))`` with a custom peer tuple -- the fixed
    ``auth_client`` fixture below always uses ``TestClient``'s default
    ``("testclient", 50000)`` peer, which is exactly what the loopback-vs-LAN
    posture gate needs to vary per test (#1822).
    """
    import os

    from hal0.api import create_app

    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0_home"))
    os.makedirs(tmp_path / "hal0_home" / "etc" / "hal0", exist_ok=True)

    return create_app


def test_status_route_reports_posture(auth_client) -> None:
    resp = auth_client.get("/api/auth/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "auth_required": False,
        "has_admin_key": False,
        "lan_exposed": False,
        "admin_gated": False,
        "admin_sign_in_required": False,
        "tier": "anon",
    }


def test_status_route_reports_lan_exposed(auth_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    resp = auth_client.get("/api/auth/status")
    assert resp.status_code == 200
    assert resp.json()["lan_exposed"] is True


# ``admin_sign_in_required`` is the dashboard's single front-door signal: would an
# ADMIN-class request from THIS caller be refused right now? It must agree with
# the enforcement middleware in every posture, so each case below pairs the
# status read with a real ADMIN route hit from the same client.


def _status_and_admin_read(client) -> tuple[bool, int]:
    status = client.get("/api/auth/status").json()["admin_sign_in_required"]
    return status, client.get("/api/settings").status_code


def test_status_sign_in_required_for_lan_peer_on_keyed_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforcement reads OFF, yet the posture gate refuses this caller's ADMIN
    requests -- status must say so, or the dashboard renders a half-dead app."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        body = c.get("/api/auth/status").json()
        required, admin_status = _status_and_admin_read(c)
    assert body["auth_required"] is False
    assert required is True
    assert admin_status == 401


def test_status_sign_in_not_required_after_login(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        assert c.post("/api/auth/login", json={"key": "the-real-key"}).status_code == 200
        required, admin_status = _status_and_admin_read(c)
    assert required is False
    assert admin_status not in (401, 403)


def test_status_sign_in_not_required_for_loopback_peer_on_keyed_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator at the console is never gated, so never asked to sign in."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        required, admin_status = _status_and_admin_read(c)
    assert required is False
    assert admin_status not in (401, 403)


def test_status_sign_in_not_required_without_admin_key_on_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyless box: nothing to sign in with, and nothing is gated."""
    from fastapi.testclient import TestClient

    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        required, admin_status = _status_and_admin_read(c)
    assert required is False
    assert admin_status not in (401, 403)


def test_status_sign_in_not_required_on_loopback_bind_with_key(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keyed box that is not LAN-bound gates nothing while enforcement is off."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.delenv("HAL0_BIND_HOST", raising=False)  # defaults to 127.0.0.1
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        required, admin_status = _status_and_admin_read(c)
    assert required is False
    assert admin_status not in (401, 403)


def test_status_sign_in_required_for_client_key_on_gated_box(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client key is a credential, but not one that opens ADMIN routes: the
    caller is still told an admin sign-in is needed (the route itself 403s)."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_CLIENT_KEY", "the-client-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    headers = {"Authorization": "Bearer the-client-key"}
    with TestClient(app, client=("203.0.113.5", 51000), headers=headers) as c:
        body = c.get("/api/auth/status").json()
        admin_status = c.get("/api/settings").status_code
    assert body["tier"] == "client"
    assert body["admin_sign_in_required"] is True
    assert admin_status == 403


# ``admin_gated`` is the other half of the per-caller picture: is an admin
# session what stands between THIS caller and ADMIN routes? It stays true after
# signing in (that is how the dashboard knows "log out" means something) and is
# false for a caller the gate exempts, whatever cookie they happen to hold.


def test_status_admin_gated_stays_true_after_login_from_lan_peer(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        before = c.get("/api/auth/status").json()
        assert c.post("/api/auth/login", json={"key": "the-real-key"}).status_code == 200
        after = c.get("/api/auth/status").json()
    assert (before["admin_gated"], before["admin_sign_in_required"]) == (True, True)
    assert (after["admin_gated"], after["admin_sign_in_required"]) == (True, False)


def test_status_admin_not_gated_for_loopback_peer_holding_a_session(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An on-box browser (or an SSH-forwarded one) is exempt from the posture
    gate. A session cookie it holds changes nothing about its access, so the
    dashboard must not present it as a signed-in session to log out of."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        assert c.post("/api/auth/login", json={"key": "the-real-key"}).status_code == 200
        body = c.get("/api/auth/status").json()
    assert body["tier"] == "admin"
    assert body["admin_gated"] is False
    assert body["admin_sign_in_required"] is False


def test_status_admin_gated_when_enforcement_on(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        assert c.get("/api/auth/status").json()["admin_gated"] is True


def test_status_sign_in_required_when_enforcement_on_and_anonymous(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit enforcement: required for every anonymous caller, loopback too."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        required, admin_status = _status_and_admin_read(c)
    assert required is True
    assert admin_status == 401


def test_status_route_never_leaks_the_key(auth_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "super-secret-value")
    resp = auth_client.get("/api/auth/status")
    assert resp.status_code == 200
    assert "super-secret-value" not in resp.text
    assert resp.json()["has_admin_key"] is True


def test_login_rejects_when_no_admin_key_configured(auth_client) -> None:
    resp = auth_client.post("/api/auth/login", json={"key": "anything"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "auth.invalid_key"


def test_login_rejects_wrong_key(auth_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "wrong"})
    assert resp.status_code == 401


def test_login_success_sets_session_cookie(auth_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "the-real-key"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "tier": "admin", "session_ttl_s": 8 * 3600}
    assert agents_auth.SESSION_COOKIE_NAME in resp.cookies


def _max_age(resp) -> int:
    import re

    match = re.search(r"max-age=(\d+)", resp.headers.get("set-cookie", ""), re.IGNORECASE)
    assert match, resp.headers.get("set-cookie")
    return int(match.group(1))


def test_login_without_remember_is_an_eight_hour_session(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "the-real-key"})
    cookie = resp.cookies[agents_auth.SESSION_COOKIE_NAME]
    assert _max_age(resp) == 8 * 3600
    assert agents_auth.verify_session_cookie(cookie, now=time.time() + 9 * 3600) is False


def test_login_with_remember_is_a_thirty_day_session(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Remember me": the browser keeps the cookie, and the server honours it,
    for 30 days -- both halves, or the operator is back at the login tomorrow."""
    import time

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "the-real-key", "remember": True})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "tier": "admin", "session_ttl_s": 30 * 24 * 3600}
    cookie = resp.cookies[agents_auth.SESSION_COOKIE_NAME]
    assert _max_age(resp) == 30 * 24 * 3600
    day = 24 * 3600
    assert agents_auth.verify_session_cookie(cookie, now=time.time() + 29 * day) is True
    assert agents_auth.verify_session_cookie(cookie, now=time.time() + 31 * day) is False


# ``Secure``: the session cookie must not travel in cleartext when the browser
# reached hal0 over TLS (a reverse proxy in front of the plain :8080 listener).
# Plain-HTTP installs keep working: Secure is set only when TLS was observed.


def _set_cookie(resp) -> str:
    return resp.headers.get("set-cookie", "")


def test_login_over_plain_http_leaves_cookie_without_secure(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "the-real-key"})
    assert resp.status_code == 200
    assert "secure" not in _set_cookie(resp).lower()


def test_login_over_https_marks_cookie_secure(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    with TestClient(auth_app_factory(), base_url="https://hal0.example") as c:
        resp = c.post("/api/auth/login", json={"key": "the-real-key"})
    assert resp.status_code == 200
    assert "; secure" in _set_cookie(resp).lower()


def test_login_behind_tls_proxy_marks_cookie_secure(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proxy terminates TLS and speaks plain HTTP to :8080; it says so
    with X-Forwarded-Proto. Honouring that header can only ADD Secure to the
    sender's own cookie, so it needs no trust setting."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post(
        "/api/auth/login",
        json={"key": "the-real-key"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert resp.status_code == 200
    assert "; secure" in _set_cookie(resp).lower()


def test_logout_over_https_clears_with_secure(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clearing Set-Cookie carries the same attribute, so a browser that
    refuses to let a non-Secure cookie touch a Secure one still deletes it."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    with TestClient(auth_app_factory(), base_url="https://hal0.example") as c:
        c.post("/api/auth/login", json={"key": "the-real-key"})
        resp = c.post("/api/auth/logout")
    assert resp.status_code == 200
    assert "; secure" in _set_cookie(resp).lower()


def test_login_remember_with_wrong_key_sets_no_cookie(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    resp = auth_client.post("/api/auth/login", json={"key": "nope", "remember": True})
    assert resp.status_code == 401
    assert agents_auth.SESSION_COOKIE_NAME not in resp.cookies


def test_logout_clears_session_cookie(auth_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    auth_client.post("/api/auth/login", json={"key": "the-real-key"})
    resp = auth_client.post("/api/auth/logout")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    # The Set-Cookie header expires the session cookie (max-age 0 / past date).
    set_cookie = resp.headers.get("set-cookie", "")
    assert agents_auth.SESSION_COOKIE_NAME in set_cookie


def test_require_toggle_persists_and_applies_live(
    auth_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT /api/auth/require flips the persisted toggle; the gate reads it live."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    auth_mod._require_auth_cache = None

    # Auth off by default → an ADMIN route is reachable with no creds.
    assert auth_client.get("/api/settings").status_code not in (401, 403)

    # Enable auth (rides through unauthenticated because enforcement is still off).
    resp = auth_client.put("/api/auth/require", json={"require_auth": True})
    assert resp.status_code == 200
    assert resp.json() == {"require_auth": True, "applies_live": True}
    auth_mod._require_auth_cache = None

    # Now the same ADMIN route denies with no creds — applied live, no restart.
    assert auth_client.get("/api/settings").status_code in (401, 403)


def test_require_toggle_refuses_enable_without_admin_key(auth_client) -> None:
    """Enabling auth with no admin key would lock everyone out → 400."""
    resp = auth_client.put("/api/auth/require", json={"require_auth": True})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "auth.no_admin_key"


def test_dev_open_bypass_reaches_admin_route_with_no_creds(auth_client) -> None:
    """Loopback + no keys configured: the pre-existing suite's world.

    An ADMIN-classified route (``GET /api/settings``) must still be
    reachable with zero credentials -- this is the whole point of the
    dev-open posture default, and what keeps the other ~700 existing
    tests green without modification.
    """
    resp = auth_client.get("/api/settings")
    assert resp.status_code not in (401, 403), resp.text


# ---------------------------------------------------------------------------
# Posture-coupled ADMIN gate, end-to-end (#1822): loopback-vs-LAN request
# classification through a real app + TestClient with a custom peer.


def test_posture_gate_blocks_admin_route_from_lan_peer_on_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HAL0_REQUIRE_AUTH is OFF, but a LAN-bound box with a key set still
    401s an ADMIN route hit from an off-box peer."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        resp = c.get("/api/settings")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "auth.required"


def test_posture_gate_allows_loopback_peer_on_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator at the console (loopback peer) stays frictionless even
    though the box itself is bound to every interface."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        resp = c.get("/api/settings")
    assert resp.status_code not in (401, 403), resp.text


def test_posture_gate_open_on_loopback_bind_regardless_of_peer(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loopback-bound box never gates on peer -- an unreachable-in-practice
    scenario (the kernel wouldn't route a real LAN peer to a loopback bind),
    but the gate must not rely on that; it checks the bind explicitly."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.delenv("HAL0_BIND_HOST", raising=False)  # defaults to 127.0.0.1
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        resp = c.get("/api/settings")
    assert resp.status_code not in (401, 403), resp.text


def test_posture_gate_open_without_admin_key_even_on_lan_bind(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No admin key yet -> bootstrap window, mirrors AuthClass.BOOTSTRAP:
    nothing to log in with, so the gate must not lock the operator out."""
    from fastapi.testclient import TestClient

    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        resp = c.get("/api/settings")
    assert resp.status_code not in (401, 403), resp.text


def test_posture_gate_admin_session_reaches_admin_route_from_lan_peer(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A logged-in admin session clears the gate from any peer -- login
    itself is OPEN-classified, so the gate never blocks reaching it."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        login = c.post("/api/auth/login", json={"key": "the-real-key"})
        assert login.status_code == 200
        resp = c.get("/api/settings")
    assert resp.status_code not in (401, 403), resp.text


def test_oauth_callback_not_gated_by_lan_admin_gate(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2266: a provider redirect from an off-box browser with no hal0 session
    must reach the callback handler (which then enforces the state nonce),
    while its ADMIN siblings stay gated."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        resp = c.get("/api/oauth/google/callback", params={"code": "c", "state": "never-issued"})
        # Reached the route: the handler's own bad-state page, not auth.required.
        assert resp.status_code == 400, resp.text
        assert "not recognized" in resp.text

        assert c.get("/api/oauth/google/status").status_code == 401
        assert c.get("/api/oauth/google/callback/extra").status_code == 401
        assert c.get("/api/oauth/a/b/callback").status_code == 401


def test_oauth_callback_not_gated_when_require_auth_on(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2266 with full enforcement on: the callback is OPEN, everything else
    under /api/oauth still answers 401 without credentials."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "true")
    auth_mod._require_auth_cache = None
    app = auth_app_factory()
    with TestClient(app) as c:
        resp = c.get("/api/oauth/google/callback", params={"code": "c", "state": "never-issued"})
        assert resp.status_code == 400, resp.text
        assert "not recognized" in resp.text

        assert c.get("/api/oauth/google/status").status_code == 401
        assert c.get("/api/oauth/providers").status_code == 401
        assert c.post("/api/oauth/google/callback").status_code == 401
    auth_mod._require_auth_cache = None


def test_posture_gate_covers_approvals_route(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The named #1822 scenario: approve executes gated tools (model_pull,
    slot_delete, config_write); the approvals list route must be gated the
    same as every other ADMIN route -- refused from an off-box peer, allowed
    with an admin session."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    app = auth_app_factory()
    with TestClient(app, client=("203.0.113.5", 51000)) as c:
        denied = c.get("/api/agent/approvals")
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "auth.required"

        login = c.post("/api/auth/login", json={"key": "the-real-key"})
        assert login.status_code == 200

        allowed = c.get("/api/agent/approvals")
        assert allowed.status_code not in (401, 403), allowed.text


# Installer routes (``/api/install/*``) are BOOTSTRAP: open until an admin key
# exists, then held to the ADMIN rule, the posture-coupled gate included.

_LAN_PEER = ("192.0.2.5", 51000)


def _sentinel(tmp_path: Path) -> Path:
    return tmp_path / "hal0_home" / "var-lib" / "hal0" / ".first_run_done"


def test_posture_gate_refuses_installer_routes_from_lan_peer_without_credential(
    auth_app_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    with TestClient(app, client=_LAN_PEER) as c:
        state = c.get("/api/install/state")
        complete = c.post("/api/install/complete")
    assert state.status_code == 401, state.text
    assert state.json()["error"]["code"] == "auth.required"
    assert complete.status_code == 401, complete.text
    assert not _sentinel(tmp_path).exists()


def test_posture_gate_admits_installer_routes_with_admin_key_bearer(
    auth_app_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    headers = {"Authorization": "Bearer the-real-key"}
    with TestClient(app, client=_LAN_PEER, headers=headers) as c:
        state = c.get("/api/install/state")
        complete = c.post("/api/install/complete")
    assert state.status_code == 200, state.text
    assert complete.status_code == 200, complete.text
    assert _sentinel(tmp_path).exists()


def test_posture_gate_admits_installer_routes_with_dashboard_session(
    auth_app_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    with TestClient(app, client=_LAN_PEER) as c:
        login = c.post("/api/auth/login", json={"key": "the-real-key"})
        assert login.status_code == 200
        state = c.get("/api/install/state")
    assert state.status_code == 200, state.text


def test_posture_gate_refuses_installer_routes_to_client_key(
    auth_app_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_CLIENT_KEY", "a-client-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    headers = {"Authorization": "Bearer a-client-key"}
    with TestClient(app, client=_LAN_PEER, headers=headers) as c:
        state = c.get("/api/install/state")
        complete = c.post("/api/install/complete")
    assert state.status_code == 403, state.text
    assert state.json()["error"]["code"] == "auth.forbidden"
    assert complete.status_code == 403, complete.text
    assert not _sentinel(tmp_path).exists()


def test_installer_routes_open_from_lan_peer_without_admin_key(
    auth_app_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First run: no admin key exists, so there is nothing to sign in with."""
    from fastapi.testclient import TestClient

    monkeypatch.delenv("HAL0_ADMIN_KEY", raising=False)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    with TestClient(app, client=_LAN_PEER) as c:
        state = c.get("/api/install/state")
        complete = c.post("/api/install/complete")
    assert state.status_code == 200, state.text
    assert complete.status_code == 200, complete.text
    assert _sentinel(tmp_path).exists()


def test_installer_routes_open_from_loopback_peer_on_keyed_lan_bind(
    auth_app_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator at the console reaches the installer without a credential."""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HAL0_ADMIN_KEY", "the-real-key")
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    monkeypatch.delenv("HAL0_REQUIRE_AUTH", raising=False)
    app = auth_app_factory()
    with TestClient(app, client=("127.0.0.1", 51000)) as c:
        state = c.get("/api/install/state")
        complete = c.post("/api/install/complete")
    assert state.status_code == 200, state.text
    assert complete.status_code == 200, complete.text
    assert _sentinel(tmp_path).exists()


# ---------------------------------------------------------------------------
# #2633: regenerate_secret — the "sign out every session" primitive


def test_regenerate_secret_invalidates_every_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    cookie = agents_auth.mint_session_cookie()
    assert agents_auth.verify_session_cookie(cookie)

    assert agents_auth.regenerate_secret() is True

    assert agents_auth.verify_session_cookie(cookie) is False
    assert agents_auth.verify_session_cookie(agents_auth.mint_session_cookie())
    assert oct((tmp_path / "secret.bin").stat().st_mode & 0o777) == "0o600"
    assert [p.name for p in tmp_path.iterdir()] == ["secret.bin"]


def test_regenerate_secret_without_a_secret_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No secret on disk means no session can verify; creating one here (as
    root, from the CLI) would leave a file the service user cannot read."""
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "agents" / "secret.bin"))
    assert agents_auth.regenerate_secret() is False
    assert not (tmp_path / "agents").exists()


def test_regenerate_secret_as_non_root_never_chowns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service user cannot chown to a gid it is not in; a non-root rotation
    must not try, or every default admin rotation from the API would fail."""
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    cookie = agents_auth.mint_session_cookie()
    real_gid = (tmp_path / "secret.bin").stat().st_gid

    def refuse(*_a: object) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(agents_auth.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(agents_auth.os, "getegid", lambda: real_gid + 1)
    monkeypatch.setattr(agents_auth.os, "fchown", refuse)

    assert agents_auth.regenerate_secret() is True
    assert agents_auth.verify_session_cookie(cookie) is False
    assert [p.name for p in tmp_path.iterdir()] == ["secret.bin"]


def test_regenerate_secret_as_root_keeps_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root (``sudo hal0 auth reset-key``) hands the new file back to its owner."""
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    agents_auth.mint_session_cookie()
    st = (tmp_path / "secret.bin").stat()

    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(agents_auth.os, "geteuid", lambda: 0)
    monkeypatch.setattr(agents_auth.os, "getegid", lambda: 0)
    monkeypatch.setattr(agents_auth.os, "fchown", lambda _fd, uid, gid: calls.append((uid, gid)))

    assert agents_auth.regenerate_secret() is True
    assert calls == [(st.st_uid, st.st_gid)]
