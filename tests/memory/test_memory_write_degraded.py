"""#1420 — the retain pipeline needs its own health signal.

``HindsightProvider.degraded`` (#1301) answers exactly one question: *is the
daemon answering?* On lxc105 the daemon answered perfectly — it accepted every
retain, returned ``200`` with an ``operation_id``, and served recalls — while
the LLM fact-extraction step failed asynchronously against an offline
``utility`` slot. 170 failed operations, no durable fact newer than 8 days,
and ``/api/status.memory_degraded: false`` the whole time.

So the fix is a SECOND, distinct signal rather than widening the first: the
issue's own preferred option ("Keep ``memory_degraded`` meaning what it means
today so #1301's contract is unchanged"), and the only one that survives the
observed half-alive state — reads fine, writes silently dropped. Conflating
them would report the read path as broken when it demonstrably is not.

``memory_write_degraded`` is fed by two observations of the *write* path:

  1. a retain that raises (the synchronous half), and
  2. the engine's own failed-operation counter increasing between two samples
     (the asynchronous half — the shape lxc105 actually hit, where every
     retain call succeeds).

Both are held for a window rather than cleared by the next accepted retain: an
accepted retain proves the front door works, which is precisely the evidence
that was already misleading.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hal0.errors import MemoryEngineUnavailable
from hal0.memory.hindsight_provider import HindsightProvider


class _FakeClient:
    """Hindsight client whose retain outcome and operation counts the test drives."""

    def __init__(self) -> None:
        self.retain_error: Exception | None = None
        #: bank -> {status: total} as the engine's operations endpoint reports it.
        self.operations: dict[str, dict[str, int]] = {}
        self.operation_calls: list[tuple[str, str | None]] = []
        self.request_error: Exception | None = None
        #: bank -> [op_id, ...] failed ids the auto-retry sweep should see/retry.
        self.failed_ids: dict[str, list[str]] = {}
        self.retried: list[str] = []
        #: Operation ids the engine answers 409 for on retry: a batch_retain
        #: parent with no incomplete sub-batch (#3949). They stay failed.
        self.refuses: set[str] = set()
        self.retry_requests: list[str] = []
        #: Operation ids the engine answers 409 "cannot be retried: status is"
        #: for: something moved them between the listing and the POST.
        self.moved: set[str] = set()
        #: ``(method, path, timeout_s)`` of every request that carried a timeout.
        self.timeouts: list[tuple[str, str, Any]] = []
        #: Called with the operation id before each retry POST is answered.
        self.on_retry: Any = None
        #: bank -> operation rows (``task_type``/``status``/``created_at``/…),
        #: any order. A ``type``-filtered list is answered from these exactly
        #: as hindsight-api 0.9.2 does (#1833): ``WHERE status AND
        #: operation_type``, ``ORDER BY created_at DESC``, ``LIMIT``/``OFFSET``,
        #: plus the filtered ``total``.
        self.rows: dict[str, list[dict[str, Any]]] = {}
        #: Called before each ``type``-filtered list is answered, so a test can
        #: land new rows between two requests.
        self.before_list: Any = None
        self.list_limits: list[int] = []
        self.typed_calls: list[dict[str, Any]] = []
        #: bank -> the engine's ``GET /banks/{bank}/stats`` payload (#2404).
        self.stats: dict[str, dict[str, Any]] = {}
        self.stats_error: Exception | None = None

    async def bank_stats(self, *, bank_id: str, refresh: bool | None = None) -> dict[str, Any]:
        if self.stats_error is not None:
            raise self.stats_error
        return self.stats.get(bank_id, {"bank_id": bank_id, "total_nodes": 0})

    async def retain(self, **_kwargs: Any) -> dict[str, str]:
        if self.retain_error is not None:
            raise self.retain_error
        return {"operation_id": "op-1"}

    async def recall(self, **_kwargs: Any) -> dict[str, list[Any]]:
        return {"results": []}

    async def request_json(
        self, method: str, path: str, *, params: dict[str, Any] | None = None, **_kw: Any
    ) -> Any:
        if self.request_error is not None:
            raise self.request_error
        params = params or {}
        if "timeout_s" in _kw:
            self.timeouts.append((method, path, _kw["timeout_s"]))
        if method == "GET" and path.endswith("/operations") and "limit" in params:
            # The engine's own rule (``limit`` is ``le=100``): a larger page is
            # a 422, not a truncated answer (#3944).
            self.list_limits.append(int(params["limit"]))
            if int(params["limit"]) > 100:
                raise RuntimeError("422 Unprocessable Entity: limit must be <= 100")
        if method == "GET" and path.endswith("/operations") and "type" in params:
            return self._list_typed(path, params)
        if method == "GET" and path.endswith("/operations") and params.get("limit") != 1:
            bank = path.split("/banks/", 1)[1].split("/", 1)[0]
            ids = self.failed_ids.get(bank, [])
            offset = int(params.get("offset") or 0)
            page = ids[offset : offset + int(params["limit"])]
            return {"operations": [{"id": op_id} for op_id in page], "total": len(ids)}
        if method == "POST" and path.endswith("/retry"):
            op_id = path.rsplit("/", 2)[1]
            self.retry_requests.append(op_id)
            if self.on_retry is not None:
                self.on_retry(op_id)
            if op_id in self.moved:
                raise httpx.HTTPStatusError(
                    "409 Conflict",
                    request=httpx.Request("POST", "http://engine.test" + path),
                    response=httpx.Response(
                        409, text=f"Operation {op_id} cannot be retried: status is 'pending'"
                    ),
                )
            if op_id in self.refuses:
                raise httpx.HTTPStatusError(
                    "409 Conflict",
                    request=httpx.Request("POST", "http://engine.test" + path),
                    response=httpx.Response(409, text="no incomplete sub-batches to retry"),
                )
            self.retried.append(op_id)
            for ids in self.failed_ids.values():
                if op_id in ids:
                    ids.remove(op_id)
            return {"success": True}
        bank = path.split("/banks/", 1)[1].split("/", 1)[0]
        status = params.get("status")
        self.operation_calls.append((bank, status))
        return {"total": self.operations.get(bank, {}).get(str(status), 0), "operations": []}

    def _list_typed(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        bank = path.split("/banks/", 1)[1].split("/", 1)[0]
        self.typed_calls.append(dict(params))
        if self.before_list is not None:
            self.before_list(params)
        matched = [
            r
            for r in self.rows.get(bank, [])
            if r.get("status") == params.get("status") and r.get("task_type") == params["type"]
        ]
        matched.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 20)
        return {"total": len(matched), "operations": matched[offset : offset + limit]}


def _provider(client: _FakeClient) -> HindsightProvider:
    return HindsightProvider(client=client, client_id="hermes", unified_bank=True)


# ── the synchronous half: a retain that raises ───────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, ConnectionResetError]
)
async def test_connection_failure_has_retry_hint(failure: type[Exception]) -> None:
    client = _FakeClient()
    client.retain_error = failure("engine unavailable")
    p = _provider(client)
    with pytest.raises(MemoryEngineUnavailable) as caught:
        await p.add("note")
    assert caught.value.__cause__ is client.retain_error
    assert caught.value.status == 503
    assert caught.value.code == "memory.engine_unavailable"
    assert caught.value.details == {"retry_after_s": 5}
    assert "retry" in caught.value.message
    assert p.write_degraded is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 422, 500, 503])
async def test_engine_response_is_not_reclassified(status: int) -> None:
    client = _FakeClient()
    client.retain_error = httpx.HTTPStatusError(
        "engine rejected retain",
        request=httpx.Request("POST", "/retain"),
        response=httpx.Response(status),
    )
    p = _provider(client)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await p.add("note")
    assert caught.value is client.retain_error
    assert p.write_degraded is True


@pytest.mark.asyncio
async def test_read_timeout_is_not_a_connect_failure() -> None:
    client = _FakeClient()
    client.retain_error = httpx.ReadTimeout("engine took too long")
    p = _provider(client)
    with pytest.raises(httpx.ReadTimeout) as caught:
        await p.add("note")
    assert caught.value is client.retain_error
    assert p.write_degraded is True


@pytest.mark.asyncio
async def test_retain_failure_marks_writes_degraded() -> None:
    client = _FakeClient()
    p = _provider(client)
    assert p.write_degraded is False

    client.retain_error = ConnectionError("connection refused")
    with pytest.raises(MemoryEngineUnavailable) as caught:
        await p.add("x", dataset="shared", client_id="hermes")
    assert caught.value.__cause__ is client.retain_error

    assert p.write_degraded is True


@pytest.mark.asyncio
async def test_a_single_accepted_retain_does_not_clear_the_write_signal() -> None:
    """An accepted retain proves the front door works — the exact evidence
    that was already lying. Only the hold window clears it."""
    client = _FakeClient()
    p = _provider(client)
    client.retain_error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        await p.add("x", dataset="shared", client_id="hermes")

    client.retain_error = None
    await p.add("y", dataset="shared", client_id="hermes")

    assert p.write_degraded is True


@pytest.mark.asyncio
async def test_write_signal_clears_after_the_hold_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])

    client = _FakeClient()
    p = _provider(client)
    client.retain_error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        await p.add("x", dataset="shared", client_id="hermes")
    assert p.write_degraded is True

    fake_now[0] += hp._WRITE_FAILURE_HOLD_S + 1
    assert p.write_degraded is False


# ── the asynchronous half: the shape lxc105 actually hit ─────────────────────


@pytest.mark.asyncio
async def test_growing_failed_operation_count_degrades_writes_despite_200s() -> None:
    """Every retain returns 200 + operation_id; extraction fails behind it."""
    client = _FakeClient()
    p = _provider(client)

    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 900}
    client.operations["shared"] = {"failed": 170, "pending": 2, "processing": 0}
    first = await p.write_health()
    assert first["degraded"] is False, "first sample has no delta yet — no verdict"
    assert first["operations"]["failed"] == 170

    client.operations["shared"] = {"failed": 173, "pending": 5, "processing": 0}
    second = await p.write_health(max_age_s=0)

    assert second["degraded"] is True
    assert second["reason"] == "retain_operations_failing"
    assert p.write_degraded is True
    # ...and the READ path is still reported healthy — #1301's flag is untouched.
    assert p.degraded is False


@pytest.mark.asyncio
async def test_stable_failed_count_is_not_degraded() -> None:
    """A historic backlog on an otherwise healthy box must stay green — the
    counter is cumulative, so an absolute threshold would never recover."""
    client = _FakeClient()
    p = _provider(client)
    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 900}
    client.operations["shared"] = {"failed": 170, "pending": 0, "processing": 0}

    await p.write_health()
    out = await p.write_health(max_age_s=0)

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_write_health_is_ttl_cached() -> None:
    """/api/status is polled every few seconds — the probe must not be."""
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 0, "pending": 0, "processing": 0}

    await p.write_health()
    calls_after_first = len(client.operation_calls)
    await p.write_health()

    assert len(client.operation_calls) == calls_after_first


@pytest.mark.asyncio
async def test_write_health_is_fail_soft_when_the_probe_errors() -> None:
    """An engine without the operations endpoint (or an outage) must not raise
    into /api/status — it degrades to whatever the retain path observed."""
    client = _FakeClient()
    p = _provider(client)
    client.request_error = RuntimeError("404 not found")

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "unknown"
    assert out["operations"] is None


@pytest.mark.asyncio
async def test_a_raised_retain_wins_over_a_clean_probe() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 0, "pending": 0, "processing": 0}
    client.retain_error = ConnectionError("refused")
    with pytest.raises(MemoryEngineUnavailable) as caught:
        await p.add("x", dataset="shared", client_id="hermes")
    assert caught.value.__cause__ is client.retain_error

    out = await p.write_health()

    assert out["degraded"] is True
    assert out["reason"] == "retain_failed"
    assert "refused" in (out["last_error"] or "")


# ── stalled in-flight operations (#1833) ─────────────────────────────────────
#
# Retains wedged in ``pending``/``processing`` never touch the ``failed``
# counter, so a delta-only verdict read "landing" on a store that had never
# held a fact (ct152: facts=0, five ops processing, the engine's own worker
# logging ``[STUCK_STACK] age=603s threshold=600s``).


def _row(
    op_id: str,
    age_s: float,
    *,
    status: str,
    task_type: str = "retain",
    done_s: float | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "id": op_id,
        "task_type": task_type,
        "status": status,
        "created_at": (now - timedelta(seconds=age_s)).isoformat(),
    }
    if done_s is not None:
        row["updated_at"] = (now - timedelta(seconds=done_s)).isoformat()
    return row


def _inflight(
    client: _FakeClient,
    *,
    pending: list[float],
    processing: list[float],
    task_type: str = "retain",
) -> None:
    """Seed in-flight rows of ``task_type`` by age (seconds), with matching
    unfiltered per-status counts."""
    client.rows["shared"] = [
        _row(f"{status}-{i}", age, status=status, task_type=task_type)
        for status, ages in (("pending", pending), ("processing", processing))
        for i, age in enumerate(ages)
    ]
    client.operations["shared"] = {
        "failed": 0,
        "pending": len(pending),
        "processing": len(processing),
    }


def _completed(
    client: _FakeClient, age_s: float, done_s: float | None, *, task_type: str = "retain"
) -> None:
    rows = client.rows.setdefault("shared", [])
    rows.append(
        _row(f"done-{len(rows)}", age_s, status="completed", task_type=task_type, done_s=done_s)
    )


@pytest.mark.asyncio
async def test_an_op_stuck_in_processing_degrades_writes_with_no_failures() -> None:
    """The ct152 shape: failed=0, ops in flight past the worker's own stuck
    threshold, nothing ever completed — must not read as landing. And it is
    right on the FIRST sample: no hal0-side history is needed."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[30.0] * 5, processing=[603.0, 400.0, 300.0, 200.0, 100.0])

    out = await p.write_health()

    assert out["degraded"] is True
    assert out["reason"] == "retain_operations_stalled"
    assert "oldest 603s" in (out["last_error"] or "")
    assert out["operations"] == {"failed": 0, "pending": 5, "processing": 5, "unretryable": 0}


