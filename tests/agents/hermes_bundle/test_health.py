from __future__ import annotations

from pathlib import Path

import yaml

from hal0.agents.hermes import bundle
from hal0.agents.hermes.bundle import health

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
