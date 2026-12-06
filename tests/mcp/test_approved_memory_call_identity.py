"""#4325: an approved memory call runs as the caller who queued it.

The approver's request must never decide the identity or privacy the call
acts under; the values captured at queue time are replayed.
"""

from __future__ import annotations

from typing import Any

import pytest

from hal0.api.mcp_mount import client_id_resolver, private_resolver
from hal0.mcp import admin
from hal0.mcp.approval_queue import ApprovalQueue
from hal0.memory.namespace import MemoryNamespaceError, namespace_label, replay_caller


@pytest.fixture
def queue() -> ApprovalQueue:
    return ApprovalQueue()


def _recorder(seen: list[tuple[str, bool]]) -> Any:
    async def _dispatch(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        seen.append((client_id_resolver(), private_resolver()))
        return {"status": "ok"}

    return _dispatch


async def _queue_call(
    queue: ApprovalQueue, dispatcher: Any, *, identity: str | None, private: bool
) -> dict[str, Any]:
    return await admin.dispatch(
        tool="memory_mental_model_delete",
        args={"id": "mm-1"},
        client_id="agent",
        bearer="t",
        base_url="http://t",
        approval_queue=queue,
        memory_dispatcher=dispatcher,
        memory_identity=identity,
        memory_private=private,
    )


@pytest.mark.asyncio
async def test_approved_call_replays_captured_identity_and_private(queue: ApprovalQueue) -> None:
    seen: list[tuple[str, bool]] = []
    queued = await _queue_call(queue, _recorder(seen), identity="hermes-a", private=True)
    entry = queue.get(queued["approval_id"])
    assert entry is not None
    assert entry.as_dict()["namespace"] == "private:hermes-a"
    # Approve from a context that has no request: the resolvers would say
    # anonymous / not private without the replay.
    await queue.approve(queued["approval_id"])
    assert seen == [("hermes-a", True)]
    assert (client_id_resolver(), private_resolver()) == ("anonymous", False)


@pytest.mark.asyncio
async def test_shared_caller_is_shown_and_replayed_as_shared(queue: ApprovalQueue) -> None:
    seen: list[tuple[str, bool]] = []
    queued = await _queue_call(queue, _recorder(seen), identity="hermes-a", private=False)
    assert queue.get(queued["approval_id"]).as_dict()["namespace"] == "shared"  # type: ignore[union-attr]
    await queue.approve(queued["approval_id"])
    assert seen == [("hermes-a", False)]


@pytest.mark.asyncio
async def test_record_without_captured_values_runs_as_today_and_reads_unknown(
    queue: ApprovalQueue,
) -> None:
    seen: list[tuple[str, bool]] = []
    queued = await _queue_call(queue, _recorder(seen), identity=None, private=False)
    assert queue.get(queued["approval_id"]).as_dict()["namespace"] == "unknown"  # type: ignore[union-attr]
    await queue.approve(queued["approval_id"])
    assert seen == [("anonymous", False)]


@pytest.mark.asyncio
async def test_same_call_from_two_namespaces_is_two_approvals(queue: ApprovalQueue) -> None:
    a = await _queue_call(queue, _recorder([]), identity="hermes-a", private=True)
    b = await _queue_call(queue, _recorder([]), identity="hermes-b", private=True)
    assert a["approval_id"] != b["approval_id"]


@pytest.mark.asyncio
async def test_same_shared_call_from_two_callers_is_two_approvals(queue: ApprovalQueue) -> None:
    # Both act in ``shared`` by name, but some memory tools also reach the
    # caller's own private records, so each caller keeps its own approval.
    a = await _queue_call(queue, _recorder([]), identity="hermes-a", private=False)
    b = await _queue_call(queue, _recorder([]), identity="hermes-b", private=False)
    assert a["approval_id"] != b["approval_id"]


@pytest.mark.asyncio
async def test_same_call_from_the_same_caller_still_merges(queue: ApprovalQueue) -> None:
    a = await _queue_call(queue, _recorder([]), identity="hermes-a", private=False)
    b = await _queue_call(queue, _recorder([]), identity="hermes-a", private=False)
    assert a["approval_id"] == b["approval_id"]


@pytest.mark.asyncio
async def test_replay_resets_after_the_call_even_when_it_raises() -> None:
    with pytest.raises(RuntimeError), replay_caller("hermes-a", True):
        assert client_id_resolver() == "hermes-a"
        raise RuntimeError("boom")
    assert (client_id_resolver(), private_resolver()) == ("anonymous", False)


def test_replay_refuses_an_identity_the_resolver_would_refuse() -> None:
    for bad in ("../x", "a b", "x" * 65, ""):
        with pytest.raises(MemoryNamespaceError), replay_caller(bad, True):
            pass


def test_namespace_label() -> None:
    assert namespace_label("a", True) == "private:a"
    assert namespace_label("a", False) == "shared"
    assert namespace_label("anonymous", True) == "shared"
    assert namespace_label(None, None) == "unknown"
