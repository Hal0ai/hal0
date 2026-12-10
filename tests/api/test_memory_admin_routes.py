"""Tests for the Hindsight admin surface — /api/memory/engine + /api/memory/banks/*.

The admin router forwards an allowlisted slice of the Hindsight REST API
(loopback :9177) through hal0-api so the dashboard can manage banks, browse
the graph, and drive recall/reflect/operations. These tests stub Hindsight
with an httpx.MockTransport behind the real HindsightRestClient.

Run targeted:
    .venv/bin/python -m pytest tests/api/test_memory_admin_routes.py -q
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hal0.activity import AuditStore
from hal0.api.middleware import error_codes
from hal0.api.routes import memory_admin
from hal0.memory.hindsight_client import HindsightRestClient

# ── harness ────────────────────────────────────────────────────────────────────


class _Recorder:
    """Captures upstream requests; serves canned responses by (method, path)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responses: dict[tuple[str, str], httpx.Response] = {}
        self.fail_connect = False

    def respond(self, method: str, path: str, status: int, body: Any) -> None:
        self.responses[(method, path)] = httpx.Response(status, json=body)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_connect:
            raise httpx.ConnectError("connection refused", request=request)
        self.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "body": request.content.decode() if request.content else "",
            }
        )
        key = (request.method, request.url.path)
        if key in self.responses:
            return self.responses[key]
        return httpx.Response(200, json={"echo": request.url.path})


class _HindsightStubProvider:
    """Duck-typed provider exposing the hindsight client like HindsightProvider."""

    def __init__(self, client: HindsightRestClient) -> None:
        self.hindsight_client = client


class _OtherEngineProvider:
    """A provider with no hindsight client (e.g. pgvector fallback)."""


def _build_app(provider: Any) -> FastAPI:
    app = FastAPI()
    error_codes.install(app)
    app.include_router(memory_admin.router, prefix="/api/memory", tags=["memory"])
    app.state.memory_provider = provider
    return app


@pytest.fixture
def recorder() -> _Recorder:
    return _Recorder()


@pytest.fixture
def client(recorder: _Recorder) -> Iterator[TestClient]:
    transport = httpx.MockTransport(recorder.handler)
    http = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9177")
    rest = HindsightRestClient(http_client=http, api_key="hal0-local-noauth")
    app = _build_app(_HindsightStubProvider(rest))
    with TestClient(app) as c:
        yield c


# ── gating ─────────────────────────────────────────────────────────────────────


def test_banks_503_when_memory_disabled() -> None:
    app = _build_app(None)
    with TestClient(app) as c:
        r = c.get("/api/memory/banks")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "memory.unavailable"


def test_banks_501_when_engine_not_hindsight() -> None:
    app = _build_app(_OtherEngineProvider())
    with TestClient(app) as c:
        r = c.get("/api/memory/banks")
    assert r.status_code == 501
    assert r.json()["error"]["code"] == "memory.engine_unsupported"


def test_bank_id_with_invalid_chars_400(client: TestClient) -> None:
    r = client.get("/api/memory/banks/bad..id/stats")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "memory.invalid_bank"


def test_colon_namespaced_bank_id_forwards(client: TestClient, recorder: _Recorder) -> None:
    """Foreign agents mint colon-namespaced banks (``claude::mint``,
    ``global:hal0``) directly on the shared engine; the admin surface must
    browse them instead of 400ing (the "stats unavailable" bug)."""
    for bank in ("claude::mint", "global:hal0", "private:claude"):
        recorder.respond(
            "GET", f"/v1/default/banks/{bank}/stats", 200, {"bank_id": bank, "total_nodes": 1}
        )
        r = client.get(f"/api/memory/banks/{bank}/stats")
        assert r.status_code == 200, (bank, r.json())
        assert r.json()["bank_id"] == bank
        assert recorder.requests[-1]["path"] == f"/v1/default/banks/{bank}/stats"


def test_leading_colon_bank_id_still_400(client: TestClient) -> None:
    r = client.get("/api/memory/banks/:sneaky/stats")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "memory.invalid_bank"


def test_dotted_bank_id_forwards(client: TestClient, recorder: _Recorder) -> None:
    """The hindsight coding-agent plugin names a bank after the repo, and repo
    names carry dots (``coding-agent::ultrareview-1.4``). The grammar used to
    block every dot as a "path trick", so such a bank browsed fine through the
    engine but 400ed on every hal0 route — including its own delete."""
    bank = "coding-agent::ultrareview-1.4"
    recorder.respond(
        "GET", f"/v1/default/banks/{bank}/stats", 200, {"bank_id": bank, "total_nodes": 1}
    )
    r = client.get(f"/api/memory/banks/{bank}/stats")
    assert r.status_code == 200, r.json()
    assert recorder.requests[-1]["path"] == f"/v1/default/banks/{bank}/stats"


