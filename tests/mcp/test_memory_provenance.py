"""Memory client provenance annotates writes without setting a session id."""

from __future__ import annotations

import pytest

from hal0.mcp import memory
from tests.api.test_memory_extraction_ctx_preflight import StubHindsightWrapper


@pytest.mark.asyncio
async def test_memory_add_tags_user_and_chat_from_provenance() -> None:
    w = StubHindsightWrapper()
    await memory._memory_add(
        w,
        {"text": "x"},
        client_id="client",
        private=False,
        provenance={"user": "alexander-smith", "chat_id": "abc-123"},
    )
    call = w.add_calls[0]
    assert "user:alexander-smith" in call["tags"]
    assert call["metadata"]["chat_id"] == "abc-123"
    assert "session_id" not in call["metadata"]


@pytest.mark.asyncio
async def test_memory_add_caller_chat_id_wins() -> None:
    w = StubHindsightWrapper()
    await memory._memory_add(
        w,
        {"text": "x", "metadata": {"chat_id": "mine"}},
        client_id="client",
        private=False,
        provenance={"chat_id": "abc"},
    )
    assert w.add_calls[0]["metadata"]["chat_id"] == "mine"


@pytest.mark.asyncio
async def test_provenance_never_sets_a_session_id() -> None:
    """A session id becomes the document id in the provider, collapsing a chat into one note."""
    w = StubHindsightWrapper()
    await memory._memory_add(
        w, {"text": "x"}, client_id="client", private=False, provenance={"chat_id": "abc"}
    )
    assert "session_id" not in w.add_calls[0]["metadata"]
    assert w.add_calls[0]["document_id"] is None


@pytest.mark.asyncio
async def test_memory_add_without_provenance_is_unchanged() -> None:
    w = StubHindsightWrapper()
    await memory._memory_add(w, {"text": "x"}, client_id="a", private=False)
    assert not any(t.startswith("user:") for t in w.add_calls[0]["tags"])
    assert "chat_id" not in w.add_calls[0]["metadata"]


@pytest.mark.asyncio
async def test_dispatcher_threads_the_resolver_into_memory_add() -> None:
    w = StubHindsightWrapper()
    dispatch = memory.make_dispatcher(
        w,
        client_id_resolver=lambda: "client",
        provenance_resolver=lambda: {"user": "bob", "chat_id": "s1"},
    )
    out = await dispatch("memory_add", {"text": "x"})
    assert out["status"] == "ok"
    assert "user:bob" in w.add_calls[0]["tags"]