@pytest.mark.asyncio
async def test_a_stalled_batch_retain_parent_is_seen() -> None:
    """``POST /memories`` with ``async`` queues a ``batch_retain`` parent over
    ``retain`` children (hindsight-api 0.9.2); both are retain work."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[700.0], processing=[], task_type="batch_retain")

    out = await p.write_health()

    assert out["reason"] == "retain_operations_stalled"


@pytest.mark.asyncio
async def test_a_stale_head_is_found_behind_a_page_of_fresh_retains() -> None:
    """The list is newest-first: a wedged queue that keeps accepting retains
    has >50 fresh rows in front of its stale head. The oldest row (offset
    total-1) must still be the one aged."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[10.0] * 60 + [900.0, 950.0], processing=[])

    out = await p.write_health()

    assert out["degraded"] is True
    assert out["reason"] == "retain_operations_stalled"
    assert "oldest 950s" in (out["last_error"] or "")


@pytest.mark.asyncio
async def test_retains_landing_between_count_and_lookup_do_not_hide_the_stale_head() -> None:
    """Rows queued after the total is read shift every newest-first offset,
    so the row at the stale ``total - 1`` is a fresh one. The lookup re-reads
    the total its own response carries and retries at the new offset."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[10.0, 10.0, 10.0, 900.0], processing=[])
    landed = []

    def land_two(params: dict[str, Any]) -> None:
        if int(params.get("offset") or 0) > 0 and not landed:
            landed.append(True)
            client.rows["shared"] += [_row(f"new-{i}", 0.0, status="pending") for i in range(2)]

    client.before_list = land_two

    out = await p.write_health()

    assert landed
    assert out["reason"] == "retain_operations_stalled"
    assert "oldest 900s" in (out["last_error"] or "")


@pytest.mark.asyncio
async def test_an_old_pending_consolidation_is_not_a_retain_stall() -> None:
    """The operations list carries every task type; a consolidation queued
    behind a busy worker is not the retain pipeline stalling."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[5000.0], processing=[], task_type="consolidation")

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"
    assert {c["type"] for c in client.typed_calls} <= {"retain", "batch_retain"}


