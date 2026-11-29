"""Unit tests for :mod:`hal0.mcp.memory` schema + dispatcher.

Covers each tool's arg validation and return shape per ADR-0005 §2,
plus the ``--private`` toggle namespace promotion rule from §3 and
the server-injected ``source`` rule from §5.

The :class:`_FakeWrapper` stands in for the Memory-engine team's
``CogneeWrapper``. Its method signatures match the contract baked
into :mod:`hal0.mcp.memory`'s docstring.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from hal0.mcp import memory
from hal0.memory.hindsight_provider import HindsightProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError])
async def test_add_engine_unavailable(failure: type[httpx.RequestError]) -> None:
    engine = AsyncMock()
    engine.retain.side_effect = failure("engine unavailable")
    provider = HindsightProvider(client=engine)
    dispatcher = memory.make_dispatcher(provider)
    out = await dispatcher("memory_add", {"text": "note"})
    assert out == {
        "status": "error",
        "error": {
            "code": "memory.engine_unavailable",
            "detail": "Memory engine unavailable; retry shortly.",
            "details": {"retry_after_s": 5},
        },
    }
    assert provider.write_degraded is True


class _FakeWrapper:
    def __init__(self) -> None:
        self.add_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []
        self._counter = 0

    async def add(
        self,
        *,
        text: str,
        dataset: str,
        tags: list[str],
        source: str,
        metadata: dict[str, Any],
        client_id: str | None = None,
        document_id: str | None = None,
        entities: list[dict[str, Any]] | None = None,
        observation_scopes: Any = None,
        strategy: str | None = None,
        update_mode: str | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        self.add_calls.append(
            {
                "text": text,
                "dataset": dataset,
                "tags": tags,
                "source": source,
                "metadata": metadata,
                "client_id": client_id,
                "document_id": document_id,
                "entities": entities,
                "observation_scopes": observation_scopes,
                "strategy": strategy,
                "update_mode": update_mode,
                "sync": sync,
            }
        )
        self._counter += 1
        return {"id": document_id or f"id-{self._counter}", "timestamp": "2026-05-22T00:00:00Z"}

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.search_calls.append(kwargs)
        return [{"id": "id-1", "text": "hi", "score": 0.9}]

    async def list_items(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls.append(kwargs)
        return {"items": [{"id": "id-1"}], "next_cursor": None}

    async def delete(
        self,
        *,
        ids: list[str],
        client_id: str | None = None,
        dataset: str | list[str] | None = None,
    ) -> dict[str, Any]:
        self.delete_calls.append({"ids": ids, "client_id": client_id, "dataset": dataset})
        return {"deleted": len(ids)}


@pytest.fixture
def wrapper() -> _FakeWrapper:
    return _FakeWrapper()


@pytest.fixture
def dispatcher(wrapper: _FakeWrapper):
    return memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
    )


@pytest.mark.asyncio
async def test_memory_add_happy_path(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_add", {"text": "hello world"})
    assert out["status"] == "ok"
    assert out["id"] == "id-1"
    assert out["timestamp"] == "2026-05-22T00:00:00Z"
    call = wrapper.add_calls[0]
    assert call["text"] == "hello world"
    assert call["dataset"] == "shared"  # ADR-0005 §3 default
    assert call["source"] == "pi-coder"  # server-injected per §5
    assert call["tags"] == []
    assert call["metadata"] == {}


@pytest.mark.asyncio
async def test_memory_add_rejects_caller_supplied_source(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    """Per ADR-0005 §5, source is server-injected and clients cannot lie."""
    out = await dispatcher("memory_add", {"text": "x", "source": "fake-agent"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"


@pytest.mark.asyncio
async def test_memory_add_private_namespace_promotion(wrapper: _FakeWrapper) -> None:
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: True,
    )
    await disp("memory_add", {"text": "secret"})
    assert wrapper.add_calls[0]["dataset"] == "private:pi-coder"


@pytest.mark.asyncio
async def test_memory_add_requires_text(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_add", {})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"


@pytest.mark.asyncio
async def test_memory_add_empty_text_rejected(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_add", {"text": "   "})
    assert out["status"] == "error"


@pytest.mark.asyncio
async def test_memory_search_returns_results_list(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_search", {"query": "cats"})
    assert out["status"] == "ok"
    assert out["results"] == [{"id": "id-1", "text": "hi", "score": 0.9}]
    call = wrapper.search_calls[0]
    # Default limit is 10 per ADR-0005 §2.
    assert call["limit"] == 10
    # Non-private mode reads ``shared`` only.
    assert call["dataset"] == "shared"


@pytest.mark.asyncio
async def test_memory_search_private_mode_reads_both_datasets(
    wrapper: _FakeWrapper,
) -> None:
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: True,
    )
    await disp("memory_search", {"query": "cats"})
    assert wrapper.search_calls[0]["dataset"] == ["shared", "private:pi-coder"]


@pytest.mark.asyncio
async def test_memory_search_accepts_dataset_list(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    """Known-namespace list entries (ADR 0005 closed table) pass through."""
    await dispatcher("memory_search", {"query": "x", "dataset": ["shared", "private:pi-coder"]})
    assert wrapper.search_calls[0]["dataset"] == ["shared", "private:pi-coder"]


@pytest.mark.asyncio
async def test_memory_search_dataset_list_filters_foreign_namespace(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    """Diagnosis #8: a ``dataset`` list containing a foreign/unrecognized
    namespace must be filtered (fail-open-empty), not forwarded verbatim
    to the engine — matching the REST resolver (resolve_read_datasets)."""
    await dispatcher(
        "memory_search",
        {"query": "x", "dataset": ["shared", "junk-bank", "private:someone-else"]},
    )
    assert wrapper.search_calls[0]["dataset"] == ["shared"]


@pytest.mark.asyncio
async def test_memory_search_limit_bounds(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_search", {"query": "x", "limit": 0})
    assert out["status"] == "error"
    out = await dispatcher("memory_search", {"query": "x", "limit": 999})
    assert out["status"] == "error"


@pytest.mark.asyncio
async def test_memory_list_uses_shared_default(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_list", {})
    assert out["status"] == "ok"
    assert wrapper.list_calls[0]["dataset"] == "shared"
    assert wrapper.list_calls[0]["limit"] == 50


@pytest.mark.asyncio
async def test_memory_delete_returns_count(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    out = await dispatcher("memory_delete", {"ids": ["a", "b", "c"]})
    assert out["status"] == "ok"
    assert out["deleted"] == 3


@pytest.mark.asyncio
async def test_memory_delete_requires_non_empty_list(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher("memory_delete", {"ids": []})
    assert out["status"] == "error"
    out = await dispatcher("memory_delete", {})
    assert out["status"] == "error"


@pytest.mark.asyncio
async def test_unknown_tool_returns_typed_error(dispatcher: Any) -> None:
    out = await dispatcher("memory_telepathy", {"q": "x"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.unknown_memory_tool"


@pytest.mark.asyncio
async def test_tags_normalised_from_csv(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    await dispatcher("memory_add", {"text": "x", "tags": "a, b, c"})
    assert wrapper.add_calls[0]["tags"] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_private_without_client_id_errors(wrapper: _FakeWrapper) -> None:
    """Promoting to private:<client_id> requires an actual client_id."""
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: None,
        private_resolver=lambda: True,
    )
    out = await disp("memory_add", {"text": "x"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"


@pytest.mark.asyncio
async def test_standalone_server_tools_carry_annotations(wrapper: _FakeWrapper) -> None:
    """The standalone /mcp/memory server must surface MCP hints —
    matching what the admin server reports for the same tool names."""
    server = memory.build_server(wrapper=wrapper)
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}
    for tool_name in ("memory_add", "memory_search", "memory_list", "memory_delete"):
        ann = by_name[tool_name].annotations
        assert ann is not None, f"{tool_name}: annotations missing"
        assert ann.readOnlyHint is not None
        assert ann.destructiveHint is not None
        assert ann.idempotentHint is not None
        assert ann.openWorldHint is not None
    # memory_delete is the destructive one.
    assert by_name["memory_delete"].annotations.destructiveHint is True
    # memory_search + memory_list are reads.
    assert by_name["memory_search"].annotations.readOnlyHint is True
    assert by_name["memory_list"].annotations.readOnlyHint is True


# ── PR: MCP hardening (typed schemas, document_id, delete dataset, scrub) ───


@pytest.mark.asyncio
async def test_memory_add_document_id_passthrough(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    """A caller-supplied document_id reaches the wrapper (conversation upsert)."""
    out = await dispatcher("memory_add", {"text": "turn 2", "document_id": "conv-abc_1"})
    assert out["status"] == "ok"
    assert out["id"] == "conv-abc_1"
    assert wrapper.add_calls[0]["document_id"] == "conv-abc_1"


@pytest.mark.asyncio
async def test_memory_add_document_id_grammar_enforced(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    """document_id becomes an engine URL path segment — bad grammar is a schema error."""
    out = await dispatcher("memory_add", {"text": "x", "document_id": "../../etc/passwd"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"
    assert not wrapper.add_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("document_id", ["conv-abc_1\n", "private:alice:notes\n", "conv\t"])
async def test_memory_add_refuses_a_document_id_with_a_newline_or_control_character(
    wrapper: _FakeWrapper, dispatcher: Any, document_id: str
) -> None:
    """#4158: ``conv-abc_1\\n`` used to pass the grammar and reach the engine."""
    out = await dispatcher("memory_add", {"text": "x", "document_id": document_id})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"
    assert not wrapper.add_calls


