"""The doctor rows that read ``GET /api/auth/local-callers`` (#4184).

Pure classifiers over canned payloads; nothing dials hal0-api. The route is
ADMIN, so a doctor run without the admin tier gets no report and the rows say
they could not run, with the remedy.
"""

from __future__ import annotations

from typing import Any

import pytest

from hal0.cli import doctor_all as da


def _report(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "has_admin_key": True,
        "attribution": {
            "self_test": {
                "ran": True,
                "ok": True,
                "paths": ["sock_diag", "proc"],
                "detail": {"sock_diag": "ok", "proc": "ok"},
            },
            "lookup_paths": ["sock_diag", "proc"],
            "outcomes": {"attributed": 3},
            "lookup_ms": {"p50": 0.4, "p99": 1.2},
            "recent": [],
        },
        "loopback_keyless": {
            "total": 0,
            "evicted": 0,
            "by_route": {},
            "by_account": {},
            "pairs": [],
            "since": 0,
        },
        "forwarded": {
            "proxy_headers": True,
            "forwarded_allow_ips": "127.0.0.1",
            "source": "server",
            "trust_forwarded_for": False,
        },
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


AUTH = {"auth_required": False, "has_admin_key": True}

ROWS = [
    da.check_local_attribution,
    da.check_loopback_keyless,
    da.check_forwarded_allow_ips,
    da.check_forwarded_for_agreement,
]


@pytest.mark.parametrize("row", ROWS)
def test_without_the_admin_tier_each_row_could_not_run(row) -> None:
    got = row(None, auth=AUTH)
    assert got.status == "warn"
    assert "could not run this check" in got.detail
    assert "sudo hal0 doctor all" in got.detail and "HAL0_ADMIN_KEY" in got.detail


@pytest.mark.parametrize("row", ROWS)
def test_with_hal0_api_down_each_row_says_so(row) -> None:
    got = row(None, auth=None)
    assert got.status == "warn"
    assert "could not run this check" in got.detail and "did not answer" in got.detail


def test_attribution_passes_naming_the_path() -> None:
    got = da.check_local_attribution(_report(), auth=AUTH)
    assert (got.key, got.status) == ("local-attribution", "pass")
    assert "sock_diag" in got.detail and "p99" in got.detail


def test_attribution_fails_when_no_path_works() -> None:
    report = _report(
        attribution={
            "self_test": {
                "ran": True,
                "ok": False,
                "paths": [],
                "detail": {"sock_diag": "error", "proc": "no-proc"},
            },
            "lookup_paths": [],
        }
    )
    got = da.check_local_attribution(report, auth=AUTH)
    assert got.status == "fail"
    assert "sock_diag: error" in got.detail and "proc: no-proc" in got.detail


def test_attribution_warns_when_not_run_by_hal0_serve() -> None:
    report = _report(forwarded={"source": "environment"})
    got = da.check_local_attribution(report, auth=AUTH)
    assert got.status == "warn"
    assert "hal0 serve" in got.detail


def test_keyless_passes_on_a_box_without_a_key() -> None:
    got = da.check_loopback_keyless(_report(has_admin_key=False), auth=AUTH)
    assert (got.key, got.status) == ("loopback-keyless", "pass")
    assert "no admin key" in got.detail


def test_keyless_passes_at_zero() -> None:
    assert da.check_loopback_keyless(_report(), auth=AUTH).status == "pass"


def test_keyless_warns_with_counts_per_account_and_route() -> None:
    report = _report(
        loopback_keyless={
            "total": 5,
            "by_account": {"operator": 4, "unattributed (timeout)": 1},
            "by_route": {"GET settings": 3, "POST slot actions": 2},
        }
    )
    got = da.check_loopback_keyless(report, auth=AUTH)
    assert got.status == "warn"
    assert "5 keyless ADMIN request" in got.detail
    assert "operator (4)" in got.detail and "GET settings (3)" in got.detail
    assert "sudo hal0" in got.detail


@pytest.mark.parametrize(
    ("allow", "status"),
    [
        ("127.0.0.1", "pass"),
        (["127.0.0.1", "::1"], "pass"),
        ("127.0.0.0/8", "pass"),
        ("", "pass"),
        ("*", "warn"),
        ("127.0.0.1,192.0.2.1", "warn"),
        (["198.51.100.0/24"], "warn"),
        ("proxy.example", "warn"),
    ],
)
def test_forwarded_allow_ips_warns_beyond_loopback(allow: Any, status: str) -> None:
    report = _report(forwarded={"forwarded_allow_ips": allow, "source": "environment"})
    got = da.check_forwarded_allow_ips(report, auth=AUTH)
    assert (got.key, got.status) == ("forwarded-allow-ips", status)
    if status == "warn":
        assert "FORWARDED_ALLOW_IPS" in got.detail


def test_forwarded_allow_ips_passes_when_uvicorn_ignores_the_headers() -> None:
    report = _report(forwarded={"proxy_headers": False, "forwarded_allow_ips": "*"})
    assert da.check_forwarded_allow_ips(report, auth=AUTH).status == "pass"


@pytest.mark.parametrize(
    ("proxy_headers", "allow", "trust", "status"),
    [
        (True, "127.0.0.1", False, "pass"),
        (True, "127.0.0.1", True, "warn"),
        (True, "*", True, "pass"),
        (False, "127.0.0.1", True, "warn"),
        (False, "127.0.0.1", False, "pass"),
    ],
)
def test_forwarded_for_agreement(proxy_headers: bool, allow: str, trust: bool, status: str) -> None:
    report = _report(
        forwarded={
            "proxy_headers": proxy_headers,
            "forwarded_allow_ips": allow,
            "trust_forwarded_for": trust,
        }
    )
    got = da.check_forwarded_for_agreement(report, auth=AUTH)
    assert (got.key, got.status) == ("forwarded-for-agreement", status)
    if status == "warn":
        assert "trust_forwarded_for" in got.detail


def test_build_all_checks_runs_the_four_rows_after_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    def fake_get(path: str, base: str | None = None, *, timeout: float = 10.0) -> Any:
        fetched.append(path)
        return {"/api/auth/status": AUTH, "/api/auth/local-callers": _report()}.get(path)

    payload_names = ("health", "urls", "system", "capabilities", "memory", "services")
    monkeypatch.setattr(da, "gather_payloads", lambda base=None: dict.fromkeys(payload_names))
    monkeypatch.setattr(da, "build_checks", lambda **_k: [])
    monkeypatch.setattr(da, "_get_any", fake_get)
    for name in [n for n in da.__all__ if n.startswith("check_")]:
        if name in {r.__name__ for r in ROWS} or name == "check_auth_posture":
            continue
        monkeypatch.setattr(da, name, lambda *a, _n=name, **k: da.Check(_n, _n, "pass", "stubbed"))
    keys = [c.key for c in da.build_all_checks()]
    assert keys[:5] == [
        "auth",
        "local-attribution",
        "loopback-keyless",
        "forwarded-allow-ips",
        "forwarded-for-agreement",
    ]
    assert fetched.count("/api/auth/local-callers") == 1
