"""hal0-api runs the attribution self-test at start (#4184), and never fails a boot on it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hal0.api import local_attribution as la


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAL0_AGENT_SECRET_PATH", str(tmp_path / "secret.bin"))
    monkeypatch.setenv("HAL0_HOME", str(tmp_path / "hal0_home"))
    os.makedirs(tmp_path / "hal0_home" / "etc" / "hal0", exist_ok=True)


def test_the_package_docstring_says_attribution_needs_hal0_serve() -> None:
    import hal0.api

    doc = hal0.api.__doc__ or ""
    assert "uvicorn hal0.api:app" in doc
    assert "`hal0 serve`" in doc and "unattributed" in doc


def _phase(app, name: str):
    return [p for p in app.state.boot_report.phases if p.name == name]


def test_boot_runs_the_self_test(isolated, monkeypatch: pytest.MonkeyPatch) -> None:
    from hal0.api import create_app

    calls: list[float] = []

    def fake(*, timeout: float = 1.0) -> la.SelfTest:
        calls.append(timeout)
        return la.SelfTest(ran=True, ok=True, paths=("proc",))

    monkeypatch.setattr(la, "run_self_test", fake)
    app = create_app()
    with TestClient(app):
        pass
    assert len(calls) == 1
    [phase] = _phase(app, "local_attribution")
    assert phase.status == "ok"


def test_a_failing_self_test_does_not_fail_the_boot(
    isolated, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hal0.api import create_app

    def boom(*, timeout: float = 1.0) -> la.SelfTest:
        raise RuntimeError("no netlink here")

    monkeypatch.setattr(la, "run_self_test", boom)
    app = create_app()
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
    [phase] = _phase(app, "local_attribution")
    assert phase.status == "ok"
