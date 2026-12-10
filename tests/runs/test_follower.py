"""The follower turns Hermes events into the run's own stored events and ends the run."""

from __future__ import annotations

import json
from typing import Any

from hal0.bridge.errors import BridgeError
from hal0.identity.caller import Caller
from hal0.runs.approvals import Approvals
from hal0.runs.follower import MAX_FAILURES, MAX_TEXT_BYTES, RunFollower, _Tail


class FakeSource:
    """Scripted Hermes: each ``events`` call plays the next script (events, or an error)."""

    def __init__(self, *scripts: list[Any], snapshot: dict[str, Any] | None = None) -> None:
        self.scripts = list(scripts)
        self.snap = snapshot or {"status": "running"}
        self.resumed: list[int] = []

    async def events(self, run, last_seq):  # type: ignore[no-untyped-def]
        self.resumed.append(last_seq)
        script = self.scripts.pop(0) if self.scripts else []
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item

    async def snapshot(self, run):  # type: ignore[no-untyped-def]
        if isinstance(self.snap, Exception):
            raise self.snap
        return self.snap


def ev(seq: int, name: str, **fields: Any) -> dict[str, Any]:
    return {"event": name, "seq": seq, **fields}


async def _setup(world, *scripts, snapshot=None):  # type: ignore[no-untyped-def]
    svc, _ids, _launcher, _p = world
    run = await svc.start(Caller(kind="operator"), "worker", "t")
    src = FakeSource(*scripts, snapshot=snapshot)
    approvals = Approvals(svc.runs, lambda *a: None)
    sleeps: list[float] = []

    async def nap(s: float) -> None:
        sleeps.append(s)

    fol = RunFollower(svc, src, approvals, sleep=nap)
    approvals.on_decided = fol.approval_decided
    return svc, run, src, approvals, fol, sleeps


def _stored(svc, run_id):  # type: ignore[no-untyped-def]
    return [(t, json.loads(d)) for _s, t, d in svc.runs.events_after(run_id, -1)]


async def _drain(fol: RunFollower, run) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    fol.follow(run)
    await asyncio.wait_for(asyncio.gather(*list(fol._tasks.values())), 5)


def _with_hermes(svc, run):  # type: ignore[no-untyped-def]
    return svc.runs.get(run.id)


async def test_text_tools_and_completion(world) -> None:  # type: ignore[no-untyped-def]
    script = [
        ev(0, "message.delta", delta="po"),
        ev(1, "tool.started", tool="terminal", preview="ls"),
        ev(2, "message.delta", delta="ng"),
        ev(3, "tool.completed", tool="terminal", duration=1.5, error=False),
        ev(4, "run.completed", output="pong"),
    ]
    svc, run, _src, _a, fol, _s = await _setup(world, script)
    await _drain(fol, _with_hermes(svc, run))
    got = _stored(svc, run.id)
    assert [t for t, _ in got if t != "run.state"] == [
        "text.delta", "tool.started", "text.delta", "tool.completed", "run.completed",
    ]  # fmt: skip
    started, done = got[1][1], got[3][1]
    assert started["name"] == "terminal" and started["summary"] == "ls"
    assert done["tool_id"] == started["tool_id"] and done["duration_ms"] == 1500 and done["ok"]
    assert svc.runs.get(run.id).state == "done"
    assert got[-1][0] == "run.state" and got[-1][1]["run"]["state"] == "done"


async def test_failed_and_cancelled(world) -> None:  # type: ignore[no-untyped-def]
    svc, run, *_rest, fol, _s = await _setup(world, [ev(0, "run.failed", error="boom")])
    await _drain(fol, _with_hermes(svc, run))
    assert svc.runs.get(run.id).state == "failed"
    assert _stored(svc, run.id)[-1][1]["reason"] == "boom"
    svc2, run2, *_r, fol2, _ = await _setup(world, [ev(0, "run.cancelled")])
    await _drain(fol2, _with_hermes(svc2, run2))
    assert svc2.runs.get(run2.id).state == "cancelled"