@pytest.mark.asyncio
async def test_a_recent_non_retain_completion_does_not_hide_a_retain_stall() -> None:
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[], processing=[900.0])
    _completed(client, 60.0, 5.0, task_type="consolidation")

    out = await p.write_health()

    assert out["reason"] == "retain_operations_stalled"


@pytest.mark.asyncio
async def test_hold_window_expiry_does_not_clear_while_ops_are_still_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The oscillation: failed grows, the retry ladder moves the ops back out
    of ``failed``, and the timed hold expires with nothing recovered."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)

    client.operations["shared"] = {"failed": 0, "pending": 4, "processing": 4}
    await p.write_health()
    client.operations["shared"] = {"failed": 4, "pending": 0, "processing": 4}
    assert (await p.write_health(max_age_s=0))["reason"] == "retain_operations_failing"

    # Retry ladder requeues them; the hold window then runs out.
    fake_now[0] += hp._WRITE_FAILURE_HOLD_S + 1
    _inflight(client, pending=[], processing=[700.0])
    out = await p.write_health(max_age_s=0)

    assert out["degraded"] is True
    assert out["reason"] == "retain_operations_stalled"


@pytest.mark.asyncio
async def test_young_in_flight_ops_are_not_stalled() -> None:
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[5.0], processing=[120.0])

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_a_recent_completion_keeps_a_draining_backlog_green() -> None:
    """Evidence-based: an old op in a backlog that IS draining (an op
    completed inside the window) is not a stall — read from completed rows'
    ``updated_at``, not a count retention can prune."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[900.0, 30.0], processing=[60.0])
    _completed(client, 1200.0, 45.0)

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_an_older_retain_completing_now_clears_a_stall() -> None:
    """The list is ordered by CREATION, not completion: the newest-created
    completed retain finished long ago, while an older-created one (a long
    extraction) finished just now. That fresh completion is the evidence."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[], processing=[900.0])
    _completed(client, 1000.0, 950.0)  # newest-created, completed long ago
    _completed(client, 2000.0, 5.0)  # older-created, completed just now

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_a_completion_older_than_the_window_does_not_clear_a_stall() -> None:
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[], processing=[900.0])
    _completed(client, 5000.0, 4000.0)

    out = await p.write_health()

    assert out["reason"] == "retain_operations_stalled"