def test_dotted_bank_id_delete_forwards(client: TestClient, recorder: _Recorder) -> None:
    bank = "coding-agent::ultrareview-1.4"
    r = client.delete(f"/api/memory/banks/{bank}?confirm={bank}")
    assert r.status_code == 200, r.json()
    assert recorder.requests[-1]["method"] == "DELETE"
    assert recorder.requests[-1]["path"] == f"/v1/default/banks/{bank}"


@pytest.mark.parametrize("bank", ["...", ".hidden", "a..b", "bad..id"])
def test_dot_segment_bank_ids_still_400(client: TestClient, bank: str) -> None:
    """Dots are allowed inside an id; a dot-only segment, a leading dot and a
    ``..`` run are not — those are the shapes that read as path syntax. (A
    bare ``.``/``..`` segment never reaches the handler: the HTTP client
    normalises it away before the request leaves.)"""
    r = client.get(f"/api/memory/banks/{bank}/stats")
    assert r.status_code == 400, (bank, r.status_code)
    assert r.json()["error"]["code"] == "memory.invalid_bank"


# ── #1796: unknown-bank stats must 404, not 200 with zeroed counters ───────────


def test_stats_for_unknown_bank_404s(client: TestClient, recorder: _Recorder) -> None:
    """Hindsight's own /stats answers 200 all-zero for a bank that was never
    created — the exact shape reported live. The route must double-check
    against the bank listing and 404 rather than forward that verbatim."""
    recorder.respond("GET", "/v1/default/banks/ghost-bank/stats", 200, {"bank_id": "ghost-bank"})
    recorder.respond("GET", "/v1/default/banks", 200, {"banks": [{"bank_id": "shared"}]})
    r = client.get("/api/memory/banks/ghost-bank/stats")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "memory.bank_not_found"


def test_stats_for_real_but_empty_bank_still_200s(client: TestClient, recorder: _Recorder) -> None:
    """A real bank with genuinely zero items must NOT 404 — only an id
    missing from the bank listing does."""
    recorder.respond("GET", "/v1/default/banks/fresh-bank/stats", 200, {"bank_id": "fresh-bank"})
    recorder.respond("GET", "/v1/default/banks", 200, {"banks": [{"bank_id": "fresh-bank"}]})
    r = client.get("/api/memory/banks/fresh-bank/stats")
    assert r.status_code == 200
    assert r.json()["bank_id"] == "fresh-bank"


# ── forwarding: reads ──────────────────────────────────────────────────────────