async def test_text_is_bounded(world) -> None:  # type: ignore[no-untyped-def]
    big = [ev(i, "message.delta", delta="x" * 100) for i in range(100)]
    svc, run, *_r, fol, _s = await _setup(world, [*big, ev(100, "run.completed", output="")])
    await _drain(fol, _with_hermes(svc, run))
    texts = [d["text"] for t, d in _stored(svc, run.id) if t == "text.delta"]
    assert "".join(texts) == "x" * 10000
    assert max(len(t) for t in texts) <= MAX_TEXT_BYTES


async def test_approval_roundtrip(world) -> None:  # type: ignore[no-untyped-def]
    script = [
        ev(0, "approval.request", request_id="r1", execution_generation=2, tool="rm"),
        ev(1, "approval.settled", request_id="r1"),
        ev(2, "run.completed", output="ok"),
    ]
    svc, run, _src, approvals, fol, _s = await _setup(world, script)
    await _drain(fol, _with_hermes(svc, run))
    types = [t for t, _ in _stored(svc, run.id)]
    assert "approval.request" in types and "approval.decided" in types
    assert approvals.pending(run.id) == []
    assert svc.runs.get(run.id).state == "done"


async def test_unreadable_stream_fails_run_after_retries(world) -> None:  # type: ignore[no-untyped-def]
    boom = BridgeError("bridge.agent_unavailable", "down")
    svc, run, _src, _a, fol, sleeps = await _setup(world, *[[boom]] * (MAX_FAILURES + 2))
    await _drain(fol, _with_hermes(svc, run))
    assert svc.runs.get(run.id).state == "failed"
    assert len(sleeps) == MAX_FAILURES - 1


async def test_stream_end_then_terminal_snapshot(world) -> None:  # type: ignore[no-untyped-def]
    svc, run, *_r, fol, _s = await _setup(world, [], snapshot={"status": "completed"})
    await _drain(fol, _with_hermes(svc, run))
    assert svc.runs.get(run.id).state == "done"


async def test_stop_cancels_followers(world) -> None:  # type: ignore[no-untyped-def]
    svc, run, *_r, fol, _s = await _setup(world, [])
    fol.follow(_with_hermes(svc, run))
    await fol.stop()
    assert fol._tasks == {}
    fol.follow(_with_hermes(svc, run))
    assert fol._tasks == {}


async def test_tool_events_carry_args_and_cut_output(world) -> None:  # type: ignore[no-untyped-def]
    long = "é" * 2000  # 4000 bytes
    script = [
        ev(
            0,
            "tool.started",
            tool="terminal",
            preview="ls",
            args={"cmd": "ls -la", "deep": {"x": 1}},
        ),
        ev(1, "tool.completed", tool="terminal", duration=0.5, error=False, output=long),
        ev(2, "tool.started", tool="read", preview="a"),
        ev(
            3,
            "tool.completed",
            tool="read",
            duration=0.1,
            error=False,
            output="short",
            status="skipped",
        ),
        ev(4, "run.completed", output="done"),
    ]
    svc, run, _src, _a, fol, _s = await _setup(world, script)
    await _drain(fol, _with_hermes(svc, run))
    got = [(t, d) for t, d in _stored(svc, run.id) if t.startswith("tool.")]
    assert got[0][1]["args"] == "cmd=ls -la"  # nested values are left out
    out = got[1][1]["output"]
    assert len(out.encode()) <= 2048 and out == long[: len(out)]
    assert "skipped" not in got[1][1]
    assert "args" not in got[2][1]
    assert got[3][1]["output"] == "short" and got[3][1]["skipped"] is True