@pytest.mark.asyncio
async def test_the_first_completion_clears_a_stall() -> None:
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[30.0], processing=[900.0])
    assert (await p.write_health())["reason"] == "retain_operations_stalled"

    _completed(client, 900.0, 2.0)
    out = await p.write_health(max_age_s=0)

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_unparseable_op_timestamps_are_not_read_as_a_stall() -> None:
    """No evidence of age is no evidence of a stall — fail soft to the
    existing verdict rather than reddening a healthy box."""
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 0, "pending": 1, "processing": 1}
    client.rows["shared"] = [
        {"id": "op-a", "task_type": "retain", "status": "processing", "created_at": "t1"},
        {"id": "op-b", "task_type": "retain", "status": "pending"},
    ]

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_an_unparseable_completion_stamp_is_not_read_as_a_stall() -> None:
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[], processing=[900.0])
    _completed(client, 1000.0, None)

    out = await p.write_health()

    assert out["degraded"] is False


@pytest.mark.asyncio
async def test_a_failed_completion_probe_is_not_read_as_a_stall() -> None:
    """The completed lookup raising is no data — it must not turn red."""
    client = _FakeClient()
    p = _provider(client)
    _inflight(client, pending=[], processing=[900.0])

    def fail_completed(params: dict[str, Any]) -> None:
        if params.get("status") == "completed":
            raise RuntimeError("engine hiccup")

    client.before_list = fail_completed

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


# ── auto-retry of no-chat-model dead letters (#1792) ──────────────────────


@pytest.mark.asyncio
async def test_auto_retry_noop_when_nothing_failed() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 0, "pending": 0, "processing": 0}

    assert await p.maybe_auto_retry_dead_letters() is None
    assert client.retried == []


@pytest.mark.asyncio
async def test_auto_retry_lists_within_the_engines_page_limit() -> None:
    """#3944: the engine rejects ``limit`` above 100 with a 422.

    The sweep asked for 200, the 422 was swallowed at debug level, and no
    failed write was ever requeued. The fake client enforces the engine's rule
    on every list request, so the request shape cannot drift past it again.
    """
    client = _FakeClient()
    p = _provider(client)
    client.failed_ids["shared"] = ["op-1", "op-2"]
    client.operations["shared"] = {"failed": 2, "pending": 0, "processing": 0}
    result = await p.maybe_auto_retry_dead_letters()

    assert result is not None and result["queued"] == 2
    assert sorted(client.retried) == ["op-1", "op-2"]
    assert client.list_limits and max(client.list_limits) <= 100


@pytest.mark.asyncio
async def test_auto_retry_requeues_every_failed_op_on_the_tracked_bank() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.failed_ids["shared"] = ["op-1", "op-2"]
    client.operations["shared"] = {"failed": 2, "pending": 0, "processing": 0}

    result = await p.maybe_auto_retry_dead_letters()

    assert result is not None
    assert result["banks"] == {"shared": {"queued": 2, "skipped": 0, "refused": 0, "sweep": 1}}
    assert result["queued"] == 2
    assert result["skipped"] == 0
    assert sorted(client.retried) == ["op-1", "op-2"]


@pytest.mark.asyncio
async def test_auto_retry_respects_the_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])

    client = _FakeClient()
    p = _provider(client)
    client.failed_ids["shared"] = ["op-1"]
    client.operations["shared"] = {"failed": 1, "pending": 0, "processing": 0}

    first = await p.maybe_auto_retry_dead_letters()
    assert first is not None

    client.failed_ids["shared"] = ["op-2"]
    client.operations["shared"] = {"failed": 1, "pending": 0, "processing": 0}
    fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S - 1
    assert await p.maybe_auto_retry_dead_letters() is None
    assert "op-2" not in client.retried

    fake_now[0] += 2  # past the cooldown now
    second = await p.maybe_auto_retry_dead_letters()
    assert second is not None
    assert "op-2" in client.retried


@pytest.mark.asyncio
async def test_auto_retry_stops_after_the_sweep_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pipeline that keeps failing for a DIFFERENT reason after a model
    loads must stop being auto-retried and go back to reading as FAILING —
    this budget is what makes that happen."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])

    client = _FakeClient()
    p = _provider(client)

    for i in range(hp._AUTO_RETRY_MAX_SWEEPS):
        client.failed_ids["shared"] = [f"op-{i}"]
        client.operations["shared"] = {"failed": 1, "pending": 0, "processing": 0}
        assert await p.maybe_auto_retry_dead_letters() is not None
        fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1

    client.failed_ids["shared"] = ["op-final"]
    client.operations["shared"] = {"failed": 1, "pending": 0, "processing": 0}
    assert await p.maybe_auto_retry_dead_letters() is None
    assert "op-final" not in client.retried


