"""Attribution observes only (#4184): it changes no caller's access.

The same requests, under every posture, get the same status and the same
judged principal whether the connection carries no record (attribution off),
or a record naming any account, or none at all. The per-caller answers the
dashboard and the approval routes read are pinned the same way. When the
enforcing half (#4280) lands, this test is the one it must change on purpose.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hal0.api import auth as auth_mod
from hal0.api import local_attribution as la
from hal0.api import local_callers
from hal0.api.auth import (
    AuthEnforcementMiddleware,
    admin_gated,
    admin_sign_in_required,
    approval_decision_refusal,
    judged_principal,
)

ADMIN_KEY = "admin-key-for-observe-only"
CLIENT_KEY = "client-key-for-observe-only"

RECORDS: dict[str, la.Attribution | None] = {
    "off": None,
    "root": la.Attribution("attributed", uid=0, path="sock_diag"),
    "person": la.Attribution("attributed", uid=1000, path="proc"),
    "system": la.Attribution("attributed", uid=33, path="sock_diag"),
    "agent-like": la.Attribution("attributed", uid=990, path="sock_diag"),
    "overflow": la.Attribution("unattributed", reason="overflow-uid"),
    "closing": la.Attribution("unattributed", reason="not-established"),
    "timeout": la.Attribution("unattributed", reason="timeout"),
    "network": la.Attribution("network"),
}

POSTURES: dict[str, dict[str, str]] = {
    "open-keyless": {},
    "open-keyed": {"HAL0_ADMIN_KEY": ADMIN_KEY, "HAL0_CLIENT_KEY": CLIENT_KEY},
    "lan-keyed": {
        "HAL0_ADMIN_KEY": ADMIN_KEY,
        "HAL0_CLIENT_KEY": CLIENT_KEY,
        "HAL0_BIND_HOST": "0.0.0.0",
    },
    "enforced": {
        "HAL0_ADMIN_KEY": ADMIN_KEY,
        "HAL0_CLIENT_KEY": CLIENT_KEY,
        "HAL0_REQUIRE_AUTH": "1",
    },
}

CREDENTIALS: dict[str, dict[str, str]] = {
    "none": {},
    "admin": {"Authorization": f"Bearer {ADMIN_KEY}"},
    "client": {"Authorization": f"Bearer {CLIENT_KEY}"},
    "wrong": {"Authorization": "Bearer not-a-key"},
}

REQUESTS = [
    ("GET", "/api/health"),
    ("GET", "/v1/models"),
    ("POST", "/v1/chat/completions"),
    ("GET", "/api/settings"),
    ("PUT", "/api/auth/require"),
    ("POST", "/api/install/answers"),
    ("GET", "/api/bridge/me"),
    ("GET", "/mcp/admin/mcp"),
    ("GET", "/mcp/memory/mcp"),
    ("POST", "/api/approvals/x/approve"),
]

PEERS = ["127.0.0.1", "192.0.2.40"]


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    auth_mod._require_auth_cache = None
    local_callers._reset()
    yield
    local_callers._reset()


def _run(record: la.Attribution | None, peer: str) -> list[tuple[Any, ...]]:
    seen: list[tuple[Any, ...]] = []

    async def inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
        principal = judged_principal(scope)
        seen.append(
            (
                principal,
                admin_gated(scope),
                admin_sign_in_required(scope),
                approval_decision_refusal(scope),
            )
        )
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    gate = AuthEnforcementMiddleware(inner)

    async def outer(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if record is not None:
            scope["state"] = {**(scope.get("state") or {}), la.KEY: record}
        await gate(scope, receive, send)

    results: list[tuple[Any, ...]] = []
    client = TestClient(outer, client=(peer, 50000))  # no lifespan: the stub has none
    for (method, path), (cred_name, headers) in itertools.product(REQUESTS, CREDENTIALS.items()):
        seen.clear()
        resp = client.request(method, path, headers=headers)
        results.append((method, path, cred_name, resp.status_code, tuple(seen)))
    return results


@pytest.mark.parametrize("posture", list(POSTURES))
@pytest.mark.parametrize("peer", PEERS)
def test_every_record_gets_the_same_answers_as_attribution_off(
    posture: str, peer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in POSTURES[posture].items():
        monkeypatch.setenv(name, value)
    # "off" is production's answer for a missing record, not the test fallback.
    monkeypatch.setattr(la, "_absent_record_policy", la._production_absent_record_policy)
    baseline = _run(RECORDS["off"], peer)
    for name, record in RECORDS.items():
        if record is None:
            continue
        assert _run(record, peer) == baseline, f"record {name!r} changed an answer"
    # The test suite's own stand-in for a missing record changes nothing either.
    from tests.conftest import _test_only_absent_record_policy

    monkeypatch.setattr(la, "_absent_record_policy", _test_only_absent_record_policy)
    assert _run(None, peer) == baseline


def test_the_matrix_is_not_vacuous(monkeypatch: pytest.MonkeyPatch) -> None:
    """The baseline really holds refusals and admissions, so equality means something."""
    for name, value in POSTURES["enforced"].items():
        monkeypatch.setenv(name, value)
    statuses = {r[3] for r in _run(RECORDS["root"], "127.0.0.1")}
    assert {200, 401, 403} <= statuses