async def test_decided_approval_says_who_and_when(world) -> None:  # type: ignore[no-untyped-def]
    script = [
        ev(0, "approval.request", request_id="r1", execution_generation=2, tool="rm"),
        ev(1, "approval.settled", request_id="r1", choice="deny"),
        ev(2, "run.completed", output=""),
    ]
    svc, run, _src, _a, fol, _s = await _setup(world, script)
    await _drain(fol, _with_hermes(svc, run))
    stored = dict(_stored(svc, run.id))
    asked, decided = stored["approval.request"]["approval"], stored["approval.decided"]["approval"]
    assert asked["decided_by"] is None and asked["decided_at"] is None
    assert decided["state"] == "denied" and decided["decided_by"] == "hermes"
    assert decided["decided_at"]


async def test_pending_approval_carries_args_and_targets(world) -> None:  # type: ignore[no-untyped-def]
    _svc, run, _src, approvals, _fol, _s = await _setup(world, [])
    approvals.record(
        run.id,
        {
            "request_id": "r1",
            "execution_generation": 2,
            "tool": "terminal",
            "args": {"command": "rm -rf build", "cwd": "/w"},
            "target_args": ["cwd", "nope"],
            "runs_as": {"identity": "alice", "private": True},
        },
    )
    (item,) = approvals.pending(run.id)
    shown = approvals.view(item)
    assert shown["args"] == {"command": "rm -rf build", "cwd": "/w"}
    assert shown["target_args"] == ["cwd", "command"]
    assert shown["runs_as"] == {"identity": "alice", "private": True}


async def test_auto_decided_approval_is_recorded_as_auto(world) -> None:  # type: ignore[no-untyped-def]
    _svc, run, _src, approvals, fol, _s = await _setup(world, [])
    item = approvals.record(run.id, {"request_id": "r9", "execution_generation": 1, "tool": "rm"})
    fol.approval_decided(item, "approved", True)
    fol.approval_decided(item, "denied")
    done = [d["approval"] for t, d in _stored(_svc, run.id) if t == "approval.decided"]
    assert [(a["state"], a["decided_by"]) for a in done] == [
        ("approved", "auto"),
        ("denied", "operator"),
    ]


async def test_approved_call_reports_outcome_from_its_tool_result(world) -> None:  # type: ignore[no-untyped-def]
    script = [
        ev(0, "approval.request", request_id="r1", execution_generation=2, tool="rm"),
        ev(1, "approval.settled", request_id="r1", choice="once"),
        ev(2, "tool.started", tool="rm"),
        ev(3, "tool.completed", tool="rm", error="permission denied"),
        ev(4, "run.completed", output=""),
    ]
    svc, run, _src, _a, fol, _s = await _setup(world, script)
    await _drain(fol, _with_hermes(svc, run))
    done = [d["approval"] for t, d in _stored(svc, run.id) if t == "approval.decided"]
    assert done[0]["outcome"] is None and done[0]["error"] is None
    assert done[-1]["state"] == "approved" and done[-1]["decided_by"] == "hermes"
    assert done[-1]["outcome"] == "failed" and done[-1]["error"] == "permission denied"


async def test_approved_call_that_succeeds_is_executed(world) -> None:  # type: ignore[no-untyped-def]
    _svc, run, _src, approvals, fol, _s = await _setup(world, [])
    item = approvals.record(run.id, {"request_id": "r9", "execution_generation": 1, "tool": "rm"})
    fol.approval_decided(item, "approved")
    fol._tool_completed(run.id, _Tail(0, None), {"tool": "rm"}, 5)
    done = [d["approval"] for t, d in _stored(_svc, run.id) if t == "approval.decided"]
    assert done[-1]["outcome"] == "executed" and done[-1]["error"] is None
    assert done[-1]["decided_by"] == "operator"


async def test_denied_call_has_no_outcome(world) -> None:  # type: ignore[no-untyped-def]
    _svc, run, _src, approvals, fol, _s = await _setup(world, [])
    item = approvals.record(run.id, {"request_id": "r9", "execution_generation": 1, "tool": "rm"})
    fol.approval_decided(item, "denied")
    fol._tool_completed(run.id, _Tail(0, None), {"tool": "rm"}, 5)
    done = [d["approval"] for t, d in _stored(_svc, run.id) if t == "approval.decided"]
    assert len(done) == 1 and done[0]["outcome"] is None