# ── #3945: every bank the box writes to, not the platform bank alone ─────────

SHARED, PRIVATE = "hal0:shared", "hal0:private"


def _two_bank(client: _FakeClient) -> HindsightProvider:
    return HindsightProvider(
        client=client, client_id="hermes", two_bank=True, bank=SHARED, private_bank=PRIVATE
    )


@pytest.mark.asyncio
async def test_operation_counts_cover_the_private_bank() -> None:
    """The observed case: 27 pending and 1 processing on the shared bank were
    all that status showed, with 17 pending and 3 processing on the private
    bank missing."""
    client = _FakeClient()
    p = _two_bank(client)
    client.operations[SHARED] = {"failed": 0, "pending": 27, "processing": 1}
    client.operations[PRIVATE] = {"failed": 2, "pending": 17, "processing": 3}
    client.stats[PRIVATE] = {"total_nodes": 40}

    out = await p.write_health()

    assert out["operations"] == {"failed": 2, "pending": 44, "processing": 4, "unretryable": 0}
    assert out["bank"] == SHARED
    assert out["banks"][SHARED]["operations"]["pending"] == 27
    assert out["banks"][PRIVATE]["operations"] == {
        "failed": 2,
        "pending": 17,
        "processing": 3,
        "unretryable": 0,
    }
    assert out["reason"] == "ok" and out["degraded"] is False


@pytest.mark.asyncio
async def test_a_stall_on_the_private_bank_degrades_writes() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    client.operations[SHARED] = {"failed": 0, "pending": 0, "processing": 0}
    client.rows[PRIVATE] = [_row("stuck", 900.0, status="processing")]
    client.operations[PRIVATE] = {"failed": 0, "pending": 0, "processing": 1}

    out = await p.write_health()

    assert out["degraded"] is True
    assert out["reason"] == "retain_operations_stalled"
    assert f"bank {PRIVATE}" in out["last_error"]
    assert out["banks"][PRIVATE]["reason"] == "retain_operations_stalled"
    assert out["banks"][SHARED] == {
        "degraded": False,
        "reason": "ok",
        "last_error": None,
        "operations": {"failed": 0, "pending": 0, "processing": 0, "unretryable": 0},
        "fact_count": None,
    }


@pytest.mark.asyncio
async def test_failures_growing_on_the_private_bank_degrade_writes() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    client.stats[PRIVATE] = {"total_nodes": 9}
    client.operations[PRIVATE] = {"failed": 1, "pending": 0, "processing": 0}
    assert (await p.write_health())["degraded"] is False
    client.operations[PRIVATE] = {"failed": 4, "pending": 0, "processing": 0}

    out = await p.write_health(max_age_s=0)

    assert out["degraded"] is True
    assert out["reason"] == "retain_operations_failing"
    assert f"3 retain operation(s) failed on bank {PRIVATE}" in out["last_error"]


@pytest.mark.asyncio
async def test_no_write_ever_landed_is_seen_on_the_private_bank() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    client.stats[SHARED] = {"total_nodes": 12}
    client.operations[PRIVATE] = {"failed": 5, "pending": 0, "processing": 0}

    out = await p.write_health()

    assert out["reason"] == "no_write_ever_landed"
    assert out["banks"][PRIVATE]["reason"] == "no_write_ever_landed"
    assert out["banks"][SHARED]["reason"] == "ok"


@pytest.mark.asyncio
async def test_one_bank_that_cannot_be_sampled_is_unknown_on_its_own() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    real = client.request_json

    async def private_is_down(method: str, path: str, **kw: Any) -> Any:
        if f"/banks/{PRIVATE}/" in path:
            raise RuntimeError("503")
        return await real(method, path, **kw)

    client.request_json = private_is_down  # type: ignore[method-assign]
    client.operations[SHARED] = {"failed": 0, "pending": 3, "processing": 0}

    out = await p.write_health()

    # "ok" means every bank the box writes to answered.
    assert out["reason"] == "unknown" and out["degraded"] is False
    assert out["operations"] == {"failed": 0, "pending": 3, "processing": 0, "unretryable": 0}
    assert out["banks"][PRIVATE]["reason"] == "unknown"
    assert out["banks"][PRIVATE]["operations"] is None


@pytest.mark.asyncio
async def test_the_cached_verdict_cannot_be_changed_by_a_caller() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    first = await p.write_health()
    first["banks"][PRIVATE]["operations"]["pending"] = 99
    assert (await p.write_health())["banks"][PRIVATE]["operations"]["pending"] == 0


@pytest.mark.asyncio
async def test_auto_retry_requeues_failed_ops_on_the_private_bank() -> None:
    """Failed retains on the private bank were never listed, so never
    requeued: on a box with Hermes that is the main write path."""
    client = _FakeClient()
    p = _two_bank(client)
    client.failed_ids[PRIVATE] = ["priv-1", "priv-2"]
    client.failed_ids[SHARED] = ["shared-1"]
    client.operations[PRIVATE] = {"failed": 2, "pending": 0, "processing": 0}
    client.operations[SHARED] = {"failed": 1, "pending": 0, "processing": 0}
    client.stats[PRIVATE] = client.stats[SHARED] = {"total_nodes": 3}

    result = await p.maybe_auto_retry_dead_letters()

    assert result is not None and result["queued"] == 3
    assert result["banks"][PRIVATE] == {"queued": 2, "skipped": 0, "refused": 0, "sweep": 1}
    assert sorted(client.retried) == ["priv-1", "priv-2", "shared-1"]


