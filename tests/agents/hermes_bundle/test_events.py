from __future__ import annotations

from hal0.agents.hermes.bundle import _http, events

from .conftest import Calls, FakeCtx


def _sync(monkeypatch) -> None:
    monkeypatch.setattr(events, "_BLOCKING", True)


def test_tool_hooks_post_started_and_completed(calls: Calls, ctx: FakeCtx, monkeypatch) -> None:
    _sync(monkeypatch)
    monkeypatch.setenv("HAL0_RUN_ID", "run-1")
    events.register(ctx)
    ctx.hooks["pre_tool_call"](tool_name="read_file", tool_call_id="c1", session_id="s1", args={})
    ctx.hooks["post_tool_call"](
        tool_name="read_file",
        tool_call_id="c1",
        session_id="s1",
        duration_ms=42,
        status="success",
        result="x",
    )
    started, completed = (c[2] for c in calls.log)
    assert calls.log[0][:2] == ("POST", "/api/activity/events")
    assert (
        started is not None and started["kind"] == "tool.started" and started["run_id"] == "run-1"
    )
    assert completed is not None and completed["kind"] == "tool.completed"
    assert completed["duration_ms"] == 42 and completed["run_id"] == "run-1"


def test_a_failed_post_never_raises_into_hermes(calls: Calls, ctx: FakeCtx, monkeypatch) -> None:
    _sync(monkeypatch)
    events.register(ctx)
    calls.error = _http.Hal0Error(500, "boom")
    ctx.hooks["pre_tool_call"](tool_name="t")
    ctx.hooks["post_tool_call"](tool_name="t", duration_ms=1)
    ctx.hooks["subagent_start"](parent_session_id="p")
    calls.error = OSError("down")
    ctx.hooks["subagent_stop"](parent_session_id="p")


def test_subagent_start_records_a_same_slot_child(calls: Calls, ctx: FakeCtx, monkeypatch) -> None:
    _sync(monkeypatch)
    monkeypatch.setenv("HAL0_RUN_ID", "run-9")
    events.register(ctx)
    ctx.hooks["subagent_start"](parent_session_id="p", child_session_id="c", child_role="leaf")
    body = calls.log[-1][2]
    assert body is not None
    assert (body["kind"], body["same_slot"], body["run_id"]) == ("subagent.started", True, "run-9")


def test_the_post_runs_off_the_tool_path(calls: Calls, ctx: FakeCtx) -> None:
    events.register(ctx)
    ctx.hooks["pre_tool_call"](tool_name="t")  # returns without waiting for hal0
