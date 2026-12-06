"""Resilience of the hal0-brain steward chat (KB-2/3 §5, invariants 5-7).

Pins the graceful-degradation behaviors the spec documents:

  * an undecided approval gate times out WITHOUT executing the gated call, and
    the model's next-round tool message carries the documented "still pending"
    hint;
  * the tool loop survives a tool raising — the exception becomes an
    ``{"error": ...}`` tool result the model reacts to, and the turn continues;
  * the brain-slot fallback chain: ``_resolve_profile`` degrades to the built-in
    prompt + ``BRAIN_SLOT_MODEL`` (``hal0/brain``, the virtual slot the resolver
    degrades to ``agent``) when no persona resolves, and a brain-slot transport
    failure surfaces as the documented ``error`` + ``done`` frames.

Scripted stub LLM, no network. See docs/rework/hal0-specs/spec-kb23-brain-tools.md.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hal0.api.routes import board_chat as bc
from hal0.config.schema import BrainChatConfig, Hal0Config
from hal0.mcp import admin
from hal0.mcp.approval_queue import ApprovalQueue

# ── harness ──────────────────────────────────────────────────────────────────


class _StubLLM:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(body))
        return self._responses.pop(0) if self._responses else _final("done")


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ]
    }


def _final(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class _FakeStore:
    """A ``BoardClient`` stand-in for the steward's board tools (ADR-0046).

    ``raise_on`` names the store method that blows up, so the loop's
    "a tool raised" paths can be driven without a real board.
    """

    def __init__(self, *, board_result: Any = None, raise_on: str | None = None) -> None:
        self.board_result = board_result if board_result is not None else {"lanes": {}}
        self.raise_on = raise_on
        self.calls: list[str] = []

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if self.raise_on == name:
            raise RuntimeError("board store exploded")

    async def get_board(self, *, board: str | None = None, **kw: Any) -> Any:
        self._hit("get_board")
        return self.board_result

    async def get_task(self, task_id: str, **kw: Any) -> Any:
        self._hit("get_task")
        return {"id": task_id}

    async def list_assignees(self, *, board: str | None = None, **kw: Any) -> Any:
        self._hit("list_assignees")
        return []

    async def get_orchestration(self, **kw: Any) -> Any:
        self._hit("get_orchestration")
        return {}

    async def update_task(self, task_id: str, patch: dict[str, Any], **kw: Any) -> Any:
        self._hit("update_task")
        return {"ok": True, "id": task_id}


class _RestRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kw) -> dict[str, Any]:
        self.calls.append(kw)
        return {"ok": True}


def _fake_request(
    stub: _StubLLM,
    *,
    store: _FakeStore | None = None,
    queue: ApprovalQueue | None = None,
    persona_root: Path | None = None,
) -> Any:
    state = SimpleNamespace(
        board_chat_llm=stub,
        board_client=store if store is not None else _FakeStore(),
        hermes_kanban=None,
        approval_queue=queue if queue is not None else ApprovalQueue(),
        self_api_base_url="http://testserver",
        brain_persona_root=persona_root or Path("/nonexistent-personas-root"),
        memory_dispatcher=None,
        hal0_config=Hal0Config(brain_chat=BrainChatConfig(read_only=False)),
        audit=None,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state), headers={})


def _parse(frame: str) -> dict[str, Any]:
    assert frame.startswith("data: ")
    return json.loads(frame[len("data: ") :].strip())


async def _collect(request: Any, text: str = "go") -> list[dict[str, Any]]:
    payload = {"messages": [{"role": "user", "content": text}]}
    return [_parse(f) async for f in bc._chat_stream(request, payload)]


def _run(coro):
    return asyncio.run(coro)


# ── #5 undecided approval gate times out; nothing executes ───────────────────


def test_undecided_gate_times_out_without_executing(monkeypatch) -> None:
    rest = _RestRecorder()
    monkeypatch.setattr(admin, "_call_rest", rest)
    monkeypatch.setattr(bc, "_APPROVAL_WAIT_S", 0.15)
    monkeypatch.setattr(bc, "_APPROVAL_POLL_S", 0.02)
    queue = ApprovalQueue()
    stub = _StubLLM([_tool_call("model_delete", {"model_id": "x"}, "c1"), _final("parked")])
    request = _fake_request(stub, queue=queue)

    events = _run(_collect(request))
    assert events[-1]["type"] == "done"
    # The gated call NEVER executed and stays pending for later operator action.
    assert rest.calls == []
    assert [p["tool"] for p in queue.list_pending()] == ["model_delete"]
    # The tool message the model saw next round carries the documented hint.
    tool_msg = next(m for m in stub.calls[-1]["messages"] if m.get("role") == "tool")
    assert "still pending" in tool_msg["content"]


# ── #6 the loop survives a tool raising ──────────────────────────────────────


def test_tool_loop_survives_a_tool_raising() -> None:
    """A read that raises becomes an {"error": ...} tool result; the turn
    continues to a normal completion instead of crashing the stream."""
    store = _FakeStore(raise_on="get_board")  # the board read will raise
    stub = _StubLLM([_tool_call("get_board", {}, "c1"), _final("recovered")])
    request = _fake_request(stub, store=store)

    events = _run(_collect(request))
    result = next(e for e in events if e["type"] == "tool_result")
    assert "error" in result["result"]
    assert "exploded" in result["result"]["error"]
    # The loop kept going: a second LLM round ran and the turn ended cleanly.
    assert len(stub.calls) == 2
    assert {"type": "token", "text": "recovered"} in events
    assert events[-1] == {"type": "done"}


def test_mutation_raising_is_caught_and_audited_as_error() -> None:
    """A mutation that raises inside dispatch is surfaced as an error tool
    result (not an unhandled exception)."""
    store = _FakeStore(raise_on="update_task")  # move_task's store write will raise
    stub = _StubLLM(
        [_tool_call("move_task", {"task_id": "t1", "status": "done"}, "c1"), _final("noted")]
    )
    request = _fake_request(stub, store=store)

    events = _run(_collect(request))
    result = next(e for e in events if e["type"] == "tool_result")
    assert "error" in result["result"]
    assert events[-1] == {"type": "done"}


# ── #7 brain-slot fallback chain ─────────────────────────────────────────────


def test_resolve_profile_falls_back_when_persona_absent() -> None:
    """No hal0-brain persona -> built-in prompt + BRAIN_SLOT_MODEL anchor."""
    request = _fake_request(_StubLLM([_final("x")]))
    prompt, model = bc._resolve_profile(request)
    assert prompt == bc._SYSTEM_PROMPT
    assert model == bc.BRAIN_SLOT_MODEL == "hal0/brain"


def test_default_completion_drives_the_fallback_capable_brain_slot() -> None:
    """With no per-request / config / persona model, the turn drives
    ``hal0/brain`` — the virtual slot whose resolver chain degrades to the
    ``agent`` slot when no brain slot is loaded."""
    stub = _StubLLM([_final("hello")])
    request = _fake_request(stub)
    _run(_collect(request))
    assert stub.calls[0]["model"] == "hal0/brain"


def test_brain_slot_transport_failure_surfaces_error_and_done() -> None:
    """A brain-slot transport error (the injected LLM returns an error
    envelope) ends the stream with the documented error + done frames, not a
    crash."""
    stub = _StubLLM([{"error": "primary slot transport failure: connection refused"}])
    request = _fake_request(stub)
    events = _run(_collect(request))
    err = next(e for e in events if e["type"] == "error")
    assert "transport failure" in err["message"]
    assert events[-1] == {"type": "done"}


@pytest.mark.asyncio
async def test_chat_stream_serves_without_a_hermes_client() -> None:
    """No hermes_kanban wired at all -> the turn still runs and the board read
    answers from the local store (hal0 owns the board — KB-4/#1829). The old
    "operator board backend not configured" precondition is gone."""
    store = _FakeStore(board_result={"lanes": {"todo": [{"id": "t1", "title": "local"}]}})
    stub = _StubLLM([_tool_call("get_board", {}, "c1"), _final("all clear")])
    request = _fake_request(stub, store=store)
    assert request.app.state.hermes_kanban is None
    frames = [_parse(f) async for f in bc._chat_stream(request, {"messages": []})]
    assert [f for f in frames if f["type"] == "error"] == []
    result = next(f for f in frames if f["type"] == "tool_result")
    assert result["result"] == {"tasks": [{"id": "t1", "title": "local"}]}
    assert frames[-1] == {"type": "done"}


# ── #4326 an approved call that returned an error envelope ───────────────────


def test_failed_approval_passes_the_error_envelope_on_whole() -> None:
    envelope = {
        "status": "error",
        "error": {"code": "mcp.memory_failed", "message": "bank is read-only"},
        "detail": "bank is read-only",
    }
    entry = SimpleNamespace(result=envelope, error="mcp.memory_failed")
    assert bc._failed_approval_result(entry) == envelope


def test_failed_approval_without_an_envelope_reports_the_error_text() -> None:
    entry = SimpleNamespace(result=None, error="RuntimeError: boom")
    assert bc._failed_approval_result(entry) == {
        "status": "error",
        "error": "RuntimeError: boom",
    }
    assert bc._failed_approval_result(SimpleNamespace(result={"ok": True}, error=None)) == {
        "status": "error",
        "error": "approved call failed",
    }
