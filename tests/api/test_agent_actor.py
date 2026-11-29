"""The actor a Hermes repair or restart is credited to comes from its credential (#3671).

It used to be the ``X-hal0-Agent`` header, or ``hal0-dashboard`` without one, so
a repair an agent or a script started was logged as the operator's.
"""

from __future__ import annotations

import pytest
from starlette.requests import Request

from hal0.api import auth
from hal0.api.agents.restart import _resolve_actor
from hal0.api.auth import AuthPrincipal


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw})


def _as(monkeypatch: pytest.MonkeyPatch, principal: AuthPrincipal) -> None:
    monkeypatch.setattr(auth, "judged_principal", lambda _scope: principal)


@pytest.mark.parametrize(
    ("principal", "actor"),
    [
        (AuthPrincipal(tier="admin", source="cookie"), "dashboard-session"),
        (AuthPrincipal(tier="admin", source="bearer"), "admin-key"),
        (AuthPrincipal(tier="admin", source="api_key"), "admin-key"),
        (AuthPrincipal(tier="client", source="bearer"), "client-key"),
        (AuthPrincipal(tier="client", source="api_key"), "client-key"),
        (AuthPrincipal(tier="anon", source="none"), "unauthenticated"),
    ],
)
def test_actor_names_the_credential(
    monkeypatch: pytest.MonkeyPatch, principal: AuthPrincipal, actor: str
) -> None:
    _as(monkeypatch, principal)
    assert _resolve_actor(_request()) == actor


def test_a_bridge_client_is_named_by_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, AuthPrincipal(tier="bridge", source="bearer", name="laptop"))
    assert _resolve_actor(_request()) == "bridge:laptop"


def test_a_bridge_clients_agent_header_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, AuthPrincipal(tier="bridge", source="bearer", name="laptop"))
    assert _resolve_actor(_request({"X-hal0-Agent": "hal0-dashboard"})) == "bridge:laptop"


def test_a_header_alone_no_longer_names_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old actor was the header; now it is a label beside the credential."""
    _as(monkeypatch, AuthPrincipal(tier="anon", source="none"))
    actor = _resolve_actor(_request({"X-hal0-Agent": "hal0-dashboard"}))
    assert actor == "unauthenticated as hal0-dashboard (unverified)"


def test_an_agent_claim_with_its_key_is_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0.agent_identity as ai

    _as(monkeypatch, AuthPrincipal(tier="admin", source="bearer"))
    monkeypatch.setattr(
        ai, "judge_claim", lambda name, key: ai.CLAIM_VERIFIED if key == "k" else ai.CLAIM_RESERVED
    )
    headers = {"X-hal0-Agent": "hermes", "X-hal0-Agent-Key": "k"}
    assert _resolve_actor(_request(headers)) == "admin-key as hermes (verified)"
    del headers["X-hal0-Agent-Key"]
    assert _resolve_actor(_request(headers)) == "admin-key as hermes (unverified)"


@pytest.mark.parametrize("value", ["", "   ", "private:hermes", "has space", "x" * 65, "a;b"])
def test_a_malformed_agent_header_is_left_out(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # Only a well-formed name reaches the log line: no spaces, quotes or other text.
    _as(monkeypatch, AuthPrincipal(tier="admin", source="cookie"))
    assert _resolve_actor(_request({"X-hal0-Agent": value})) == "dashboard-session"


def test_the_real_resolver_reads_an_admin_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through :func:`hal0.api.auth.judged_principal`, nothing patched."""
    monkeypatch.setenv("HAL0_ADMIN_KEY", "admin-secret-for-test")
    monkeypatch.delenv("HAL0_CLIENT_KEY", raising=False)
    assert _resolve_actor(_request({"Authorization": "Bearer admin-secret-for-test"})) == (
        "admin-key"
    )
    assert _resolve_actor(_request({"Authorization": "Bearer wrong"})) == "unauthenticated"
