from __future__ import annotations

import contextlib
import json

from hal0.agents.hermes.bundle import _http, memory, provider, runs
from hal0.agents.hermes.bundle import admin as admin_piece
from hal0.agents.hermes.bundle import map as map_piece

from .conftest import Calls, FakeCtx


def test_model_ids_are_slot_names() -> None:
    payload = {"data": [{"id": "agent"}, {"id": "chat"}, {"id": ""}, {"nope": 1}]}
    assert provider.slot_names(payload) == ["agent", "chat"]
    assert provider.slot_names(None) == []


def test_provider_fetch_models_degrades_to_none(calls: Calls) -> None:
    calls.error = OSError("down")
    assert provider.Hal0Provider().fetch_models() is None
    calls.error = None
    calls.answers[("GET", "/v1/models")] = {"data": [{"id": "agent"}]}
    assert provider.Hal0Provider().fetch_models() == ["agent"]


def test_session_end_posts_the_transcript_to_the_session_route(calls: Calls, ctx: FakeCtx) -> None:
    memory.register(ctx)
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    ctx.hooks["post_llm_call"](session_id="s1", conversation_history=history)
    ctx.hooks["on_session_end"](session_id="s1", completed=True)
    method, path, body = calls.log[-1]
    assert (method, path) == ("POST", "/api/memory2/session")
    assert body is not None and body["session_id"] == "s1" and len(body["transcript"]) == 2
    ctx.hooks["on_session_end"](session_id="s1")  # sent once, nothing left
    assert len(calls.log) == 1


def test_session_end_failure_stays_inside_the_bundle(calls: Calls, ctx: FakeCtx) -> None:
    memory.register(ctx)
    ctx.hooks["post_llm_call"](
        session_id="s2", conversation_history=[{"role": "user", "content": "x"}]
    )
    calls.error = _http.Hal0Error(503, "memory.unavailable")
    ctx.hooks["on_session_end"](session_id="s2")


def test_recall_uses_the_profiles_project(calls: Calls, ctx: FakeCtx, monkeypatch) -> None:
    monkeypatch.setenv("HAL0_PROJECT", "hal0")
    memory.register(ctx)
    ctx.tools["hal0_recall"]({"query": "why"})
    assert calls.log[-1] == (
        "POST",
        "/api/memory2/recall",
        {"query": "why", "limit": 10, "project": "hal0"},
    )


def test_session_start_injects_the_map_summary(ctx: FakeCtx, monkeypatch) -> None:
    map_piece.register(ctx)
    ctx.hooks["on_session_start"](session_id="s1")
    assert ctx.injected == []  # the stub map is empty
    monkeypatch.setattr(map_piece, "map_summary", lambda: "box: 1 gpu")
    ctx.hooks["on_session_start"](session_id="s1")
    assert ctx.injected == [("box: 1 gpu", "user", "s1")]


def test_run_tools_call_the_run_routes(calls: Calls, ctx: FakeCtx) -> None:
    runs.register(ctx)
    ctx.tools["hal0_run"]({"agent": "worker", "task": "t", "writes": True})
    ctx.tools["hal0_wait"]({"run_id": "r1", "timeout_s": 10})
    ctx.tools["hal0_steer"]({"run_id": "r1", "text": "go"})
    ctx.tools["hal0_answer"]({"run_id": "r1", "text": "yes"})
    assert [c[:2] for c in calls.log] == [
        ("POST", "/api/runs"),
        ("GET", "/api/runs/r1/wait?timeout_s=10.0"),
        ("POST", "/api/runs/r1/steer"),
        ("POST", "/api/runs/r1/steer"),
    ]


def test_a_403_reason_reaches_the_model_verbatim(calls: Calls, ctx: FakeCtx) -> None:
    runs.register(ctx)
    calls.error = _http.Hal0Error(403, "agent 'lead' may not run 'worker'")
    out = json.loads(ctx.tools["hal0_run"]({"agent": "worker", "task": "t"}))
    assert out == {"error": "agent 'lead' may not run 'worker'", "status": 403}


def test_provider_registers_through_the_context(ctx: FakeCtx) -> None:
    provider.register(ctx)
    assert ctx.providers and ctx.providers[0].name == "hal0"


def test_remember_without_text_is_a_tool_error_not_a_keyerror() -> None:
    import json

    from hal0.agents.hermes.bundle import memory

    out = json.loads(memory.remember({}))
    assert "text" in out["error"]


def test_remember_retries_private_when_shared_is_refused(monkeypatch) -> None:
    from hal0.agents.hermes.bundle import _http, memory

    sent: list[dict] = []

    def fake(method, path, body=None, **_):
        sent.append(dict(body))
        if not body["private"]:
            raise _http.Hal0Error(403, "grant.memory.shared")
        return {"ok": True}

    monkeypatch.setattr(_http, "call", fake)
    monkeypatch.delenv("HAL0_RUN_ID", raising=False)
    out = json.loads(memory.remember({"text": "x"}))
    assert [b["private"] for b in sent] == [False, True]
    assert out["ok"] is True
    assert out["saved_as"] == "private"
    assert "private memory, not shared" in out["note"]
    sent.clear()
    with contextlib.suppress(_http.Hal0Error):
        memory.remember({"text": "x", "private": False})
    assert len(sent) == 1


_REAL_START = admin_piece._start_retry  # the conftest stubs it per test


