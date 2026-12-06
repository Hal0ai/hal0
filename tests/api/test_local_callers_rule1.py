"""Warn-only rule 1 (#4184): keyless ADMIN requests from the box are counted and logged.

Counting never changes a request: these tests also check the status is what
it would have been. The connection record is injected the way the uvicorn hook
leaves it, under ``scope["state"]``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from hal0.api import auth as auth_mod
from hal0.api import local_attribution as la
from hal0.api import local_callers
from hal0.api.auth import AuthEnforcementMiddleware

ADMIN_KEY = "admin-key-for-rule1-tests"
CLIENT_KEY = "client-key-for-rule1-tests"

ROOT = la.Attribution("attributed", uid=0, path="fake", peer=("127.0.0.1", 1))
PERSON = la.Attribution("attributed", uid=1000, path="fake", peer=("127.0.0.1", 1))
GONE = la.Attribution("unattributed", reason="not-found", peer=("127.0.0.1", 1))
NETWORK = la.Attribution("network", peer=("192.0.2.40", 1))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    auth_mod._require_auth_cache = None
    local_callers._reset()
    monkeypatch.setattr(la, "_names", {0: "root", 1000: "operator"})
    yield
    local_callers._reset()


async def _ok(scope: dict[str, Any], receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def _with_record(app: Any, record: la.Attribution | None) -> Any:
    async def wrapped(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if record is not None and scope["type"] in ("http", "websocket"):
            scope["state"] = {**(scope.get("state") or {}), la.KEY: record}
        await app(scope, receive, send)

    return wrapped


def _client(record: la.Attribution | None, peer: str = "127.0.0.1") -> TestClient:
    return TestClient(_with_record(AuthEnforcementMiddleware(_ok), record), client=(peer, 50000))


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("HAL0_CLIENT_KEY", CLIENT_KEY)


def _lines(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in logs if e.get("event") == "hal0.auth.loopback_keyless"]


def test_a_keyless_admin_request_from_the_box_is_counted_and_still_admitted(keyed) -> None:
    with capture_logs() as logs:
        resp = _client(PERSON).get("/api/settings?token=should-not-appear")
    assert resp.status_code == 200
    snap = local_callers.snapshot()
    assert snap["total"] == 1
    assert snap["by_account"] == {"operator": 1}
    [line] = _lines(logs)
    assert line["route"].startswith("GET ")
    assert line["local_account"] == "operator" and line["local_uid"] == 1000
    assert line["credential"] == "none"
    assert line["count_since_last_line"] == 1
    assert "should-not-appear" not in str(line) and "/api/settings" not in str(line)


def test_bootstrap_counts_once_a_key_exists(keyed) -> None:
    resp = _client(ROOT).post("/api/install/answers", json={})
    assert resp.status_code == 200
    assert local_callers.snapshot()["total"] == 1


def test_a_client_key_on_an_admin_route_is_counted_without_the_key(keyed) -> None:
    with capture_logs() as logs:
        _client(PERSON).get("/api/settings", headers={"Authorization": f"Bearer {CLIENT_KEY}"})
    [line] = _lines(logs)
    assert line["credential"] == "client"
    assert CLIENT_KEY not in str(logs)


def test_an_unattributed_local_caller_is_counted_under_its_reason(keyed) -> None:
    _client(GONE).get("/api/settings")
    assert local_callers.snapshot()["by_account"] == {"unattributed (not-found)": 1}


@pytest.mark.parametrize(
    ("record", "headers", "path"),
    [
        (PERSON, {"Authorization": f"Bearer {ADMIN_KEY}"}, "/api/settings"),  # admin tier
        (NETWORK, {}, "/api/settings"),  # not on the box
        (PERSON, {}, "/api/health"),  # OPEN
        (PERSON, {}, "/v1/models/x"),  # OPEN
        (PERSON, {}, "/v1/chat/completions"),  # CLIENT
    ],
)
def test_what_rule_1_does_not_count(keyed, record, headers, path) -> None:
    _client(record).get(path, headers=headers)
    assert local_callers.snapshot()["total"] == 0


def test_nothing_is_counted_on_a_box_without_an_admin_key() -> None:
    _client(PERSON).get("/api/settings")
    assert local_callers.snapshot()["total"] == 0


def test_nothing_is_counted_when_enforcement_already_refuses(
    keyed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HAL0_REQUIRE_AUTH", "1")
    assert _client(PERSON).get("/api/settings").status_code == 401
    assert local_callers.snapshot()["total"] == 0


def test_one_line_a_minute_per_route_and_account(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(local_callers, "_clock", lambda: now[0])
    with capture_logs() as logs:
        for _ in range(5):
            local_callers.note(method="GET", route="a", account="x", uid=1, credential="none")
        local_callers.note(method="GET", route="b", account="x", uid=1, credential="none")
        local_callers.note(method="GET", route="a", account="y", uid=2, credential="none")
        now[0] += 59.0
        local_callers.note(method="GET", route="a", account="x", uid=1, credential="none")
        now[0] += 1.0
        local_callers.note(method="GET", route="a", account="x", uid=1, credential="none")
    lines = _lines(logs)
    assert [(e["route"], e["local_account"], e["count_since_last_line"]) for e in lines] == [
        ("GET a", "x", 1),
        ("GET b", "x", 1),
        ("GET a", "y", 1),
        ("GET a", "x", 6),
    ]
    assert local_callers.snapshot()["total"] == 9


def test_lines_are_capped_across_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_callers, "_clock", lambda: 5000.0)
    with capture_logs() as logs:
        for i in range(local_callers.MAX_LINES_PER_MINUTE + 10):
            local_callers.note(method="GET", route=f"r{i}", account="x", uid=1, credential="none")
    assert len(_lines(logs)) == local_callers.MAX_LINES_PER_MINUTE
    assert local_callers.snapshot()["total"] == local_callers.MAX_LINES_PER_MINUTE + 10


def test_the_counter_is_bounded_and_its_total_exact() -> None:
    extra = 10
    for i in range(local_callers.MAX_PAIRS + extra):
        local_callers.note(method="GET", route=f"r{i}", account="x", uid=1, credential="none")
    snap = local_callers.snapshot()
    assert len(snap["pairs"]) == local_callers.MAX_PAIRS
    assert snap["evicted"] == extra
    assert snap["total"] == local_callers.MAX_PAIRS + extra
    routes = [p["route"] for p in snap["pairs"]]
    assert "GET r0" not in routes and f"GET r{local_callers.MAX_PAIRS + extra - 1}" in routes


def test_a_failing_counter_never_touches_the_request(keyed, monkeypatch) -> None:
    def boom(**_kw: Any) -> None:
        raise RuntimeError("counter broke")

    monkeypatch.setattr(local_callers, "note", boom)
    assert _client(PERSON).get("/api/settings").status_code == 200


def test_an_account_name_arriving_later_does_not_split_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_callers, "_clock", lambda: 1000.0)
    with capture_logs() as logs:
        local_callers.note(method="GET", route="a", account="uid 1000", uid=1000, credential="none")
        local_callers.note(method="GET", route="a", account="operator", uid=1000, credential="none")
    assert len(_lines(logs)) == 1
    snap = local_callers.snapshot()
    assert snap["total"] == 2
    assert snap["by_account"] == {"operator": 2}
    assert len(snap["pairs"]) == 1