@pytest.mark.asyncio
async def test_each_bank_has_its_own_sweep_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _two_bank(client)
    client.stats[PRIVATE] = client.stats[SHARED] = {"total_nodes": 3}
    for i in range(hp._AUTO_RETRY_MAX_SWEEPS + 1):
        client.failed_ids[SHARED] = [f"s-{i}"]
        client.operations[SHARED] = {"failed": 1, "pending": 0, "processing": 0}
        await p.maybe_auto_retry_dead_letters()
        fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1
    assert f"s-{hp._AUTO_RETRY_MAX_SWEEPS}" not in client.retried  # shared's budget is spent

    client.failed_ids[PRIVATE] = ["priv-1"]
    client.operations[PRIVATE] = {"failed": 1, "pending": 0, "processing": 0}
    result = await p.maybe_auto_retry_dead_letters()
    assert result is not None and "priv-1" in client.retried


# ── #3949: failed operations the engine will not retry ──────────────────────


def _parents(client: _FakeClient, bank: str, n: int, *extra: str) -> list[str]:
    """``n`` failed batch_retain parents the engine refuses, newest first, with
    ``extra`` retryable ids behind them."""
    parents = [f"parent-{i}" for i in range(n)]
    client.refuses |= set(parents)
    client.failed_ids[bank] = [*parents, *extra]
    client.operations[bank] = {"failed": n + len(extra), "pending": 0, "processing": 0}
    client.stats[bank] = {"total_nodes": 50}
    return parents


@pytest.mark.asyncio
async def test_refused_operations_are_reported_apart_from_failed_writes() -> None:
    client = _FakeClient()
    p = _provider(client)
    _parents(client, "shared", 70, "op-a", "op-b")

    result = await p.maybe_auto_retry_dead_letters()

    assert result is not None
    assert (result["queued"], result["refused"], result["skipped"]) == (2, 70, 0)
    client.operations["shared"]["failed"] = 70  # the two requeued ones left the list
    out = await p.write_health(max_age_s=0)
    assert out["operations"] == {"failed": 0, "pending": 0, "processing": 0, "unretryable": 70}
    assert out["degraded"] is False


@pytest.mark.asyncio
async def test_refused_operations_are_asked_once_and_cost_no_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The observed case: 70 batch_retain parents were refused on every sweep
    and used up the five-sweep budget, so a later failure that could be
    retried waited for a restart."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)
    parents = _parents(client, "shared", 70)

    for _ in range(hp._AUTO_RETRY_MAX_SWEEPS + 3):
        await p.maybe_auto_retry_dead_letters()
        fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1

    assert sorted(client.retry_requests) == sorted(parents)  # each asked exactly once
    assert p._auto_retry["shared"].sweeps == 0
    lists_so_far = len(client.list_limits)

    # Nothing changed: no list request beyond the three status counts.
    await p.maybe_auto_retry_dead_letters()
    assert len(client.list_limits) == lists_so_far + 3

    # A real failure arrives much later and is still retried.
    client.failed_ids["shared"].insert(0, "op-late")
    client.operations["shared"]["failed"] = 71
    fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1
    result = await p.maybe_auto_retry_dead_letters()
    assert result is not None and result["queued"] == 1
    assert client.retried == ["op-late"]


@pytest.mark.asyncio
async def test_a_retryable_operation_behind_a_page_of_refused_ones_is_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)
    _parents(client, "shared", 130, "op-old")

    first = await p.maybe_auto_retry_dead_letters()
    assert first is not None and first["refused"] == 100 and first["queued"] == 0
    fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1
    second = await p.maybe_auto_retry_dead_letters()

    assert second is not None and second["queued"] == 1
    assert client.retried == ["op-old"]
    assert max(client.list_limits) <= 100


@pytest.mark.asyncio
async def test_a_refused_record_that_was_deleted_is_no_longer_counted() -> None:
    client = _FakeClient()
    p = _provider(client)
    _parents(client, "shared", 3)
    await p.maybe_auto_retry_dead_letters()
    assert (await p.write_health(max_age_s=0))["operations"]["unretryable"] == 3

    client.failed_ids["shared"] = []
    client.operations["shared"]["failed"] = 0
    out = await p.write_health(max_age_s=0)
    assert out["operations"] == {"failed": 0, "pending": 0, "processing": 0, "unretryable": 0}


@pytest.mark.asyncio
async def test_a_retry_the_engine_fails_for_another_reason_still_costs_a_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a 409 is "nothing to retry". An engine erroring on retries is the
    broken pipeline the budget exists for."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)
    client.failed_ids["shared"] = ["op-1"]
    client.operations["shared"] = {"failed": 1, "pending": 0, "processing": 0}
    client.stats["shared"] = {"total_nodes": 5}
    real = client.request_json

    async def retry_errors(method: str, path: str, **kw: Any) -> Any:
        if method == "POST":
            client.retry_requests.append(path)
            raise httpx.HTTPStatusError(
                "500",
                request=httpx.Request("POST", "http://engine.test" + path),
                response=httpx.Response(500, text="boom"),
            )
        return await real(method, path, **kw)

    client.request_json = retry_errors  # type: ignore[method-assign]
    for _ in range(hp._AUTO_RETRY_MAX_SWEEPS + 4):
        await p.maybe_auto_retry_dead_letters()
        fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1

    assert len(client.retry_requests) == hp._AUTO_RETRY_MAX_SWEEPS
    assert (await p.write_health(max_age_s=0))["operations"]["unretryable"] == 0


# ── #2404: a static failed backlog on a store that never landed a write ─────
#
# After a restart the in-memory ``failed`` delta is gone, so a bank holding a
# static failed backlog, zero facts and nothing in flight read "ok". The
# verdict needs the three-way guard: failed > 0, facts == 0, and no retain
# ever completed. A fresh install (failed == 0) must stay neutral.


