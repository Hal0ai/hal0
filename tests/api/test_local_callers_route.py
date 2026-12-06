"""``GET /api/auth/local-callers`` (#4184): the attribution and rule 1 report.

The route is ADMIN by an explicit exposure rule, so a caller without the admin
tier cannot learn which accounts connect. It returns counts and the self-test,
never a key. The app here is the auth router behind the real enforcement
middleware, which is all the route needs.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api import local_attribution as la
from hal0.api import local_callers
from hal0.api.auth import AuthEnforcementMiddleware
from hal0.api.routes import auth as auth_routes
from hal0.security.exposure import AuthClass, classify, match_rule

ADMIN_KEY = "admin-key-for-local-callers-tests"


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    auth_mod._require_auth_cache = None
    local_callers._reset()
    yield
    local_callers._reset()


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth_routes.router, prefix="/api/auth")
    app.add_middleware(AuthEnforcementMiddleware)
    return app


def test_the_route_has_an_explicit_admin_rule() -> None:
    rule = match_rule("GET", "/api/auth/local-callers")
    assert rule is not None
    assert rule.label == "auth local callers report"
    assert rule.auth_class is AuthClass.ADMIN
    assert classify("GET", "/api/auth/local-callers") is AuthClass.ADMIN


def test_a_caller_without_the_admin_tier_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    with TestClient(_app()) as c:
        assert c.get("/api/auth/local-callers").status_code == 401
        ok = c.get("/api/auth/local-callers", headers={"Authorization": f"Bearer {ADMIN_KEY}"})
    assert ok.status_code == 200


def test_off_box_callers_on_a_lan_box_need_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("HAL0_BIND_HOST", "0.0.0.0")
    with TestClient(_app(), client=("192.0.2.40", 50000)) as c:
        assert c.get("/api/auth/local-callers").status_code == 401


def test_the_report_carries_counts_and_never_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    local_callers.note(
        method="GET", route="settings", account="uid 1000", uid=1000, credential="none"
    )
    with TestClient(_app()) as c:
        body = c.get(
            "/api/auth/local-callers", headers={"Authorization": f"Bearer {ADMIN_KEY}"}
        ).json()
    assert set(body) >= {"attribution", "loopback_keyless", "forwarded", "has_admin_key"}
    assert body["loopback_keyless"]["total"] == 1
    assert body["loopback_keyless"]["by_route"] == {"GET settings": 1}
    assert body["loopback_keyless"]["by_account"] == {"uid 1000": 1}
    assert {"self_test", "lookup_paths", "recent", "lookup_ms"} <= set(body["attribution"])
    assert {"proxy_headers", "forwarded_allow_ips", "trust_forwarded_for"} <= set(body["forwarded"])
    assert ADMIN_KEY not in str(body)


def test_the_report_names_the_trusted_proxy_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(la, "_server_config", None)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.0.2.1")
    monkeypatch.setenv("HAL0_TRUST_FORWARDED_FOR", "1")
    with TestClient(_app()) as c:
        body = c.get("/api/auth/local-callers").json()
    assert body["forwarded"]["forwarded_allow_ips"] == "192.0.2.1"
    assert body["forwarded"]["source"] == "environment"
    assert body["forwarded"]["trust_forwarded_for"] is True