def _listing(*names: str) -> dict:
    tools = [
        {"name": n, "description": f"{n} tool", "inputSchema": {"type": "object"}} for n in names
    ]
    return {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}}


def test_admin_piece_registers_exactly_the_granted_tools(calls: Calls, ctx: FakeCtx) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.answers[("POST", "/mcp")] = _listing("slot_list", "enable_auto_memory", "hal0-map")
    admin.register(ctx)
    assert set(ctx.tools) == {"slot_list", "hal0-map"}  # the always-on tool stays with its piece
    assert calls.log[0][2]["method"] == "tools/list"  # type: ignore[index]


def test_admin_piece_registers_none_without_a_grant(calls: Calls, ctx: FakeCtx) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.answers[("POST", "/mcp")] = _listing()
    admin.register(ctx)
    assert ctx.tools == {}


def test_admin_piece_failure_registers_none_and_logs_no_key(
    calls: Calls, ctx: FakeCtx, caplog
) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.error = _http.Hal0Error(401, "bad key h0k_SECRET")
    admin.register(ctx)
    assert ctx.tools == {}
    assert "h0k_SECRET" not in caplog.text


def test_admin_tool_call_goes_to_the_surface_and_reports_a_refusal(
    calls: Calls, ctx: FakeCtx
) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.answers[("POST", "/mcp")] = _listing("slot_list")
    admin.register(ctx)
    calls.answers[("POST", "/mcp")] = {
        "result": {"content": [{"type": "text", "text": "unknown tool"}], "isError": True}
    }
    out = json.loads(ctx.tools["slot_list"]({"a": 1}))
    assert out == {"error": "unknown tool"}
    method, path, body = calls.log[-1]
    assert (method, path) == ("POST", "/mcp")
    assert body["params"] == {"name": "slot_list", "arguments": {"a": 1}}  # type: ignore[index]


def test_a_run_tool_without_its_run_id_names_the_missing_argument(
    calls: Calls, ctx: FakeCtx
) -> None:
    runs.register(ctx)
    for name in ("hal0_wait", "hal0_steer", "hal0_answer"):
        out = json.loads(ctx.tools[name]({"text": "go"}))
        assert out == {"error": "missing argument: run_id"}
    assert calls.log == []


def test_admin_tool_call_sends_the_session_it_was_made_in(calls: Calls, ctx: FakeCtx) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.answers[("POST", "/mcp")] = _listing("slot_restart")
    admin.register(ctx)
    calls.answers[("POST", "/mcp")] = {"result": {"content": [], "isError": False}}
    ctx.tools["slot_restart"]({"name": "a"}, session_id="s-1", task_id="t")
    assert calls.headers[-1] == {"X-Hal0-Session": "s-1"}
    ctx.tools["slot_restart"]({"name": "a"})
    assert calls.headers[-1] is None


def test_admin_retry_registers_the_tools_once_hal0_answers(
    calls: Calls, ctx: FakeCtx, monkeypatch
) -> None:
    from hal0.agents.hermes.bundle import admin, health

    calls.error = OSError("connection refused")
    admin.register(ctx)
    assert ctx.tools == {}
    assert health.health()["granted_tools"] == "not_listed"

    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:  # hal0-api comes up during the third wait
            calls.error = None
            calls.answers[("POST", "/mcp")] = _listing("slot_list")

    monkeypatch.setattr(admin.time, "sleep", sleep)
    admin._retry(ctx)
    assert waits == [2.0, 4.0, 8.0]  # a growing wait
    assert set(ctx.tools) == {"slot_list"}  # no gateway restart needed
    assert health.health()["granted_tools"] == "listed"
    method, path, body = calls.log[-1]  # the new state is reported
    assert (method, path) == ("POST", "/api/agents/worker/plugin-health")
    assert body is not None and body["granted_tools"] == "listed"


def test_admin_retry_wait_stops_growing_at_the_cap(calls: Calls, ctx: FakeCtx, monkeypatch) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.error = OSError("down")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 9:
            calls.error = None
            calls.answers[("POST", "/mcp")] = _listing()

    monkeypatch.setattr(admin.time, "sleep", sleep)
    admin._retry(ctx)
    assert max(waits) == admin.RETRY_MAX_S


def test_a_revoked_grant_still_refuses_at_call_time_after_a_retry(
    calls: Calls, ctx: FakeCtx, monkeypatch
) -> None:
    from hal0.agents.hermes.bundle import admin

    calls.error = OSError("down")
    admin.register(ctx)
    monkeypatch.setattr(
        admin.time,
        "sleep",
        lambda _s: (
            calls.answers.update({("POST", "/mcp"): _listing("slot_list")})
            or setattr(calls, "error", None)
        ),
    )
    admin._retry(ctx)
    calls.answers[("POST", "/mcp")] = {
        "result": {"content": [{"type": "text", "text": "not granted"}], "isError": True}
    }
    assert json.loads(ctx.tools["slot_list"]({})) == {"error": "not granted"}


def test_one_retry_thread_at_a_time(ctx: FakeCtx, monkeypatch) -> None:
    from hal0.agents.hermes.bundle import admin

    started: list[dict] = []

    class FakeThread:
        def __init__(self, **kw: object) -> None:
            started.append(kw)

        def start(self) -> None:
            pass

    monkeypatch.setattr(admin.threading, "Thread", FakeThread)
    monkeypatch.setattr(admin, "_retrying", False)
    _REAL_START(ctx)
    _REAL_START(ctx)
    assert len(started) == 1 and started[0]["daemon"] is True