@pytest.mark.asyncio
async def test_static_failed_backlog_with_no_facts_reads_no_write_ever_landed() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 7, "pending": 0, "processing": 0}
    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 0}

    out = await p.write_health()

    assert out["degraded"] is True
    assert out["reason"] == "no_write_ever_landed"
    assert out["fact_count"] == 0
    assert out["operations"]["failed"] == 7


@pytest.mark.asyncio
async def test_fresh_install_with_no_failures_stays_ok() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 0, "pending": 0, "processing": 0}
    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 0}

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_failed_backlog_with_stored_facts_stays_ok() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 7, "pending": 0, "processing": 0}
    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 120}

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_failed_backlog_with_a_completed_retain_stays_ok() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 7, "pending": 0, "processing": 0}
    client.stats["shared"] = {"bank_id": "shared", "total_nodes": 0}
    _completed(client, 5000.0, 4000.0)

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


@pytest.mark.asyncio
async def test_unreadable_bank_stats_is_not_read_as_no_write_ever_landed() -> None:
    client = _FakeClient()
    p = _provider(client)
    client.operations["shared"] = {"failed": 7, "pending": 0, "processing": 0}
    client.stats_error = RuntimeError("stats down")

    out = await p.write_health()

    assert out["degraded"] is False
    assert out["reason"] == "ok"


# ── the retry sweep's bounds (review of #3945/#3949) ─────────────────────────