@pytest.mark.asyncio
async def test_memory_add_surfaces_async_operation_id(dispatcher_factory: Any = None) -> None:
    """Engines that ingest asynchronously return operation_id — it must
    survive to the caller so ingestion can be polled."""

    class _AsyncEngineWrapper(_FakeWrapper):
        async def add(self, **kwargs: Any) -> dict[str, Any]:
            self.add_calls.append(kwargs)
            return {"id": "doc-1", "timestamp": "t", "operation_id": "op-42"}

    wrapper = _AsyncEngineWrapper()
    disp = memory.make_dispatcher(wrapper, client_id_resolver=lambda: "a", private_resolver=None)
    out = await disp("memory_add", {"text": "x"})
    assert out["status"] == "ok"
    assert out["operation_id"] == "op-42"


@pytest.mark.asyncio
async def test_memory_delete_dataset_directs_sweep(wrapper: _FakeWrapper, dispatcher: Any) -> None:
    """An explicit dataset directs the engine's bank sweep (ADR 0005:
    ``shared`` or the caller's own private namespace)."""
    out = await dispatcher("memory_delete", {"ids": ["d1"], "dataset": "shared"})
    assert out["status"] == "ok"
    assert wrapper.delete_calls[0]["dataset"] == "shared"


@pytest.mark.asyncio
async def test_memory_delete_dataset_list_filters_foreign_namespace(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    """Diagnosis #8: same closed-namespace filtering as memory_search/
    memory_recall applies to memory_delete's dataset list."""
    out = await dispatcher(
        "memory_delete", {"ids": ["d1"], "dataset": ["shared", "not-a-real-bank"]}
    )
    assert out["status"] == "ok"
    assert wrapper.delete_calls[0]["dataset"] == ["shared"]


@pytest.mark.asyncio
async def test_memory_delete_dataset_unknown_string_rejected(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    """A single unknown-string dataset raises rather than silently
    reaching the engine as a literal bank id."""
    out = await dispatcher("memory_delete", {"ids": ["d1"], "dataset": "not-a-real-bank"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"
    assert not wrapper.delete_calls


@pytest.mark.asyncio
async def test_memory_recall_dataset_list_filters_foreign_namespace() -> None:
    """Diagnosis #8: memory_recall's dataset list is namespace-filtered
    the same way memory_search/memory_delete's are."""

    class _RecallWrapper(_FakeWrapper):
        def __init__(self) -> None:
            super().__init__()
            self.recall_calls: list[dict[str, Any]] = []

        async def recall(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.recall_calls.append(kwargs)
            return []

    wrapper = _RecallWrapper()
    disp = memory.make_dispatcher(
        wrapper, client_id_resolver=lambda: "pi-coder", private_resolver=lambda: False
    )
    out = await disp(
        "memory_recall",
        {"query": "cats", "dataset": ["shared", "totally-made-up"]},
    )
    assert out["status"] == "ok"
    assert wrapper.recall_calls[0]["dataset"] == ["shared"]


@pytest.mark.asyncio
async def test_memory_failed_error_scrubs_engine_urls() -> None:
    """httpx repeats the internal engine URL in error messages — the MCP
    envelope must not leak it to remote callers."""

    class _Resp:
        status_code = 404

    class _EngineError(Exception):
        def __init__(self) -> None:
            super().__init__(
                "Client error '404 Not Found' for url 'http://127.0.0.1:9177/v1/default/banks/x'"
            )
            self.response = _Resp()

    class _BoomWrapper(_FakeWrapper):
        async def delete(self, **kwargs: Any) -> dict[str, Any]:
            raise _EngineError()

    disp = memory.make_dispatcher(
        _BoomWrapper(), client_id_resolver=lambda: "a", private_resolver=None
    )
    out = await disp("memory_delete", {"ids": ["x"]})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_failed"
    assert "127.0.0.1" not in out["error"]["detail"]
    assert "9177" not in out["error"]["detail"]
    assert "404" in out["error"]["detail"]


@pytest.mark.asyncio
async def test_standalone_server_publishes_typed_schemas(wrapper: _FakeWrapper) -> None:
    """Tools must advertise real parameter schemas — the old single
    ``args: object`` param made every client guess the call shape."""
    server = memory.build_server(wrapper=wrapper)
    tools = await server.list_tools()
    props = {t.name: set((t.inputSchema or {}).get("properties", {})) for t in tools}
    assert {"text", "dataset", "tags", "metadata", "document_id"} <= props["memory_add"]
    assert {"query", "limit", "dataset", "tags", "before", "after"} <= props["memory_search"]
    assert {"ids", "dataset"} <= props["memory_delete"]
    assert {"query", "max_tokens", "types", "dataset", "tags"} <= props["memory_recall"]


@pytest.mark.asyncio
async def test_standalone_server_legacy_args_envelope_still_works(
    wrapper: _FakeWrapper,
) -> None:
    """Pre-schema clients sent {"args": {...}} — that envelope keeps working,
    with explicit params winning over same-named args keys."""
    server = memory.build_server(wrapper=wrapper)
    result = await server.call_tool("memory_add", {"args": {"text": "legacy shape"}})
    # FastMCP returns (content, structured) — the structured payload carries the envelope.
    structured = result[1] if isinstance(result, tuple) else result
    assert structured["status"] == "ok"
    assert wrapper.add_calls[0]["text"] == "legacy shape"


# ── #1302: standalone /mcp/memory bulk-delete approval gate ──────────────────
#
# ``mcp__hal0-admin__memory_delete`` gates ``len(ids) > 1`` through the
# approval queue, but the standalone dispatcher used to execute bulk
# deletes directly — an agent that could reach ``/mcp/memory`` bypassed
# the gate entirely by using the narrow server instead of the admin one.


@pytest.mark.asyncio
async def test_standalone_bulk_delete_enqueues_for_approval(wrapper: _FakeWrapper) -> None:
    """>1 id must gate through the approval queue, not execute."""
    from hal0.mcp.approval_queue import ApprovalQueue

    queue = ApprovalQueue()
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
        approval_queue=queue,
    )
    out = await disp("memory_delete", {"ids": ["a", "b", "c"]})

    assert out["status"] == "pending_approval"
    assert out["approval_id"]
    assert wrapper.delete_calls == []  # nothing ran
    pending = queue.list_pending()
    assert len(pending) == 1
    assert pending[0]["tool"] == "memory_delete"
    assert pending[0]["client_id"] == "pi-coder"


@pytest.mark.asyncio
async def test_standalone_bulk_delete_runs_on_approval(wrapper: _FakeWrapper) -> None:
    """Approving the queued entry executes the real delete."""
    from hal0.mcp.approval_queue import ApprovalQueue

    queue = ApprovalQueue()
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
        approval_queue=queue,
    )
    out = await disp("memory_delete", {"ids": ["a", "b"]})
    result = await queue.approve(out["approval_id"])

    assert wrapper.delete_calls[0]["ids"] == ["a", "b"]
    assert wrapper.delete_calls[0]["client_id"] == "pi-coder"
    assert result["result"]["deleted"] == 2


@pytest.mark.asyncio
async def test_standalone_single_delete_stays_autonomous(wrapper: _FakeWrapper) -> None:
    """One id is not a bulk delete — it still runs inline."""
    from hal0.mcp.approval_queue import ApprovalQueue

    queue = ApprovalQueue()
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
        approval_queue=queue,
    )
    out = await disp("memory_delete", {"ids": ["only-one"]})

    assert out["status"] == "ok"
    assert out["deleted"] == 1
    assert queue.list_pending() == []


@pytest.mark.asyncio
async def test_standalone_non_delete_tools_never_gate(wrapper: _FakeWrapper) -> None:
    """The gate is delete-specific; reads and writes stay autonomous."""
    from hal0.mcp.approval_queue import ApprovalQueue

    queue = ApprovalQueue()
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
        approval_queue=queue,
    )
    assert (await disp("memory_add", {"text": "x"}))["status"] == "ok"
    assert (await disp("memory_search", {"query": "x"}))["status"] == "ok"
    assert queue.list_pending() == []


@pytest.mark.asyncio
async def test_standalone_bulk_delete_ungated_without_queue(wrapper: _FakeWrapper) -> None:
    """No queue wired (admin's in-process path, tests) → gating is the
    caller's job and the dispatcher executes as before."""
    disp = memory.make_dispatcher(
        wrapper,
        client_id_resolver=lambda: "pi-coder",
        private_resolver=lambda: False,
    )
    out = await disp("memory_delete", {"ids": ["a", "b"]})
    assert out["status"] == "ok"
    assert wrapper.delete_calls[0]["ids"] == ["a", "b"]


@pytest.mark.asyncio
async def test_bulk_delete_gate_matches_admin_classification() -> None:
    """One owner per fact: the standalone gate must reuse admin's
    ``is_gated`` rather than re-deriving the >1 threshold."""
    from hal0.mcp.admin import is_gated

    assert is_gated("memory_delete", {"ids": ["a", "b"]}) is True
    assert is_gated("memory_delete", {"ids": ["a"]}) is False


# ── #1796: tool-argument errors must surface as isError:true ────────────────
#
# make_dispatcher()'s error envelope (``{"status": "error", ...}``) is a
# normal return value, not an exception — FastMCP has no way to know it
# means "this call failed" unless something raises. Before this fix every
# one of this mount's ~20 tools returned isError:false even on a hard
# validation failure (a wrong field name, an unknown tool, ...).


@pytest.mark.asyncio
async def test_standalone_server_raises_toolerror_on_dispatcher_failure(
    wrapper: _FakeWrapper,
) -> None:
    """Calling ``memory_add`` with no ``text`` — a dispatcher-level
    validation failure — must raise, not just return an error dict, so the
    FastMCP lowlevel handler flips isError to true instead of embedding the
    error envelope as if it were a successful payload."""
    from mcp.server.fastmcp.exceptions import ToolError

    server = memory.build_server(wrapper=wrapper)
    with pytest.raises(ToolError):
        await server.call_tool("memory_add", {"args": {}})


def test_server_stamps_hal0_version_not_sdk_version() -> None:
    """serverInfo.version must be hal0's own version, not the ``mcp`` SDK
    package version FastMCP falls back to when nothing sets it explicitly
    (FastMCP's constructor has no ``version`` kwarg)."""
    import hal0

    server = memory.build_server(wrapper=_FakeWrapper())
    assert server._mcp_server.version == hal0.__version__


# ── per-call ``private`` argument (spec: per-call private, ADR-0035 d9) ──────


@pytest.mark.asyncio
async def test_memory_add_private_arg_writes_the_callers_private_namespace(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher("memory_add", {"text": "mine", "private": True})
    assert out["status"] == "ok"
    assert wrapper.add_calls[0]["dataset"] == "private:pi-coder"


@pytest.mark.asyncio
async def test_memory_add_private_false_stays_shared(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    await dispatcher("memory_add", {"text": "x", "private": False})
    assert wrapper.add_calls[0]["dataset"] == "shared"


@pytest.mark.asyncio
async def test_memory_add_private_arg_cannot_loosen_a_private_header(
    wrapper: _FakeWrapper,
) -> None:
    """``private: false`` never undoes a private header: it only adds privacy."""
    disp = memory.make_dispatcher(
        wrapper, client_id_resolver=lambda: "pi-coder", private_resolver=lambda: True
    )
    await disp("memory_add", {"text": "x", "private": False})
    assert wrapper.add_calls[0]["dataset"] == "private:pi-coder"


@pytest.mark.asyncio
async def test_memory_add_private_arg_must_be_boolean(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher("memory_add", {"text": "x", "private": "yes"})
    assert out["status"] == "error"
    assert out["error"]["code"] == "mcp.memory_schema"
    assert wrapper.add_calls == []


@pytest.mark.asyncio
async def test_memory_add_private_arg_cannot_name_another_agents_namespace(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher(
        "memory_add", {"text": "x", "private": True, "dataset": "private:victim"}
    )
    assert out["status"] == "ok"
    assert wrapper.add_calls[0]["dataset"] == "private:pi-coder"


@pytest.mark.asyncio
async def test_memory_add_private_arg_refuses_anonymous(wrapper: _FakeWrapper) -> None:
    disp = memory.make_dispatcher(
        wrapper, client_id_resolver=lambda: "anonymous", private_resolver=lambda: False
    )
    out = await disp("memory_add", {"text": "x", "private": True})
    assert out["status"] == "error"
    assert wrapper.add_calls == []


@pytest.mark.asyncio
async def test_memory_add_accepts_the_private_id_add_returned(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher(
        "memory_add", {"text": "again", "private": True, "document_id": "private:pi-coder:notes"}
    )
    assert out["status"] == "ok"
    assert wrapper.add_calls[0]["document_id"] == "private:pi-coder:notes"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["a:b", "private:x", "private::x", "private:a b:c", "x/y", "p:" + "a" * 70]
)
async def test_memory_add_still_rejects_other_document_ids(
    wrapper: _FakeWrapper, dispatcher: Any, bad: str
) -> None:
    out = await dispatcher("memory_add", {"text": "x", "document_id": bad})
    assert out["status"] == "error"
    assert wrapper.add_calls == []


@pytest.mark.asyncio
async def test_a_shared_write_cannot_send_a_private_prefixed_document_id(
    wrapper: _FakeWrapper, dispatcher: Any
) -> None:
    out = await dispatcher("memory_add", {"text": "x", "document_id": "private:pi-coder:notes"})
    assert out["status"] == "error" and out["error"]["code"] == "mcp.memory_schema"
    assert wrapper.add_calls == []
