from __future__ import annotations

from pathlib import Path

import yaml

from hal0.agents.hermes import bundle
from hal0.agents.hermes.bundle import _http, health

from .conftest import Calls, FakeCtx


def test_one_piece_raising_leaves_the_others_loaded(
    calls: Calls, ctx: FakeCtx, monkeypatch
) -> None:
    from hal0.agents.hermes.bundle import memory

    def boom(_: object) -> None:
        raise RuntimeError("secret-detail")

    monkeypatch.setattr(memory, "register", boom)
    bundle.register(ctx)  # never raises into Hermes
    report = health.health()
    assert report["pieces"]["memory"] == "degraded:memory"
    assert report["pieces"]["runs"] == "loaded"
    assert report["pieces"]["events"] == "loaded"
    assert "hal0_run" in ctx.tools and "pre_tool_call" in ctx.hooks
    assert "secret-detail" not in str(report)


def test_health_lists_the_degraded_piece_and_is_posted(
    calls: Calls, ctx: FakeCtx, monkeypatch
) -> None:
    from hal0.agents.hermes.bundle import runs

    monkeypatch.setattr(runs, "register", lambda _: 1 / 0)
    bundle.register(ctx)
    method, path, body = calls.log[-1]
    assert (method, path) == ("POST", "/api/agents/worker/plugin-health")
    assert body is not None and body["degraded"] == ["degraded:runs"]


def test_a_failed_health_post_never_raises(calls: Calls, ctx: FakeCtx) -> None:
    calls.error = OSError("no route to hal0")
    bundle.register(ctx)
    assert health.health()["pieces"]["events"] == "loaded"


def test_plugin_declares_the_hermes_api_from_f0() -> None:
    manifest = yaml.safe_load(Path(bundle.__file__).with_name("plugin.yaml").read_text())
    assert manifest["hermes_plugin_api"] == health.HERMES_PLUGIN_API == "0.23.3"
    assert set(health.PIECES) == {"provider", "memory", "map", "runs", "events", "admin"}


def test_two_profiles_in_one_process_each_report_their_own_state(calls: Calls, monkeypatch) -> None:
    """A multiplexed gateway loads the plugin once per profile in one process."""
    from hal0.agents.hermes.bundle import admin, memory

    monkeypatch.setattr(admin, "_start_retry", lambda ctx, pinned=None: None)
    real_listing = admin.granted_tools

    def listing(pinned=None):
        if _http.agent_name() == "alpha":
            raise OSError("hal0 is not answering")
        return real_listing(pinned)

    calls.answers[("POST", "/mcp")] = {"result": {"tools": []}}
    monkeypatch.setattr(admin, "granted_tools", listing)

    monkeypatch.setenv("HAL0_AGENT_NAME", "alpha")
    bundle.register(FakeCtx())
    monkeypatch.setenv("HAL0_AGENT_NAME", "beta")
    monkeypatch.setattr(memory, "register", lambda _: 1 / 0)  # beta's memory piece degrades
    bundle.register(FakeCtx())

    posted = {
        path: body for method, path, body in calls.log if path.endswith("/plugin-health") and body
    }
    alpha = posted["/api/agents/alpha/plugin-health"]
    beta = posted["/api/agents/beta/plugin-health"]
    assert alpha["granted_tools"] == "not_listed" and beta["granted_tools"] == "listed"
    assert alpha["pieces"]["memory"] == "loaded" and alpha["degraded"] == []
    assert beta["pieces"]["memory"] == "degraded:memory"
    assert health.health("alpha")["granted_tools"] == "not_listed"
    assert health.health("beta")["granted_tools"] == "listed"
    assert health.health("gamma")["pieces"]["memory"] == "missing"


def test_register_warns_once_when_no_profile_is_in_scope(monkeypatch, caplog):
    from hal0.agents.hermes import bundle

    monkeypatch.setattr(bundle, "current_profile", lambda: "")
    monkeypatch.setattr(bundle, "load_piece", lambda *a, **k: None)
    monkeypatch.setattr(bundle, "report_health", lambda *a, **k: None)
    with caplog.at_level("WARNING", logger="hal0.bundle"):
        bundle.register(object())
    assert sum("no profile in scope" in r.message for r in caplog.records) == 1