def _gate(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """A write gate the test can set: ``gate[0] = True`` pauses writes."""
    import hal0.memory.hindsight_provider as hp

    gate = [False]
    monkeypatch.setattr(hp, "read_gate", lambda: {"reason": "test"} if gate[0] else None)
    return gate


def _many_failed(client: _FakeClient, bank: str, n: int) -> list[str]:
    ids = [f"op-{i:03d}" for i in range(n)]
    client.failed_ids[bank] = list(ids)  # the fake removes what is retried
    client.operations[bank] = {"failed": n, "pending": 0, "processing": 0}
    client.stats[bank] = {"total_nodes": 5}
    return ids


@pytest.mark.asyncio
async def test_the_gate_is_read_again_before_every_requeue(monkeypatch: pytest.MonkeyPatch) -> None:
    """An embedder switch or a fold-in can set the gate in the middle of a
    sweep. Clear at the start, set after the first POST: no second POST."""
    gate = _gate(monkeypatch)
    client = _FakeClient()
    p = _provider(client)
    ids = _many_failed(client, "shared", 40)
    client.on_retry = lambda _op: gate.__setitem__(0, True)

    result = await p.maybe_auto_retry_dead_letters()

    assert client.retry_requests == [ids[0]]
    assert result is not None and result["queued"] == 1
    assert result["banks"]["shared"]["interrupted"] == 1
    # It requeued one, so it is charged one sweep; the 39 it did not get to
    # are held against nothing.
    assert p._auto_retry["shared"].sweeps == 1


@pytest.mark.asyncio
async def test_a_sweep_stopped_before_it_queued_anything_costs_no_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = _gate(monkeypatch)
    client = _FakeClient()
    p = _provider(client)
    _many_failed(client, "shared", 5)
    real = client.request_json

    async def gate_after_listing(method: str, path: str, **kw: Any) -> Any:
        out = await real(method, path, **kw)
        if (
            method == "GET"
            and "status" in (kw.get("params") or {})
            and kw["params"].get("limit", 1) > 1
        ):
            gate[0] = True
        return out

    client.request_json = gate_after_listing  # type: ignore[method-assign]
    result = await p.maybe_auto_retry_dead_letters()

    assert client.retry_requests == []
    assert result is not None and result["banks"]["shared"]["interrupted"] == 1
    assert p._auto_retry["shared"].sweeps == 0


@pytest.mark.asyncio
async def test_a_set_gate_stops_the_pass_over_the_banks(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _gate(monkeypatch)
    client = _FakeClient()
    p = _two_bank(client)
    _many_failed(client, SHARED, 3)
    _many_failed(client, PRIVATE, 3)
    client.on_retry = lambda _op: gate.__setitem__(0, True)
    await p.maybe_auto_retry_dead_letters()
    assert len(client.retry_requests) == 1  # nothing on the second bank either


@pytest.mark.asyncio
async def test_a_409_that_says_the_operation_moved_on_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Listed as failed, then a worker or a retry by hand moved it to
    pending before our POST: 409 "cannot be retried: status is". That is
    not "nothing to retry". If it fails again it is retried on a later sweep."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)
    _many_failed(client, "shared", 1)
    client.moved = {"op-000"}

    first = await p.maybe_auto_retry_dead_letters()
    assert first is not None and (first["queued"], first["refused"], first["skipped"]) == (0, 0, 0)
    assert p._auto_retry["shared"].refused == set()
    assert p._auto_retry["shared"].sweeps == 0  # no budget charged
    assert (await p.write_health(max_age_s=0))["operations"]["unretryable"] == 0

    # It failed again later, and the engine will take the retry this time.
    client.moved = set()
    fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1
    second = await p.maybe_auto_retry_dead_letters()
    assert second is not None and second["queued"] == 1
    assert client.retried == ["op-000"]


@pytest.mark.asyncio
async def test_a_409_with_a_body_that_says_neither_is_remembered_as_nothing_and_charged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 the code does not recognise is not trusted to be permanent, and
    not trusted to be harmless either: it is not remembered, and it costs a
    sweep, so a permanent one cannot be asked for a hundred times a minute."""
    import hal0.memory.hindsight_provider as hp

    fake_now = [1000.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: fake_now[0])
    client = _FakeClient()
    p = _provider(client)
    _many_failed(client, "shared", 2)
    real = client.request_json

    async def odd(method: str, path: str, **kw: Any) -> Any:
        if method == "POST":
            client.retry_requests.append(path)
            raise httpx.HTTPStatusError(
                "409",
                request=httpx.Request("POST", "http://engine.test" + path),
                response=httpx.Response(409, text="conflict"),
            )
        return await real(method, path, **kw)

    client.request_json = odd  # type: ignore[method-assign]
    for _ in range(hp._AUTO_RETRY_MAX_SWEEPS + 3):
        await p.maybe_auto_retry_dead_letters()
        fake_now[0] += hp._AUTO_RETRY_COOLDOWN_S + 1
    assert p._auto_retry["shared"].refused == set()
    assert len(client.retry_requests) == 2 * hp._AUTO_RETRY_MAX_SWEEPS


@pytest.mark.asyncio
async def test_a_connection_failure_mid_sweep_stops_it_and_costs_no_budget() -> None:
    client = _FakeClient()
    p = _two_bank(client)
    _many_failed(client, SHARED, 3)
    _many_failed(client, PRIVATE, 3)
    real = client.request_json

    async def away(method: str, path: str, **kw: Any) -> Any:
        if method == "POST":
            client.retry_requests.append(path)
            raise httpx.ConnectError("refused")
        return await real(method, path, **kw)

    client.request_json = away  # type: ignore[method-assign]
    result = await p.maybe_auto_retry_dead_letters()

    assert len(client.retry_requests) == 1
    assert result is not None and result["banks"][SHARED]["interrupted"] == 1
    assert PRIVATE not in result["banks"]
    assert p._auto_retry[SHARED].sweeps == 0


@pytest.mark.asyncio
async def test_a_listing_that_cannot_reach_the_engine_costs_no_budget_but_an_error_does() -> None:
    client = _FakeClient()
    p = _provider(client)
    _many_failed(client, "shared", 2)
    real = client.request_json

    async def listing_fails(method: str, path: str, **kw: Any) -> Any:
        params = kw.get("params") or {}
        if method == "GET" and params.get("status") == "failed" and params.get("limit", 1) > 1:
            raise failure
        return await real(method, path, **kw)

    client.request_json = listing_fails  # type: ignore[method-assign]
    failure: Exception = httpx.ConnectTimeout("slow")
    await p.maybe_auto_retry_dead_letters()
    assert p._auto_retry["shared"].sweeps == 0

    p._auto_retry["shared"].last_at = None
    failure = httpx.HTTPStatusError(
        "500",
        request=httpx.Request("GET", "http://engine.test/x"),
        response=httpx.Response(500, text="boom"),
    )
    await p.maybe_auto_retry_dead_letters()
    assert p._auto_retry["shared"].sweeps == 1


@pytest.mark.asyncio
async def test_every_engine_call_of_a_sweep_has_a_short_timeout() -> None:
    import hal0.memory.hindsight_provider as hp

    client = _FakeClient()
    p = _provider(client)
    _many_failed(client, "shared", 2)
    await p.maybe_auto_retry_dead_letters()
    sweep = [t for t in client.timeouts if t[0] == "POST" or "operations" in t[1]]
    assert sweep and all(t[2] == hp._AUTO_RETRY_CALL_TIMEOUT_S for t in sweep)
    assert any(t[0] == "POST" for t in sweep)
    assert hp._AUTO_RETRY_CALL_TIMEOUT_S <= 15


@pytest.mark.asyncio
async def test_a_sweep_stops_at_its_time_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import hal0.memory.hindsight_provider as hp

    client = _FakeClient()
    p = _two_bank(client)
    _many_failed(client, SHARED, 5)
    _many_failed(client, PRIVATE, 5)
    monkeypatch.setattr(hp, "_AUTO_RETRY_SWEEP_BUDGET_S", -1.0)
    result = await p.maybe_auto_retry_dead_letters()
    assert client.retry_requests == []
    assert result is not None and result["banks"][SHARED]["interrupted"] == 1
    assert PRIVATE not in result["banks"]
    assert p._auto_retry[SHARED].sweeps == 0


@pytest.mark.asyncio
async def test_no_write_ever_landed_uses_the_count_the_status_rows_show() -> None:
    import hal0.memory.hindsight_provider as hp

    """Three failed records, all of them ones the engine refuses to retry,
    zero facts: nothing failed that a retry could mend, and the line says
    ``failed=0``. The verdict must not read FAILING over it."""
    client = _FakeClient()
    p = _provider(client)
    _parents(client, "shared", 3)
    client.stats["shared"] = {"total_nodes": 0}
    await p.maybe_auto_retry_dead_letters()

    out = await p.write_health(max_age_s=0)

    assert out["operations"]["failed"] == 0 and out["operations"]["unretryable"] == 3
    assert out["reason"] == "ok" and out["degraded"] is False

    # A box that already knows three refused records, with one real failure
    # beside them and no history of the counter moving (as after a restart
    # that kept the process): the message counts that one only.
    cold_client = _FakeClient()
    cold = _provider_cold(cold_client)
    cold._auto_retry["shared"] = hp._BankRetry(refused={"parent-0", "parent-1", "parent-2"})
    cold_client.operations["shared"] = {"failed": 4, "pending": 0, "processing": 0}
    cold_client.stats["shared"] = {"total_nodes": 0}
    out = await cold.write_health(max_age_s=0)
    assert out["reason"] == "no_write_ever_landed"
    assert "1 failed, 0 facts" in out["last_error"]
    assert out["operations"]["failed"] == 1 and out["operations"]["unretryable"] == 3


def _provider_cold(client: _FakeClient) -> HindsightProvider:
    """A provider that has not yet sampled: no failed-counter history, so only
    the no-write-ever-landed check can speak (as after a restart)."""
    return HindsightProvider(client=client, client_id="hermes", unified_bank=True)
