"""Golden path #15 — core operation with Hermes disabled or removed.

REWORK.md §Golden-path verification, scenario 15; guiding principle 7 ("Keep
core hal0 functional without Hermes"). Driven through the public surface with
every Hermes runtime surface disabled (no ``HERMES_*`` env — the board proxy
resolves its base URL + session token from there, so their absence is exactly
"Hermes not provisioned / removed").

Contract pinned (durable across SLOT increment B): with Hermes absent the
control plane still builds and serves its core —

    GET  /api/health        liveness
    GET  /api/slots         slot control plane
    GET  /api/models        model store
    GET  /v1/models         inference catalogue
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _hermes_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model a box where Hermes is disabled / never installed."""
    for key in ("HERMES_SESSION_TOKEN", "HERMES_DASHBOARD_BASE_URL", "HERMES_HOME"):
        monkeypatch.delenv(key, raising=False)


def test_core_routes_live_without_hermes(client_factory) -> None:
    with client_factory() as client:
        # create_app() built + lifespan ran to completion with Hermes absent.
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/slots").status_code == 200
        assert client.get("/api/models").status_code == 200
        assert client.get("/v1/models").status_code == 200