def test_banks_list_forwards_and_returns_payload(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond(
        "GET", "/v1/default/banks", 200, {"banks": [{"bank_id": "shared", "fact_count": 2}]}
    )
    r = client.get("/api/memory/banks")
    assert r.status_code == 200
    assert r.json()["banks"][0]["bank_id"] == "shared"


def test_graph_forwards_query_params(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("GET", "/v1/default/banks/shared/graph", 200, {"nodes": [], "edges": []})
    r = client.get(
        "/api/memory/banks/shared/graph", params={"type": "world", "limit": 50, "q": "x"}
    )
    assert r.status_code == 200
    fwd = recorder.requests[-1]
    assert fwd["path"] == "/v1/default/banks/shared/graph"
    assert fwd["params"] == {"type": "world", "limit": "50", "q": "x"}


def test_entities_graph_min_count_param(client: TestClient, recorder: _Recorder) -> None:
    r = client.get("/api/memory/banks/shared/entities/graph", params={"min_count": 2})
    assert r.status_code == 200
    fwd = recorder.requests[-1]
    assert fwd["path"] == "/v1/default/banks/shared/entities/graph"
    assert fwd["params"] == {"min_count": "2"}


def test_timeseries_maps_to_memories_timeseries(client: TestClient, recorder: _Recorder) -> None:
    r = client.get("/api/memory/banks/shared/stats/timeseries", params={"period": "7d"})
    assert r.status_code == 200
    fwd = recorder.requests[-1]
    assert fwd["path"] == "/v1/default/banks/shared/stats/memories-timeseries"
    assert fwd["params"] == {"period": "7d"}


def test_memories_list_maps_paths_and_params(client: TestClient, recorder: _Recorder) -> None:
    r = client.get(
        "/api/memory/banks/shared/memories",
        params={"type": "world", "q": "alpha", "limit": 10, "offset": 5},
    )
    assert r.status_code == 200
    fwd = recorder.requests[-1]
    assert fwd["path"] == "/v1/default/banks/shared/memories/list"
    assert fwd["params"] == {"type": "world", "q": "alpha", "limit": "10", "offset": "5"}


# ── forwarding: writes ─────────────────────────────────────────────────────────


def test_recall_post_passes_body_through(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond(
        "POST", "/v1/default/banks/shared/memories/recall", 200, {"results": [{"text": "x"}]}
    )
    body = {"query": "what changed", "budget": "high", "include": {"entities": {}}}
    r = client.post("/api/memory/banks/shared/recall", json=body)
    assert r.status_code == 200
    fwd = recorder.requests[-1]
    assert fwd["path"] == "/v1/default/banks/shared/memories/recall"
    assert '"budget": "high"' in fwd["body"] or '"budget":"high"' in fwd["body"]


def test_reflect_post_forwards(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("POST", "/v1/default/banks/shared/reflect", 200, {"text": "you are hal0"})
    r = client.post("/api/memory/banks/shared/reflect", json={"query": "who am i"})
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/reflect"


def test_memory_curate_patch_forwards(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond(
        "PATCH",
        "/v1/default/banks/shared/memories/fact-1",
        200,
        {"id": "fact-1", "text": "edited", "state": "invalidated"},
    )
    r = client.patch(
        "/api/memory/banks/shared/memories/fact-1",
        json={"text": "edited", "state": "invalidated", "reason": "stale"},
    )
    assert r.status_code == 200
    assert r.json()["state"] == "invalidated"
    fwd = recorder.requests[-1]
    assert fwd["method"] == "PATCH"
    assert fwd["path"] == "/v1/default/banks/shared/memories/fact-1"
    assert '"reason": "stale"' in fwd["body"] or '"reason":"stale"' in fwd["body"]


# ── #1026: response-shape guards on the cognition consoles ──────────────────────


def test_recall_shape_drift_maps_to_502(client: TestClient, recorder: _Recorder) -> None:
    # Upstream drops the ``results`` key → loud 502 instead of a blank console.
    recorder.respond("POST", "/v1/default/banks/shared/memories/recall", 200, {"answers": []})
    r = client.post("/api/memory/banks/shared/recall", json={"query": "x"})
    assert r.status_code == 502
    payload = r.json()["error"]
    assert payload["code"] == "memory.engine_shape"
    assert payload["details"]["expected_key"] == "results"


def test_reflect_shape_drift_maps_to_502(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("POST", "/v1/default/banks/shared/reflect", 200, {"summary": "nope"})
    r = client.post("/api/memory/banks/shared/reflect", json={"query": "x"})
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "memory.engine_shape"


def test_directives_get_shape_guard(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("GET", "/v1/default/banks/shared/directives", 200, {"items": [], "total": 0})
    r = client.get("/api/memory/banks/shared/directives")
    assert r.status_code == 200

    recorder.respond("GET", "/v1/default/banks/shared/directives", 200, {"directives": []})
    r = client.get("/api/memory/banks/shared/directives")
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "memory.engine_shape"


def test_knowledge_base_tree_and_page_forward(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/knowledge-base/tree",
        200,
        {"nodes": [{"id": "f1", "name": "Showcase"}]},
    )
    r = client.get("/api/memory/banks/shared/knowledge-base/tree")
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/knowledge-base/tree"

    recorder.respond("GET", "/v1/default/banks/shared/knowledge-base/pages/p1", 200, {"id": "p1"})
    r = client.get("/api/memory/banks/shared/knowledge-base/pages/p1")
    assert r.status_code == 200


def test_knowledge_page_refresh_and_edit_go_through_engine_routes(
    client: TestClient, recorder: _Recorder
) -> None:
    """#3564: a 1.x engine serves no page refresh and no page PATCH.

    hal0 forwards neither; a page is refreshed and edited through the mental
    model its tree node names, on routes the engine does serve.
    """
    before = len(recorder.requests)
    r = client.post("/api/memory/banks/shared/knowledge-base/pages/kp-1/refresh")
    assert r.status_code == 404
    r = client.patch("/api/memory/banks/shared/knowledge-base/pages/kp-1", json={"tags": []})
    assert r.status_code == 405
    assert len(recorder.requests) == before

    recorder.respond(
        "POST",
        "/v1/default/banks/shared/mental-models/mm-1/refresh",
        200,
        {"operation_id": "op-1"},
    )
    r = client.post("/api/memory/banks/shared/mental-models/mm-1/refresh")
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "POST"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/mental-models/mm-1/refresh"

    recorder.respond("PATCH", "/v1/default/banks/shared/mental-models/mm-1", 200, {"id": "mm-1"})
    r = client.patch("/api/memory/banks/shared/mental-models/mm-1", json={"tags": ["a"]})
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "PATCH"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/mental-models/mm-1"


def test_mental_model_clear_and_full_refresh_forward(
    client: TestClient, recorder: _Recorder
) -> None:
    """#3576: the repair empties a hidden model, then refreshes it in full."""
    recorder.respond(
        "POST", "/v1/default/banks/shared/mental-models/mm-1/clear", 200, {"id": "mm-1"}
    )
    r = client.post("/api/memory/banks/shared/mental-models/mm-1/clear")
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "POST"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/mental-models/mm-1/clear"

    recorder.respond(
        "POST",
        "/v1/default/banks/shared/mental-models/mm-1/refresh",
        200,
        {"operation_id": "op-1"},
    )
    r = client.post("/api/memory/banks/shared/mental-models/mm-1/refresh", json={"mode": "full"})
    assert r.status_code == 200
    assert '"mode"' in recorder.requests[-1]["body"] and '"full"' in recorder.requests[-1]["body"]


def test_bank_create_put_and_delete_forward(client: TestClient, recorder: _Recorder) -> None:
    r = client.put("/api/memory/banks/scratch", json={"retain_extraction_mode": "concise"})
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "PUT"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/scratch"

    # Bank deletion is guarded: without a matching ?confirm= it is rejected
    # (400) with a dry-run preview, and the DELETE is NOT forwarded upstream
    # (a read-only stats probe for the preview is allowed).
    r = client.delete("/api/memory/banks/scratch")
    assert r.status_code == 400
    details = r.json()["error"]["details"]
    assert details["bank_id"] == "scratch" and details["requires_confirm"] is True
    assert details["preview"]["bank_id"] == "scratch"
    assert not any(rq["method"] == "DELETE" for rq in recorder.requests)

    # Mismatched confirmation is likewise rejected without forwarding a DELETE.
    r = client.delete("/api/memory/banks/scratch?confirm=other")
    assert r.status_code == 400
    assert not any(rq["method"] == "DELETE" for rq in recorder.requests)

    # Matching confirmation forwards the DELETE.
    r = client.delete("/api/memory/banks/scratch?confirm=scratch")
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "DELETE"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/scratch"


def test_unconfirmed_bank_delete_returns_stats_preview(
    client: TestClient, recorder: _Recorder
) -> None:
    """#1024: an unconfirmed bank delete surfaces a dry-run item-count preview."""
    recorder.respond(
        "GET",
        "/v1/default/banks/scratch/stats",
        200,
        {"total_nodes": 42, "total_documents": 7, "total_observations": 3, "unrelated": "x"},
    )
    r = client.delete("/api/memory/banks/scratch")
    assert r.status_code == 400
    preview = r.json()["error"]["details"]["preview"]
    assert preview["stats_available"] is True
    assert preview["item_count"] == 42
    assert preview["counts"] == {
        "total_nodes": 42,
        "total_documents": 7,
        "total_observations": 3,
    }
    # The rejection still forwarded no DELETE upstream.
    assert not any(rq["method"] == "DELETE" for rq in recorder.requests)


def test_unconfirmed_bank_delete_preview_failsoft_when_stats_unreachable(
    recorder: _Recorder,
) -> None:
    """The preview degrades gracefully when the stats probe fails — still 400."""
    recorder.fail_connect = True
    transport = httpx.MockTransport(recorder.handler)
    http = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9177")
    rest = HindsightRestClient(http_client=http, api_key="hal0-local-noauth")
    app = _build_app(_HindsightStubProvider(rest))
    with TestClient(app) as c:
        r = c.delete("/api/memory/banks/scratch")
    assert r.status_code == 400
    preview = r.json()["error"]["details"]["preview"]
    assert preview["stats_available"] is False
    assert preview["item_count"] is None


def test_operation_retry_and_consolidate_forward(client: TestClient, recorder: _Recorder) -> None:
    r = client.post("/api/memory/banks/shared/operations/op-1/retry")
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/operations/op-1/retry"

    r = client.post("/api/memory/banks/shared/consolidate", json={})
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/consolidate"


def test_operation_discard_uses_terminal_delete_not_cancel(
    client: TestClient, recorder: _Recorder
) -> None:
    """Discarding a failed op must hit the engine's ``/delete`` route.

    The bare ``DELETE .../operations/{id}`` is the engine's cancel, which
    409s on a failed row ("only 'pending' and 'processing' operations can be
    cancelled"), so the Operations tab could never clear failed work.
    """
    r = client.delete("/api/memory/banks/shared/operations/op-1/delete")
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "DELETE"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/operations/op-1/delete"

    r = client.delete("/api/memory/banks/shared/operations/op-2")
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/operations/op-2"


def test_operation_get_flags_zero_fact_retain(client: TestClient, recorder: _Recorder) -> None:
    """#2030: the single-op poll target must say when a completed retain
    learned nothing — a bare `completed`/`error_message: null` for a retain
    that stored nothing retrievable is the regression."""
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/operations/op-1",
        200,
        {
            "operation_id": "op-1",
            "operation_type": "retain",
            "status": "completed",
            "retry_count": 0,
            "error_message": None,
            "result_metadata": {"document_id": "doc-1", "unit_ids_count": 0, "items_count": 1},
        },
    )
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/documents/doc-1",
        200,
        {"id": "doc-1", "memory_unit_count": 0},
    )
    r = client.get("/api/memory/banks/shared/operations/op-1")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "completed"  # visible, not reclassified as error
    assert body["facts_extracted"] == 0
    assert body["nothing_learned"] is True
    assert "nothing was learned" in body["notice"]


def test_operation_get_nonzero_yield_passes_through_with_count(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/operations/op-2",
        200,
        {
            "operation_id": "op-2",
            "operation_type": "retain",
            "status": "completed",
            "result_metadata": {"document_id": "doc-2", "unit_ids_count": 11},
        },
    )
    r = client.get("/api/memory/banks/shared/operations/op-2")
    assert r.status_code == 200
    body = r.json()
    assert body["facts_extracted"] == 11
    assert "nothing_learned" not in body
    assert "notice" not in body
    # A non-zero yield needs no document fetch — exactly one upstream call.
    assert [q["path"] for q in recorder.requests] == ["/v1/default/banks/shared/operations/op-2"]


def test_operation_get_non_retain_op_is_verbatim(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/operations/op-3",
        200,
        {"operation_id": "op-3", "operation_type": "consolidation", "status": "completed"},
    )
    r = client.get("/api/memory/banks/shared/operations/op-3")
    assert r.status_code == 200
    assert r.json() == {
        "operation_id": "op-3",
        "operation_type": "consolidation",
        "status": "completed",
    }


def test_mental_model_refresh_forwards(client: TestClient, recorder: _Recorder) -> None:
    r = client.post("/api/memory/banks/shared/mental-models/mm-1/refresh")
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/mental-models/mm-1/refresh"


def test_document_delete_and_reprocess_forward(client: TestClient, recorder: _Recorder) -> None:
    r = client.delete("/api/memory/banks/shared/documents/doc-1")
    assert r.status_code == 200
    assert recorder.requests[-1]["method"] == "DELETE"
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/documents/doc-1"

    r = client.post("/api/memory/banks/shared/documents/doc-1/reprocess")
    assert r.status_code == 200
    assert recorder.requests[-1]["path"] == "/v1/default/banks/shared/documents/doc-1/reprocess"


# ── #1024: destructive ops are audited ─────────────────────────────────────────


def _build_app_with_audit(provider: Any, audit: AuditStore) -> FastAPI:
    app = _build_app(provider)
    app.state.audit = audit
    return app


def test_destructive_ops_land_audit_rows(recorder: _Recorder, tmp_path: Any) -> None:
    audit = AuditStore(tmp_path / "audit.db")
    audit.init_schema()
    transport = httpx.MockTransport(recorder.handler)
    http = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9177")
    rest = HindsightRestClient(http_client=http, api_key="hal0-local-noauth")
    app = _build_app_with_audit(_HindsightStubProvider(rest), audit)

    with TestClient(app) as c:
        # Rejected (unconfirmed) bank delete → NOT a destructive op → no row.
        assert c.delete("/api/memory/banks/scratch").status_code == 400
        assert audit.query(action="memory.bank.delete") == []

        # Confirmed bank delete → audited, actor derived from X-hal0-Agent.
        r = c.delete(
            "/api/memory/banks/scratch?confirm=scratch", headers={"X-hal0-Agent": "hermes"}
        )
        assert r.status_code == 200
        # A generic table DELETE (document) → audited via _make_handler.
        assert c.delete("/api/memory/banks/scratch/documents/doc-1").status_code == 200

    bank_rows = audit.query(action="memory.bank.delete")
    assert bank_rows, "expected a memory.bank.delete audit row"
    assert bank_rows[0]["outcome"] == "ok"
    assert bank_rows[0]["actor"] == "mcp:hermes"
    assert bank_rows[0]["target"] == "scratch"

    doc_rows = audit.query(action="memory.document.delete")
    assert doc_rows, "expected a memory.document.delete audit row"
    assert doc_rows[0]["actor"] == "dashboard"
    assert doc_rows[0]["target"] == "/v1/default/banks/scratch/documents/doc-1"


def test_curate_patch_lands_audit_row(recorder: _Recorder, tmp_path: Any) -> None:
    """PR #1987 review M7: curate PATCH used to ride _FORWARDS unaudited —

    a soft-delete (state="invalidated") is reversible, so it correctly stays
    out of DESTRUCTIVE_MEMORY_ROUTES/CONFIRM_GUARDED_MEMORY_ROUTES, but it
    still needs a record_action row so "who invalidated this, when" is
    answerable, the same way every DELETE forward already is.
    """
    audit = AuditStore(tmp_path / "audit.db")
    audit.init_schema()
    recorder.respond(
        "PATCH",
        "/v1/default/banks/shared/memories/fact-1",
        200,
        {"id": "fact-1", "state": "invalidated"},
    )
    transport = httpx.MockTransport(recorder.handler)
    http = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9177")
    rest = HindsightRestClient(http_client=http, api_key="hal0-local-noauth")
    app = _build_app_with_audit(_HindsightStubProvider(rest), audit)

    with TestClient(app) as c:
        r = c.patch(
            "/api/memory/banks/shared/memories/fact-1",
            json={"state": "invalidated", "reason": "stale"},
            headers={"X-hal0-Agent": "hermes"},
        )
        assert r.status_code == 200

    rows = audit.query(action="memory.memory.curate")
    assert rows, "expected a memory.memory.curate audit row"
    assert rows[0]["outcome"] == "ok"
    assert rows[0]["actor"] == "mcp:hermes"
    assert rows[0]["target"] == "/v1/default/banks/shared/memories/fact-1"


def test_curate_patch_clears_bank_graph_cache(client: TestClient, recorder: _Recorder) -> None:
    """PR #1987 review M5: a curate PATCH must invalidate the bank's cached

    graph slab immediately — otherwise a units/subgraph GET within the 45s
    TTL keeps serving pre-mutation salience/link_counts_by_type.
    """
    from hal0.api.routes import _memory_subgraph as sg

    memory_admin._GRAPH_CACHE = sg.GraphCache()
    memory_admin._GRAPH_CACHE.put("shared:memories::", {"nodes": [], "edges": []})
    memory_admin._GRAPH_CACHE.put("other-bank:memories::", {"nodes": [], "edges": []})

    recorder.respond(
        "PATCH",
        "/v1/default/banks/shared/memories/fact-1",
        200,
        {"id": "fact-1", "state": "invalidated"},
    )
    r = client.patch(
        "/api/memory/banks/shared/memories/fact-1",
        json={"state": "invalidated"},
    )
    assert r.status_code == 200
    assert memory_admin._GRAPH_CACHE.peek("shared:memories::") is None
    # a differently-prefixed bank's slab is untouched.
    assert memory_admin._GRAPH_CACHE.peek("other-bank:memories::") is not None


# ── upstream error mapping ─────────────────────────────────────────────────────


def test_upstream_4xx_maps_to_same_status_with_engine_error_code(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond("GET", "/v1/default/banks/ghost/stats", 404, {"detail": "bank not found"})
    r = client.get("/api/memory/banks/ghost/stats")
    assert r.status_code == 404
    payload = r.json()["error"]
    assert payload["code"] == "memory.engine_error"
    assert "bank not found" in str(payload["details"])


def test_upstream_5xx_maps_to_502(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("GET", "/v1/default/banks", 500, {"detail": "boom"})
    r = client.get("/api/memory/banks")
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "memory.engine_error"


def test_upstream_unreachable_maps_to_503(client: TestClient, recorder: _Recorder) -> None:
    recorder.fail_connect = True
    r = client.get("/api/memory/banks")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "memory.engine_unreachable"


# ── GET /api/memory/engine (fail-soft aggregator) ──────────────────────────────


def test_engine_aggregator_reports_version_features_and_bank_count(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond(
        "GET",
        "/version",
        200,
        {"api_version": "0.7.2", "features": {"observations": True, "mcp": True}},
    )
    recorder.respond(
        "GET",
        "/v1/default/banks",
        200,
        {"banks": [{"bank_id": "shared"}, {"bank_id": "private__hermes"}]},
    )
    r = client.get("/api/memory/engine")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["engine"] == "hindsight"
    assert body["reachable"] is True
    assert body["version"] == "0.7.2"
    assert body["features"]["observations"] is True
    assert body["banks_total"] == 2


def test_engine_aggregator_fail_soft_when_unreachable(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.fail_connect = True
    r = client.get("/api/memory/engine")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["reachable"] is False
    assert body["version"] is None


def test_engine_aggregator_when_memory_disabled() -> None:
    app = _build_app(None)
    with TestClient(app) as c:
        r = c.get("/api/memory/engine")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is False
    assert body["reachable"] is False
    assert body["engine"] is None


# ── mounted on the real app ────────────────────────────────────────────────────


def test_engine_route_mounted_on_create_app(tmp_hal0_home: str) -> None:
    from hal0.api import create_app

    app = create_app()
    with TestClient(app) as c:
        r = c.get("/api/memory/engine")
    # Any non-404 means the router is mounted; payload contract covered above.
    assert r.status_code == 200
    assert "enabled" in r.json()


# ── /banks/{bank_id}/profile — composed; the engine's own route is a 410 ──────

_LISTED_BANKS = {
    "banks": [
        # ``q`` is a substring filter on id or name: a near-miss id is listed too.
        {
            "bank_id": "shared-archive",
            "name": "Archive",
            "disposition": {"skepticism": 1, "literalism": 1, "empathy": 1},
            "mission": "old",
        },
        {
            "bank_id": "shared",
            "name": "Shared brain",
            "disposition": {"skepticism": 5, "literalism": 1, "empathy": 2},
            "mission": "help the household",
        },
    ]
}


def test_profile_get_composes_from_the_bank_list(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("GET", "/v1/default/banks", 200, _LISTED_BANKS)
    r = client.get("/api/memory/banks/shared/profile")
    assert r.status_code == 200
    assert r.json() == {
        "bank_id": "shared",
        "name": "Shared brain",
        "disposition": {"skepticism": 5, "literalism": 1, "empathy": 2},
        "mission": "help the household",
        "background": "help the household",
    }
    assert [(q["method"], q["path"]) for q in recorder.requests] == [("GET", "/v1/default/banks")]
    assert recorder.requests[0]["params"]["q"] == "shared"


def test_profile_get_unknown_bank_404(client: TestClient, recorder: _Recorder) -> None:
    recorder.respond("GET", "/v1/default/banks", 200, _LISTED_BANKS)
    r = client.get("/api/memory/banks/nope/profile")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "memory.bank_not_found"


def test_profile_put_writes_traits_as_config_overrides(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond("GET", "/v1/default/banks", 200, _LISTED_BANKS)
    r = client.put(
        "/api/memory/banks/shared/profile", json={"disposition": {"skepticism": 4, "empathy": 3}}
    )
    assert r.status_code == 200, r.text
    patches = [q for q in recorder.requests if q["method"] == "PATCH"]
    assert [q["path"] for q in patches] == ["/v1/default/banks/shared/config"]
    assert json.loads(patches[0]["body"]) == {
        "updates": {"disposition_skepticism": 4, "disposition_empathy": 3}
    }
    assert not any(q["path"].endswith("/profile") for q in recorder.requests)
    assert r.json()["bank_id"] == "shared"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"disposition": {}},
        {"disposition": {"cheerfulness": 3}},
        {"disposition": {"skepticism": 0}},
        {"disposition": {"skepticism": 6}},
        {"disposition": {"skepticism": "4"}},
        {"disposition": {"skepticism": True}},
    ],
)
def test_profile_put_rejects_bad_bodies(
    client: TestClient, recorder: _Recorder, body: dict[str, Any]
) -> None:
    recorder.respond("GET", "/v1/default/banks", 200, _LISTED_BANKS)
    r = client.put("/api/memory/banks/shared/profile", json=body)
    assert r.status_code == 422
    assert not [q for q in recorder.requests if q["method"] == "PATCH"]


def test_profile_put_unknown_bank_404_without_writing(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond("GET", "/v1/default/banks", 200, _LISTED_BANKS)
    r = client.put("/api/memory/banks/nope/profile", json={"disposition": {"empathy": 2}})
    assert r.status_code == 404
    assert not [q for q in recorder.requests if q["method"] == "PATCH"]


def test_profile_get_resolves_an_alias_to_the_canonical_bank(
    client: TestClient, recorder: _Recorder
) -> None:
    recorder.respond(
        "GET",
        "/v1/default/banks",
        200,
        {
            "banks": [
                {
                    "bank_id": "shared",
                    "name": "Shared brain",
                    "disposition": {"skepticism": 3, "literalism": 3, "empathy": 3},
                    "mission": "",
                    "matched_aliases": ["household"],
                }
            ],
            "total": 1,
        },
    )
    r = client.get("/api/memory/banks/household/profile")
    assert r.status_code == 200
    assert r.json()["bank_id"] == "shared"


def _paged_client(handler: Any) -> TestClient:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9177"
    )
    rest = HindsightRestClient(http_client=http, api_key="hal0-local-noauth")
    return TestClient(_build_app(_HindsightStubProvider(rest)))


def test_profile_get_walks_pages_of_substring_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_admin, "_PROFILE_LIST_PAGE", 2)
    pages = {
        "0": [{"bank_id": "shared-a"}, {"bank_id": "shared-b"}],
        "2": [{"bank_id": "shared-c"}, {"bank_id": "shared", "name": "Shared"}],
    }
    offsets: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        offset = request.url.params.get("offset", "0")
        offsets.append(offset)
        return httpx.Response(200, json={"banks": pages.get(offset, []), "total": 4})

    with _paged_client(handler) as c:
        r = c.get("/api/memory/banks/shared/profile")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Shared"
    assert offsets == ["0", "2"]


def test_profile_get_stops_when_the_listing_is_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_admin, "_PROFILE_LIST_PAGE", 2)
    offsets: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        offsets.append(offset)
        banks = [{"bank_id": f"shared-{offset}"}, {"bank_id": f"shared-{offset + 1}"}]
        return httpx.Response(200, json={"banks": banks if offset < 4 else [], "total": 4})

    with _paged_client(handler) as c:
        r = c.get("/api/memory/banks/shared/profile")
    assert r.status_code == 404
    assert offsets == [0, 2]


def test_bank_stats_placeholder_for_an_alias_is_not_a_404(
    client: TestClient, recorder: _Recorder
) -> None:
    # An empty real bank addressed by its 1.0 alias answers the all-zero
    # placeholder; the existence check must accept the alias.
    recorder.respond(
        "GET",
        "/v1/default/banks/household/stats",
        200,
        {"total_nodes": 0, "total_links": 0, "total_documents": 0},
    )
    recorder.respond(
        "GET",
        "/v1/default/banks",
        200,
        {"banks": [{"bank_id": "shared", "matched_aliases": ["household"]}], "total": 1},
    )
    r = client.get("/api/memory/banks/household/stats")
    assert r.status_code == 200, r.text


def test_admin_surface_reads_private_documents_in_full(
    client: TestClient, recorder: _Recorder
) -> None:
    """#3573: the agent read tools hold back other agents' private memory; the
    operator's admin surface does not, and is not routed through them."""
    private = {"id": "a-priv", "tags": ["visibility:private", "agent:alice"]}
    recorder.respond(
        "GET", "/v1/default/banks/shared/documents", 200, {"items": [private], "total": 1}
    )
    recorder.respond(
        "GET",
        "/v1/default/banks/shared/documents/a-priv",
        200,
        {**private, "original_text": "alice's secret"},
    )
    listed = client.get("/api/memory/banks/shared/documents")
    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()["items"]] == ["a-priv"]
    doc = client.get("/api/memory/banks/shared/documents/a-priv")
    assert doc.status_code == 200
    assert doc.json()["original_text"] == "alice's secret"


def test_shared_bank_delete_is_refused(client: TestClient, recorder: _Recorder) -> None:
    """#4651: the shared bank is never deleted, confirmed or not."""
    for url in (
        "/api/memory/banks/hal0:shared",
        "/api/memory/banks/hal0:shared?confirm=hal0:shared",
        # Other spellings of the same bank: case, a percent-encoded colon, the legacy name.
        "/api/memory/banks/HAL0:Shared?confirm=HAL0:Shared",
        "/api/memory/banks/hal0%3Ashared?confirm=hal0:shared",
        "/api/memory/banks/shared?confirm=shared",
        "/api/memory/banks/Shared",
    ):
        r = client.delete(url)
        assert r.status_code == 403
        err = r.json()["error"]
        assert err["code"] == "memory.shared_bank_protected"
        assert "cannot be deleted" in err["message"]
    assert not any(rq["method"] == "DELETE" for rq in recorder.requests)
    # An ordinary bank still deletes.
    assert client.delete("/api/memory/banks/scratch?confirm=scratch").status_code == 200
