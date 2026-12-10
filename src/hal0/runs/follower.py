"""Follow a started run on Hermes and write what it does into the run's own event history.

One task per live run reads Hermes's event stream and stores each event, in the shape
``ui/CONTRACTS.md`` names, with :meth:`RunService.record_event`. A terminal event (or a
terminal snapshot) ends the run through :meth:`RunService.finish`.

Bounds: Hermes sends one ``message.delta`` per token, so text is joined into chunks of at
most ``MAX_TEXT_BYTES``; a stored event is at most ``MAX_EVENT_BYTES`` (the service
refuses more); the store keeps the newest ``EVENT_KEEP`` events per run; at most
``MAX_OPEN_TOOLS`` started-but-unfinished tool calls are remembered per run.

Each stored event carries ``hseq``, the Hermes sequence number it came from, so a
follower started after a restart resumes the stream where the last one stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

import structlog

from hal0.bridge.errors import BridgeError
from hal0.runs.approvals import ApprovalRequest, Approvals
from hal0.runs.service import RunService
from hal0.runs.tree import TERMINAL, Run, RunState, run_view

log = structlog.get_logger(__name__)

MAX_TEXT_BYTES = 2048
TEXT_FLUSH_S = 0.25
MAX_OPEN_TOOLS = 64
MAX_PREVIEW = 400
#: A tool's output kept on its step, in bytes; longer output is cut and marked.
MAX_OUTPUT = 2048
#: Failures in a row (no event between them) before the run is marked failed.
MAX_FAILURES = 5
BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0)
#: Seconds to wait before reconnecting to a stream that ended while Hermes still runs.
QUIET_RECONNECT_S = 1.0

_ENDS: dict[str, tuple[RunState, str | None]] = {
    "run.completed": ("done", None),
    "run.failed": ("failed", "the agent run failed"),
    "run.cancelled": ("cancelled", None),
    "run.interrupted": ("failed", "the run was interrupted"),
}
_SNAPSHOT_ENDS: dict[str, tuple[RunState, str | None]] = {
    "completed": ("done", None),
    "failed": ("failed", "the agent run failed"),
    "cancelled": ("cancelled", None),
    "interrupted": ("failed", "the run was interrupted"),
}
_FORGOTTEN = "Hermes no longer knows this run"


class Source(Protocol):
    def events(self, run: Run, last_seq: int) -> Any: ...
    async def snapshot(self, run: Run) -> dict[str, Any]: ...


class RunFollower:
    def __init__(
        self,
        service: RunService,
        source: Source,
        approvals: Approvals,
        *,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self._svc, self._src, self._approvals, self._sleep = service, source, approvals, sleep
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stopped = False

    # -- lifecycle -------------------------------------------------------------

    def follow(self, run: Run) -> None:
        """Start following ``run``; one follower per run, none after :meth:`stop`."""
        if self._stopped or run.id in self._tasks or not run.hermes_run_id:
            return
        task = asyncio.create_task(self._follow(run.id), name=f"run-follow:{run.id}")
        self._tasks[run.id] = task
        task.add_done_callback(functools.partial(self._forget, run.id))

    def following(self, run_id: str) -> bool:
        return run_id in self._tasks

    async def reattach(self) -> int:
        """Follow every run the store still holds as live (after a restart)."""
        runs = await asyncio.to_thread(self._svc.runs.live)
        for run in runs:
            self.follow(run)
        return len(runs)

    def _forget(self, run_id: str, _task: asyncio.Task[None]) -> None:
        self._tasks.pop(run_id, None)

    async def stop(self) -> None:
        self._stopped = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def approval_decided(self, item: ApprovalRequest, state: str, auto: bool = False) -> None:
        """Operator answered an approval: say so in the run's history."""
        if state == "approved":
            self._approvals.expect_result(item, "auto" if auto else "operator", datetime.now(UTC))
        self._emit(
            item.run_id,
            "approval.decided",
            {
                "approval": Approvals.view(
                    item, state, "auto" if auto else "operator", datetime.now(UTC)
                )
            },
        )
        self._emit_state(item.run_id)

    # -- the loop --------------------------------------------------------------

    async def _follow(self, run_id: str) -> None:
        try:
            await self._loop(run_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("runs.follow_failed", run_id=run_id)
            await self._end(run_id, "failed", "hal0 lost track of the run")

    async def _loop(self, run_id: str) -> None:
        state = _Tail(*self._resume(run_id))
        if state.reopen is not None:
            self._reopen_approval(run_id, state.reopen)
        failures = 0
        while True:
            run = self._svc.runs.get(run_id)
            if run is None or run.over:
                self._approvals.drop_run(run_id)
                return
            try:
                async for event in self._src.events(run, state.hseq):
                    failures = 0
                    if await self._on_event(run, state, event):
                        return
                    again = self._svc.runs.get(run_id)
                    if again is None or again.over:
                        self._flush(run_id, state)
                        return
                self._flush(run_id, state)
            except BridgeError as exc:
                self._flush(run_id, state)
                failures += 1
                log.warning("runs.follow_stream_failed", run_id=run_id, error=str(exc))
                if failures >= MAX_FAILURES:
                    if not await self._snapshot_ends(run):
                        await self._end(run_id, "failed", f"Hermes could not be read: {exc}")
                    return
                await self._sleep(BACKOFF_S[min(failures, len(BACKOFF_S)) - 1])
                continue
            # The stream closed without a terminal event: ask Hermes where the run is.
            if await self._snapshot_ends(run):
                return
            await self._sleep(QUIET_RECONNECT_S)

    async def _snapshot_ends(self, run: Run) -> bool:
        """End the run if Hermes says it is over (or has forgotten it); True when ended."""
        try:
            snap = await self._src.snapshot(run)
        except BridgeError as exc:
            if getattr(exc, "hermes_status", None) == 404:
                await self._end(run.id, "failed", _FORGOTTEN)
                return True
            return False
        end = _SNAPSHOT_ENDS.get(str(snap.get("status")))
        if end is None:
            return False
        output = snap.get("output")
        if end[0] == "done" and isinstance(output, str):
            self._emit(run.id, "run.completed", {"output": output})
        await self._end(run.id, *end)
        return True

    # -- one Hermes event ------------------------------------------------------

    async def _on_event(self, run: Run, tail: _Tail, event: dict[str, Any]) -> bool:
        """Store one event; True when it ended the run."""
        name = str(event.get("event") or event.get("type") or "")
        seq = event.get("seq")
        hseq = seq if isinstance(seq, int) else tail.hseq
        if name == "message.delta":
            self._buffer(run.id, tail, event.get("delta"), hseq)
            return False
        self._flush(run.id, tail)
        tail.hseq = hseq
        if name == "tool.started":
            self._tool_started(run.id, tail, event, hseq)
        elif name == "tool.completed":
            self._tool_completed(run.id, tail, event, hseq)
        elif name == "approval.request":
            self._approval_requested(run.id, event, hseq)
        elif name == "approval.settled":
            self._approval_settled(run.id, event, hseq)
        elif name == "clarify.request":
            self._question_asked(run.id, event, hseq)
        elif name == "clarify.settled":
            self._question_settled(run.id, event, hseq)
        elif name in _ENDS:
            state, reason = _ENDS[name]
            if state == "done":
                output = event.get("output")
                self._emit(
                    run.id,
                    "run.completed",
                    {"output": output if isinstance(output, str) else ""},
                    hseq,
                )
            else:
                err = event.get("error")
                reason = err if isinstance(err, str) and err else reason
            await self._end(run.id, state, reason)
            return True
        return False

    def _buffer(self, run_id: str, tail: _Tail, delta: Any, hseq: int) -> None:
        text = delta if isinstance(delta, str) else ""
        if not tail.text:
            tail.started = time.monotonic()
        tail.text.append(text)
        tail.size += len(text.encode())
        tail.hseq = hseq
        if tail.size >= MAX_TEXT_BYTES or time.monotonic() - tail.started >= TEXT_FLUSH_S:
            self._flush(run_id, tail)

    def _flush(self, run_id: str, tail: _Tail) -> None:
        if not tail.text:
            return
        text, tail.text, tail.size = "".join(tail.text), [], 0
        raw = text.encode()
        # One event is never larger than the service accepts: split on a byte boundary.
        while raw:
            piece, raw = raw[:MAX_TEXT_BYTES], raw[MAX_TEXT_BYTES:]
            self._emit(run_id, "text.delta", {"text": piece.decode(errors="ignore")}, tail.hseq)

    def _tool_started(self, run_id: str, tail: _Tail, event: dict[str, Any], hseq: int) -> None:
        name = str(event.get("tool") or "tool")
        tool_id = f"t{hseq}"
        if len(tail.tools) >= MAX_OPEN_TOOLS:
            tail.tools.pop(0)
        tail.tools.append((name, tool_id))
        preview = event.get("preview")
        summary = (preview if isinstance(preview, str) else "")[:MAX_PREVIEW]
        data: dict[str, Any] = {"tool_id": tool_id, "name": name, "summary": summary}
        args = _args_text(event.get("args", event.get("arguments")))
        if args:
            data["args"] = args
        self._emit(run_id, "tool.started", data, hseq)

    def _tool_completed(self, run_id: str, tail: _Tail, event: dict[str, Any], hseq: int) -> None:
        name = str(event.get("tool") or "tool")
        at = next((i for i, (n, _) in enumerate(tail.tools) if n == name), None)
        tool_id = tail.tools.pop(at)[1] if at is not None else f"t{hseq}"
        seconds = event.get("duration")
        ms = int(seconds * 1000) if isinstance(seconds, (int, float)) else 0
        data: dict[str, Any] = {"tool_id": tool_id, "duration_ms": ms, "ok": not event.get("error")}
        output = _output_text(event)
        if output:
            data["output"] = output
        if event.get("skipped") is True or event.get("status") == "skipped":
            data["skipped"] = True
        self._emit(run_id, "tool.completed", data, hseq)
        failure = event.get("error")
        text = failure if isinstance(failure, str) else ""
        settled = self._approvals.result(run_id, name, not failure, text[:MAX_PREVIEW])
        if settled is not None:  # a gated call: its card learns how the call went
            self._emit(run_id, "approval.decided", {"approval": settled}, hseq)

    def _question_asked(self, run_id: str, event: dict[str, Any], hseq: int) -> None:
        """A Hermes ``clarify.request`` becomes a stored ``question.request``."""
        text = event.get("question") or event.get("prompt") or event.get("text") or ""
        self._emit(
            run_id,
            "question.request",
            {
                "text": str(text)[:MAX_TEXT_BYTES],
                "asked_at": datetime.now(UTC).isoformat(),
                "request_id": str(event.get("request_id", "")),
                "generation": int(event.get("execution_generation") or 0),
            },
            hseq,
        )

    def _question_settled(self, run_id: str, event: dict[str, Any], hseq: int) -> None:
        """Hermes closed the question (answered elsewhere, or timed out): close it here too."""
        asked = self._svc.runs.pending_question(run_id)
        if asked is None:
            return
        self._emit(
            run_id,
            "question.answered",
            {
                "request_id": asked.get("request_id", ""),
                "answered_by": "hermes",
                "answered_at": datetime.now(UTC).isoformat(),
            },
            hseq,
        )

    def _approval_requested(self, run_id: str, event: dict[str, Any], hseq: int) -> None:
        item = self._approvals.record(run_id, event)
        self._emit(
            run_id,
            "approval.request",
            {
                "approval": Approvals.view(item),
                "hermes": {"request_id": item.request_id, "generation": item.generation},
            },
            hseq,
        )
        self._emit_state(run_id)

    def _approval_settled(self, run_id: str, event: dict[str, Any], hseq: int) -> None:
        item = self._approvals.settle(run_id, str(event.get("request_id", "")))
        if item is None:  # the operator's own answer already said so
            return
        choice = str(event.get("choice") or "")
        state = "approved" if choice in ("approve", "once", "session", "always") else "denied"
        when = datetime.now(UTC)
        if state == "approved":
            self._approvals.expect_result(item, "hermes", when)
        self._emit(
            run_id,
            "approval.decided",
            {"approval": Approvals.view(item, state, "hermes", when)},
            hseq,
        )
        self._emit_state(run_id)

    # -- storing ---------------------------------------------------------------

    def _emit(self, run_id: str, type_: str, data: dict[str, Any], hseq: int | None = None) -> None:
        if hseq is not None:
            data = {**data, "hseq": hseq}
        try:
            self._svc.record_event(run_id, type_, data)
        except Exception:
            log.warning("runs.follow_event_dropped", run_id=run_id, type=type_, exc_info=True)

    def _emit_state(self, run_id: str) -> None:
        run = self._svc.runs.get(run_id)
        if run is not None:
            self._emit(run_id, "run.state", {"run": run_view(run)})

    async def _end(self, run_id: str, state: RunState, reason: str | None) -> None:
        run = self._svc.runs.get(run_id)
        if run is None or run.over:
            return
        self._approvals.drop_run(run_id)
        try:
            await self._svc.finish(run_id, state)
        except Exception:
            log.exception("runs.finish_failed", run_id=run_id)
            self._svc.runs.set_state(run_id, state)
        run = self._svc.runs.get(run_id)
        if run is not None and run.state in TERMINAL:
            data: dict[str, Any] = {"run": run_view(run)}
            if reason:
                data["reason"] = reason
            self._emit(run_id, "run.state", data)

    # -- resuming --------------------------------------------------------------

    def _resume(self, run_id: str) -> tuple[int, dict[str, Any] | None]:
        """The Hermes seq to resume after, and the approval request still waiting, if any."""
        last = self._svc.runs.last_event(run_id)
        hseq = -1
        if last is not None:
            hseq = _hseq(last[2])
        run = self._svc.runs.get(run_id)
        if run is None or run.state != "waiting-approval" or self._approvals.holds(run_id):
            return hseq, None
        pending: dict[str, Any] | None = None
        for _seq, type_, data in self._svc.runs.events_after(run_id, -1, limit=5000):
            if type_ == "approval.request":
                pending = json.loads(data)
            elif type_ == "approval.decided":
                pending = None
        return hseq, pending

    def _reopen_approval(self, run_id: str, stored: dict[str, Any]) -> None:
        hermes = stored.get("hermes") or {}
        shown = stored.get("approval") or {}
        self._approvals.record(
            run_id,
            {
                "summary": shown.get("summary"),
                "tool": shown.get("tool"),
                "args": shown.get("args"),
                "target_args": shown.get("target_args"),
                "runs_as": shown.get("runs_as"),
                "request_id": hermes.get("request_id"),
                "execution_generation": hermes.get("generation"),
            },
        )


def _args_text(value: Any) -> str:
    """The arguments of a tool call as one short line (an object becomes ``key=value`` pairs)."""
    if isinstance(value, str):
        return value[:MAX_PREVIEW]
    if isinstance(value, dict):
        text = ", ".join(
            f"{k}={v}" for k, v in value.items() if isinstance(v, (str, int, float, bool))
        )
        return text[:MAX_PREVIEW]
    return ""


def _output_text(event: dict[str, Any]) -> str:
    """What the tool printed, cut at ``MAX_OUTPUT`` bytes on a character boundary."""
    value = event.get("output", event.get("result"))
    if not isinstance(value, str) or not value:
        return ""
    raw = value.encode()
    if len(raw) <= MAX_OUTPUT:
        return value
    return raw[:MAX_OUTPUT].decode(errors="ignore")


class _Tail:
    """What one follower remembers between events."""

    def __init__(self, hseq: int, reopen: dict[str, Any] | None) -> None:
        self.hseq = hseq
        self.reopen = reopen
        self.text: list[str] = []
        self.size = 0
        self.started = 0.0
        self.tools: list[tuple[str, str]] = []


def _hseq(data: str) -> int:
    try:
        value = json.loads(data).get("hseq")
    except ValueError:
        return -1
    return value if isinstance(value, int) else -1
