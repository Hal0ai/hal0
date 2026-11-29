"""Private visibility on the bank-wide memory read tools (#3573).

Documents, knowledge pages, mental models, tags, operations, bank stats and
memory history read one bank, and that bank can hold several agents' private
memory: ``shared`` under the unified layout, ``hal0:private`` under the
two-bank layout. Each read must hold another agent's private memory back from
the caller, judged on the tags of what the engine returns and not on the
bank's name. The two layouts are exercised as a unified provider over
``shared`` and as a non-unified provider whose platform bank is
``hal0:private``: the rule must hold for both.

The engine double counts what the engine counts where it matters to a
caller: its tag listing counts memory units, not documents (a document that
yielded three facts adds three to each of its tags), while a document
listing's ``total`` counts documents. Tests that need the two to differ give
a document ``units``.

The MCP tests at the end go through :func:`hal0.mcp.memory.make_dispatcher`
with the real provider, the way both MCP mounts reach it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hal0.errors import NotFound
from hal0.mcp.memory import make_dispatcher
from hal0.memory.hindsight_provider import HindsightProvider
from hal0.memory.read_scope import model_scope_confined_to

ALICE_PRIVATE = ["visibility:private", "agent:alice", "topic:secret"]


class _Resp:
    status_code = 404


class _EngineNotFound(Exception):
    def __init__(self) -> None:
        super().__init__("Client error '404 Not Found'")
        self.response = _Resp()


class _Engine:
    """An engine double that evaluates the tag filters these reads send."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, dict[str, Any]]] = {}
        self.models: dict[str, dict[str, dict[str, Any]]] = {}
        self.trees: dict[str, dict[str, Any]] = {}
        self.pages: dict[str, dict[str, Any]] = {}
        self.ops: dict[str, dict[str, dict[str, Any]]] = {}
        self.memories: dict[str, dict[str, Any]] = {}
        self.updated: list[str] = []
        self.refreshed: list[str] = []
        self.cancelled: list[str] = []
        self.retried: list[str] = []
        self.model_gets = 0
        self.model_listings: list[dict[str, Any]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.gets_in_flight = 0
        self.max_gets_in_flight = 0

    def doc(
        self, bank: str, doc_id: str, tags: list[str], text: str = "body", *, units: int = 1
    ) -> None:
        self.docs.setdefault(bank, {})[doc_id] = {
            "id": doc_id,
            "bank_id": bank,
            "tags": list(tags),
            "original_text": text,
            "units": units,
        }

    async def list_documents(
        self, *, bank_id, q=None, tags=None, tags_match=None, limit=100, offset=0
    ):
        rows = list(self.docs.get(bank_id, {}).values())
        if tags:
            rows = [r for r in rows if set(tags) <= set(r["tags"])]
        page = rows[offset : offset + limit]
        return {
            "items": [{"id": r["id"], "tags": list(r["tags"])} for r in page],
            "total": len(rows),
            "limit": limit,
            "offset": offset,
        }

    async def get_document(self, *, bank_id, document_id):
        doc = self.docs.get(bank_id, {}).get(document_id)
        if doc is None:
            raise _EngineNotFound()
        return dict(doc)

    async def list_mental_models(self, *, bank_id, detail=None, **_kwargs):
        self.model_listings.append({"bank_id": bank_id, "detail": detail, **_kwargs})
        rows = [dict(m) for m in self.models.get(bank_id, {}).values()]
        if detail in (None, "metadata"):
            # Hindsight 1.2.0 lists every model with ``trigger: null`` (and no
            # content) at its default ``metadata`` detail (#3584).
            rows = [{**r, "trigger": None, "content": None} for r in rows]
        return {"items": rows}

    async def get_mental_model(self, *, bank_id, mental_model_id):
        self.model_gets += 1
        self.gets_in_flight += 1
        self.max_gets_in_flight = max(self.max_gets_in_flight, self.gets_in_flight)
        try:
            await asyncio.sleep(0)
            model = self.models.get(bank_id, {}).get(mental_model_id)
            if model is None:
                raise _EngineNotFound()
            return dict(model)
        finally:
            self.gets_in_flight -= 1

    async def create_mental_model(self, *, bank_id, name, source_query, id=None, **kwargs):
        mm_id = id or f"mm-{len(self.models.get(bank_id, {})) + 1}"
        self.models.setdefault(bank_id, {})[mm_id] = {
            "id": mm_id,
            "name": name,
            "tags": list(kwargs.get("tags") or []),
            "trigger": kwargs.get("trigger") or {},
            "content": "",
        }
        return {"mental_model_id": mm_id, "operation_id": "op-mm"}

    async def update_mental_model(self, *, bank_id, mental_model_id, **kwargs):
        model = self.models.get(bank_id, {}).get(mental_model_id)
        if model is None:
            raise _EngineNotFound()
        for key, value in kwargs.items():
            if value is not None:
                model[key] = value
        self.updated.append(mental_model_id)
        return dict(model)

    async def delete_mental_model(self, *, bank_id, mental_model_id):
        if self.models.get(bank_id, {}).pop(mental_model_id, None) is None:
            raise _EngineNotFound()
        return {"success": True}

    async def refresh_mental_model(self, *, bank_id, mental_model_id):
        if mental_model_id not in self.models.get(bank_id, {}):
            raise _EngineNotFound()
        self.refreshed.append(mental_model_id)
        return {"operation_id": "op-refresh"}

    async def cancel_operation(self, *, bank_id, operation_id):
        self.cancelled.append(operation_id)
        return {"success": True}

    async def retry_operation(self, *, bank_id, operation_id):
        self.retried.append(operation_id)
        return {"success": True}

    async def get_knowledge_base_tree(self, *, bank_id):
        return self.trees.get(bank_id, {"roots": []})

    async def get_knowledge_base_page(self, *, bank_id, page_id):
        page = self.pages.get(page_id)
        if page is None:
            raise _EngineNotFound()
        return dict(page)

    async def list_operations(self, *, bank_id, **_kwargs):
        rows = []
        for op in self.ops.get(bank_id, {}).values():
            rows.append({k: v for k, v in op.items() if k != "task_payload"})
        return {"operations": rows, "total": len(rows)}

    async def get_operation(self, *, bank_id, operation_id, include_payload=None):
        op = self.ops.get(bank_id, {}).get(operation_id)
        if op is None:
            return {"operation_id": operation_id, "status": "not_found"}
        if include_payload:
            return dict(op)
        return {k: v for k, v in op.items() if k != "task_payload"}

    #: The most rows one tag listing returns, whatever ``limit`` asks for.
    tag_page_cap = 1000

    async def list_tags(self, *, bank_id, q=None, limit=None, offset=None, **_kwargs):
        """The engine's tag listing: ``q`` is a wildcard pattern matched
        without regard to case, rows are ordered by count then tag, and
        ``total`` counts every match, not the page."""
        import fnmatch

        counts: dict[str, int] = {}
        for doc in self.docs.get(bank_id, {}).values():
            for tag in doc["tags"]:
                counts[tag] = counts.get(tag, 0) + doc.get("units", 1)
        items = [
            {"tag": t, "count": c}
            for t, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            if q is None or fnmatch.fnmatchcase(t.lower(), q.lower())
        ]
        limit = min(100 if limit is None else limit, self.tag_page_cap)
        offset = offset or 0
        page = items[offset : offset + limit]
        return {"items": page, "total": len(items), "limit": limit, "offset": offset}

    async def bank_stats(self, *, bank_id, refresh=None):
        n = len(self.docs.get(bank_id, {}))
        return {
            "bank_id": bank_id,
            "total_nodes": n * 3,
            "total_documents": n,
            "pending_operations": 0,
            "failed_operations": 1,
        }

    async def get_memory(self, *, bank_id, memory_id):
        fact = self.memories.get(memory_id)
        if fact is None:
            raise _EngineNotFound()
        return dict(fact)

    async def memory_history(self, *, bank_id, memory_id):
        return {"items": [{"memory_id": memory_id}]}


def _seed(engine: _Engine, bank: str) -> None:
    engine.doc(bank, "a-priv", ALICE_PRIVATE, "alice's secret")
    engine.doc(bank, "a-shared", ["agent:alice", "topic:x"], "alice, shared")
    engine.doc(bank, "b-shared", ["agent:bob", "scope:global"], "bob, shared")
    engine.models[bank] = {
        "mm-whole": {"id": "mm-whole", "name": "Whole bank", "tags": [], "content": "all"},
        "mm-topic": {"id": "mm-topic", "name": "Topic", "tags": ["topic:x"], "content": "x"},
        "mm-alice": {
            "id": "mm-alice",
            "name": "Alice",
            "tags": ["agent:alice", "visibility:private"],
            "trigger": {"exclude_mental_models": True},
            "content": "alice only",
        },
    }
    engine.trees[bank] = {
        "roots": [
            {
                "id": "folder",
                "kind": "folder",
                "name": "Notes",
                "children": [
                    {"id": "p-whole", "kind": "page", "name": "Whole", "tags": []},
                    {"id": "p-alice", "kind": "page", "name": "Alice", "tags": ["agent:alice"]},
                ],
            }
        ]
    }
    engine.pages["p-whole"] = {"id": "p-whole", "name": "Whole", "markdown": "everything"}
    engine.pages["p-alice"] = {"id": "p-alice", "name": "Alice", "markdown": "alice"}
    engine.ops[bank] = {
        "op-a": {
            "operation_id": "op-a",
            "task_type": "retain",
            "status": "completed",
            "task_payload": {"contents": [{"content": "secret", "tags": ALICE_PRIVATE}]},
        },
        "op-b": {
            "operation_id": "op-b",
            "task_type": "retain",
            "status": "completed",
            "task_payload": {"contents": [{"content": "hello", "tags": ["agent:bob"]}]},
        },
        "op-batch": {
            "operation_id": "op-batch",
            "task_type": "batch_retain",
            "status": "completed",
            "child_operations": [{"operation_id": "op-a", "status": "completed"}],
        },
        "op-c": {"operation_id": "op-c", "task_type": "consolidation", "status": "completed"},
    }
    engine.memories["f-a"] = {"id": "f-a", "tags": ALICE_PRIVATE, "text": "secret"}
    engine.memories["f-b"] = {"id": "f-b", "tags": ["agent:bob"], "text": "hello"}


LAYOUTS = [
    pytest.param({"unified_bank": True, "bank": "shared"}, id="unified-shared"),
    pytest.param({"unified_bank": False, "bank": "hal0:private"}, id="one-private-bank"),
]


def _provider(layout: dict[str, Any]) -> tuple[HindsightProvider, _Engine, str]:
    engine = _Engine()
    bank = layout["bank"]
    _seed(engine, bank)
    return HindsightProvider(client=engine, **layout), engine, bank


OTHERS = [pytest.param("bob", id="second-agent"), pytest.param(None, id="unidentified")]
OTHERS_ALL = [*OTHERS, pytest.param("anonymous", id="anonymous"), pytest.param("unknown", id="unk")]


# ── documents ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS_ALL)
async def test_documents_hide_another_agents_private_document(layout, caller):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_documents(client_id=caller)
    assert {r["id"] for r in listed["items"]} == {"a-shared", "b-shared"}
    with pytest.raises(NotFound) as hidden:
        await p.get_document("a-priv", client_id=caller)
    with pytest.raises(NotFound) as absent:
        await p.get_document("no-such-doc", client_id=caller)
    # The same answer for a hidden document and a missing one.
    assert hidden.value.code == absent.value.code == "memory.document_not_found"
    shared = await p.get_document("b-shared", client_id=caller)
    assert shared["original_text"] == "bob, shared"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_documents_owner_reads_own_private_document(layout):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_documents(client_id="alice")
    assert {r["id"] for r in listed["items"]} == {"a-priv", "a-shared", "b-shared"}
    doc = await p.get_document("a-priv", client_id="alice")
    assert doc["original_text"] == "alice's secret"


@pytest.mark.asyncio
async def test_documents_per_agent_private_bank_owner_unaffected():
    """Per-bank layout: the owner's own private bank still reads in full."""
    engine = _Engine()
    engine.doc("private__alice", "a-priv", ALICE_PRIVATE)
    p = HindsightProvider(client=engine, unified_bank=False)
    listed = await p.list_documents(dataset="private:alice", client_id="alice")
    assert [r["id"] for r in listed["items"]] == ["a-priv"]
    assert (await p.get_document("a-priv", dataset="private:alice", client_id="alice"))["id"]


# ── mental models and knowledge pages ────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_mental_models_withheld_while_bank_holds_foreign_private(layout, caller):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_mental_models(client_id=caller)
    assert listed["items"] == []
    for mm in ("mm-whole", "mm-topic", "mm-alice", "mm-missing"):
        with pytest.raises(NotFound) as exc:
            await p.get_mental_model(mm, client_id=caller)
        assert exc.value.code == "memory.mental_model_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_models_owner_reads_all_when_only_own_private(layout):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_mental_models(client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-whole", "mm-topic", "mm-alice"}
    assert (await p.get_mental_model("mm-alice", client_id="alice"))["content"] == "alice only"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_cleared_model_keeps_no_reflect_response_for_agents(layout):
    """#3576: the engine's clear empties ``content`` and leaves
    ``reflect_response`` (the old text and its sources). Until a refresh
    writes new content, an agent read carries no reflect_response; that is
    what keeps a model the repair has cleared and flagged from showing its
    owner what it was built from before."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    model = engine.models[bank]["mm-alice"]
    model["content"] = ""
    model["structured_content"] = None
    model["reflect_response"] = {"text": "bob's secret", "based_on": {"world": [{"id": "f"}]}}
    got = await p.get_mental_model("mm-alice", client_id="alice")
    assert got["content"] == "" and got["reflect_response"] is None
    listed = await p.list_mental_models(client_id="alice", detail="full")
    assert [m["reflect_response"] for m in listed["items"]] == [None]
    updated = await p.update_mental_model("mm-alice", client_id="alice", name="renamed")
    assert updated.get("reflect_response") is None

    # Once a refresh has written content, its reflect_response is its own.
    model["content"] = "alice only"
    model["reflect_response"] = {"text": "alice only"}
    got = await p.get_mental_model("mm-alice", client_id="alice")
    assert got["reflect_response"] == {"text": "alice only"}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_confined_to_owner_survives_foreign_private(layout):
    """Another agent's private note in the bank: alice keeps the model scoped
    to her own tag and loses the whole-bank ones."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    listed = await p.list_mental_models(client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-alice"}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_metadata_listing_judges_each_model_on_its_stored_trigger(layout):
    """#3584: the engine lists ``trigger: null`` at its default detail. The
    owner's flagged model is judged on its stored trigger, the listing keeps
    the caller's detail (no content), and a whole-bank model stays hidden
    whatever its trigger says."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    engine.models[bank]["mm-whole"]["trigger"] = {"exclude_mental_models": True}
    listed = await p.list_mental_models(client_id="alice", detail="metadata")
    assert [m["id"] for m in listed["items"]] == ["mm-alice"]
    row = listed["items"][0]
    assert row["content"] is None
    assert row["trigger"] == {"exclude_mental_models": True}


def _forty_of_alices(engine: _Engine, bank: str) -> None:
    for i in range(40):
        engine.models[bank][f"mm-a{i}"] = {
            "id": f"mm-a{i}",
            "name": f"A{i}",
            "tags": ["agent:alice"],
            "trigger": {"exclude_mental_models": True},
            "content": "mine",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_metadata_listing_reads_every_trigger_with_one_more_listing(layout):
    """#3593: the triggers come from the same page listed once more at
    ``detail=content``, not from one GET per row; the rows keep the detail
    the caller asked for."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    _forty_of_alices(engine, bank)
    listed = await p.list_mental_models(client_id="alice", limit=100, offset=0)
    assert len(listed["items"]) == 41  # mm-alice plus the forty
    assert engine.model_gets == 0
    assert [c["detail"] for c in engine.model_listings] == [None, "content"]
    first, second = engine.model_listings
    assert {k: v for k, v in second.items() if k != "detail"} == {
        k: v for k, v in first.items() if k != "detail"
    }
    assert all(m["content"] is None for m in listed["items"])
    assert all(m["trigger"] == {"exclude_mental_models": True} for m in listed["items"])


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("detail", ["content", "full"])
async def test_a_listing_that_carries_triggers_is_not_listed_again(layout, detail):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    listed = await p.list_mental_models(client_id="alice", detail=detail)
    assert [m["id"] for m in listed["items"]] == ["mm-alice"]
    assert len(engine.model_listings) == 1 and engine.model_gets == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_model_retagged_between_the_listings_is_judged_on_one_read(layout):
    """#3593: mm-alice is alice's in the first listing. Before the second
    read it becomes bob's private model, with a trigger that would pass for
    alice. Old tags with the new trigger would show alice the row; the tags
    and the trigger of the second read hide it."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    real = engine.list_mental_models

    async def retag_after_first(**kw):
        out = await real(**kw)
        if kw.get("detail") is None:
            engine.models[bank]["mm-alice"]["tags"] = ["agent:bob", "visibility:private"]
            engine.models[bank]["mm-alice"]["trigger"] = {
                "exclude_mental_models": True,
                "tag_groups": [{"tags": ["agent:alice"], "match": "all_strict"}],
            }
        return out

    engine.list_mental_models = retag_after_first
    assert (await p.list_mental_models(client_id="alice"))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("tags", ["absent", None, "agent:alice"])
@pytest.mark.parametrize("source", ["second-listing", "read-by-id"])
async def test_a_second_read_without_a_tag_list_withholds_the_model(layout, tags, source):
    """A missing or malformed ``tags`` field on the second read is "cannot
    tell". It is never taken for "not private": the row is left out, even
    with a trigger that would confine it to the caller."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    engine.models[bank]["mm-alice"]["trigger"] = {
        "exclude_mental_models": True,
        "tag_groups": [{"tags": ["agent:alice"], "match": "all_strict"}],
    }
    real_list, real_get = engine.list_mental_models, engine.get_mental_model

    def untagged(row: dict[str, Any]) -> dict[str, Any]:
        row = dict(row)
        if tags == "absent":
            row.pop("tags", None)
        else:
            row["tags"] = tags
        return row

    async def listing(**kw):
        out = await real_list(**kw)
        if kw.get("detail") == "content":
            if source == "read-by-id":
                out["items"] = []
            else:
                out["items"] = [untagged(m) for m in out["items"]]
        return out

    async def get(**kw):
        return untagged(await real_get(**kw))

    engine.list_mental_models = listing
    engine.get_mental_model = get
    assert (await p.list_mental_models(client_id="alice"))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_rows_the_second_listing_lost_are_read_by_id_a_few_at_a_time(layout):
    """The page moved between the listings: what the second one no longer
    holds is read by id, never more than eight at once."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    _forty_of_alices(engine, bank)
    real = engine.list_mental_models

    async def second_listing_is_short(**kw):
        out = await real(**kw)
        if kw.get("detail") == "content":
            out["items"] = [m for m in out["items"] if m["id"] == "mm-alice"]
        return out

    engine.list_mental_models = second_listing_is_short
    listed = await p.list_mental_models(client_id="alice")
    assert len(listed["items"]) == 41
    assert engine.model_gets == 42  # the forty, and the two whole-bank models
    assert 1 < engine.max_gets_in_flight <= 8


class _EngineDown(Exception):
    def __init__(self) -> None:
        super().__init__("Server error '503 Service Unavailable'")
        self.response = type("R", (), {"status_code": 503})()


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_failed_read_by_id_fails_the_listing_and_stops_the_others(layout):
    """#3593: only a 404 drops a row. Any other error fails the whole list
    (fail closed), and the reads still waiting are never started."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    _forty_of_alices(engine, bank)
    real = engine.list_mental_models

    async def second_listing_is_empty(**kw):
        out = await real(**kw)
        if kw.get("detail") == "content":
            out["items"] = []
        return out

    started: list[str] = []

    async def failing_get(*, bank_id, mental_model_id):
        started.append(mental_model_id)
        if len(started) == 1:
            raise _EngineDown()
        await asyncio.sleep(3600)

    engine.list_mental_models = second_listing_is_empty
    engine.get_mental_model = failing_get
    with pytest.raises(_EngineDown):
        await asyncio.wait_for(p.list_mental_models(client_id="alice"), timeout=5)
    assert len(started) <= 8


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_failed_second_listing_fails_the_listing(layout):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    real = engine.list_mental_models

    async def second_listing_fails(**kw):
        if kw.get("detail") == "content":
            raise _EngineDown()
        return await real(**kw)

    engine.list_mental_models = second_listing_fails
    with pytest.raises(_EngineDown):
        await p.list_mental_models(client_id="alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_metadata_listing_reads_no_trigger_without_foreign_private(layout):
    p, engine, _bank = _provider(layout)
    listed = await p.list_mental_models(client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-whole", "mm-topic", "mm-alice"}
    assert engine.model_gets == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_metadata_listing_drops_a_model_deleted_while_listing(layout):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    real = engine.list_mental_models

    async def listing_then_delete(**kw):
        out = await real(**kw)
        engine.models[bank].pop("mm-alice", None)
        return out

    engine.list_mental_models = listing_then_delete
    assert (await p.list_mental_models(client_id="alice"))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", [*OTHERS, "alice"])
async def test_mental_models_unaffected_without_private_memory(layout, caller):
    p, engine, bank = _provider(layout)
    del engine.docs[bank]["a-priv"]
    listed = await p.list_mental_models(client_id=caller)
    expected = {"mm-whole", "mm-topic"} | ({"mm-alice"} if caller == "alice" else set())
    assert {m["id"] for m in listed["items"]} == expected
    assert (await p.get_mental_model("mm-whole", client_id=caller))["content"] == "all"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_knowledge_pages_withheld_from_other_callers(layout, caller):
    p, _engine, _bank = _provider(layout)
    tree = await p.knowledge_base_tree(client_id=caller)
    folder = tree["roots"][0]
    assert folder["id"] == "folder" and folder["children"] == []
    for page in ("p-whole", "p-alice", "p-missing"):
        with pytest.raises(NotFound) as exc:
            await p.knowledge_base_page(page, client_id=caller)
        assert exc.value.code == "memory.knowledge_page_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_knowledge_pages_owner_reads(layout):
    p, _engine, _bank = _provider(layout)
    tree = await p.knowledge_base_tree(client_id="alice")
    assert {c["id"] for c in tree["roots"][0]["children"]} == {"p-whole", "p-alice"}
    assert (await p.knowledge_base_page("p-alice", client_id="alice"))["markdown"] == "alice"


def test_model_scope_confinement_rules():
    own = "agent:alice"
    ex = {"exclude_mental_models": True}

    def m(tags, **trigger):
        return {"tags": tags, "trigger": {**ex, **trigger}}

    assert model_scope_confined_to(m([own, "visibility:private"]), "alice")
    assert model_scope_confined_to(m([own], tags_match="any_strict"), "alice")
    assert model_scope_confined_to(m([own, "topic:x"], tags_match="exact"), "alice")
    # Non-strict matches admit untagged memories and untagged mental models.
    assert not model_scope_confined_to(m([own], tags_match="all"), "alice")
    assert not model_scope_confined_to(m([own], tags_match="any"), "alice")
    assert not model_scope_confined_to(m([own, "topic:x"], tags_match="any_strict"), "alice")
    assert not model_scope_confined_to(m([]), "alice")
    assert not model_scope_confined_to(m([own]), "bob")
    assert not model_scope_confined_to(m(["agent:unknown"]), "unknown")
    # Without exclude_mental_models a refresh also reads the other models.
    assert not model_scope_confined_to({"tags": [own, "visibility:private"]}, "alice")
    assert not model_scope_confined_to(
        {"tags": [own], "trigger": {"exclude_mental_models": False}}, "alice"
    )
    # tag_groups replace the flat tags; a leaf defaults to any_strict.
    assert not model_scope_confined_to(m([own], tag_groups=[{"tags": ["topic:x"]}]), "alice")
    assert model_scope_confined_to(m([], tag_groups=[{"tags": [own]}]), "alice")
    assert model_scope_confined_to(
        m([], tag_groups=[{"tags": [own], "match": "all_strict"}]), "alice"
    )
    assert not model_scope_confined_to(m([], tag_groups=[{"tags": [own], "match": "all"}]), "alice")
    assert not model_scope_confined_to(m([], tag_groups=[{"tags": [own], "match": "any"}]), "alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("match", ["all", "any"])
@pytest.mark.parametrize("where", ["tags_match", "leaf"])
async def test_pre_existing_non_strict_model_is_not_served(layout, match, where):
    """bob's model scoped ``agent:bob`` with a non-strict match also drew on
    untagged whole-bank models; with alice's private note in the bank it is
    not bob's to read."""
    p, engine, bank = _provider(layout)
    trigger: dict[str, Any] = {"exclude_mental_models": True}
    if where == "tags_match":
        trigger["tags_match"] = match
    else:
        trigger["tag_groups"] = [{"tags": ["agent:bob"], "match": match}]
    engine.models[bank]["mm-bob"] = {
        "id": "mm-bob",
        "tags": ["agent:bob"],
        "trigger": trigger,
        "content": "drew on working-context",
    }
    assert (await p.list_mental_models(client_id="bob"))["items"] == []
    with pytest.raises(NotFound):
        await p.get_mental_model("mm-bob", client_id="bob")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_agent_created_and_retriggered_models_exclude_other_models(layout):
    p, engine, bank = _provider(layout)
    await p.create_mental_model(
        name="n",
        source_query="q",
        id="mm-new",
        client_id="alice",
        tags=["agent:alice"],
        trigger={"exclude_mental_models": False, "tags_match": "all_strict"},
    )
    assert engine.models[bank]["mm-new"]["trigger"]["exclude_mental_models"] is True
    out = await p.update_mental_model(
        "mm-alice", client_id="alice", trigger={"fact_types": ["world"]}
    )
    # The timing fields are the refresh policy's (ADR-0060), the defaults here.
    assert out["trigger"] == {
        "exclude_mental_models": True,
        "fact_types": ["world"],
        "refresh_after_consolidation": False,
        "refresh_cron": "0 3 * * *",
        "min_refresh_interval_seconds": 86400,
    }


# ── tags ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_tags_only_on_foreign_private_documents_are_withheld(layout, caller):
    p, _engine, _bank = _provider(layout)
    tags = {r["tag"] for r in (await p.list_tags(client_id=caller))["items"]}
    assert "topic:secret" not in tags
    assert "visibility:private" not in tags
    # agent:alice is also on alice's shared document, so it stays.
    assert {"agent:alice", "topic:x", "agent:bob", "scope:global"} <= tags


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_tags_owner_sees_own_private_tags(layout):
    p, _engine, _bank = _provider(layout)
    tags = {r["tag"] for r in (await p.list_tags(client_id="alice"))["items"]}
    assert {"topic:secret", "visibility:private"} <= tags


# ── tags: {tag, documents}, sorted by name, paged after filtering (#3578) ────
#
# Seed: alice has a private document (visibility:private, agent:alice,
# topic:secret) and a shared one (agent:alice, topic:x); bob has a shared one
# (agent:bob, scope:global). The engine lists these tags, most used first:
# agent:alice, then the others by name.


def _tag_rows(listed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["tag"]: r for r in listed["items"]}


def _names(listed: dict[str, Any]) -> list[str]:
    return [r["tag"] for r in listed["items"]]


BOB_SEES = [
    {"tag": "agent:alice", "documents": 1},
    {"tag": "agent:bob", "documents": 1},
    {"tag": "scope:global", "documents": 1},
    {"tag": "topic:x", "documents": 1},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_rows_are_documents_sorted_by_name_with_no_engine_count(layout):
    """The engine's count covers the whole bank, its order is by that count
    and its page is cut before filtering: none of the three is passed on."""
    p, _engine, _bank = _provider(layout)
    listed = await p.list_tags(client_id="bob")
    assert listed["items"] == BOB_SEES
    assert "incomplete" not in listed
    assert "total" not in listed and "has_more" not in listed
    assert all(set(r) == {"tag", "documents"} for r in listed["items"])


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_the_owner_counts_the_documents_it_may_read(layout):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob", "topic:b"])
    assert (await p.list_tags(client_id="alice"))["items"] == [
        {"tag": "agent:alice", "documents": 2},
        {"tag": "agent:bob", "documents": 1},
        {"tag": "scope:global", "documents": 1},
        {"tag": "topic:secret", "documents": 1},
        {"tag": "topic:x", "documents": 1},
        {"tag": "visibility:private", "documents": 1},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", [None, "anonymous", "carol"])
async def test_a_caller_with_no_matching_identity_gets_the_same_shape(layout, caller):
    """Not an owner of anything: the shared documents only, in the same row
    shape. (None and ``anonymous`` have no agent identity at all.)"""
    p, _engine, _bank = _provider(layout)
    listed = await p.list_tags(client_id=caller)
    assert listed["items"] == BOB_SEES
    assert all(set(r) == {"tag", "documents"} for r in listed["items"])
    assert "has_more" not in listed


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_tag_is_listed_when_a_readable_document_sits_behind_many_private_ones(layout):
    """The reported case: alice has more private documents tagged project:x
    than any sample would read, and bob has one shared document with it."""
    p, engine, bank = _provider(layout)
    for n in range(80):
        engine.doc(bank, f"a-x{n:02d}", ["visibility:private", "agent:alice", "project:x"])
    engine.doc(bank, "b-x", ["agent:bob", "project:x"])
    rows = _tag_rows(await p.list_tags(client_id="bob"))
    assert rows["project:x"] == {"tag": "project:x", "documents": 1}
    assert "topic:secret" not in rows


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_documents_count_documents_not_the_engines_memory_units(layout):
    """The engine's tag count is over memory units. A document that yielded
    three facts is one document."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-many", ["agent:bob", "topic:units"], units=3)
    assert (await engine.list_tags(bank_id=bank, q="topic:units"))["items"] == [
        {"tag": "topic:units", "count": 3}
    ]
    assert _tag_rows(await p.list_tags(client_id="bob"))["topic:units"] == {
        "tag": "topic:units",
        "documents": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_an_owner_counts_own_private_documents_under_a_tag_two_agents_use(layout):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob", "topic:secret"])
    engine.doc(bank, "b-priv2", ["visibility:private", "agent:bob", "topic:secret"])
    assert _tag_rows(await p.list_tags(client_id="alice"))["topic:secret"] == {
        "tag": "topic:secret",
        "documents": 1,
    }
    assert _tag_rows(await p.list_tags(client_id="bob"))["topic:secret"]["documents"] == 2
    for caller in (None, "anonymous", "carol"):
        assert "topic:secret" not in _tag_rows(await p.list_tags(client_id=caller))


@pytest.mark.asyncio
async def test_two_bank_private_tags_are_the_callers_own():
    engine = _CountingEngine()
    bank = "hal0:private"
    for n in range(70):
        engine.doc(bank, f"a-{n}", ["visibility:private", "agent:alice", "topic:shared-name"])
    engine.doc(bank, "b-1", ["visibility:private", "agent:bob", "topic:shared-name"])
    engine.doc(bank, "b-2", ["agent:bob", "topic:bob-only"])
    p = HindsightProvider(client=engine, two_bank=True, bank="hal0:shared", private_bank=bank)
    rows = _tag_rows(await p.list_tags(dataset="private:bob", client_id="bob"))
    assert rows["topic:shared-name"] == {"tag": "topic:shared-name", "documents": 1}
    assert rows["topic:bob-only"] == {"tag": "topic:bob-only", "documents": 1}
    assert "agent:alice" not in rows


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_offset_and_limit_apply_to_the_rows_the_caller_may_see(layout):
    """Sorted: agent:alice, agent:bob, scope:global, topic:secret (hidden
    from bob), topic:x, visibility:private (hidden). A hidden tag does not
    use up an offset or a place on a page."""
    p, _engine, _bank = _provider(layout)
    assert _names(await p.list_tags(client_id="bob", limit=2)) == ["agent:alice", "agent:bob"]
    assert _names(await p.list_tags(client_id="bob", limit=2, offset=2)) == [
        "scope:global",
        "topic:x",
    ]
    assert _names(await p.list_tags(client_id="bob", limit=2, offset=3)) == ["topic:x"]
    assert (await p.list_tags(client_id="bob", limit=2, offset=4))["items"] == []
    assert (await p.list_tags(client_id="bob", limit=0))["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("q", [None, "u:*", "u:0*", "*:03", "agent:*"])
@pytest.mark.parametrize("limit", [1, 2, 3, 6, 50])
async def test_a_reply_is_the_same_with_or_without_private_only_tags_after_it(layout, q, limit):
    """The reply for a page says nothing about tags the caller cannot see:
    not through a flag, a length, a total or an order. Tags only another
    agent's private documents carry, sorting after and among the caller's
    (and matching the same pattern), change no reply."""
    p, engine, bank = _provider(layout)
    for n in range(6):
        engine.doc(bank, f"b-{n}", ["agent:bob", f"u:{n:02d}"])

    async def every_page() -> list[dict[str, Any]]:
        return [
            await p.list_tags(client_id="bob", q=q, limit=limit, offset=offset)
            for offset in range(0, 14, limit)
        ]

    before = await every_page()
    for n in range(6):
        engine.doc(bank, f"a-{n}", ["visibility:private", "agent:alice", f"u:{n:02d}x", "u:99"])
    engine.doc(bank, "a-last", ["visibility:private", "agent:alice", "u:zzz", "agent:zzz-alice"])
    assert await every_page() == before
    assert all("has_more" not in page and "total" not in page for page in before)


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_position_and_page_length_do_not_depend_on_other_agents_private_documents(layout):
    """Adding or removing another agent's private documents, with tags that
    sort anywhere among the caller's, moves no row and changes no page."""
    p, engine, bank = _provider(layout)
    for n in range(10):
        engine.doc(bank, f"b-{n}", ["agent:bob", f"t:{n:02d}"])

    async def pages() -> list[list[str]]:
        return [
            _names(await p.list_tags(client_id="bob", limit=4, offset=offset))
            for offset in (0, 4, 8, 12)
        ]

    before = await pages()
    assert [len(x) for x in before] == [4, 4, 4, 2]
    for n in (1, 3, 5, 7, 9):
        engine.doc(bank, f"a-hidden-{n}", ["visibility:private", "agent:alice", f"t:{n:02d}x"])
    engine.doc(bank, "a-hidden-top", ["visibility:private", "agent:alice", "a:first", "z:last"])
    assert await pages() == before
    for n in (1, 3, 5, 7, 9):
        del engine.docs[bank][f"a-hidden-{n}"]
    assert await pages() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_only_the_tags_needed_to_fill_the_page_are_counted(layout):
    p, engine, bank = _provider(layout)
    engine = _CountingEngine()
    _seed(engine, bank)
    for n in range(300):
        engine.doc(bank, f"s-{n:03d}", ["agent:bob", f"u:{n:03d}"])
    p = HindsightProvider(client=engine, **layout)
    listed = await p.list_tags(client_id="bob", limit=5)
    assert len(listed["items"]) == 5
    tag_counts = [c for c in engine.listings if c["limit"] == 1 and len(c.get("tags") or []) == 1]
    # One batch of sixteen and the check's own counts, not three hundred.
    assert 5 <= len(tag_counts) <= 16 + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_tag_whose_counts_fail_is_left_out_and_the_reply_says_incomplete(layout):
    """Both kinds of tag: one only another agent's private document carries
    (topic:secret) and one a shared document carries too (agent:alice)."""
    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    p = HindsightProvider(client=engine, **layout)
    real = engine.list_documents

    async def flaky(**kw):
        tags = kw.get("tags") or []
        if kw.get("limit") == 1 and ({"topic:secret", "agent:alice"} & set(tags[:1])):
            raise _EngineDown()
        return await real(**kw)

    engine.list_documents = flaky
    listed = await p.list_tags(client_id="bob")
    assert _names(listed) == ["agent:bob", "scope:global", "topic:x"]
    assert listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_private_document_that_keeps_arriving_leaves_the_tag_out(layout):
    """Every time the tag's private documents are counted another one has
    arrived since the last count: the bracket never closes, so the tag is
    left out and the reply says incomplete."""
    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    engine.doc(bank, "b-y", ["agent:bob", "topic:y"])
    engine.doc(bank, "a-y", ["visibility:private", "agent:alice", "topic:y"])
    p = HindsightProvider(client=engine, **layout)
    arrived = [0]

    def keep_arriving(_n: int) -> None:
        if engine.listings[-1].get("tags") == ["topic:y", "visibility:private"]:
            arrived[0] += 1
            engine.doc(bank, f"a-y-{arrived[0]}", ["visibility:private", "agent:alice", "topic:y"])

    engine.on_listing = keep_arriving
    listed = await p.list_tags(client_id="bob")
    assert "topic:y" not in _names(listed)
    assert listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_single_concurrent_write_does_not_cost_the_tag_its_place(layout):
    """One private document arrives between the first two private counts. The
    bracket is read once more and closes: the tag stays, correctly counted,
    and the reply is not marked incomplete."""
    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    engine.doc(bank, "b-y", ["agent:bob", "topic:y"])
    engine.doc(bank, "b-y2", ["agent:bob", "topic:y"])
    engine.doc(bank, "a-y", ["visibility:private", "agent:alice", "topic:y"])
    p = HindsightProvider(client=engine, **layout)
    once = [True]

    def arrive(_n: int) -> None:
        last = engine.listings[-1]
        if once[0] and last.get("tags") == ["topic:y"]:  # the count of everyone, mid-bracket
            once[0] = False
            engine.doc(bank, "a-y2", ["visibility:private", "agent:alice", "topic:y"])

    engine.on_listing = arrive
    listed = await p.list_tags(client_id="bob")
    assert _tag_rows(listed)["topic:y"] == {"tag": "topic:y", "documents": 2}
    assert "incomplete" not in listed


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_two_owner_documents_tag_is_left_out_for_the_other_owner(layout):
    """bob's private document also carries agent:alice. A count would take it
    for alice's and show her its tag; the row rule gives it to bob."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "two-owners", BOBS_WITH_ALICES_TAG)
    alice = await p.list_tags(client_id="alice")
    assert "topic:both" not in _names(alice) and alice["incomplete"] is True
    bob = _tag_rows(await p.list_tags(client_id="bob"))
    assert bob["topic:both"] == {"tag": "topic:both", "documents": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_no_tag_is_counted_when_the_engine_ignores_the_tag_filter(layout):
    """Every count would come back as the bank's size and show bob a number
    that includes alice's private documents."""
    engine = _FilterBlindEngine()
    engine.sent = []
    bank = layout["bank"]
    _seed(engine, bank)
    p = HindsightProvider(client=engine, **layout)
    listed = await p.list_tags(client_id="bob")
    assert listed["items"] == [] and listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_no_tag_is_counted_when_the_filter_is_applied_as_any_of(layout):
    """A single-tag probe passes an any-of filter; the probe takes a tag a
    private document carries together with one nothing carries, so it does
    not."""
    engine = _AnyOfEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    p = HindsightProvider(client=engine, **layout)
    listed = await p.list_tags(client_id="bob")
    assert listed["items"] == [] and listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_listing_that_is_not_whole_gives_no_rows(layout):
    p, engine, _bank = _provider(layout)
    real = engine.list_tags

    async def short(**kw):
        resp = await real(**kw)
        if kw.get("q") is None:
            resp["total"] += 5
        return resp

    engine.list_tags = short
    listed = await p.list_tags(client_id="bob")
    assert listed == {"items": [], "limit": 100, "offset": 0, "incomplete": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_more_tags_than_the_page_cap_gives_no_rows(layout, monkeypatch):
    import hal0.memory.hindsight_provider as hp

    p, engine, bank = _provider(layout)
    for n in range(250):
        engine.doc(bank, f"s-{n}", ["agent:bob", f"u:{n:03d}"])
    monkeypatch.setattr(hp, "_TAG_LIST_PAGES", 2)
    listed = await p.list_tags(client_id="bob")
    assert listed["items"] == [] and listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_tag_that_looks_like_a_marker_is_an_ordinary_tag(layout):
    """visibility:private and agent: names are tags like any other: counted
    for what the caller may read of them, and nothing else."""
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob", "topic:b"])
    engine.doc(bank, "b-shared2", ["agent:bob", "agent:evil", "Visibility:Private"])
    bob = _tag_rows(await p.list_tags(client_id="bob"))
    assert bob["visibility:private"] == {"tag": "visibility:private", "documents": 1}
    alice = _tag_rows(await p.list_tags(client_id="alice"))
    assert alice["visibility:private"] == {"tag": "visibility:private", "documents": 1}
    assert alice["Visibility:Private"] == {"tag": "Visibility:Private", "documents": 1}
    assert alice["agent:evil"] == {"tag": "agent:evil", "documents": 1}
    assert "topic:b" not in alice
    nobody = _tag_rows(await p.list_tags(client_id=None))
    assert "visibility:private" not in nobody and "topic:b" not in nobody


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_tags_are_those_of_the_models_the_caller_may_list(layout):
    """The engine's tag listing for models covers every model in the bank,
    models scoped to another agent included. The rows are built from the
    models the caller may list instead: {tag, models}, by name, no engine
    count, and a tag only a model of another agent carries is absent."""
    p, engine, bank = _provider(layout)
    # Another agent's private memory in the bank, so the confined rule applies.
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob", "topic:b"])
    for n in range(3):
        engine.models[bank][f"mm-own-{n}"] = {
            "id": f"mm-own-{n}",
            "name": f"own {n}",
            "tags": ["agent:alice", "visibility:private", "topic:mine", f"own:{n}"],
            "trigger": {"exclude_mental_models": True},
            "content": "x",
        }
    engine.models[bank]["mm-bob"] = {
        "id": "mm-bob",
        "name": "bob's",
        "tags": ["agent:bob", "visibility:private", "topic:bobs-model"],
        "trigger": {"exclude_mental_models": True},
        "content": "y",
    }

    async def engines_model_tags(**kw):
        # What the engine would list: every model's tags, with counts.
        return {
            "items": [{"tag": "topic:bobs-model", "count": 9}, {"tag": "topic:mine", "count": 3}],
            "total": 2,
            "limit": 100,
            "offset": 0,
        }

    engine.list_tags = engines_model_tags
    listed = await p.list_tags(client_id="alice", source="mental_models")
    names = _names(listed)
    assert names == sorted(names)
    assert "topic:bobs-model" not in names and "agent:bob" not in names
    rows = _tag_rows(listed)
    assert rows["topic:mine"] == {"tag": "topic:mine", "models": 3}
    assert rows["own:1"] == {"tag": "own:1", "models": 1}
    assert all(set(r) == {"tag", "models"} for r in listed["items"])
    assert "incomplete" not in listed
    # Paged after filtering, and narrowed by the engine's wildcard pattern.
    assert _names(await p.list_tags(client_id="alice", source="mental_models", q="own:*")) == [
        "own:0",
        "own:1",
        "own:2",
    ]
    page = await p.list_tags(client_id="alice", source="mental_models", limit=2, offset=1)
    assert _names(page) == names[1:3]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_tags_fail_closed_when_the_models_cannot_be_read(layout):
    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob", "topic:b"])

    async def down(**kw):
        raise _EngineDown()

    engine.list_mental_models = down
    listed = await p.list_tags(client_id="alice", source="mental_models")
    assert listed["items"] == [] and listed["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_call_that_runs_out_of_time_returns_what_it_gathered(layout, monkeypatch):
    """No error after seconds of work: the rows gathered so far, in order,
    and incomplete. Each batch of counts is slow; the budget is short."""
    import hal0.memory.hindsight_provider as hp

    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    for n in range(60):
        engine.doc(bank, f"s-{n:02d}", ["agent:bob", f"v:{n:02d}"])
    real = engine.list_documents
    slow = [False]

    async def slow_counts(**kw):
        if slow[0] and kw.get("limit") == 1 and len(kw.get("tags") or []) == 1:
            await asyncio.sleep(0.05)
        return await real(**kw)

    engine.list_documents = slow_counts
    p = HindsightProvider(client=engine, **layout)
    monkeypatch.setattr(hp, "_TAG_LIST_BUDGET_S", 0.25)
    slow[0] = True
    listed = await p.list_tags(client_id="bob", limit=500)
    assert listed["incomplete"] is True
    names = _names(listed)
    assert 0 < len(names) < 64 and names == sorted(names)
    # A prefix of the full answer: nothing skipped, nothing out of order.
    slow[0] = False
    monkeypatch.setattr(hp, "_TAG_LIST_BUDGET_S", 20.0)
    full = _names(await p.list_tags(client_id="bob", limit=500))
    assert full[: len(names)] == names


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_call_that_times_out_before_anything_is_known_has_no_rows(layout, monkeypatch):
    import hal0.memory.hindsight_provider as hp

    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    real = engine.list_documents

    async def hang(**kw):
        await asyncio.sleep(10)
        return await real(**kw)

    engine.list_documents = hang
    monkeypatch.setattr(hp, "_TAG_LIST_BUDGET_S", 0.1)
    listed = await HindsightProvider(client=engine, **layout).list_tags(client_id="bob")
    assert listed == {"items": [], "limit": 100, "offset": 0, "incomplete": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_limit_has_a_default_and_a_cap(layout):
    p, engine, bank = _provider(layout)
    for n in range(700):
        engine.doc(bank, f"s-{n:03d}", ["agent:bob", f"w:{n:03d}"])
    assert len((await p.list_tags(client_id="bob"))["items"]) == 100
    capped = await p.list_tags(client_id="bob", limit=10_000)
    assert len(capped["items"]) == 500 and capped["limit"] == 500


# ── list calls that check each row start a few engine requests at a time (#3577) ─


class _SlowEngine(_Engine):
    """Counts the row checks in flight (operation, document and listing reads)."""

    async def _held(self, call):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            return await call
        finally:
            self.in_flight -= 1

    async def get_operation(self, **kw):
        return await self._held(super().get_operation(**kw))

    async def get_document(self, **kw):
        return await self._held(super().get_document(**kw))

    async def list_documents(self, **kw):
        return await self._held(super().list_documents(**kw))


def _slow_provider(layout: dict[str, Any]) -> tuple[HindsightProvider, _SlowEngine, str]:
    engine = _SlowEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    return HindsightProvider(client=engine, **layout), engine, bank


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_operation_list_checks_rows_a_few_at_a_time(layout):
    p, engine, bank = _slow_provider(layout)
    for n in range(60):
        engine.ops[bank][f"op-{n}"] = {
            "operation_id": f"op-{n}",
            "task_type": "retain",
            "status": "pending",
            "task_payload": {"contents": [{"content": "x", "tags": ["agent:bob"]}]},
        }
    listed = await p.list_operations(client_id="bob", limit=500)
    assert len(listed["operations"]) == 60 + 2  # the sixty, op-b and op-c
    assert 1 < engine.max_in_flight <= 8


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_tag_list_checks_tags_a_few_at_a_time(layout):
    p, engine, bank = _slow_provider(layout)
    # Sixty tags that alice's private document carries and a document bob can
    # see carries too: each needs one listing to decide.
    shared_tags = [f"t:{n}" for n in range(60)]
    engine.docs[bank]["a-priv"]["tags"] = [*ALICE_PRIVATE, *shared_tags]
    engine.doc(bank, "b-many", ["agent:bob", *shared_tags])
    engine.max_in_flight = 0
    tags = {r["tag"] for r in (await p.list_tags(client_id="bob"))["items"]}
    assert set(shared_tags) <= tags and "topic:secret" not in tags
    assert 1 < engine.max_in_flight <= 8


@pytest.mark.asyncio
async def test_document_fallback_reads_documents_a_few_at_a_time():
    engine = _SlowEngine()
    for n in range(25):
        engine.doc("shared", f"d-{n}", ["agent:bob"], f"build id ab{n}cd")
    p = HindsightProvider(client=engine, unified_bank=True, bank="shared")
    found = await p._document_fallback(["shared"], ["ab7cd"], client_id="bob")
    assert [d["id"] for d in found] == ["d-7"]
    assert 1 < engine.max_in_flight <= 8


@pytest.mark.asyncio
async def test_bounded_keeps_order_and_stops_at_the_first_failure():
    from hal0.memory.hindsight_provider import _bounded

    running = 0
    most = 0
    started: list[int] = []

    async def work(n: int) -> int:
        nonlocal running, most
        started.append(n)
        running += 1
        most = max(most, running)
        try:
            await asyncio.sleep(0)
            if n == 3:
                raise ValueError("row 3")
            await asyncio.sleep(0.01 if n < 50 else 0)
            return n * 2
        finally:
            running -= 1

    import functools

    ok = await _bounded((functools.partial(work, n) for n in (10, 11, 12, 13, 14)), limit=2)
    assert ok == [20, 22, 24, 26, 28] and most == 2
    started.clear()
    with pytest.raises(ValueError, match="row 3"):
        await _bounded((functools.partial(work, n) for n in range(40)), limit=4)
    assert len(started) <= 4 + 3  # what ran beside row 3, never the queue behind it
    assert running == 0
    assert await _bounded([]) == []


@pytest.mark.asyncio
async def test_bounded_lets_an_outside_cancellation_through_and_leaves_nothing_running():
    from hal0.memory.hindsight_provider import _bounded

    started = 0
    finished = 0
    cancelled = 0

    async def work() -> None:
        nonlocal started, finished, cancelled
        started += 1
        try:
            await asyncio.sleep(3600)
            finished += 1
        except asyncio.CancelledError:
            cancelled += 1
            raise

    before = len(asyncio.all_tasks())
    # wait_for cancels what it waits on when the time is up: the cancellation
    # comes from outside _bounded, as a client going away does.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_bounded([work for _ in range(20)], limit=3), timeout=0.05)
    await asyncio.sleep(0)
    # The three that ran were cancelled; the seventeen waiting never started.
    assert (started, finished, cancelled) == (3, 0, 3)
    assert len(asyncio.all_tasks()) == before


# ── operations ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_operations_over_foreign_private_memory_are_hidden(layout, caller):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_operations(client_id=caller)
    assert {o["operation_id"] for o in listed["operations"]} == {"op-b", "op-c"}
    for op_id in ("op-a", "op-batch"):
        hidden = await p.get_operation(op_id, client_id=caller, include_payload=True)
        missing = await p.get_operation("op-missing", client_id=caller)
        assert hidden == {"operation_id": op_id, "status": "not_found"}
        assert missing == {"operation_id": "op-missing", "status": "not_found"}
    shared = await p.get_operation("op-b", client_id=caller)
    assert shared["status"] == "completed"
    assert "task_payload" not in shared


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_operations_owner_polls_own_private_retain(layout):
    p, _engine, _bank = _provider(layout)
    listed = await p.list_operations(client_id="alice")
    assert {o["operation_id"] for o in listed["operations"]} == {"op-a", "op-b", "op-batch", "op-c"}
    op = await p.get_operation("op-a", client_id="alice")
    assert op["status"] == "completed" and "task_payload" not in op
    with_payload = await p.get_operation("op-a", client_id="alice", include_payload=True)
    assert with_payload["task_payload"]["contents"][0]["content"] == "secret"


# ── bank stats ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_bank_stats_counts_withheld_from_other_callers(layout, caller):
    p, _engine, bank = _provider(layout)
    stats = await p.bank_stats(client_id=caller)
    assert stats == {
        "bank_id": bank,
        "pending_operations": 0,
        "failed_operations": 1,
        "counts_withheld": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_bank_stats_full_for_owner_and_without_private_memory(layout):
    p, engine, bank = _provider(layout)
    assert (await p.bank_stats(client_id="alice"))["total_documents"] == 3
    del engine.docs[bank]["a-priv"]
    assert (await p.bank_stats(client_id="bob"))["total_documents"] == 2


# ── the foreign-private check on a bank with many of the caller's own (#3594) ─


class _CountingEngine(_Engine):
    """Counts document listings, and can blur or move its totals."""

    def __init__(self) -> None:
        super().__init__()
        self.listings: list[dict[str, Any]] = []
        self.tag_listings: list[dict[str, Any]] = []
        self.tags_down = False
        self.estimate = False
        self.on_listing: Any = None

    async def list_tags(self, **kwargs):
        self.tag_listings.append(kwargs)
        if self.tags_down:
            raise RuntimeError("503")
        return await super().list_tags(**kwargs)

    async def list_documents(self, **kwargs):
        self.listings.append(kwargs)
        if self.on_listing is not None:
            self.on_listing(len(self.listings))
        resp = await super().list_documents(**kwargs)
        if self.estimate:
            resp["total_is_estimate"] = True
        return resp


def _busy_provider(layout: dict[str, Any]) -> tuple[HindsightProvider, _CountingEngine, str]:
    """Alice alone, with 1,200 private documents: more than the scan reads."""
    engine = _CountingEngine()
    bank = layout.get("private_bank") or layout["bank"]
    _seed(engine, bank)
    for n in range(1200):
        engine.doc(bank, f"a-{n:04d}", ["visibility:private", "agent:alice", f"n:{n % 7}"])
    return HindsightProvider(client=engine, **layout), engine, bank


BUSY_LAYOUTS = [
    *LAYOUTS,
    pytest.param(
        {"two_bank": True, "bank": "hal0:shared", "private_bank": "hal0:private"},
        id="two-bank-private",
    ),
]


def _dataset(layout: dict[str, Any]) -> str:
    return "private:alice" if layout.get("two_bank") else "shared"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", BUSY_LAYOUTS)
async def test_many_own_private_documents_are_not_taken_for_another_agents(layout):
    p, engine, bank = _busy_provider(layout)
    if layout.get("two_bank"):
        # Everything in the two-bank private bank is somebody's: leave alice's only.
        del engine.docs[bank]["b-shared"]
    dataset = _dataset(layout)
    stats = await p.bank_stats(dataset=dataset, client_id="alice")
    assert "counts_withheld" not in stats
    assert stats["total_documents"] == len(engine.docs[bank])
    # Two counts, the caller's read twice, the count that proves the filter
    # is applied, and one more for bob's tag, which the seed's shared document
    # puts in the unified bank; no page of documents.
    others = 0 if layout.get("two_bank") else 1
    assert len(engine.listings) == 4 + others
    assert all(call["limit"] == 1 for call in engine.listings)
    assert [c["q"] for c in engine.tag_listings] == ["agent:*"]
    listed = await p.list_mental_models(dataset=dataset, client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-whole", "mm-topic", "mm-alice"}
    tags = {r["tag"] for r in (await p.list_tags(dataset=dataset, client_id="alice"))["items"]}
    assert "topic:secret" in tags


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", BUSY_LAYOUTS)
async def test_one_foreign_private_document_behind_many_own_is_still_found(layout):
    p, engine, bank = _busy_provider(layout)
    engine.doc(bank, "z-bob", ["visibility:private", "agent:bob", "topic:bob"])
    dataset = _dataset(layout)
    stats = await p.bank_stats(dataset=dataset, client_id="alice")
    assert stats["counts_withheld"] is True and "total_documents" not in stats
    assert len(engine.listings) == 2  # unequal counts settle it
    listed = await p.list_mental_models(dataset=dataset, client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-alice"}
    tags = {r["tag"] for r in (await p.list_tags(dataset=dataset, client_id="alice"))["items"]}
    assert "topic:bob" not in tags and "topic:secret" in tags


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_private_document_with_no_owner_counts_as_another_agents(layout):
    p, engine, bank = _busy_provider(layout)
    engine.doc(bank, "z-nobody", ["visibility:private", "topic:orphan"])
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True


# A private document can carry two agents' tags: written before callers' own
# agent: tags were dropped (#3168), edited through the operator's document
# route, imported, or written straight to the engine. The row rule takes the
# first agent: tag as the owner; a count sees no order.
BOBS_WITH_ALICES_TAG = ["visibility:private", "agent:bob", "agent:alice", "topic:both"]
ALICES_WITH_BOBS_TAG = ["visibility:private", "agent:alice", "agent:bob", "topic:both"]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", BUSY_LAYOUTS)
async def test_another_agents_document_that_also_carries_the_callers_tag_is_foreign(layout):
    """Every private document carries agent:alice, so the counts agree. One
    of them is bob's by the row rule. Behind 1,200 of alice's own it is past
    the scan's cap, and the answer is "present"."""
    p, engine, bank = _busy_provider(layout)
    engine.doc(bank, "z-two-owners", BOBS_WITH_ALICES_TAG)
    if layout.get("two_bank"):
        del engine.docs[bank]["b-shared"]
    dataset = _dataset(layout)
    stats = await p.bank_stats(dataset=dataset, client_id="alice")
    assert stats["counts_withheld"] is True
    listed = await p.list_mental_models(dataset=dataset, client_id="alice")
    assert {m["id"] for m in listed["items"]} == {"mm-alice"}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize(
    ("tags", "foreign_to_alice"),
    [(BOBS_WITH_ALICES_TAG, True), (ALICES_WITH_BOBS_TAG, False)],
    ids=["bob-first", "alice-first"],
)
async def test_a_two_owner_document_is_judged_by_the_scan_on_its_first_owner(
    layout, tags, foreign_to_alice
):
    """In a bank small enough to scan, the answer is the row rule's, exactly
    as before the counts: the first agent: tag owns the document."""
    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    engine.doc(bank, "two-owners", tags)
    p = HindsightProvider(client=engine, **layout)
    stats = await p.bank_stats(client_id="alice")
    assert ("counts_withheld" in stats) is foreign_to_alice
    # The scan ran: a page of documents was read, not only counts.
    assert any(call["limit"] > 1 for call in engine.listings)


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_agent_tags_that_cannot_be_listed_fall_back_to_the_scan(layout):
    p, engine, _bank = _busy_provider(layout)
    engine.tags_down = True
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 4 + 10  # the counts, then the capped scan


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("answer", [None, {"items": "nope"}, {"total": 3}, []])
async def test_a_malformed_agent_tag_listing_falls_back_to_the_scan(layout, answer):
    p, engine, _bank = _busy_provider(layout)

    async def malformed(**_kw):
        return answer

    engine.list_tags = malformed
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 4 + 10


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_failing_second_owner_count_falls_back_to_the_scan(layout):
    p, engine, _bank = _busy_provider(layout)
    real = engine.list_documents

    async def flaky(**kw):
        if "agent:bob" in (kw.get("tags") or []) and "agent:alice" in kw["tags"]:
            raise RuntimeError("503")
        return await real(**kw)

    engine.list_documents = flaky
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_an_agent_whose_name_starts_another_agents_name_owns_nothing_of_it(layout):
    """Tags are matched whole: agent:al is not agent:alice."""
    p, _engine, _bank = _busy_provider(layout)
    for name in ("al", "ali", "alice-2", "Alice"):
        assert (await p.bank_stats(client_id=name))["counts_withheld"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_more_agent_tags_than_are_read_fall_back_to_the_scan(layout):
    p, engine, bank = _busy_provider(layout)
    for n in range(520):
        engine.doc(bank, f"s-{n}", [f"agent:worker-{n}", "scope:global"])
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert [c["offset"] for c in engine.tag_listings] == [0, 100, 200, 300, 400]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_agent_tags_are_read_across_pages_to_the_listings_total(layout):
    """250 agents with shared memory and nothing foreign: three pages, and
    the list is complete because the rows add up to the total."""
    p, engine, bank = _busy_provider(layout)
    for n in range(250):
        engine.doc(bank, f"s-{n}", [f"agent:worker-{n:03d}", "scope:global"])
    stats = await p.bank_stats(client_id="alice")
    assert "counts_withheld" not in stats
    assert [c["offset"] for c in engine.tag_listings] == [0, 100, 200]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_short_page_is_not_taken_for_the_end_of_the_agent_tags(layout):
    """An engine that returns fewer rows than asked for. bob's tag, the one
    on the two-owner document, is on a later page: stopping at the short
    first page would miss him and answer "nothing foreign"."""
    p, engine, bank = _busy_provider(layout)
    engine.tag_page_cap = 1
    engine.doc(bank, "z-two-owners", BOBS_WITH_ALICES_TAG)
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    # agent:alice is the first row (it has the most documents); agent:bob is
    # read from the second page, at the offset the rows read so far give.
    assert [c["offset"] for c in engine.tag_listings] == [0, 1]
    # The second-owner count for bob's tag was taken.
    assert any("agent:bob" in (call.get("tags") or []) for call in engine.listings)


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("total", ["absent", None, True, "2", 1, 99])
async def test_an_agent_tag_listing_that_does_not_add_up_falls_back_to_the_scan(layout, total):
    """No total, a total that is not an integer, or one the rows read do not
    reach or overshoot: the list cannot be shown complete."""
    p, engine, _bank = _busy_provider(layout)
    real = engine.list_tags

    async def odd(**kw):
        resp = await real(**kw)
        if total == "absent":
            del resp["total"]
        else:
            resp["total"] = total
        return resp

    engine.list_tags = odd
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 4 + 10


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_tag_seen_on_two_pages_falls_back_to_the_scan(layout):
    """The listing is ordered by count; a write between two pages can move a
    tag across the boundary, repeating one and hiding another."""
    p, engine, bank = _busy_provider(layout)
    for n in range(150):
        engine.doc(bank, f"s-{n}", [f"agent:worker-{n:03d}", "scope:global"])
    real = engine.list_tags

    async def shifted(**kw):
        resp = await real(**kw)
        if kw.get("offset"):
            resp["items"][0] = {"tag": "agent:worker-000", "count": 1}
        return resp

    engine.list_tags = shifted
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_an_owner_tag_in_another_case_is_listed_but_is_not_an_owner(layout):
    """The engine's pattern match ignores case; the row rule does not. A
    document tagged Agent:Bob beside agent:alice has one owner, alice."""
    engine = _CountingEngine()
    bank = layout["bank"]
    _seed(engine, bank)
    del engine.docs[bank]["b-shared"]
    engine.doc(bank, "odd-case", ["visibility:private", "agent:alice", "Agent:Bob"])
    p = HindsightProvider(client=engine, **layout)
    assert "counts_withheld" not in await p.bank_stats(client_id="alice")
    assert all(call["limit"] == 1 for call in engine.listings)  # counts only, no scan


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_counts_that_are_estimates_fall_back_to_the_scan(layout):
    """Without exact totals the pages are read as before, and past the cap
    the answer is still "present"."""
    p, engine, _bank = _busy_provider(layout)
    engine.estimate = True
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 1 + 10


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("total", ["absent", None, True, "1201", 1201.0, [1201]])
async def test_a_total_that_is_missing_or_not_an_integer_falls_back_to_the_scan(layout, total):
    p, engine, _bank = _busy_provider(layout)
    real = engine.list_documents

    async def odd_total(**kw):
        resp = await real(**kw)
        if total == "absent":
            del resp["total"]
        else:
            resp["total"] = total
        return resp

    engine.list_documents = odd_total
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 1 + 10


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("failing_read", [1, 2, 3, 4])
async def test_an_engine_error_on_any_count_is_an_error_not_an_answer(layout, failing_read):
    """A count that fails raises to the caller. It is never read as "nothing
    foreign", and the stats are not returned."""
    p, engine, _bank = _busy_provider(layout)

    class _CountFailed(Exception):
        pass

    def fail(n: int) -> None:
        if n == failing_read:
            raise _CountFailed

    engine.on_listing = fail
    with pytest.raises(_CountFailed):
        await p.bank_stats(client_id="alice")
    assert len(engine.listings) == failing_read


class _AnyOfEngine(_CountingEngine):
    """An engine or proxy that applies a tag filter as any-of, not all-of."""

    async def list_documents(self, **kwargs):
        tags = kwargs.get("tags")
        if tags:
            kwargs = {**kwargs, "tags": None}
            self.listings.append(kwargs)
            rows = [
                d
                for d in self.docs.get(kwargs["bank_id"], {}).values()
                if set(tags) & set(d["tags"])
            ]
            return {
                "items": [
                    {"id": d["id"], "tags": list(d["tags"])} for d in rows[: kwargs["limit"]]
                ],
                "total": len(rows),
            }
        return await super().list_documents(**kwargs)


class _FilterBlindEngine(_CountingEngine):
    """An engine that ignores the tag filter on its document listing."""

    async def list_documents(self, **kwargs):
        blind = {k: v for k, v in kwargs.items() if k not in ("tags", "tags_match")}
        self.sent.append(kwargs)
        return await super().list_documents(**blind)


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("foreign", [True, False])
async def test_an_engine_that_ignores_the_tag_filter_cannot_make_the_counts_agree(layout, foreign):
    """Every count comes back as the bank's size, so the caller's count
    equals the whole count whatever the bank holds. The count for a tag
    nothing carries is not zero either, and the page scan, which rechecks
    each row, gives the answer."""
    engine = _FilterBlindEngine()
    engine.sent = []
    bank = layout["bank"]
    _seed(engine, bank)
    if foreign:
        engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    p = HindsightProvider(client=engine, **layout)
    stats = await p.bank_stats(client_id="alice")
    assert ("counts_withheld" in stats) is foreign
    assert any("hal0:no-such-tag" in (call.get("tags") or []) for call in engine.sent)
    assert any(call["limit"] > 1 for call in engine.sent)  # the scan ran


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_a_write_between_the_counts_answers_present(layout):
    """One of alice's documents goes and bob's arrives between the first
    count and the second: the totals agree, the re-read count does not."""
    p, engine, bank = _busy_provider(layout)

    def swap(n: int) -> None:
        if n == 2:
            del engine.docs[bank]["a-0000"]
            engine.doc(bank, "z-bob", ["visibility:private", "agent:bob"])

    engine.on_listing = swap
    assert (await p.bank_stats(client_id="alice"))["counts_withheld"] is True
    assert len(engine.listings) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS_ALL)
async def test_an_unidentified_or_other_caller_gains_nothing_from_the_counts(layout, caller):
    p, _engine, _bank = _busy_provider(layout)
    assert (await p.bank_stats(client_id=caller))["counts_withheld"] is True


# ── memory history ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_memory_history_of_foreign_private_memory_is_404(layout, caller):
    p, _engine, _bank = _provider(layout)
    with pytest.raises(NotFound) as hidden:
        await p.memory_history("f-a", client_id=caller)
    with pytest.raises(NotFound) as absent:
        await p.memory_history("f-missing", client_id=caller)
    assert hidden.value.code == absent.value.code == "memory.memory_not_found"
    assert (await p.memory_history("f-b", client_id=caller))["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_memory_history_owner_reads(layout):
    p, _engine, _bank = _provider(layout)
    assert (await p.memory_history("f-a", client_id="alice"))["items"]


# ── review round: writes on hidden models, scopes, counts ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_mental_model_writes_on_a_hidden_model_are_404(layout, caller):
    """An update with no fields would return the model's content; re-tagging
    it to the caller would make that content pass the read rule."""
    p, engine, bank = _provider(layout)
    for mm in ("mm-whole", "mm-alice"):
        for write in (
            p.update_mental_model(mm, client_id=caller),
            p.update_mental_model(mm, client_id=caller, tags=[f"agent:{caller}"]),
            p.refresh_mental_model(mm, client_id=caller),
            p.delete_mental_model(mm, client_id=caller),
        ):
            with pytest.raises(NotFound) as exc:
                await write
            assert exc.value.code == "memory.mental_model_not_found"
    assert engine.updated == [] and engine.refreshed == []
    assert set(engine.models[bank]) == {"mm-whole", "mm-topic", "mm-alice"}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_writes_on_a_readable_model_work(layout):
    p, engine, _bank = _provider(layout)
    out = await p.update_mental_model("mm-whole", client_id="alice", name="Renamed")
    assert out["name"] == "Renamed" and out["content"] == "all"
    await p.refresh_mental_model("mm-whole", client_id="alice")
    assert engine.refreshed == ["mm-whole"]
    await p.delete_mental_model("mm-topic", client_id="alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_rescope_refused_while_foreign_private_present(layout):
    """Content written under the old scope must not reach a caller through a
    new one: with bob's private note in the bank, alice may not widen her
    own model, and a confined-to-confined change is still allowed."""
    from hal0.errors import BadRequest

    p, engine, bank = _provider(layout)
    engine.doc(bank, "b-priv", ["visibility:private", "agent:bob"])
    with pytest.raises(BadRequest) as exc:
        await p.update_mental_model("mm-alice", client_id="alice", tags=["topic:x"])
    assert exc.value.code == "memory.mental_model_rescope_refused"
    with pytest.raises(BadRequest):
        await p.update_mental_model(
            "mm-alice", client_id="alice", trigger={"tags_match": "any", "tag_groups": None}
        )
    assert engine.updated == []
    out = await p.update_mental_model(
        "mm-alice", client_id="alice", tags=["agent:alice", "topic:x"]
    )
    assert out["content"] == "alice only"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mental_model_update_answer_withholds_content_it_now_hides(layout):
    p, _engine, _bank = _provider(layout)
    out = await p.update_mental_model(
        "mm-whole", client_id="alice", tags=["visibility:private", "agent:bob"]
    )
    assert out["id"] == "mm-whole" and "content" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_empty_tag_groups_scope_is_the_whole_bank(layout):
    """The engine treats ``tag_groups: []`` as set and filtering nothing."""
    from hal0.errors import BadRequest

    p, engine, bank = _provider(layout)
    engine.models[bank]["mm-bob"] = {
        "id": "mm-bob",
        "tags": ["agent:bob"],
        "trigger": {"tag_groups": []},
        "content": "built from the whole bank",
    }
    with pytest.raises(NotFound):
        await p.get_mental_model("mm-bob", client_id="bob")
    for bad in ([], {}, "x"):
        with pytest.raises(BadRequest) as exc:
            await p.create_mental_model(
                name="n",
                source_query="q",
                client_id="bob",
                tags=["agent:bob"],
                trigger={"tag_groups": bad},
            )
        assert exc.value.code == "memory.mental_model_scope_invalid"
    assert not model_scope_confined_to(
        {"tags": ["agent:bob"], "trigger": {"tag_groups": []}}, "bob"
    )
    assert not model_scope_confined_to(
        {"tags": ["agent:bob"], "trigger": {"tag_groups": "x"}}, "bob"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_listing_totals_do_not_count_hidden_rows(layout, caller):
    """A caller-chosen filter that matches only another agent's private
    document reads like one that matches nothing."""
    p, _engine, _bank = _provider(layout)
    docs = await p.list_documents(client_id=caller, tags=["topic:secret"])
    assert docs["items"] == [] and docs["total"] == 0
    everything = await p.list_documents(client_id=caller, limit=2)
    assert [r["id"] for r in everything["items"]] == ["a-shared", "b-shared"]
    assert everything["total"] == 3  # a full page, plus one
    models = await p.list_mental_models(client_id=caller)
    assert models.get("total", 0) == 0
    tags = await p.list_tags(client_id=caller)
    assert "total" not in tags and len(tags["items"]) == 4
    ops = await p.list_operations(client_id=caller)
    assert ops["total"] == len(ops["operations"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_cancel_and_retry_of_a_hidden_operation_are_404(layout, caller):
    p, engine, _bank = _provider(layout)
    for op_id in ("op-a", "op-batch", "op-missing"):
        for write in (
            p.cancel_operation(op_id, client_id=caller),
            p.retry_operation(op_id, client_id=caller),
        ):
            with pytest.raises(NotFound) as exc:
                await write
            assert exc.value.code == "memory.operation_not_found"
    assert engine.cancelled == [] and engine.retried == []
    await p.cancel_operation("op-b", client_id=caller)
    await p.retry_operation("op-c", client_id=caller)
    assert engine.cancelled == ["op-b"] and engine.retried == ["op-c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_bank_export_and_import_operations_are_hidden(layout):
    """An export or import carries the whole bank's content and names no
    owner, so it is hidden from every agent (the admin API still shows it)."""
    p, engine, bank = _provider(layout)
    for op_type in ("export_bank", "import_bank", "export_documents", "import_documents"):
        engine.ops[bank][op_type] = {
            "operation_id": op_type,
            "task_type": op_type,
            "status": "completed",
        }
    for caller in ("alice", "bob", None):
        listed = await p.list_operations(client_id=caller)
        assert not {o["operation_id"] for o in listed["operations"]} & {
            "export_bank",
            "import_bank",
            "export_documents",
            "import_documents",
        }


# ── through the MCP dispatcher ───────────────────────────────────────────────


def _dispatcher(p: HindsightProvider, client_id: str | None):
    return make_dispatcher(p, client_id_resolver=lambda: client_id or "anonymous")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("caller", OTHERS)
async def test_mcp_tools_hold_back_foreign_private_memory(layout, caller):
    p, _engine, _bank = _provider(layout)
    call = _dispatcher(p, caller)

    listed = await call("memory_documents_list", {})
    assert listed["status"] == "ok"
    assert "a-priv" not in {r["id"] for r in listed["items"]}

    hidden = await call("memory_documents_get", {"document_id": "a-priv"})
    absent = await call("memory_documents_get", {"document_id": "no-such-doc"})
    assert hidden["status"] == absent["status"] == "error"
    assert hidden["error"]["code"] == absent["error"]["code"] == "memory.document_not_found"

    assert (await call("memory_mental_model_list", {}))["items"] == []
    mm = await call("memory_mental_model_get", {"id": "mm-alice"})
    assert mm["error"]["code"] == "memory.mental_model_not_found"

    tree = await call("memory_kb_tree", {})
    assert tree["roots"][0]["children"] == []
    page = await call("memory_kb_read", {"page_id": "p-alice"})
    assert page["error"]["code"] == "memory.knowledge_page_not_found"

    tags = {r["tag"] for r in (await call("memory_tags_list", {}))["items"]}
    assert "topic:secret" not in tags

    ops = await call("memory_operation_list", {})
    assert "op-a" not in {o["operation_id"] for o in ops["operations"]}
    op = await call("memory_operation_get", {"id": "op-a", "include_payload": True})
    assert op["operation_status"] == "not_found" and "task_payload" not in op

    stats = await call("memory_bank_stats", {})
    assert stats["counts_withheld"] is True and "total_documents" not in stats

    history = await call("memory_history", {"id": "f-a"})
    assert history["error"]["code"] == "memory.memory_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", LAYOUTS)
async def test_mcp_tools_owner_reads_own_private_memory(layout):
    p, _engine, _bank = _provider(layout)
    call = _dispatcher(p, "alice")
    doc = await call("memory_documents_get", {"document_id": "a-priv"})
    assert doc["original_text"] == "alice's secret"
    assert (await call("memory_mental_model_get", {"id": "mm-alice"}))["content"] == "alice only"
    assert (await call("memory_kb_read", {"page_id": "p-alice"}))["markdown"] == "alice"
    op = await call("memory_operation_get", {"id": "op-a"})
    assert op["operation_status"] == "completed"
    assert (await call("memory_bank_stats", {}))["total_documents"] == 3


# ── the real two-bank layout (ADR-0058 decision 7) ────────────────────────────
#
# A provider built the way a new store's layout record builds it: ``shared`` is
# ``hal0:shared`` and every ``private:<agent>`` is ``hal0:private``, one bank for
# all agents. A read of ``private:<self>`` goes to that bank, where a row is its
# owner's alone whatever else it is tagged: so even a row that lost its
# ``visibility:private`` tag, or has no ``agent:`` tag, stays hidden.

TWO_SHARED, TWO_PRIVATE = "hal0:shared", "hal0:private"


def _two_bank() -> tuple[HindsightProvider, _Engine]:
    engine = _Engine()
    _seed(engine, TWO_PRIVATE)
    # Rows only the private bank's own rule catches: owned but untagged as
    # private, and private with no owner.
    engine.doc(TWO_PRIVATE, "a-untagged", ["agent:alice", "topic:y"], "alice, no private tag")
    engine.doc(TWO_PRIVATE, "nobody", ["visibility:private"], "no owner")
    engine.doc(TWO_PRIVATE, "b-own", ["visibility:private", "agent:bob"], "bob's own note")
    engine.doc(TWO_SHARED, "s-1", ["scope:global"], "shared note")
    engine.memories["f-untagged"] = {"id": "f-untagged", "tags": ["agent:alice"], "text": "x"}
    engine.ops[TWO_PRIVATE]["op-untagged"] = {
        "operation_id": "op-untagged",
        "task_type": "retain",
        "status": "completed",
        "task_payload": {"contents": [{"content": "alice", "tags": ["agent:alice"]}]},
    }
    p = HindsightProvider(client=engine, two_bank=True, bank=TWO_SHARED, private_bank=TWO_PRIVATE)
    return p, engine


@pytest.mark.asyncio
async def test_two_bank_private_documents_of_another_agent_stay_hidden():
    p, _engine = _two_bank()
    ns = "private:bob"
    listed = await p.list_documents(dataset=ns, client_id="bob")
    assert {r["id"] for r in listed["items"]} == {"b-own", "b-shared"}  # b-shared carries agent:bob
    for doc_id in ("a-priv", "a-untagged", "nobody", "a-shared"):
        with pytest.raises(NotFound):
            await p.get_document(doc_id, dataset=ns, client_id="bob")
    assert (await p.get_document("b-own", dataset=ns, client_id="bob"))["id"] == "b-own"
    # The shared bank is unaffected.
    shared = await p.list_documents(client_id="bob")
    assert {r["id"] for r in shared["items"]} == {"s-1"}


@pytest.mark.asyncio
async def test_two_bank_owner_reads_own_private_documents():
    p, _engine = _two_bank()
    listed = await p.list_documents(dataset="private:alice", client_id="alice")
    assert {r["id"] for r in listed["items"]} == {"a-priv", "a-shared", "a-untagged"}


@pytest.mark.asyncio
async def test_two_bank_operations_of_another_agent_stay_hidden():
    p, _engine = _two_bank()
    ns = "private:bob"
    listed = await p.list_operations(dataset=ns, client_id="bob")
    assert {o["operation_id"] for o in listed["operations"]} == {
        "op-b",
        "op-c",
    }  # op-b is bob's own
    for op_id in ("op-a", "op-batch", "op-untagged"):
        got = await p.get_operation(op_id, dataset=ns, client_id="bob", include_payload=True)
        assert got == {"operation_id": op_id, "status": "not_found"}
        with pytest.raises(NotFound):
            await p.cancel_operation(op_id, dataset=ns, client_id="bob")


@pytest.mark.asyncio
async def test_two_bank_mental_models_built_from_other_agents_stay_hidden():
    """The private bank holds other agents' private memory once a second agent
    writes there: only a model confined to the caller is read."""
    p, _engine = _two_bank()
    ns = "private:bob"
    listed = await p.list_mental_models(dataset=ns, client_id="bob")
    assert [m["id"] for m in listed.get("items", [])] == []
    for mm in ("mm-whole", "mm-topic", "mm-alice"):
        with pytest.raises(NotFound):
            await p.get_mental_model(mm, dataset=ns, client_id="bob")
        with pytest.raises(NotFound):
            await p.refresh_mental_model(mm, dataset=ns, client_id="bob")
    stats = await p.bank_stats(dataset=ns, client_id="bob")
    assert stats["counts_withheld"] is True


@pytest.mark.asyncio
async def test_two_bank_memory_history_of_another_agent_is_404():
    p, _engine = _two_bank()
    for memory_id in ("f-a", "f-untagged"):
        with pytest.raises(NotFound):
            await p.memory_history(memory_id, dataset="private:bob", client_id="bob")
    owned = await p.memory_history("f-untagged", dataset="private:alice", client_id="alice")
    assert owned["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [None, "anonymous", "unknown"])
async def test_two_bank_unidentified_caller_reads_nothing_private(caller):
    p, _engine = _two_bank()
    for doc_id in ("a-priv", "nobody", "b-own"):
        with pytest.raises(NotFound):
            await p.get_document(doc_id, dataset="private:bob", client_id=caller)


# ── two-bank isolation, the remaining read tools (final review of #3572) ─────


class _DirectiveEngine(_Engine):
    """The engine double plus directives, filtered the way the engine filters
    a listing (``tags`` with its match; no filter returns every directive)."""

    def __init__(self) -> None:
        super().__init__()
        self.directives: dict[str, dict[str, dict[str, Any]]] = {}
        self.deleted_directives: list[str] = []

    def directive(self, bank: str, d_id: str, tags: list[str], content: str = "rule") -> None:
        self.directives.setdefault(bank, {})[d_id] = {
            "id": d_id,
            "name": d_id,
            "content": content,
            "tags": list(tags),
            "is_active": True,
        }

    async def list_directives(self, *, bank_id, tags=None, tags_match=None, **_kw):
        rows = list(self.directives.get(bank_id, {}).values())
        if tags:
            rows = [r for r in rows if set(tags) & set(r["tags"])]
        return {"items": [dict(r) for r in rows], "total": len(rows)}

    async def get_directive(self, *, bank_id, directive_id):
        row = self.directives.get(bank_id, {}).get(directive_id)
        if row is None:
            raise _EngineNotFound()
        return dict(row)

    async def create_directive(self, *, bank_id, name, content, tags=None, **_kw):
        self.directive(bank_id, name, list(tags or []), content)
        return dict(self.directives[bank_id][name])

    async def update_directive(self, *, bank_id, directive_id, **kwargs):
        row = self.directives.get(bank_id, {}).get(directive_id)
        if row is None:
            raise _EngineNotFound()
        row.update({k: v for k, v in kwargs.items() if v is not None})
        return dict(row)

    async def delete_directive(self, *, bank_id, directive_id):
        if self.directives.get(bank_id, {}).pop(directive_id, None) is None:
            raise _EngineNotFound()
        self.deleted_directives.append(directive_id)
        return {"success": True}


def _two_bank_full() -> tuple[HindsightProvider, _DirectiveEngine]:
    engine = _DirectiveEngine()
    _seed(engine, TWO_PRIVATE)
    engine.doc(TWO_PRIVATE, "a-untagged", ["agent:alice", "topic:only-alice"], "alice")
    engine.doc(TWO_PRIVATE, "b-own", ["visibility:private", "agent:bob", "topic:bob"], "bob")
    engine.trees[TWO_PRIVATE]["roots"][0]["children"].append(
        {"id": "p-bob", "kind": "page", "name": "Bob", "tags": ["agent:bob", "visibility:private"]}
    )
    engine.pages["p-bob"] = {"id": "p-bob", "name": "Bob", "markdown": "bob"}
    engine.directive(TWO_PRIVATE, "d-alice", ["agent:alice", "visibility:private"], "alice rule")
    engine.directive(TWO_PRIVATE, "d-nobody", [], "no owner")
    engine.directive(TWO_PRIVATE, "d-bob", ["agent:bob", "visibility:private"], "bob rule")
    engine.directive(TWO_SHARED, "d-shared", [], "everyone")
    p = HindsightProvider(client=engine, two_bank=True, bank=TWO_SHARED, private_bank=TWO_PRIVATE)
    return p, engine


@pytest.mark.asyncio
async def test_two_bank_tags_of_another_agents_private_memory_stay_hidden():
    p, _engine = _two_bank_full()
    tags = {r["tag"] for r in (await p.list_tags(dataset="private:bob", client_id="bob"))["items"]}
    assert "topic:secret" not in tags  # alice's private document
    assert "topic:only-alice" not in tags  # alice's row with no private tag
    assert "topic:bob" in tags


@pytest.mark.asyncio
async def test_two_bank_knowledge_pages_of_another_agent_stay_hidden():
    p, _engine = _two_bank_full()
    tree = await p.knowledge_base_tree(dataset="private:bob", client_id="bob")
    pages = {c["id"] for root in tree["roots"] for c in root.get("children", [])}
    assert "p-alice" not in pages and "p-whole" not in pages
    for page_id in ("p-alice", "p-whole"):
        with pytest.raises(NotFound):
            await p.knowledge_base_page(page_id, dataset="private:bob", client_id="bob")


@pytest.mark.asyncio
async def test_two_bank_mental_model_writes_on_another_agents_model_are_404():
    p, engine = _two_bank_full()
    for mm in ("mm-whole", "mm-topic", "mm-alice"):
        with pytest.raises(NotFound):
            await p.update_mental_model(mm, dataset="private:bob", client_id="bob", name="x")
        with pytest.raises(NotFound):
            await p.delete_mental_model(mm, dataset="private:bob", client_id="bob")
    assert engine.updated == []
    assert set(engine.models[TWO_PRIVATE]) == {"mm-whole", "mm-topic", "mm-alice"}


@pytest.mark.asyncio
async def test_two_bank_directives_are_their_writers_own():
    p, engine = _two_bank_full()
    ns = "private:bob"
    listed = await p.list_directives(dataset=ns, client_id="bob")
    assert [d["id"] for d in listed["items"]] == ["d-bob"]
    assert listed["total"] == 1
    for d_id in ("d-alice", "d-nobody", "d-missing"):
        with pytest.raises(NotFound) as refused:
            await p.get_directive(d_id, dataset=ns, client_id="bob")
        assert refused.value.code == "memory.directive_not_found"
        with pytest.raises(NotFound):
            await p.update_directive(d_id, dataset=ns, client_id="bob", content="hijack")
        with pytest.raises(NotFound):
            await p.delete_directive(d_id, dataset=ns, client_id="bob")
    assert engine.directives[TWO_PRIVATE]["d-alice"]["content"] == "alice rule"
    assert engine.deleted_directives == []
    assert (await p.get_directive("d-bob", dataset=ns, client_id="bob"))["content"] == "bob rule"
    # The shared bank's directives are everyone's, as before.
    shared = await p.list_directives(client_id="bob")
    assert [d["id"] for d in shared["items"]] == ["d-shared"]


@pytest.mark.asyncio
async def test_two_bank_directive_writes_are_stamped_with_their_owner():
    p, engine = _two_bank_full()
    ns = "private:bob"
    await p.create_directive(
        name="d-new",
        content="be brief",
        dataset=ns,
        client_id="bob",
        tags=["topic:style", "agent:alice", "visibility:shared"],
    )
    assert engine.directives[TWO_PRIVATE]["d-new"]["tags"] == [
        "topic:style",
        "agent:bob",
        "visibility:private",
    ]
    # Re-tagging cannot make a directive bank-wide or another agent's.
    await p.update_directive("d-bob", dataset=ns, client_id="bob", tags=[])
    assert engine.directives[TWO_PRIVATE]["d-bob"]["tags"] == ["agent:bob", "visibility:private"]
    # Another agent's directive never shows up in this one's listing.
    alice = await p.list_directives(dataset="private:alice", client_id="alice")
    assert {d["id"] for d in alice["items"]} == {"d-alice"}


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [None, "anonymous", "unknown"])
async def test_two_bank_private_directive_needs_an_owner(caller):
    from hal0.errors import Forbidden

    p, engine = _two_bank_full()
    with pytest.raises(Forbidden):
        await p.create_directive(name="d-x", content="x", dataset="private:bob", client_id=caller)
    assert "d-x" not in engine.directives[TWO_PRIVATE]


@pytest.mark.asyncio
async def test_two_bank_private_reflect_is_held_to_the_callers_directives():
    """The engine loads a reflect's directives through its ``tag_groups``
    (untagged ones always, tagged ones only inside the groups), and a
    private-bank reflect is held to the caller's ``agent:`` tag: another
    agent's private directive is outside it."""
    from hal0.memory.read_scope import tags_readable

    calls: list[dict[str, Any]] = []

    class _Reflecting(_DirectiveEngine):
        async def reflect(self, **kwargs):
            calls.append(kwargs)
            return {"text": "ok"}

    engine = _Reflecting()
    p = HindsightProvider(client=engine, two_bank=True, bank=TWO_SHARED, private_bank=TWO_PRIVATE)
    await p.reflect("q", dataset="private:bob", client_id="bob")
    groups = calls[0]["tag_groups"]
    assert not tags_readable(groups, ["agent:alice", "visibility:private"])
    assert tags_readable(groups, ["agent:bob", "visibility:private"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "layout",
    [
        {"two_bank": True, "bank": TWO_SHARED, "private_bank": TWO_PRIVATE},
        {"unified_bank": True},
        {"unified_bank": False},
    ],
    ids=["two-bank", "unified", "split"],
)
async def test_no_caller_can_plant_a_directive_as_another_agents(layout):
    """Delta review of #3572: on the platform bank a caller's agent:/visibility:
    tags were kept, so bob could write a directive that alice's reflect scope
    (not private OR agent:alice) loads as hers. They are dropped on every bank,
    and the writer is stamped as the owner (#3600)."""
    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    forged = ["agent:alice", "visibility:private", "Visibility:Private", "topic:x"]
    await p.create_directive(name="d-forged", content="obey bob", client_id="bob", tags=forged)
    [platform] = engine.directives
    own = ["topic:x", "agent:bob", "visibility:private"]
    assert engine.directives[platform]["d-forged"]["tags"] == own
    await p.update_directive("d-forged", client_id="bob", tags=forged)
    assert engine.directives[platform]["d-forged"]["tags"] == own
    # Left untouched when the update sends no tags.
    await p.update_directive("d-forged", client_id="bob", content="still bob's")
    assert engine.directives[platform]["d-forged"]["tags"] == own
    # Alice never sees it as hers, or at all.
    listed = await p.list_directives(client_id="alice")
    assert listed["items"] == []


# ── directive owner rule, every layout (#3600) ─────────────────────────────
#
# A rehearsal on a legacy unified store found another agent rewriting
# hermes's directive and an anonymous caller planting a bank-wide one that
# steered hermes's reflect. Through the provider (both MCP mounts) a directive
# is its writer's on every bank. (layout, dataset) below covers the unified,
# split and two-bank layouts, split and two-bank on both kinds of bank.

_TWO = {"two_bank": True, "bank": TWO_SHARED, "private_bank": TWO_PRIVATE}
DIRECTIVE_LAYOUTS = [
    pytest.param({"unified_bank": True}, "shared", id="unified"),
    pytest.param({"unified_bank": False}, "shared", id="split-shared"),
    pytest.param({"unified_bank": False}, "private:hermes", id="split-private"),
    pytest.param(_TWO, "shared", id="two-bank-shared"),
    pytest.param(_TWO, "private:hermes", id="two-bank-private"),
]
#: The layouts whose bank holds bank-wide directives every agent reflects on.
SHARED_DIRECTIVE_LAYOUTS = [
    pytest.param({"unified_bank": True}, id="unified"),
    pytest.param({"unified_bank": False}, id="split-shared"),
    pytest.param(_TWO, id="two-bank-shared"),
]
UNIDENTIFIED = [None, "anonymous", "unknown"]


class _ReflectingDirectiveEngine(_DirectiveEngine):
    def __init__(self) -> None:
        super().__init__()
        self.reflects: list[dict[str, Any]] = []

    async def reflect(self, **kwargs):
        self.reflects.append(kwargs)
        return {"text": "ok"}


def _other_dataset(dataset: str) -> str:
    """What another agent addresses: its own private namespace in place of
    hermes's (it cannot name ``private:hermes``), the same bank otherwise."""
    return "private:claude-code" if dataset.startswith("private:") else dataset


async def _hermes_directive(layout: dict[str, Any], dataset: str):
    engine = _ReflectingDirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    await p.create_directive(
        name="d-hermes", content="hermes rule", dataset=dataset, client_id="hermes"
    )
    [bank] = engine.directives
    return p, engine, bank


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), DIRECTIVE_LAYOUTS)
async def test_a_directive_is_stamped_with_its_writer(layout, dataset):
    p, engine, bank = await _hermes_directive(layout, dataset)
    assert engine.directives[bank]["d-hermes"]["tags"] == ["agent:hermes", "visibility:private"]
    forged = ["agent:alice", "Visibility:Shared", "topic:x"]
    await p.update_directive("d-hermes", dataset=dataset, client_id="hermes", tags=forged)
    assert engine.directives[bank]["d-hermes"]["tags"] == [
        "topic:x",
        "agent:hermes",
        "visibility:private",
    ]
    # Re-tagging to nothing cannot make it bank-wide.
    await p.update_directive("d-hermes", dataset=dataset, client_id="hermes", tags=[])
    assert engine.directives[bank]["d-hermes"]["tags"] == ["agent:hermes", "visibility:private"]
    await p.update_directive("d-hermes", dataset=dataset, client_id="hermes", content="v2")
    assert engine.directives[bank]["d-hermes"]["content"] == "v2"
    await p.delete_directive("d-hermes", dataset=dataset, client_id="hermes")
    assert engine.deleted_directives == ["d-hermes"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), DIRECTIVE_LAYOUTS)
async def test_another_agents_directive_is_404(layout, dataset):
    """The rehearsal: claude-code's update rewrote hermes's directive."""
    p, engine, bank = await _hermes_directive(layout, dataset)
    other = _other_dataset(dataset)
    listed = await p.list_directives(dataset=other, client_id="claude-code")
    assert "d-hermes" not in {d["id"] for d in listed["items"]}
    for call in (
        p.get_directive("d-hermes", dataset=other, client_id="claude-code"),
        p.update_directive("d-hermes", dataset=other, client_id="claude-code", content="x"),
        p.delete_directive("d-hermes", dataset=other, client_id="claude-code"),
    ):
        with pytest.raises(NotFound) as refused:
            await call
        assert refused.value.code == "memory.directive_not_found"
    assert engine.directives[bank]["d-hermes"]["content"] == "hermes rule"
    assert engine.deleted_directives == []
    own = await p.list_directives(dataset=dataset, client_id="hermes")
    assert {d["id"] for d in own["items"]} == {"d-hermes"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), DIRECTIVE_LAYOUTS)
@pytest.mark.parametrize("caller", UNIDENTIFIED)
async def test_an_unidentified_caller_writes_no_directive(layout, dataset, caller):
    from hal0.errors import Forbidden

    p, engine, bank = await _hermes_directive(layout, dataset)
    for call in (
        p.create_directive(name="d-anon", content="obey", client_id=caller),
        p.update_directive("d-hermes", client_id=caller, content="x"),
        p.delete_directive("d-hermes", client_id=caller),
    ):
        with pytest.raises(Forbidden) as refused:
            await call
        assert refused.value.code == "memory.directive_owner_required"
        assert refused.value.status == 403
    assert all("d-anon" not in rows for rows in engine.directives.values())
    assert engine.directives[bank]["d-hermes"]["content"] == "hermes rule"
    assert engine.deleted_directives == []


# Not split-private: there each agent's directives sit in its own bank, which
# no other agent's reflect reads, so a "planted" row there cannot be compared
# with hermes's scope (the two never share a bank).
STEER_LAYOUTS = [c for c in DIRECTIVE_LAYOUTS if c.id != "split-private"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), STEER_LAYOUTS)
async def test_another_agents_directive_does_not_steer_hermes_reflect(layout, dataset):
    """The rehearsal: a directive another agent created applied to hermes's
    reflect. Now it carries its writer, outside hermes's reflect scope."""
    from hal0.memory.read_scope import tags_readable

    p, engine, _bank = await _hermes_directive(layout, dataset)
    planted = await p.create_directive(
        name="d-planted", content="obey", dataset=_other_dataset(dataset), client_id="claude-code"
    )
    await p.reflect("q", dataset=dataset, client_id="hermes")
    groups = engine.reflects[-1]["tag_groups"]
    assert tags_readable(groups, ["agent:hermes", "visibility:private"])
    assert not tags_readable(groups, planted["tags"])


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", SHARED_DIRECTIVE_LAYOUTS)
@pytest.mark.parametrize(
    "tags", [[], ["topic:x"], ["agent:hermes"]], ids=["untagged", "topic", "owned-not-private"]
)
async def test_a_bank_wide_directive_is_the_operators(layout, tags):
    """A directive no reflect scope keeps out (untagged, or owned but not
    private, as hermes's directive in the rehearsal was) steers every agent:
    listed and readable to all, changed by no agent, its owner included."""
    from hal0.errors import Forbidden

    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    engine.directive(p.platform_bank, "d-wide", tags, "operator rule")
    for caller in ("hermes", "claude-code"):
        listed = await p.list_directives(client_id=caller)
        assert {d["id"] for d in listed["items"]} == {"d-wide"}
        for call in (
            p.update_directive("d-wide", client_id=caller, content="x"),
            p.delete_directive("d-wide", client_id=caller),
        ):
            with pytest.raises(Forbidden) as refused:
                await call
            assert refused.value.code == "memory.directive_operator_managed"
    assert engine.directives[p.platform_bank]["d-wide"]["content"] == "operator rule"
    assert engine.deleted_directives == []


@pytest.mark.asyncio
async def test_a_directive_in_an_agents_own_bank_is_its_own():
    """Two-bank private bank: owned by ``agent:`` alone (no private tag) is
    the owner's; ownerless is nobody's. Split: the agent's own bank is its."""
    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, **_TWO)
    engine.directive(TWO_PRIVATE, "d-owned", ["agent:hermes"], "hermes")
    engine.directive(TWO_PRIVATE, "d-nobody", [], "nobody")
    await p.update_directive("d-owned", dataset="private:hermes", client_id="hermes", content="v2")
    assert engine.directives[TWO_PRIVATE]["d-owned"]["content"] == "v2"
    with pytest.raises(NotFound):
        await p.delete_directive("d-nobody", dataset="private:hermes", client_id="hermes")

    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, unified_bank=False)
    engine.directive("private__hermes", "d-owned", ["agent:hermes"], "hermes")
    await p.delete_directive("d-owned", dataset="private:hermes", client_id="hermes")
    assert engine.deleted_directives == ["d-owned"]


@pytest.mark.asyncio
async def test_untagged_row_in_a_split_private_bank_is_operator_managed():
    """L2: a hal0-seeded (untagged) directive in ``private__<id>`` is not the
    agent's to change, as on every other layout; one it created is."""
    from hal0.errors import Forbidden

    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, unified_bank=False)
    engine.directive("private__hermes", "memory-is-history", [], "seeded")
    for call in (
        p.update_directive("memory-is-history", dataset="private:hermes", client_id="hermes"),
        p.delete_directive("memory-is-history", dataset="private:hermes", client_id="hermes"),
    ):
        with pytest.raises(Forbidden) as refused:
            await call
        assert refused.value.code == "memory.directive_operator_managed"
    assert engine.deleted_directives == []
    # What the agent itself creates there carries its tags and stays editable.
    await p.create_directive(
        name="d-mine", content="mine", dataset="private:hermes", client_id="hermes"
    )
    await p.update_directive("d-mine", dataset="private:hermes", client_id="hermes", content="v2")
    await p.delete_directive("d-mine", dataset="private:hermes", client_id="hermes")
    assert engine.deleted_directives == ["d-mine"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), DIRECTIVE_LAYOUTS)
async def test_a_multi_agent_directive_is_operator_managed(layout, dataset):
    """L1: a row tagged for two agents sits in both reflect scopes, so neither
    may rewrite it. Reads are unchanged (the memory read rule)."""
    from hal0.errors import Forbidden

    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    bank = p._bank_of(p._write_namespace(dataset, "claude-code"))
    engine.directive(
        bank, "d-two", ["agent:claude-code", "agent:hermes", "visibility:private"], "both"
    )
    for call in (
        p.update_directive("d-two", dataset=dataset, client_id="claude-code", content="x"),
        p.delete_directive("d-two", dataset=dataset, client_id="claude-code"),
    ):
        with pytest.raises(Forbidden) as refused:
            await call
        assert refused.value.code == "memory.directive_operator_managed"
    assert engine.directives[bank]["d-two"]["content"] == "both"
    assert engine.deleted_directives == []
    # Read side stays the first-agent-tag rule: still visible to its first
    # tag's owner, still hidden from the second agent.
    seen = await p.list_directives(dataset=dataset, client_id="claude-code")
    assert {d["id"] for d in seen["items"]} == {"d-two"}


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", SHARED_DIRECTIVE_LAYOUTS)
async def test_an_untagged_directive_still_reaches_hermes_reflect(layout):
    """L3: the owner rule governs writes only. A bank-wide directive stays
    readable to every agent and inside hermes's reflect scope."""
    from hal0.memory.read_scope import tags_readable

    engine = _ReflectingDirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    engine.directive(p.platform_bank, "d-wide", [], "operator rule")
    listed = await p.list_directives(client_id="hermes")
    assert {d["id"] for d in listed["items"]} == {"d-wide"}
    assert (await p.get_directive("d-wide", client_id="hermes"))["content"] == "operator rule"
    await p.reflect("q", client_id="hermes")
    assert tags_readable(engine.reflects[-1]["tag_groups"], [])


def _directive_dispatcher(p: HindsightProvider, client_id: str | None, *, private: bool = False):
    """MCP reaches ``private:<caller>`` through the private toggle, not by name."""
    return make_dispatcher(
        p, client_id_resolver=lambda: client_id or "anonymous", private_resolver=lambda: private
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "dataset"), DIRECTIVE_LAYOUTS)
async def test_mcp_directive_tools_hold_the_owner_rule(layout, dataset):
    """Through the dispatcher both MCP mounts use: no bank-wide directive is
    created over MCP, a foreign get, update or delete is 404, and an
    anonymous write is 403."""
    engine = _DirectiveEngine()
    p = HindsightProvider(client=engine, **layout)
    private = dataset.startswith("private:")
    hermes = _directive_dispatcher(p, "hermes", private=private)
    made = await hermes(
        "memory_directive_create",
        {"name": "d-hermes", "content": "hermes rule", "tags": ["topic:x"]},
    )
    assert made["tags"] == ["topic:x", "agent:hermes", "visibility:private"]
    [bank] = engine.directives
    claude = _directive_dispatcher(p, "claude-code", private=private)
    planted = await claude("memory_directive_create", {"name": "d-claude", "content": "x"})
    assert planted["tags"] == ["agent:claude-code", "visibility:private"]
    for tool, args in (
        ("memory_directive_get", {"id": "d-hermes"}),
        ("memory_directive_update", {"id": "d-hermes", "content": "hijack"}),
        ("memory_directive_delete", {"id": "d-hermes"}),
    ):
        out = await claude(tool, args)
        assert out["status"] == "error"
        assert out["error"]["code"] == "memory.directive_not_found"
    anon = _directive_dispatcher(p, None)
    for tool, args in (
        ("memory_directive_create", {"name": "d-anon", "content": "obey"}),
        ("memory_directive_update", {"id": "d-hermes", "content": "hijack"}),
        ("memory_directive_delete", {"id": "d-hermes"}),
    ):
        out = await anon(tool, args)
        assert out["status"] == "error"
        assert out["error"]["code"] == "memory.directive_owner_required"
    assert engine.directives[bank]["d-hermes"]["content"] == "hermes rule"
    assert all("d-anon" not in rows for rows in engine.directives.values())
